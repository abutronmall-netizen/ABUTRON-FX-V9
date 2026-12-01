"""DEMO-gated agentic runtime for ABUTRON V9.

Replaces the deployed ``agentic_runtime_ro.py`` empty-candles smoke test
with a real broker-native decision pass, gated by connection environment
and activation state.

Gating rules (fail-closed):

* **Shadow decision** (real M5 candles + quotes -> brain): runs for any
  authenticated DEMO connection. LIVE connections may run the shadow
  pass read-only but will never dispatch orders.
* **Order dispatch**: only DEMO connections with ``effective_on=1`` and
  independently certified exposure may dispatch via the existing
  ``NativeDispatcher``. LIVE connections are blocked unless
  ``effective_on=1`` AND a distinct live authorization exists.
* **HOLD/reject preserved**: the brain's actual decision is recorded.
  No BUY/SELL is forced and no candidate is fabricated.
* **No fake ACK**: broker execution status is distinct from the brain
  decision. A candidate is NOT a broker-certified fill.

The existing ``AgenticDecisionEngine``, ``BrokerNativeMarketDataAdapter``,
``NativeDispatcher``, RiskGate and CRM are used unchanged — this module
wires them together with the correct gating.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..db import engine_db
from ..events import make_event
from ..execution.dispatcher import NativeDispatcher
from ..execution.receipts import ReceiptManager
from ..execution.writer_gateway import SingleWriterGateway
from .market_data import (BrokerNativeMarketDataAdapter, MarketDataError,
                          run_shadow_decision_pass)
from .operator_override import OperatorOverride, load_override
from .production import AgenticDecisionEngine


@dataclass
class AgenticRuntimeResult:
    """Result of one agentic runtime pass."""

    connection_id: str
    environment: str
    effective_on: bool
    decision_mode: str
    evaluated_symbols: List[str] = field(default_factory=list)
    candle_count: int = 0
    quote_count: int = 0
    candidates_generated: int = 0
    candidates: List[Dict[str, Any]] = field(default_factory=list)
    dispatch_results: List[Dict[str, Any]] = field(default_factory=list)
    reserved_candidate_ids: List[str] = field(default_factory=list)
    dispatch_blocked: bool = False
    dispatch_reason: str = ""
    broker_native_signal_certified: bool = False
    shadow_decision_evaluated: bool = False
    source_hash: str = ""
    source_ts: float = 0.0
    persisted_candidate_ids: List[str] = field(default_factory=list)
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "connection_id": self.connection_id,
            "environment": self.environment,
            "effective_on": self.effective_on,
            "decision_mode": self.decision_mode,
            "evaluated_symbols": self.evaluated_symbols,
            "candle_count": self.candle_count,
            "quote_count": self.quote_count,
            "candidates_generated": self.candidates_generated,
            "candidates": self.candidates,
            "dispatch_results": self.dispatch_results,
            "reserved_candidate_ids": self.reserved_candidate_ids,
            "dispatch_blocked": self.dispatch_blocked,
            "dispatch_reason": self.dispatch_reason,
            "broker_native_signal_certified": self.broker_native_signal_certified,
            "shadow_decision_evaluated": self.shadow_decision_evaluated,
            "source_hash": self.source_hash,
            "source_ts": self.source_ts,
            "persisted_candidate_ids": self.persisted_candidate_ids,
            "error": self.error,
        }


def _load_account(connection_id: str) -> Optional[Dict[str, Any]]:
    """Load the account row, or None if not found."""
    return engine_db.get_account(connection_id)


def _is_demo(account: Dict[str, Any]) -> bool:
    return str(account.get("environment", "")).lower() == "demo"


def _is_live_authorized(connection_id: str,
                        account: Dict[str, Any]) -> bool:
    """Check distinct live authorization.

    LIVE requires ``effective_on=1`` AND an authenticated live intent
    record. DEMO effective-ON does NOT authorize LIVE trading.
    """
    if not account.get("effective_on"):
        return False
    intent = engine_db.get_live_intent(connection_id)
    if intent is None:
        return False
    return bool(intent.get("authorized", 0))




def _persist_candidates(
    candidates: List[Any],
    *,
    connection_id: str,
    event_log: Any,
) -> List[str]:
    """Persist brain-generated candidates into the dispatch queue.

    Converts each ``Candidate`` to a ``CandidateRow`` dict via
    ``to_row()`` and persists it with ``execution_state="RESERVED"`` so
    the existing ``NativeDispatcher.dispatch_account()`` can pick it up.

    Returns the list of persisted candidate IDs. Fail-closed: if
    persistence fails for a candidate, it is skipped and logged.
    """
    from ..apex.engine import Candidate

    persisted_ids: List[str] = []
    for cand in candidates:
        if not isinstance(cand, Candidate):
            continue
        cand.reserved = True
        row = cand.to_row()
        row["execution_state"] = "RESERVED"
        try:
            if engine_db.add_candidate(row):
                persisted_ids.append(cand.candidate_id)
                event_log.append(make_event(
                    "agentic.candidate_persisted",
                    connection_id=connection_id,
                    order_request_id=cand.candidate_id,
                    execution_state="RESERVED",
                    reason_code="DECISION_TO_DISPATCH_CONNECTED",
                    payload={
                        "symbol": cand.symbol,
                        "direction": cand.direction,
                        "volume": cand.volume,
                        "stop_loss": cand.stop_loss,
                        "take_profit": cand.take_profit,
                    }))
            else:
                # Duplicate replay_key (at-most-once) — skip, don't re-add.
                event_log.append(make_event(
                    "agentic.candidate_duplicate",
                    connection_id=connection_id,
                    order_request_id=cand.candidate_id,
                    execution_state="RESERVED",
                    reason_code="DUPLICATE_REPLAY_KEY",
                    payload={"replay_key": cand.replay_key}))
        except Exception as exc:
            event_log.append(make_event(
                "agentic.candidate_persist_error",
                connection_id=connection_id,
                order_request_id=cand.candidate_id,
                execution_state="PERSIST_ERROR",
                reason_code="CANDIDATE_PERSIST_FAILED",
                payload={"error": str(exc)}))
    return persisted_ids

def run_agentic_pass(
    connection_id: str,
    *,
    broker: str = "",
    owner_id: str = "",
    engine: Optional[AgenticDecisionEngine] = None,
    adapter: Optional[BrokerNativeMarketDataAdapter] = None,
    dispatcher: Optional[NativeDispatcher] = None,
    since: Optional[float] = None,
    event_log: Optional[Any] = None,
    override: Optional[OperatorOverride] = None,
    native_specs: Optional[Dict[str, Dict[str, Any]]] = None,
    owner_open_risk_usd: Optional[float] = None,
    owner_equity_usd: Optional[float] = None,
    native_writer: Optional[Dict[str, str]] = None,
    owner_native_authority: Any = None,
    brain_model_sha256: str = "",
    brain_model_source: str = "",
) -> AgenticRuntimeResult:
    """Run one full agentic pass: real data -> brain -> gated dispatch.

    ``override`` is an explicit, logged, scoped operator override that
    allows dispatch past the ``DEMO_NOT_EFFECTIVE_ON`` and
    ``LIVE_NOT_AUTHORIZED`` policy gates. It does NOT bypass:

    * Market data errors (data correctness — non-negotiable)
    * Exposure certification inside ``NativeDispatcher`` (20% ceiling,
      0.15%/trade, R:R >= 1.50 — real risk invariants)

    Every bypass is logged with the operator identity, the gate that
    was bypassed, and the current risk state.
    """
    # Account-bound V9 writers use the proven native broker sizing/arm path.
    # Generic callers retain the existing decision-to-dispatch behavior.
    if native_specs is not None or native_writer is not None:
        return _run_native_agentic_pass(
            connection_id, broker=broker, owner_id=owner_id,
            engine=engine, adapter=adapter, dispatcher=dispatcher,
            since=since, event_log=event_log, override=override,
            native_specs=native_specs,
            owner_open_risk_usd=owner_open_risk_usd,
            owner_equity_usd=owner_equity_usd,
            native_writer=native_writer,
            owner_native_authority=owner_native_authority,
            brain_model_sha256=brain_model_sha256,
            brain_model_source=brain_model_source)

    log = event_log or engine_db.event_log

    # --- Load account and determine gating --------------------------
    account = _load_account(connection_id)
    if account is None:
        return AgenticRuntimeResult(
            connection_id=connection_id, environment="unknown",
            effective_on=False, decision_mode="ACCOUNT_NOT_FOUND",
            error="account not found for connection_id")

    is_demo = _is_demo(account)
    environment = account.get("environment", "unknown")
    effective_on = bool(account.get("effective_on"))

    # Resolve broker/owner from account if not explicitly provided.
    if not broker:
        broker = account.get("broker", "")
    if not owner_id:
        owner_id = account.get("owner_id", "")

    # --- Build the adapter and engine --------------------------------
    if adapter is None:
        adapter = BrokerNativeMarketDataAdapter(
            connection_id=connection_id,
            broker=broker,
            login=int(account.get("mt5_login", 0)),
            server=account.get("server", ""),
        )
    if engine is None:
        engine = AgenticDecisionEngine(live=False)

    # --- Run the real-data shadow decision pass ---------------------
    try:
        shadow = run_shadow_decision_pass(
            engine, adapter,
            connection_id=connection_id,
            broker=broker,
            owner_id=owner_id,
            account=account,
            equity=float(account.get("equity", 0.0) or 0.0),
            since=since,
        )
    except MarketDataError as exc:
        log.append(make_event(
            "agentic.market_data_error", connection_id=connection_id,
            broker=broker, execution_state="MARKET_DATA_ERROR",
            reason_code="MARKET_DATA_REJECTED",
            payload={"error": str(exc)}))
        return AgenticRuntimeResult(
            connection_id=connection_id, environment=environment,
            effective_on=effective_on,
            decision_mode="MARKET_DATA_ERROR",
            error=str(exc))

    result = AgenticRuntimeResult(
        connection_id=connection_id,
        environment=environment,
        effective_on=effective_on,
        decision_mode=shadow.get("decision_mode", "UNKNOWN"),
        evaluated_symbols=shadow.get("evaluated_symbols", []),
        candle_count=shadow.get("candle_count", 0),
        quote_count=shadow.get("quote_count", 0),
        candidates_generated=shadow.get("candidates_generated", 0),
        candidates=shadow.get("candidates", []),
        broker_native_signal_certified=shadow.get(
            "broker_native_signal_certified", False),
        shadow_decision_evaluated=shadow.get(
            "shadow_decision_evaluated", False),
        source_hash=shadow.get("source_hash", ""),
        source_ts=shadow.get("source_ts", 0.0),
    )

    # --- Persist candidates into the dispatch queue ----------------
    # Connect the decision engine to the dispatcher: persist brain-
    # generated candidates as RESERVED rows so NativeDispatcher can
    # pick them up. This closes the gap where decisions were generated
    # but never reached the dispatch queue.
    raw_candidates = shadow.get("_raw_candidates", [])
    if raw_candidates:
        persisted_ids = _persist_candidates(
            raw_candidates, connection_id=connection_id, event_log=log)
        result.persisted_candidate_ids = persisted_ids
        # candidates_generated reflects the brain's output; the persisted
        # list shows what reached the dispatch queue.

    # --- Gated dispatch ------------------------------------------
    # DEMO: dispatch only if effective_on AND exposure certified.
    # LIVE: never dispatch unless effective_on AND distinct live intent.
    # An operator override can bypass the policy gates (effective_on,
    # live authorization) but NOT market data errors or exposure
    # certification. Every bypass is logged.
    candidates = shadow.get("candidates", [])

    if not candidates:
        # No approved candidate -- HOLD/reject. Nothing to dispatch.
        log.append(make_event(
            "agentic.hold_no_dispatch", connection_id=connection_id,
            broker=broker, execution_state="HOLD",
            reason_code="NO_APPROVED_CANDIDATE"))
        return result

    # Resolve the override (load from config if not passed directly).
    if override is None:
        override = load_override()

    def _log_bypass(gate: str, ov: OperatorOverride) -> None:
        log.append(make_event(
            "agentic.override_bypass", connection_id=connection_id,
            broker=broker, execution_state="DISPATCH_OVERRIDDEN",
            reason_code=gate,
            payload={
                "authorized_by": ov.authorized_by,
                "authorized_at": ov.authorized_at,
                "reason": ov.reason,
                "gate_bypassed": gate,
                "risk_state": {
                    "environment": environment,
                    "effective_on": effective_on,
                    "candidates_generated": result.candidates_generated,
                },
            }))

    if is_demo:
        if not effective_on and not (override and override.covers(connection_id)):
            result.dispatch_blocked = True
            result.dispatch_reason = "DEMO_NOT_EFFECTIVE_ON"
            log.append(make_event(
                "agentic.dispatch_blocked", connection_id=connection_id,
                broker=broker, execution_state="BLOCKED",
                reason_code="DEMO_NOT_EFFECTIVE_ON"))
            return result
        if not effective_on and override and override.covers(connection_id):
            _log_bypass("DEMO_NOT_EFFECTIVE_ON", override)
        # DEMO dispatch is gated by the existing exposure certification
        # inside NativeDispatcher.dispatch_account(). No additional gate
        # is needed -- the dispatcher blocks on BLOCKED_INCOMPLETE_EXPOSURE.
    elif not _is_live_authorized(connection_id, account):
        if override and override.covers(connection_id):
            _log_bypass("LIVE_NOT_AUTHORIZED", override)
        else:
            result.dispatch_blocked = True
            result.dispatch_reason = "LIVE_NOT_AUTHORIZED"
            log.append(make_event(
                "agentic.dispatch_blocked", connection_id=connection_id,
                broker=broker, execution_state="BLOCKED",
                reason_code="LIVE_NOT_AUTHORIZED"))
            return result

    # --- Dispatch via the existing NativeDispatcher -----------------
    if dispatcher is None:
        dispatcher = NativeDispatcher(
            event_log=log,
            gateway=SingleWriterGateway(event_log=log),
            receipt_mgr=ReceiptManager(event_log=log),
        )

    dispatch_result = dispatcher.dispatch_account(connection_id)
    result.dispatch_results = dispatch_result.get("details", [])
    if dispatch_result.get("error"):
        result.dispatch_blocked = True
        result.dispatch_reason = dispatch_result["error"]

    log.append(make_event(
        "agentic.dispatch_complete", connection_id=connection_id,
        broker=broker, execution_state="DISPATCHED",
        payload={
            "sent": dispatch_result.get("sent", 0),
            "ack": dispatch_result.get("ack", 0),
            "unknown": dispatch_result.get("unknown", 0),
            "rejected": dispatch_result.get("rejected", 0),
            "error": dispatch_result.get("error", ""),
        }))

    return result


def _run_native_agentic_pass(
    connection_id: str,
    *,
    broker: str = "",
    owner_id: str = "",
    engine: Optional[AgenticDecisionEngine] = None,
    adapter: Optional[BrokerNativeMarketDataAdapter] = None,
    dispatcher: Optional[NativeDispatcher] = None,
    since: Optional[float] = None,
    event_log: Optional[Any] = None,
    override: Optional[OperatorOverride] = None,
    native_specs: Optional[Dict[str, Dict[str, Any]]] = None,
    owner_open_risk_usd: Optional[float] = None,
    owner_equity_usd: Optional[float] = None,
    native_writer: Optional[Dict[str, str]] = None,
    owner_native_authority: Any = None,
    brain_model_sha256: str = "",
    brain_model_source: str = "",
) -> AgenticRuntimeResult:
    """Run one full agentic pass: real data -> brain -> gated dispatch.

    ``override`` is an explicit, logged, scoped operator override that
    allows dispatch past the ``DEMO_NOT_EFFECTIVE_ON`` and
    ``LIVE_NOT_AUTHORIZED`` policy gates. It does NOT bypass:

    * Market data errors (data correctness — non-negotiable)
    * Exposure certification inside ``NativeDispatcher`` (20% ceiling,
      0.15%/trade, R:R >= 1.50 — real risk invariants)

    Every bypass is logged with the operator identity, the gate that
    was bypassed, and the current risk state.
    """
    log = event_log or engine_db.event_log

    # --- Load account and determine gating --------------------------
    account = _load_account(connection_id)
    if account is None:
        return AgenticRuntimeResult(
            connection_id=connection_id, environment="unknown",
            effective_on=False, decision_mode="ACCOUNT_NOT_FOUND",
            error="account not found for connection_id")

    is_demo = _is_demo(account)
    environment = account.get("environment", "unknown")
    effective_on = bool(account.get("effective_on"))

    # Resolve broker/owner from account if not explicitly provided.
    if not broker:
        broker = account.get("broker", "")
    if not owner_id:
        owner_id = account.get("owner_id", "")

    # --- Build the adapter and engine --------------------------------
    if adapter is None:
        adapter = BrokerNativeMarketDataAdapter(
            connection_id=connection_id,
            broker=broker,
            login=int(account.get("mt5_login", 0)),
            server=account.get("server", ""),
        )
    if engine is None:
        engine = AgenticDecisionEngine(live=False)

    # --- Run the real-data shadow decision pass ---------------------
    try:
        shadow = run_shadow_decision_pass(
            engine, adapter,
            connection_id=connection_id,
            broker=broker,
            owner_id=owner_id,
            account=account,
            equity=float(account.get("equity", 0.0) or 0.0),
            since=since,
        )
    except MarketDataError as exc:
        log.append(make_event(
            "agentic.market_data_error", connection_id=connection_id,
            broker=broker, execution_state="MARKET_DATA_ERROR",
            reason_code="MARKET_DATA_REJECTED",
            payload={"error": str(exc)}))
        return AgenticRuntimeResult(
            connection_id=connection_id, environment=environment,
            effective_on=effective_on,
            decision_mode="MARKET_DATA_ERROR",
            error=str(exc))

    result = AgenticRuntimeResult(
        connection_id=connection_id,
        environment=environment,
        effective_on=effective_on,
        decision_mode=shadow.get("decision_mode", "UNKNOWN"),
        evaluated_symbols=shadow.get("evaluated_symbols", []),
        candle_count=shadow.get("candle_count", 0),
        quote_count=shadow.get("quote_count", 0),
        candidates_generated=shadow.get("candidates_generated", 0),
        candidates=shadow.get("candidates", []),
        broker_native_signal_certified=shadow.get(
            "broker_native_signal_certified", False),
        shadow_decision_evaluated=shadow.get(
            "shadow_decision_evaluated", False),
        source_hash=shadow.get("source_hash", ""),
        source_ts=shadow.get("source_ts", 0.0),
    )

    # The brain's proposed quantity is NOT native MT5 lots. Do not persist
    # or dispatch it here; native broker sizing runs AFTER account authorization.
    # The one canonical reservation path is below.

    # --- Gated dispatch ------------------------------------------
    # DEMO: dispatch only if effective_on AND exposure certified.
    # LIVE: never dispatch unless effective_on AND distinct live intent.
    # An operator override can bypass the policy gates (effective_on,
    # live authorization) but NOT market data errors or exposure
    # certification. Every bypass is logged.
    candidates = shadow.get("candidates", [])

    # --- p20: TREND_H4_V6 replaces the brain/M15 candidates for NEW entries ---
    import os as _tf_os
    _tf_on = _tf_os.environ.get("ABUTRON_STRATEGY", "").strip().upper() == "TREND_H4_V6"
    _tf_shadow = False
    if _tf_on:
        from . import trend_h4 as _tf
        _tf_shadow = _tf.mode() != "enforce"
        _brain_n = len(candidates)
        try:
            candidates, _tf_info = _tf.trend_candidates(adapter, native_specs or {})
        except Exception as exc:  # noqa: BLE001 - fail closed: no TF candidates
            candidates, _tf_info = [], {"error": type(exc).__name__ + ":" + str(exc)[:160]}
        log.append(make_event(
            "agentic.trend_h4", connection_id=connection_id, broker=broker,
            execution_state="EVALUATING",
            reason_code="TREND_H4_V6_" + ("SHADOW" if _tf_shadow else "ENFORCE"),
            payload=dict(_tf_info, brain_candidates_discarded=_brain_n,
                         tf_candidates=len(candidates))))
        result.candidates = candidates
        result.candidates_generated = len(candidates)

    # --- p21: DIPBUY (US index mean reversion) runs IN PARALLEL with the above ---
    from . import dipbuy as _db
    _db_on = _db.enabled()
    _db_shadow = _db.mode() != "enforce"
    _db_ready, _db_not_ready = (True, "") if _db_shadow else _db.enforce_ready_full()
    _db_syms = set(_db.symbols()) if _db_on else set()
    if _db_on:
        try:
            _db_cands, _db_info = _db.dipbuy_candidates(adapter, native_specs or {})
        except Exception as exc:  # noqa: BLE001 - fail closed: no DIPBUY candidates
            _db_cands, _db_info = [], {"error": type(exc).__name__ + ":" + str(exc)[:160]}
        for _x in _db_info.get("exits", []) or []:
            log.append(make_event(
                "agentic.dipbuy_exit", connection_id=connection_id, broker=broker,
                symbol=_x.get("symbol"), order_request_id=_x.get("candidate_id"),
                execution_state=("SHADOW_NOT_SENT" if _db_shadow else "CLOSE_NOT_AVAILABLE"),
                reason_code="DIPBUY_EXIT_" + str(_x.get("reason")), payload=_x))
        if _db_info.get("decision") != "OUTSIDE_1555_NY_WINDOW" or _db_cands:
            log.append(make_event(
                "agentic.dipbuy", connection_id=connection_id, broker=broker,
                execution_state="EVALUATING",
                reason_code="DIPBUY_" + ("SHADOW" if _db_shadow else "ENFORCE"),
                payload=dict(_db_info, dipbuy_candidates=len(_db_cands),
                             enforce_ready=_db_ready, enforce_block=_db_not_ready)))
        if _db_cands:
            candidates = list(candidates) + list(_db_cands)
            result.candidates = candidates
            result.candidates_generated = len(candidates)

    # --- Entry-quality gate (demo, opt-in via ABUTRON_ENTRY_QUALITY_GATE=1) ---
    import os as _eq_os
    _eq_gate = None
    if _eq_os.environ.get("ABUTRON_ENTRY_QUALITY_GATE") == "1":
        try:
            from .entry_quality_gate import EntryQualityGate
            _eq_gate = EntryQualityGate.from_env(
                connection_id=connection_id, adapter=adapter, event_log=log)
            _eq_gate.observe()
        except Exception as exc:  # fail-safe: enforce blocks, shadow logs
            _eq_gate = None
            log.append(make_event(
                "agentic.entry_quality", connection_id=connection_id,
                broker=broker, execution_state="GATE_UNAVAILABLE",
                reason_code="ENTRY_QUALITY_GATE_UNAVAILABLE",
                payload={"error": type(exc).__name__}))
            if _eq_os.environ.get("ABUTRON_EQ_MODE", "shadow").strip().lower() == "enforce":
                result.dispatch_blocked = True
                result.dispatch_reason = "ENTRY_QUALITY_GATE_UNAVAILABLE"
                return result

    if not candidates:
        # No approved candidate -- HOLD/reject. Nothing to dispatch.
        log.append(make_event(
            "agentic.hold_no_dispatch", connection_id=connection_id,
            broker=broker, execution_state="HOLD",
            reason_code="NO_APPROVED_CANDIDATE"))
        return result

    # Resolve the override (load from config if not passed directly).
    if override is None:
        override = load_override()

    def _log_bypass(gate: str, ov: OperatorOverride) -> None:
        log.append(make_event(
            "agentic.override_bypass", connection_id=connection_id,
            broker=broker, execution_state="DISPATCH_OVERRIDDEN",
            reason_code=gate,
            payload={
                "authorized_by": ov.authorized_by,
                "authorized_at": ov.authorized_at,
                "reason": ov.reason,
                "gate_bypassed": gate,
                "risk_state": {
                    "environment": environment,
                    "effective_on": effective_on,
                    "candidates_generated": result.candidates_generated,
                },
            }))

    if is_demo:
        if not effective_on and not (override and override.covers(connection_id)):
            result.dispatch_blocked = True
            result.dispatch_reason = "DEMO_NOT_EFFECTIVE_ON"
            log.append(make_event(
                "agentic.dispatch_blocked", connection_id=connection_id,
                broker=broker, execution_state="BLOCKED",
                reason_code="DEMO_NOT_EFFECTIVE_ON"))
            return result
        if not effective_on and override and override.covers(connection_id):
            _log_bypass("DEMO_NOT_EFFECTIVE_ON", override)
        # DEMO dispatch is gated by the existing exposure certification
        # inside NativeDispatcher.dispatch_account(). No additional gate
        # is needed -- the dispatcher blocks on BLOCKED_INCOMPLETE_EXPOSURE.
    elif not _is_live_authorized(connection_id, account):
        if override and override.covers(connection_id):
            _log_bypass("LIVE_NOT_AUTHORIZED", override)
        else:
            result.dispatch_blocked = True
            result.dispatch_reason = "LIVE_NOT_AUTHORIZED"
            log.append(make_event(
                "agentic.dispatch_blocked", connection_id=connection_id,
                broker=broker, execution_state="BLOCKED",
                reason_code="LIVE_NOT_AUTHORIZED"))
            return result

    # --- Real agentic candidates -> account-scoped native reservations ---
    # The AI quantity is NOT a broker lot size. Convert only from current
    # account-bound native contract/quote/OrderCalcProfit evidence.
    if native_specs is None or owner_open_risk_usd is None or owner_equity_usd is None:
        result.dispatch_blocked = True
        result.dispatch_reason = "NATIVE_BROKER_ORDER_GEOMETRY_MISSING"
        return result
    # A model decision is not a reservation until an account-native EA
    # can actually receive it. Prevent orphaned/stale queued decisions.
    gateway = None
    if dispatcher is None:
        if not native_writer:
            result.dispatch_blocked = True
            result.dispatch_reason = "ACCOUNT_NATIVE_EA_ATTACHMENT_MISSING"
            return result
        # MQL5 native ActivationRevision is HMAC(secret, connection|seed).
        # CRM revision is a separate account control, checked independently.
        import os
        from ..crypto import hmac_sign
        if str(native_writer.get("crm_activation_revision", "")) != str(account.get("activation_revision", "")):
            result.dispatch_blocked = True
            result.dispatch_reason = "CRM_ACTIVATION_REVISION_CHANGED"
            return result
        try:
            seed = int(native_writer["activation_seed"])
            existing_secret = bool(native_writer.get("use_existing_secret", False))
            secret = (SingleWriterGateway.read_existing_secret(
                native_writer["mql5_files_dir"]) if existing_secret else
                os.environ["ABUTRON_ACTIVATION_SECRET"])
            native_rev = hmac_sign(secret, connection_id + "|" + str(seed))
        except (KeyError, ValueError, TypeError, OSError):
            result.dispatch_blocked = True
            result.dispatch_reason = "NATIVE_EA_ACTIVATION_SEED_NOT_BOUND"
            return result
        gateway = SingleWriterGateway(event_log=log)
        status = gateway.arm(
            connection_id=connection_id,
            ea_path=native_writer["ea_path"],
            expected_sha256=native_writer["ea_sha256"],
            activation_revision=native_rev,
            broker=broker,
            mql5_files_dir=native_writer["mql5_files_dir"],
            existing_secret=existing_secret,
        )
        if not status.armed:
            result.dispatch_blocked = True
            result.dispatch_reason = "ACCOUNT_NATIVE_EA_NOT_ARMED"
            return result

    from types import SimpleNamespace
    from ..execution.native_agentic_sizing import (
        NativeSizingError, plan_native_agentic_order)
    import json
    from ..config import utc_now
    # Reserve against one shared owner budget. Two simultaneous symbols must
    # not each consume the same remaining stop-risk headroom.
    if broker == "FP Markets":
        sizing_cap = float(account["per_trade_risk_pct"]) / 100.0
    elif str(account.get("environment", "")).lower() == "demo":
        # The connected DEMO account policy determines sizing on every Deriv account.
        sizing_cap = float(account["per_trade_risk_pct"]) / 100.0
    else:
        sizing_cap = 0.0015
    reserved_owner_risk_usd = float(owner_open_risk_usd)
    _watch_only = {s.strip() for s in _eq_os.environ.get(
        "ABUTRON_WATCH_ONLY_SYMBOLS", "").split(",") if s.strip()}
    for cand in candidates:
        _eq_floor = None
        _eq_info = None
        _is_db_cand = _db_on and _db.is_db(cand)
        if _is_db_cand and not _db_shadow and (not _db_ready or _eq_gate is None):
            # p21: DIPBUY enforce needs a close path + own magic on the EA, and the account guards.
            _why = _db_not_ready or "DIPBUY_GUARDS_UNAVAILABLE"
            log.append(make_event(
                "agentic.dipbuy_blocked", connection_id=connection_id, broker=broker,
                symbol=cand.get("symbol"), order_request_id=cand.get("candidate_id"),
                execution_state="HOLD", reason_code=_why,
                payload={"symbol": cand.get("symbol"), "arm": cand.get("dipbuy_arm")}))
            _db.drop_unsent(None, cand, _why)
            continue
        # Watch-only symbols (phase 8, demo): scored and logged, never ordered.
        # p21: the watch-only list belongs to the other strategies; DIPBUY trades its own list.
        if str(cand.get("symbol")) in _watch_only and not (
                _is_db_cand and str(cand.get("symbol")) in _db_syms):
            log.append(make_event(
                "agentic.watch_only_symbol", connection_id=connection_id,
                broker=broker, symbol=cand.get("symbol"),
                order_request_id=cand.get("candidate_id"),
                execution_state="HOLD", reason_code="WATCH_ONLY_SYMBOL",
                payload={"symbol": cand.get("symbol"), "direction": cand.get("direction"),
                         "conviction": cand.get("conviction")}))
            if _eq_gate is not None:
                try:
                    _eq_gate.watch_only_hold(cand)
                except Exception:  # noqa: BLE001 - logging only
                    pass
            continue
        _is_tf_cand = _tf_on and cand.get("strategy") == "TREND_H4_V6"
        _own_rules = _is_tf_cand or _is_db_cand
        if (not _own_rules and _eq_gate is not None
                and _eq_os.environ.get("ABUTRON_TREND_ALIGN", "0") == "1"):
            from .entry_quality_gate import mirror_candidate as _ta_mirror
            _ta = _eq_gate.trend_align(cand)
            if _ta.get("action") == "HOLD":
                log.append(make_event(
                    "agentic.trend_align_hold", connection_id=connection_id,
                    broker=broker, symbol=cand.get("symbol"),
                    order_request_id=cand.get("candidate_id"),
                    execution_state="HOLD", reason_code="TREND_ALIGN_HOLD",
                    payload={"direction": cand.get("direction"), "trend": _ta.get("trend"),
                             "htf_m15": _ta.get("htf_m15")}))
                continue
            if _ta.get("action") == "FLIP":
                log.append(make_event(
                    "agentic.trend_align_flip", connection_id=connection_id,
                    broker=broker, symbol=cand.get("symbol"),
                    order_request_id=cand.get("candidate_id"),
                    execution_state="EVALUATING", reason_code="TREND_ALIGN_FLIP",
                    payload={"from": cand.get("direction"), "to": _ta.get("to"),
                             "trend": _ta.get("trend"), "htf_m15": _ta.get("htf_m15")}))
                cand = _ta_mirror(cand, _ta["to"])
        if not _own_rules and _eq_os.environ.get("ABUTRON_VA_BIAS", "0") == "1":
            _va = (_eq_gate.va_bias(cand) if _eq_gate is not None
                   else {"action": "HOLD", "reason": "VA_BIAS_NO_GATE"})
            _va_payload = {k: _va.get(k) for k in ("side", "price", "bias", "VAH", "VAL", "POC",
                                                   "prior_server_day", "bars", "source")}
            if _va.get("action") != "ALLOW":
                log.append(make_event(
                    "agentic.va_bias_hold", connection_id=connection_id,
                    broker=broker, symbol=cand.get("symbol"),
                    order_request_id=cand.get("candidate_id"),
                    execution_state="HOLD", reason_code=str(_va.get("reason") or "VA_BIAS_HOLD"),
                    payload=_va_payload))
                continue
            log.append(make_event(
                "agentic.va_bias_allow", connection_id=connection_id,
                broker=broker, symbol=cand.get("symbol"),
                order_request_id=cand.get("candidate_id"),
                execution_state="EVALUATING", reason_code=str(_va.get("reason")),
                payload=_va_payload))
        if _eq_gate is not None:
            _eq_block, _eq_dec, _eq_mode = _eq_gate.check(cand)
            _eq_info = {"mode": _eq_mode, "would_block": not _eq_dec.allow,
                        "reasons": _eq_dec.reasons,
                        "min_stop_distance": _eq_dec.min_stop_distance}
            if getattr(_eq_dec, "htf", None):
                _eq_info["regime_v2"] = _eq_dec.htf.get("label")
                _eq_info["htf_m15"] = (_eq_dec.htf.get("m15") or {}).get("state")
                _eq_info["htf_h1_bias"] = _eq_dec.htf.get("h1_bias")
            if _eq_block:
                if _is_db_cand:
                    _db.drop_unsent(None, cand, "ENTRY_QUALITY_" + "+".join(_eq_dec.reasons))
                result.dispatch_reason = "ENTRY_QUALITY_BLOCKED"
                log.append(make_event(
                    "agentic.entry_quality_blocked", connection_id=connection_id,
                    broker=broker, symbol=cand.get("symbol"),
                    order_request_id=cand.get("candidate_id"),
                    execution_state="HOLD",
                    reason_code="ENTRY_QUALITY_" + "+".join(_eq_dec.reasons),
                    payload=_eq_info))
                continue
            if _eq_mode == "enforce":
                _eq_floor = _eq_dec.min_stop_distance
        # Flat sizing (demo, env-gated): same risk share on every trade instead
        # of the model's conviction-scaled share. Unset/invalid = unchanged.
        _rf_used = float(cand.get("risk_fraction", 0.0) or 0.0)
        _rf_flat_raw = _eq_os.environ.get("ABUTRON_RISK_FRACTION_FLAT", "").strip()
        _rf_flat = None
        if _rf_flat_raw:
            try:
                _v = float(_rf_flat_raw)
                if 0.0 < _v <= 1.0:
                    _rf_flat = _v
            except ValueError:
                _rf_flat = None
        _plan_cand = dict(cand)
        _trade_cap = sizing_cap
        _db_capped = False
        if _is_db_cand:
            # p21: DIPBUY sizes by its own rule (0.5 % per R; MR1 stop = 1.5R) but never above the
            # effective per-trade cap every V9 demo order gets (CRM cap x ABUTRON_RISK_FRACTION_FLAT).
            _trade_cap, _db_capped = _db.sizing_pct(cand, sizing_cap, _rf_flat)
            _rf_flat = None
            _rf_used = 1.0
            _plan_cand["risk_fraction"] = 1.0
        elif _rf_flat is not None:
            _plan_cand["risk_fraction"] = _rf_flat
            _rf_used = _rf_flat
        try:
            plan = plan_native_agentic_order(
                SimpleNamespace(**_plan_cand), native_specs[cand["symbol"]],
                equity_usd=float(account.get("equity", 0.0)),
                owner_open_risk_usd=reserved_owner_risk_usd,
                owner_equity_usd=float(owner_equity_usd),
                per_trade_risk_pct=_trade_cap,
                min_stop_distance=(None if _own_rules else _eq_floor),
                rr=(cand.get("rr") if _own_rules else None))
        except (KeyError, ValueError, TypeError, NativeSizingError) as exc:
            if _is_db_cand:
                _db.drop_unsent(None, cand, "SIZING_" + type(exc).__name__)
            log.append(make_event(
                "agentic.native_plan_rejected", connection_id=connection_id,
                broker=broker, symbol=cand.get("symbol"),
                execution_state="HOLD",
                reason_code="BROKER_NATIVE_ORDER_GEOMETRY_INVALID",
                payload={"sizing_error": type(exc).__name__,
                         "sizing_reason": str(exc),
                         "symbol": cand.get("symbol")}))
            continue
        # Connection scope is part of the replay key: one symbol/bar on
        # another account must never suppress an independent account.
        replay_key = (connection_id + ":" + str(cand["symbol"]) + ":" +
                      str(cand.get("bar_open", "")) + ":" + str(cand["direction"]))
        original_votes = cand.get("agent_votes") or {}
        # Candidate provenance is created by the trained V9 agent and
        # must survive broker sizing. Historical rows were missing it.
        decision_audit = {
            "source": "AGENTIC_V9",
            "signal_source": original_votes.get("signal_source", ""),
            "brain_model_sha256": brain_model_sha256,
            "brain_model_source": brain_model_source,
            "reasoning_backend": original_votes.get("reasoning_backend", ""),
            "reasoned_intent": str(original_votes.get("intent", "")),
            "reasoning_confidence": original_votes.get("confidence", 0.0),
            "decision_gate_reason": original_votes.get("gate_reason", ""),
            "decision_trace": original_votes.get("trace", []),
            "model_regime": cand.get("regime", ""),
            "model_conviction": cand.get("conviction", 0.0),
            "native_market_source_sha256": cand.get("native_market_source_sha256", ""),
            "closed_bar_source_hash": cand.get("closed_bar_source_hash", ""),
            "native_order_plan": plan,
        }
        if _eq_info is not None:
            decision_audit["entry_quality"] = _eq_info
        if _is_tf_cand:
            decision_audit["strategy"] = "TREND_H4_V6"
            decision_audit["tf_mode"] = "shadow" if _tf_shadow else "enforce"
            decision_audit["tf_stop_dist"] = cand.get("stop_dist")
            decision_audit["tf_atr20_h4"] = cand.get("atr20_h4")
        if _is_db_cand:
            decision_audit["strategy"] = cand.get("strategy")
            decision_audit["dipbuy_mode"] = "shadow" if _db_shadow else "enforce"
            decision_audit["dipbuy_magic"] = cand.get("magic")
            decision_audit["dipbuy_comment"] = cand.get("comment")
            decision_audit["dipbuy_R_points"] = cand.get("R_points")
            decision_audit["dipbuy_trade_cap"] = _trade_cap
            decision_audit["dipbuy_capped_by_crm"] = _db_capped
        if _rf_flat is not None:
            decision_audit["risk_fraction_flat"] = _rf_flat
            decision_audit["model_risk_fraction"] = float(cand.get("risk_fraction", 0.0) or 0.0)
        row = dict(candidate_id=cand["candidate_id"],
                   connection_id=connection_id, owner_id=owner_id,
                   broker=broker, symbol=cand["symbol"],
                   timeframe=str(cand.get("timeframe", "M5")),
                   bar_open=str(cand.get("bar_open", "")),
                   replay_key=replay_key, direction=cand["direction"],
                   conviction=float(cand.get("conviction", 0.0)),
                   agent_votes=json.dumps(decision_audit, default=str),
                   risk_fraction=_rf_used,
                   stop_risk_usd=plan["estimated_stop_risk_usd"],
                   volume=plan["volume"], price=plan["price"],
                   stop_loss=plan["stop_loss"], take_profit=plan["take_profit"],
                   entry_type="CONFIRM", trigger_price=plan["price"],
                   trail_k=2.0, trail_stop=0.0,
                   execution_state="RESERVED",
                   reason_code="V9_BROKER_NATIVE_PLAN",
                   created_at=utc_now(), updated_at=utc_now())
        if _is_tf_cand and _tf_shadow:
            # Shadow: full gate + native sizing evaluated, nothing persisted/reserved/sent.
            log.append(make_event(
                "agentic.trend_h4_shadow", connection_id=connection_id,
                broker=broker, symbol=cand.get("symbol"),
                order_request_id=cand.get("candidate_id"),
                execution_state="SHADOW_NOT_SENT", reason_code="TREND_H4_V6_SHADOW",
                payload={"symbol": cand["symbol"], "direction": cand["direction"],
                         "volume": plan["volume"], "price": plan["price"],
                         "stop_loss": plan["stop_loss"], "take_profit": plan["take_profit"],
                         "stop_risk_usd": plan["estimated_stop_risk_usd"],
                         "tf_stop_dist": cand.get("stop_dist"),
                         "entry_quality": _eq_info}))
            continue
        if _is_db_cand and _db_shadow:
            # Shadow: full gate + native sizing evaluated, nothing persisted/reserved/sent.
            log.append(make_event(
                "agentic.dipbuy_shadow", connection_id=connection_id,
                broker=broker, symbol=cand.get("symbol"),
                order_request_id=cand.get("candidate_id"),
                execution_state="SHADOW_NOT_SENT",
                reason_code="DIPBUY_" + str(cand.get("dipbuy_arm")) + "_SHADOW",
                payload={"symbol": cand["symbol"], "direction": cand["direction"],
                         "arm": cand.get("dipbuy_arm"), "magic": cand.get("magic"),
                         "comment": cand.get("comment"),
                         "volume": plan["volume"], "price": plan["price"],
                         "stop_loss": plan["stop_loss"], "take_profit": plan["take_profit"],
                         "stop_risk_usd": plan["estimated_stop_risk_usd"],
                         "trade_cap": _trade_cap, "capped_by_crm": _db_capped,
                         "entry_quality": _eq_info}))
            continue
        if engine_db.add_candidate(row):
            if _eq_gate is not None:
                _eq_gate.reserved(cand)
            reserved_owner_risk_usd += float(plan["estimated_stop_risk_usd"])
            result.reserved_candidate_ids.append(cand["candidate_id"])
            result.persisted_candidate_ids.append(cand["candidate_id"])
            log.append(make_event(
                "agentic.candidate_persisted", connection_id=connection_id,
                order_request_id=cand["candidate_id"],
                execution_state="RESERVED",
                reason_code="DECISION_TO_DISPATCH_CONNECTED",
                payload={"symbol":cand["symbol"],
                         "direction":cand["direction"],
                         "volume":plan["volume"],
                         "stop_loss":plan["stop_loss"],
                         "take_profit":plan["take_profit"]}))
    if not result.reserved_candidate_ids:
        result.dispatch_blocked = True
        result.dispatch_reason = "NO_NEW_BROKER_SIZED_AGENTIC_CANDIDATES"
        return result

    # --- Use the already-armed native single writer for this account ---
    if dispatcher is None:
        dispatcher = NativeDispatcher(
            event_log=log, gateway=gateway,
            receipt_mgr=ReceiptManager(event_log=log),
            owner_native_authority=owner_native_authority)

    dispatch_result = dispatcher.dispatch_account(
        connection_id, candidate_ids=result.reserved_candidate_ids)
    result.dispatch_results = dispatch_result.get("details", [])
    if dispatch_result.get("error"):
        result.dispatch_blocked = True
        result.dispatch_reason = dispatch_result["error"]

    log.append(make_event(
        "agentic.dispatch_complete", connection_id=connection_id,
        broker=broker, execution_state="DISPATCHED",
        payload={
            "sent": dispatch_result.get("sent", 0),
            "ack": dispatch_result.get("ack", 0),
            "unknown": dispatch_result.get("unknown", 0),
            "rejected": dispatch_result.get("rejected", 0),
            "error": dispatch_result.get("error", ""),
        }))

    return result
