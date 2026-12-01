"""V9 DEMO Deriv native CRM binding for multi-account execution.

Generalized from the proven 6207 binding to support any Deriv DEMO
account (6207, 7593, 9244, etc.). Each account has its own QA root,
activation revision table, owner report and cost report.

Read-only CRM inputs; writes only to the dedicated V9 engine DB via
explicit upsert by the production runner. Never grants LIVE execution.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any, Dict

from ..risk.owner_native_authority import CurrentBrokerOwnerRisk, NativeOwnerRiskError

EX5_SHA = "b6b63afeb7c4939a2bea1f40cfad58d8288af4009d8dc4e2534d7196162b91f3"
FP_DEMO_DIAGNOSTIC_EX5_SHA_PREVIOUS = "a311aeabfea50f00e062538983e4b884f63839628b756ea6346e2d740c49d029"
FP_DEMO_DIAGNOSTIC_EX5_SHA = "b65b3cd3076c079265bfcd28cf7efe266e88fb40df8d3a129c7acbbc3a6bbcf5"
FP_DEMO_1622_V113_EX5_SHA = "cc500c9b61f67cfccca05e20891778e985f1c2cd1bf35bb995ba90733ba6c35a"
FP_DEMO_V114_EX5_SHA = "5f7d5a7c5084ae21a66c94808f6a6af3524ebe07c776f11c8edef49bb018e42a"
# 2026-11-27 owner approved (David): v1.15 honours the platform-planned RR on fill re-anchor.
FP_DEMO_V115_EX5_SHA = "71504af2d1f3c84ccb992f9de412e4ad783550d35afd3349f0c02427bbc6e5e7"
FP_DEMO_V116_EX5_SHA = "78b5f94374d4b3d310a4f03c80280f038d6c9b15f01fc91cb7fcba41f0f592b7"  # v1.15 + read-only M1 tick-volume export (2026-11-27)
FP_DEMO_DIAGNOSTIC_EX5_SHAS = (FP_DEMO_DIAGNOSTIC_EX5_SHA, FP_DEMO_DIAGNOSTIC_EX5_SHA_PREVIOUS)

# Broker-authorized per-trade risk and portfolio ceiling (percent).
# FP Markets DEMO accounts use the existing 0512 activation policy
# (0.10% per trade, 20% portfolio drawdown ceiling). Deriv DEMO uses
# 0.15% / 20%. These are read from env so the runner never silently
# applies a generic default across brokers.
DERIV_PER_TRADE_RISK_PCT = float(os.environ.get("ABUTRON_DERIV_PER_TRADE_PCT", "0.15"))
FP_PER_TRADE_RISK_PCT = float(os.environ.get("ABUTRON_FP_PER_TRADE_PCT", "0.10"))
PORTFOLIO_CAP_PCT = float(os.environ.get("ABUTRON_PORTFOLIO_CAP_PCT", "0.20"))


class CRMBindingError(ValueError):
    pass


def _activation_table(account_suffix: str) -> str:
    """Return the CRM activation revision table name for an account."""
    return f"abutron_v4_{account_suffix}_activation_revision"


class DemoNativeCRM:
    """Native CRM binding for a single DEMO account.

    Supports Deriv and FP Markets DEMO accounts. The ``broker``
    parameter selects which broker's CRM connections and native
    reports are consumed; it defaults to ``"Deriv"`` for backward
    compatibility with the existing Deriv DEMO runners.

    Parameters:
        account_suffix: The account reference suffix (e.g. "6207",
            "7593", "9244", "0512"). Used for table names, path
            derivation, and account identity checks.
        connection_id: The 32-char CRM connection ID.
        crm_db: Path to the CRM SQLite database.
        native_owner_report: Path to the owner-wide native risk report.
        native_cost_report: Path to the native execution cost report.
        qa_data_dir: Path to the account's QA terminal data directory
            (containing MQL5/Files and MQL5/Experts).
        qa_health: Path to the QA health report (diagnostic only).
        expected_ea_sha: Expected SHA-256 of the compiled EA binary.
        broker: Broker name ("Deriv" or "FP Markets"). Defaults to
            "Deriv" for backward compatibility.
    """

    def __init__(self, *, account_suffix: str = "6207",
                 connection_id: str,
                 crm_db: str, native_owner_report: str,
                 native_cost_report: str, qa_data_dir: str, qa_health: str,
                 expected_ea_sha: str = EX5_SHA,
                 broker: str = "Deriv"):
        if broker not in ("Deriv", "FP Markets"):
            raise ValueError(f"UNSUPPORTED_BROKER: {broker}")
        self.account_suffix = account_suffix
        self.connection_id = connection_id
        self.broker = broker
        self.crm_db = Path(crm_db)
        self.native_owner_report = native_owner_report
        self.native_cost_report = Path(native_cost_report)
        self.qa_data_dir = Path(qa_data_dir)
        self.qa_health = Path(qa_health)
        self.expected_ea_sha = expected_ea_sha
        self.activation_table = _activation_table(account_suffix)
        self.current_risk = CurrentBrokerOwnerRisk(
            crm_db=str(self.crm_db), native_risk_report=self.native_owner_report)

    @staticmethod
    def _recent_json(p: Path, ttl: int = 70, root_only: bool = False):
        st = p.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_size < 30
                or st.st_size > 1_500_000 or (st.st_mode & 0o022)
                or (root_only and st.st_uid != 0)):
            raise CRMBindingError("NATIVE_ACCOUNT_SOURCE_NOT_TRUSTED")
        if not 0 <= time.time() - st.st_mtime <= ttl:
            raise CRMBindingError("NATIVE_ACCOUNT_SOURCE_NOT_CURRENT")
        with p.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def snapshot(self) -> Dict[str, Any]:
        cid = self.connection_id
        suffix = self.account_suffix
        if len(cid) != 32:
            raise CRMBindingError("CRM_CONNECTION_ID_INVALID")
        with sqlite3.connect("file:" + str(self.crm_db) + "?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                """SELECT c.id,c.account_id,c.broker,c.environment,
                          c.account_reference,c.broker_server,c.status,
                          c.worker_binding,a.status AS owner_status,
                          a.demo_execution_enabled
                   FROM apex_mt5_connections c
                   JOIN accounts a ON a.id=c.account_id
                   WHERE c.id=?""", (cid,)).fetchone()
            if row is None:
                raise CRMBindingError("CRM_CONNECTION_NOT_REGISTERED")
            if not (row["environment"] == "DEMO" and row["broker"] == self.broker
                    and str(row["account_reference"]).endswith(suffix)
                    and row["status"] == "CONNECTED" and row["worker_binding"]
                    and row["owner_status"] == "approved"):
                raise CRMBindingError(
                    f"CRM_DEMO_{suffix}_BINDING_NOT_ACTIVE")
            if self.broker == "FP Markets":
                # FP's existing native activation services already publish
                # effective_enabled into apex_trade_controls. Unlike Deriv,
                # FP has no per-account abutron_v4_*_activation_revision table.
                activation = db.execute(
                    """SELECT desired_enabled,effective_enabled,updated_at
                       FROM apex_trade_controls WHERE connection_id=?""",
                    (cid,)).fetchone()
                if activation is None:
                    raise CRMBindingError(
                        f"CRM_FP_DEMO_{suffix}_TRADE_CONTROL_MISSING")
                revision = str(activation["updated_at"])
                enabled = (activation["desired_enabled"] == 1 and
                           activation["effective_enabled"] == 1)
            else:
                activation = db.execute(
                    f"""SELECT revision,desired_enabled,effective_enabled,
                              connection_status,ack_revision,ack_expires_utc
                       FROM {self.activation_table} WHERE connection_id=?""",
                    (cid,)).fetchone()
                if activation is None:
                    raise CRMBindingError(
                        f"CRM_DEMO_{suffix}_ACTIVATION_MISSING")
                revision = activation["revision"]
                try:
                    ack_current = float(activation["ack_expires_utc"]) > time.time()
                except (TypeError, ValueError, OverflowError):
                    ack_current = False
                enabled = (activation["desired_enabled"] == 1 and
                           activation["effective_enabled"] == 1 and
                           activation["connection_status"] == "CONNECTED" and
                           activation["ack_revision"] == revision and ack_current)
            if not enabled:
                raise CRMBindingError(
                    f"CRM_DEMO_{suffix}_ORDER_SWITCH_OFF_OR_ACK_STALE")
        # Authenticate the actual current HMAC-signed MT5 position feed.
        # The old QA report refreshes every 300 seconds and is not a
        # reliable authority for a 30-second V9 execution cycle.
        from ..execution.writer_gateway import SingleWriterGateway
        from ..reconciliation.native_crm_6207 import signed_native_exposure
        native_files = str(self.qa_data_dir / "MQL5/Files")
        try:
            signed_native_exposure(
                native_files, cid=cid,
                login=int(row["account_reference"]),
                server=str(row["broker_server"]),
                secret=SingleWriterGateway.read_existing_secret(native_files),
                ttl=70)
        except (OSError, ValueError, TypeError) as exc:
            raise CRMBindingError(
                "MT5_NATIVE_SIGNED_BROKER_EXPOSURE_NOT_CURRENT:"
                + type(exc).__name__) from exc
        cost = self._recent_json(self.native_cost_report, ttl=65, root_only=True)
        if (cost.get("account_suffix") != suffix or
                cost.get("environment") != "DEMO" or
                cost.get("native_bid_ask_and_ordercalcprofit_verified") is not True
                or not isinstance(cost.get("instruments"), dict)):
            raise CRMBindingError("BROKER_NATIVE_ORDER_CONTRACT_NOT_AVAILABLE")
        risk = self.current_risk.current_owner(cid)
        ea = self.qa_data_dir / "MQL5/Experts/ABUTRON/ApexNativeWriter.ex5"
        if not ea.is_file() or ea.is_symlink():
            raise CRMBindingError("NATIVE_EA_BINARY_NOT_ATTACHED")
        actual_ea_sha = hashlib.sha256(ea.read_bytes()).hexdigest()
        allowed_ea_shas = FP_DEMO_DIAGNOSTIC_EX5_SHAS
        # v1.13 and v1.14 (trailing disabled) are allowed on the four FP demos.
        if self.account_suffix in ("0512", "1622", "1636", "2582"):
            allowed_ea_shas = allowed_ea_shas + (FP_DEMO_1622_V113_EX5_SHA, FP_DEMO_V114_EX5_SHA,
                                               FP_DEMO_V115_EX5_SHA, FP_DEMO_V116_EX5_SHA,)
        if self.expected_ea_sha not in allowed_ea_shas:
            allowed_ea_shas = allowed_ea_shas + (self.expected_ea_sha,)
        if actual_ea_sha not in allowed_ea_shas:
            raise CRMBindingError("NATIVE_EA_BINARY_CHANGED")
        self.expected_ea_sha = actual_ea_sha
        owner_eq = float(risk["aggregate_balance_usd"])
        account_eq = min(float(cost["account_equity_usd"]),
                         float(next(
                             a["snapshot"]["equity_usd"]
                             for g in self._recent_json(
                                 Path(self.native_owner_report),
                                 ttl=70, root_only=True)["owners"].values()
                             for a in g["connections"]
                             if str(a.get("account_masked", "")).endswith(suffix))))
        if account_eq <= 0 or owner_eq <= 0:
            raise CRMBindingError("BROKER_ACCOUNT_EQUITY_UNAVAILABLE")
        account = dict(
            connection_id=cid, owner_id=str(row["account_id"]),
            broker=self.broker, mt5_login=int(row["account_reference"]),
            environment="demo", server=str(row["broker_server"]),
            desired_on=1, effective_on=1,
            conn_status="CONNECTED",
            worker_binding=str(row["worker_binding"]),
            activation_revision=str(revision),
            ea_sha256=self.expected_ea_sha,
            equity=account_eq, account_currency="USD",
            per_trade_risk_pct=(FP_PER_TRADE_RISK_PCT if self.broker == "FP Markets"
                                else DERIV_PER_TRADE_RISK_PCT),
            portfolio_cap_pct=PORTFOLIO_CAP_PCT,
            symbols=("Volatility 50 Index.0" if self.broker == "Deriv"
                     else ",".join(sorted(cost["instruments"]))),
            native_positions_verified=1,
        )
        writer = dict(ea_path=str(ea), ea_sha256=self.expected_ea_sha,
                      mql5_files_dir=str(self.qa_data_dir / "MQL5/Files"),
                      crm_activation_revision=str(revision),
                      activation_seed=0, use_existing_secret=True)
        return {"account": account, "writer": writer,
                "native_specs": cost["instruments"],
                "owner_open_risk_usd": risk["aggregate_stop_risk_usd"],
                "owner_equity_usd": owner_eq,
                "current_owner_risk": risk,
                "global_demo_flag": bool(row["demo_execution_enabled"]),
                "qa_authenticated": True}


# Backward-compatible alias for the proven 6207 binding.
Demo6207NativeCRM = DemoNativeCRM
