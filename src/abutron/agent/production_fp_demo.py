"""V9 FP Markets DEMO multi-account decision-to-native-MT5 execution runner.

Modeled on the proven Deriv DEMO runner (production_deriv_demo.py).
Each FP Markets DEMO account has its own QA root, activation
authority, and cost report, but shares the same V9 brain, market
data adapter, dispatcher, and native writer infrastructure.

The core engine, RiskGate, NativeDispatcher, and market-data adapter
are broker-agnostic -- they take the broker name as a parameter.
This runner supplies ``broker="FP Markets"`` and FP-specific CRM
resolution and terminal paths.

Production account and activation source: the existing CRM.
Broker identity, data, and owner position risk: genuine native MT5.
Never enables or submits on LIVE.  LIVE FP Markets (9392) requires
a separate authenticated live-intent authorization.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path

from ..feeds.fp_native_cost import FPMarketIdle
from .crm_native_binding import DemoNativeCRM, FP_DEMO_DIAGNOSTIC_EX5_SHA
from ..risk.owner_native_authority import CurrentBrokerOwnerRisk
from ..events import EventLog
from ..feeds.mt5_terminal import Mt5TerminalManager
from .market_data import BrokerNativeMarketDataAdapter, run_shadow_decision_pass
from .production import AgenticDecisionEngine
from .substrate import BrainSubstrate, select_verified_demo_owner_model
from .risk_gate import RiskGate

CRM_DB = "/var/lib/apex-signup/accounts.sqlite3"
MODEL_SHA = "aa7ba415c5aeb4ff745670632323b203c578e198ee51b15e746577dee09e1d5c"
BROKER = "FP Markets"

# FP Markets DEMO account suffixes (from CRM / session manager).
FP_DEMO_ACCOUNTS = ("0512", "1636", "1622", "2582")

# Authorized FP Markets DEMO per-trade risk (percent). The existing FP
# 0512 activation policy uses 0.10% per trade. Configurable via env so
# the runner never silently applies the generic Deriv default (0.15%).
FP_PER_TRADE_RISK_PCT = float(os.environ.get("ABUTRON_FP_PER_TRADE_PCT", "0.10"))


def m5_file_ttl_s() -> float:
    """Bars-file freshness: a closed M5 export is usable for the full 5 minutes."""
    return float(os.environ.get("ABUTRON_M5_FILE_TTL_S", "330") or 330)


def m5_closed_grace_s() -> float:
    """Extra seconds past the 5-minute close window for export lag at the bar edge."""
    return float(os.environ.get("ABUTRON_M5_CLOSED_GRACE_S", "60") or 60)


def closed_m5_window_ok(now: float, last_bar_open: float,
                        bar_s: float = 300.0, grace_s: float | None = None) -> bool:
    """True if the latest closed M5 bar is still the current usable window."""
    grace = m5_closed_grace_s() if grace_s is None else float(grace_s)
    return (now - last_bar_open - bar_s) <= (bar_s + grace)
# Input is percentage points (20.0 -> fraction 0.20) for RiskGate's
# reported portfolio risk-fraction check; the owner drawdown limit is
# separately enforced by the existing risk infrastructure.
FP_PORTFOLIO_CAP_PCT = float(os.environ.get("ABUTRON_FP_PORTFOLIO_CAP_PCT", "20.0"))


class FPNativeMarket:
    """Closed V305 M5 bars paired with this DEMO session's native execution costs."""
    def __init__(self, files, cost, cid, login, server):
        self.files = Path(files)
        self.cost = cost
        self.cid = cid
        self.login = login
        self.server = server

    def read(self, *, connection_id=None, since=None):
        from ..feeds.fp_native_cost import _read_regular
        from ..feeds.feed_quality import Candle, candle_source_hash
        from .market_data import MarketDataError, MarketDataResult
        import math
        now = time.time()
        cost = self.cost
        nonce = cost["worker_nonce"]
        if connection_id != self.cid or not 0 <= now-cost["sample_epoch"] <= 65:
            raise MarketDataError("FP_COST_SESSION_OR_TIMESTAMP_INVALID")
        # V3.07 deep export (>=160 closed M5) when present and current;
        # otherwise the unchanged 70-bar V305 export. Same format/identity.
        text = raw = None
        self.bars_source = "V305"
        if os.environ.get("ABUTRON_FP_DEEP_BARS", "0") == "1":
            deep = self.files/f"ABUTRON_FP_BARSX_V307_{nonce}.txt"
            try:
                text, raw = _read_regular(deep, ttl=m5_file_ttl_s(), max_bytes=4_000_000)
                dl = text.splitlines()
                dh = ["ABUTRON_FP_BARS_V1", nonce, cost["heartbeat_owner"], self.server,
                      str(self.login), "DEMO"]
                if (len(dl) < 9 or dl[:6] != dh or not 0 <= now-int(dl[6]) <= m5_file_ttl_s()
                        or dl[-1] != "END\t"+str(len(dl)-8)):
                    raise MarketDataError("FP_DEEP_BARS_SESSION_OR_COUNT_MISMATCH")
                self.bars_source = "V307_DEEP"
            except Exception:  # noqa: BLE001 - fall back to the V305 export
                text = raw = None
                self.bars_source = "V305"
        if text is None:
            text, raw = _read_regular(self.files/f"ABUTRON_FP_BARS_V305_{nonce}.txt", ttl=m5_file_ttl_s())
        lines = text.splitlines()
        header = ["ABUTRON_FP_BARS_V1", nonce, cost["heartbeat_owner"], self.server, str(self.login), "DEMO"]
        if (len(lines) < 9 or lines[:6] != header or not 0 <= now-int(lines[6]) <= 100
                or lines[-1] != "END\t"+str(len(lines)-8)):
            raise MarketDataError("FP_NATIVE_M5_SESSION_OR_COUNT_MISMATCH")
        if since is not None and min(cost["sample_epoch"],int(lines[6])) < since:
            raise MarketDataError("FP_NATIVE_M5_SAMPLE_STALE")
        offset = cost["broker_clock_offset_seconds"]
        specs = cost["instruments"]
        by_symbol = {s: {} for s in specs}
        def iso(epoch):
            return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for line in lines[7:-1]:
            parts = line.split("\t")
            if len(parts) != 8:
                raise MarketDataError("FP_M5_ROW_MALFORMED")
            symbol, tf = parts[1:3]
            if tf != "M5" or symbol not in specs:
                continue
            opened = int(parts[3])-offset
            if opened + 300 > now:
                continue
            o,h,l,c = map(float,parts[4:])
            if (opened % 300 or opened in by_symbol[symbol] or
                    not all(math.isfinite(v) for v in (o,h,l,c)) or not 0 < l <= min(o,c) <= max(o,c) <= h):
                raise MarketDataError("FP_M5_BAR_INVALID")
            bar = Candle(symbol,"M5",iso(opened),iso(opened+300),o,h,l,c)
            bar.source_hash = candle_source_hash(bar)
            by_symbol[symbol][opened] = bar
        candles = []
        quotes = []
        # p17 pilot: M15 entry bars (env ABUTRON_ENTRY_TF=M15), one decision per M15 close.
        from .m15_entry import entry_tf_m15
        m15_mode = entry_tf_m15()
        m15_sel = m15_reasons = None
        if m15_mode:
            from . import m15_entry as _m15
            _root = os.environ.get("ABUTRON_DATA_ROOT", "")
            _state_path = os.environ.get("ABUTRON_M15_ENTRY_STATE") or os.path.join(_root, "m15-entry-state.json")
            _log_path = os.path.join(_root, "m15-entry-decisions.jsonl")
            _state = _m15.load_state(_state_path)
            m15_sel, m15_reasons = _m15.select_m15_entry(
                lines[7:-1] if self.bars_source == "V307_DEEP" else None,
                offset, now, sorted(specs), _state,
                int(os.environ.get("ABUTRON_M15_MIN_BARS", "160") or 160))
        for symbol, bars in by_symbol.items():
            if len(bars) < 30 or not closed_m5_window_ok(now, max(bars)):
                if m15_mode and m15_reasons is not None and symbol in (m15_sel or {}):
                    m15_reasons[symbol] = "M5_FEED_NOT_CURRENT"
                    m15_sel.pop(symbol, None)
                continue
            if m15_mode:
                if symbol not in m15_sel:
                    continue
                for _o, (_a, _h, _l, _c) in m15_sel[symbol]:
                    _b = Candle(symbol, "M15", iso(_o), iso(_o + 900), _a, _h, _l, _c)
                    _b.source_hash = candle_source_hash(_b)
                    candles.append(_b)
            else:
                candles.extend(bars[t] for t in sorted(bars))
            spec=specs[symbol]
            quotes.append(dict(spec,observed_at=iso(spec["tick_epoch"]-offset)))
        if m15_mode:
            _decided = dict(_state.get("last_decided_open") or {})
            _logged = dict(_state.get("last_logged") or {})
            for _s, _bars in (m15_sel or {}).items():
                _decided[_s] = int(_bars[-1][0])
            for _s, _why in sorted((m15_reasons or {}).items()):
                if _why == "M15_ALREADY_DECIDED":
                    continue
                _bar = int(((m15_sel or {}).get(_s) or [[0]])[-1][0])
                _key = _why + ":" + str(_bar if _bar else int(now // 900))
                if _logged.get(_s) == _key:
                    continue
                _logged[_s] = _key
                _m15.log_event(_log_path, {"ts": round(now, 3), "symbol": _s, "reason": _why,
                                           "m15_bar_open_utc": iso(_bar) if _bar else None,
                                           "evaluated": _s in (m15_sel or {}),
                                           "bars_source": self.bars_source})
            try:
                _m15.save_state(_state_path, {"last_decided_open": _decided, "last_logged": _logged,
                                              "updated_utc": iso(int(now))})
            except OSError:
                pass  # state unwritable: replay_key at-most-once still holds
            if not candles:
                digest = hashlib.sha256(raw + cost["broker_source_sha256"].encode()).hexdigest()
                return MarketDataResult([], [], self.cid, BROKER, self.login, self.server,
                                        digest, min(cost["sample_epoch"], int(lines[6])), 0,
                                        evaluated_symbols=[])
        if not candles:
            raise MarketDataError("FP_NO_CURRENT_CLOSED_M5_WINDOW")
        symbols=sorted(q["symbol"] for q in quotes)
        digest=hashlib.sha256(raw + cost["broker_source_sha256"].encode()).hexdigest()
        return MarketDataResult(candles, BrokerNativeMarketDataAdapter._build_quotes_from_snapshot(
            {"quotes":quotes},candles,self.cid), self.cid, BROKER, self.login, self.server,
            digest, min(cost["sample_epoch"],int(lines[6])), len(symbols), evaluated_symbols=symbols)


def _sizing_specs(cost_report):
    """Translate a verified V305 snapshot into native lot-sizing units."""
    # Age quotes against the already-validated cost-report sample, not
    # time.time() after brain load, which falsely trips the 3s freshness
    # check (BROKER_QUOTE_NOT_CURRENT) on otherwise current ticks.
    if "sample_epoch" not in cost_report:
        raise ValueError("FP_NATIVE_COST_SAMPLE_EPOCH_MISSING")
    now = float(cost_report["sample_epoch"])
    offset = cost_report["broker_clock_offset_seconds"]
    specs = {}
    for symbol, record in cost_report["instruments"].items():
        age = now - (record["tick_epoch"] - offset)
        if age < 0:
            raise ValueError("FP_NATIVE_TICK_FROM_FUTURE")
        specs[symbol] = dict(record,
            min_lots=record["volume_min"], max_lots=record["volume_max"],
            stops_level_points=record["stops_level"], freeze_level_points=record["freeze_level"],
            pnl_probe_displacement_ticks=record["probe_ticks"],
            broker_tick_value_loss=record["tick_value_loss"], tick_age_ms=int(age * 1000))
    return specs


def _account_paths(account_suffix: str) -> dict:
    """Derive the standard path layout for an FP Markets DEMO account.

    FP Markets DEMO trading terminals use an analogous layout to the
    Deriv DEMO terminals. These paths must be verified on the Ubuntu
    host before deployment; they are configurable via the
    ABUTRON_FP_* environment variables.
    """
    owner = os.environ.get(
        "ABUTRON_FP_OWNER_REPORT",
        "/var/lib/abutron-v4-broker-crm-supervisor-6207/customer-wide-risk-evidence.json")
    cost = os.environ.get(
        "ABUTRON_FP_COST_REPORT",
        f"/var/lib/abutron-fp-v4-{account_suffix}/v4-native-execution-cost-{account_suffix}.json")
    qa_root = os.environ.get(
        "ABUTRON_FP_QA_ROOT",
        f"/var/lib/private/abutron-pr37-direct-writer-fp-demo{account_suffix}-qa")
    data_root = os.environ.get(
        "ABUTRON_FP_DATA_ROOT",
        f"/var/lib/abutron-v9-production-fp-{account_suffix}")
    return {
        "qa_root": Path(qa_root),
        "owner": owner,
        "cost": cost,
        "data_root": data_root,
    }


def resolve_crm_fp_demo_connection(account_suffix: str) -> str:
    """Find the exact current CRM FP Markets DEMO account for a suffix."""
    with sqlite3.connect("file:" + CRM_DB + "?mode=ro", uri=True) as db:
        rows = db.execute(
            """SELECT id FROM apex_mt5_connections
               WHERE broker='FP Markets' AND environment='DEMO'
                     AND status='CONNECTED' AND account_reference LIKE '%' || ?""",
            (account_suffix,)).fetchall()
    if len(rows) != 1 or len(str(rows[0][0])) != 32:
        raise ValueError(f"CRM_FP_DEMO_{account_suffix}_CONNECTION_NOT_UNIQUE")
    return str(rows[0][0])


def write_status(path: Path, body: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(body, f, sort_keys=True, allow_nan=False, default=str)
        f.flush()
        os.fsync(f.fileno())
    tmp.chmod(0o600)
    tmp.replace(path)


def execution_session_enabled(
        account_suffix: str, *,
        qa_terminal: "Path | None" = None,
        connection_id: "str | None" = None,
        crm_db: "str | None" = None) -> bool:
    """Check that the FP MT5 chart has execution enabled and the native
    HMAC-signed broker exposure is current.

    Mirrors the Deriv check: preset must contain
    inpexposureonly=false + inptrailingenabled=true, and the signed
    native exposure must be fresh.
    """
    paths = _account_paths(account_suffix)
    if qa_terminal is None:
        qa_terminal = paths["qa_root"] / "terminal"
    else:
        qa_terminal = Path(qa_terminal)
    preset = qa_terminal / "MQL5/Presets/PR37WriterExposureOnly.set"
    if not preset.is_file() or preset.is_symlink():
        return False
    raw = preset.read_text(encoding="utf-8").lower()
    # v1.14 disables trailing (InpTrailingEnabled=false) and hard-returns in
    # ManageAgenticTrailingStops. Legacy v1.13 presets still say true.
    if "inpexposureonly=false" not in raw:
        return False
    if ("inptrailingenabled=false" not in raw
            and "inptrailingenabled=true" not in raw):
        return False
    from ..execution.writer_gateway import SingleWriterGateway
    from ..reconciliation.native_crm_6207 import signed_native_exposure
    if crm_db is None:
        crm_db = CRM_DB
    try:
        cid = connection_id if connection_id is not None \
            else resolve_crm_fp_demo_connection(account_suffix)
        with sqlite3.connect("file:" + crm_db + "?mode=ro", uri=True) as db:
            rows = db.execute(
                """SELECT account_reference,broker_server FROM apex_mt5_connections
                   WHERE id=? AND broker='FP Markets' AND environment='DEMO'""",
                (cid,)).fetchall()
        if len(rows) != 1:
            return False
        files = str(qa_terminal / "MQL5/Files")
        signed_native_exposure(
            files, cid=cid, login=int(rows[0][0]), server=str(rows[0][1]),
            secret=SingleWriterGateway.read_existing_secret(files), ttl=70)
        return True
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return False


def run(account_suffix: str, mode: str) -> dict:
    if mode not in ("preflight", "execute"):
        raise ValueError("MODE_NOT_SUPPORTED")
    paths = _account_paths(account_suffix)
    cid = resolve_crm_fp_demo_connection(account_suffix)
    from .. import db
    binding = DemoNativeCRM(
        account_suffix=account_suffix, connection_id=cid,
        crm_db=CRM_DB, broker=BROKER,
        expected_ea_sha=FP_DEMO_DIAGNOSTIC_EX5_SHA,
        native_owner_report=paths["owner"],
        native_cost_report=paths["cost"],
        qa_data_dir=str(paths["qa_root"] / "terminal"),
        qa_health=str(paths["qa_root"] / "issue38-health.json"))
    # Optional genuine FP V305 feed intake, account-bound and DEMO only.
    # Without this explicit setting, the existing root-owned report path
    # is used unchanged. No order dispatch or account switch is touched.
    native_feed_files = os.environ.get("ABUTRON_FP_FEED_FILES", "")
    cost_report = None
    if native_feed_files:
        from ..feeds.fp_native_cost import refresh_fp_v9_cost_report
        cost_report = refresh_fp_v9_cost_report(
            feed_files=native_feed_files, crm_db=CRM_DB,
            connection_id=cid, expected_suffix=account_suffix,
            target=paths["cost"], allow_verified_subset=True)
    snapshot = binding.snapshot()
    acct = snapshot["account"]
    assert acct["environment"] == "demo"
    source = Path(__file__).resolve().parents[3]
    model = source / "data/brains/unified_m5/nexus_brain.json"
    if hashlib.sha256(model.read_bytes()).hexdigest() != MODEL_SHA:
        raise ValueError("V9_TRAINED_MODEL_RELEASE_HASH_CHANGED")
    model, loaded_sha, loaded_source = select_verified_demo_owner_model(
        owner_id=str(acct["owner_id"]), baseline_path=str(model))
    brain = BrainSubstrate(brain_dir=str(model.parent))
    if brain.is_available() is not True and loaded_source == "OWNER_NATIVE_CLOSED_TRADE_BRAIN":
        # A corrupted candidate does not disable the previously working brain.
        model = source / "data/brains/unified_m5/nexus_brain.json"
        loaded_sha = MODEL_SHA
        loaded_source = "PINNED_PRODUCTION_OWNER_MODEL_LOAD_FAILED"
        brain = BrainSubstrate(brain_dir=str(model.parent))
    if brain.is_available() is not True:
        raise ValueError("V9_TRAINED_BRAIN_NOT_AVAILABLE")
    engine = AgenticDecisionEngine(
        brain_substrate=brain,
        risk_gate=RiskGate(per_trade_pct=FP_PER_TRADE_RISK_PCT / 100.0,
                           portfolio_cap_pct=FP_PORTFOLIO_CAP_PCT / 100.0),
        live=False)
    if cost_report is not None:
        engine.sizing_context = {
            "native_specs": _sizing_specs(cost_report),
            "owner_open_risk_usd": snapshot.get("owner_open_risk_usd", 0.0),
            "owner_equity_usd": snapshot.get("owner_equity_usd") or acct.get("equity"),
            "per_trade_risk_pct": FP_PER_TRADE_RISK_PCT / 100.0,
            "cost_report_path": paths["cost"],
            "feed_files": native_feed_files,
            "connection_id": cid,
            "account_suffix": account_suffix,
            "crm_db": CRM_DB,
        }
        adapter = FPNativeMarket(native_feed_files, cost_report, cid, acct["mt5_login"], acct["server"])
    else:
        manager = Mt5TerminalManager(root=str(paths["qa_root"]))
        manager.bind_demo_data_source(
            connection_id=cid, broker=BROKER,
            login=acct["mt5_login"], server=acct["server"],
            data_dir=str(paths["qa_root"] / "terminal"))
        adapter = BrokerNativeMarketDataAdapter(
            manager=manager, connection_id=cid, broker=BROKER,
            login=acct["mt5_login"], server=acct["server"],
            min_bars=30, max_stale_seconds=155)
    result = {
        "checked_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "mode": "V9_FP_DEMO_NATIVE_" + mode.upper(),
        "account_suffix": account_suffix,
        "crm_account_connected": True,
        "native_owner_current_risk_verified": True,
        "native_owner_current_stop_risk_usd": snapshot["owner_open_risk_usd"],
        "owner_equity_usd": snapshot["owner_equity_usd"],
        "crm_demo_global_flag": snapshot["global_demo_flag"],
        "trained_v9_brain_loaded": True,
        "brain_model_source": loaded_source,
        "brain_model_sha256": loaded_sha,
        "native_writer_ex5_sha": snapshot["writer"]["ea_sha256"],
        "native_orders_sent": 0,
    }
    if mode == "preflight":
        output = run_shadow_decision_pass(
            engine, adapter, connection_id=cid, broker=BROKER,
            owner_id=acct["owner_id"], account=acct,
            equity=float(acct["equity"]))
        result.update(
            status="BRAIN_DECISION_EVALUATED_EXECUTION_NOT_INVOKED",
            native_m5_bar_count=output["candle_count"],
            native_quote_count=output["quote_count"],
            candidates_generated=output["candidates_generated"])
        return result
    if not execution_session_enabled(account_suffix):
        result["status"] = "NATIVE_MT5_EXECUTION_MODE_NOT_ACTIVE"
        return result
    if cost_report is not None:
        snapshot["native_specs"] = _sizing_specs(cost_report)
    db.engine_db.upsert_account(acct)
    from .runtime import run_agentic_pass
    from ..reconciliation.native_crm_6207 import reconcile_engine_receipts
    cost_ticks = {symbol: value["tick_size"]
                  for symbol, value in snapshot["native_specs"].items()
                  if "tick_size" in value}
    receipt_before = reconcile_engine_receipts(
        engine_db=db.engine_db, crm_db=CRM_DB, cid=cid,
        login=acct["mt5_login"], server=acct["server"],
        files_dir=snapshot["writer"]["mql5_files_dir"],
        tick_sizes=cost_ticks)
    outcome = run_agentic_pass(
        cid, broker=BROKER, owner_id=acct["owner_id"], engine=engine,
        adapter=adapter, native_specs=snapshot["native_specs"],
        owner_open_risk_usd=snapshot["owner_open_risk_usd"],
        owner_equity_usd=snapshot["owner_equity_usd"],
        native_writer=snapshot["writer"],
        owner_native_authority=binding.current_risk,
        brain_model_sha256=loaded_sha,
        brain_model_source=loaded_source,
        event_log=EventLog(os.path.join(os.environ["ABUTRON_DATA_ROOT"],
                                        "native-events.jsonl")))
    receipt_after = reconcile_engine_receipts(
        engine_db=db.engine_db, crm_db=CRM_DB, cid=cid,
        login=acct["mt5_login"], server=acct["server"],
        files_dir=snapshot["writer"]["mql5_files_dir"],
        tick_sizes=cost_ticks)
    result.update(
        status=("MARKET_DATA_REJECTED" if outcome.decision_mode == "MARKET_DATA_ERROR"
                else "V9_NATIVE_DISPATCH_EVALUATED"),
        crm_native_protected_receipts=receipt_after["protected"],
        crm_native_receipts_waiting=receipt_after["unresolved"],
        candidates_generated=outcome.candidates_generated,
        native_m5_bar_count=outcome.candle_count,
        native_quote_count=outcome.quote_count,
        candidate_reservations=len(outcome.reserved_candidate_ids),
        native_orders_sent=sum(
            1 for x in outcome.dispatch_results if x.get("outcome") == "ACK"),
        native_unknown_receipts=sum(
            1 for x in outcome.dispatch_results if x.get("outcome") == "UNKNOWN"),
        dispatch_blocked=(outcome.dispatch_blocked or outcome.decision_mode == "MARKET_DATA_ERROR"),
        dispatch_reason=(outcome.error if outcome.decision_mode == "MARKET_DATA_ERROR"
                         else outcome.dispatch_reason),
    )
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--account", required=True,
                        help="FP Markets account suffix (e.g. 0512, 1636, 1622, 2582)")
    parser.add_argument("--mode", choices=("preflight", "execute"),
                        default="preflight")
    args = parser.parse_args(argv)
    paths = _account_paths(args.account)
    root = Path(os.environ.get("ABUTRON_DATA_ROOT", paths["data_root"]))
    if not root.is_dir() or root.is_symlink():
        raise ValueError("V9_PRODUCTION_DATA_ROOT_NOT_PREPARED")
    try:
        status = run(args.account, args.mode)
        exitcode = 0
    except FPMarketIdle as exc:
        status = {"checked_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                  "mode": "V9_FP_DEMO_NATIVE_" + args.mode.upper(), "account_suffix": args.account,
                  "status": "WAITING_FOR_FRESH_BROKER_TICKS", "reason_code": str(exc),
                  "verified_instruments": 0, "native_orders_sent": 0}
        exitcode = 0
    except Exception as exc:
        status = {
            "checked_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "mode": "V9_FP_DEMO_NATIVE_" + args.mode.upper(),
            "account_suffix": args.account,
            "status": "PRODUCTION_INPUT_OR_EXECUTION_ERROR",
            "reason_code": type(exc).__name__ + ":" + str(exc)[:120],
            "native_orders_sent": 0}
        exitcode = 1
    write_status(root / "status.json", status)
    print(json.dumps({k: v for k, v in status.items()
                      if k not in ("connection_id", "owner_id")},
                     sort_keys=True))
    return exitcode


if __name__ == "__main__":
    raise SystemExit(main())
