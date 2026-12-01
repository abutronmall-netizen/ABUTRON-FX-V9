"""Actual current CRM owner/account risk authority for DEMO V9 dispatch.

Read-only against CRM and root-owned broker reconciler report.
Historical exit/daystart research is NOT confused with current open stop risk.
No database writes or broker orders in this module.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import sqlite3
import stat
from pathlib import Path
from typing import Any
import logging

_LOG = logging.getLogger("abutron.risk.owner_native_authority")
# 2026-11-27 owner-approved (David, option B): a Deriv DEMO sibling that the
# publisher proved flat from its primary native bridge while CRM shows it NOT
# requested and NOT effective is re-checked here against CRM at decision time.
# Anything unclear keeps OWNER_NATIVE_CURRENT_INVENTORY_UNVERIFIED (fail-closed).
OFF_SIBLING_STATUS = "ZERO_EXPOSURE_OFF_SIBLING_PRIMARY_NATIVE_VERIFIED"


class NativeOwnerRiskError(ValueError):
    pass


def _finite_nonnegative(value: Any, label: str) -> float:
    if type(value) not in (float, int):
        raise NativeOwnerRiskError(label + "_NOT_NUMERIC")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise NativeOwnerRiskError(label + "_INVALID")
    return result


def observed_demo_headroom(group, registered, limit):
    observed = group.get("demo_observed_drawdown") or {}
    suffixes = sorted(s for s,a in registered.items() if a["environment"] == "DEMO")
    current = sum(round(e["snapshot"]["equity_usd"] * 100) for e in group["connections"]
                  if e["environment"] == "DEMO")
    peak = observed.get("peak_equity_cents")
    if (type(peak) is not int or peak <= 0 or peak < current
            or observed.get("current_equity_cents") != current
            or observed.get("account_suffixes") != suffixes
            or limit != 30.0 or observed.get("ceiling_pct") != limit):
        raise NativeOwnerRiskError("OWNER_DEMO_OBSERVED_PEAK_UNVERIFIED")
    # Broker-native signed funding records may exclude confirmed withdrawals
    # (and likewise deposits) from performance. Raw observed peaks remain
    # preserved in the report. If independent provenance is unavailable,
    # fall back to the earlier unadjusted ceiling: never invent cash credits.
    if observed.get("cashflow_adjustment_verified") is True:
        net = observed.get("verified_external_net_cents")
        adjusted = observed.get("cashflow_adjusted_current_equity_cents")
        adjusted_peak = observed.get("cashflow_adjusted_peak_equity_cents")
        withdrawn = observed.get("verified_withdrawals_cents")
        if (type(net) is not int or type(adjusted) is not int
                or type(adjusted_peak) is not int or type(withdrawn) is not int
                or withdrawn < 0 or adjusted <= 0 or adjusted_peak < adjusted
                or adjusted != current - net
                or type(observed.get("cashflow_anchor_utc")) is not int):
            raise NativeOwnerRiskError("OWNER_DEMO_NATIVE_FUNDING_ADJUSTMENT_INVALID")
        current, peak = adjusted, adjusted_peak
    # Integer arithmetic includes the exact 30% boundary.
    remaining = current * 100 - peak * (100 - int(limit))
    if remaining <= 0:
        raise NativeOwnerRiskError("OWNER_DEMO_30_PERCENT_DRAWDOWN_REACHED")
    return remaining / 10000.0


class CurrentBrokerOwnerRisk:
    """Require ALL of the owner's CRM connections in current native snapshot."""

    def __init__(self, *, crm_db: str, native_risk_report: str,
                 max_age_seconds: int = 90, require_root_owned: bool = True):
        self.crm_db = Path(crm_db)
        self.native_risk_report = Path(native_risk_report)
        self.max_age_seconds = max_age_seconds
        self.require_root_owned = require_root_owned

    def _source(self) -> dict:
        path = self.native_risk_report
        st = path.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_size < 100 or
                st.st_size > 2_000_000 or (st.st_mode & 0o022)
                or (self.require_root_owned and st.st_uid != 0)):
            raise NativeOwnerRiskError("OWNER_NATIVE_SOURCE_UNTRUSTED")
        with path.open("r", encoding="utf-8") as handle:
            report = json.load(handle)
        # Global inventory can be incomplete because another, unrelated
        # owner's broker session is disconnected. The selected owner's
        # complete CRM roster and signed, current broker exposure are
        # independently checked in current_owner() below.
        stamp = dt.datetime.fromisoformat(str(report["checked_utc"]).replace("Z","+00:00"))
        if stamp.tzinfo is None:
            raise NativeOwnerRiskError("OWNER_NATIVE_TIMESTAMP_NO_ZONE")
        age = (dt.datetime.now(dt.timezone.utc)-stamp).total_seconds()
        if not (0 <= age <= self.max_age_seconds):
            raise NativeOwnerRiskError("OWNER_NATIVE_REPORT_STALE")
        return report

    def _crm_controls(self, connection_ids):
        with sqlite3.connect(
            "file:" + str(self.crm_db) + "?mode=ro", uri=True) as conn:
            return {str(r[0]): (r[1], r[2]) for r in conn.execute(
                "SELECT connection_id,desired_enabled,effective_enabled "
                "FROM apex_trade_controls WHERE connection_id IN (%s)"
                % ",".join("?" * len(connection_ids)), list(connection_ids))}

    def _verify_off_siblings(self, group, registered, row):
        """Fail-closed re-check of publisher OFF-sibling exemptions."""
        marked = [e for e in group.get("connections", [])
                  if e.get("broker_position_reconciliation_status") == OFF_SIBLING_STATUS
                  or e.get("off_sibling_exemption") is not None
                  or (e.get("snapshot") or {}).get("off_sibling_exemption") is not None]
        if not marked:
            return
        self_suffix = str(row["account_reference"])[-4:]
        ids = [registered[str(e.get("account_masked", ""))[-4:]]["id"]
               for e in marked if str(e.get("account_masked", ""))[-4:] in registered]
        controls = self._crm_controls(ids) if ids else {}
        for e in marked:
            suffix = str(e.get("account_masked", ""))[-4:]
            reg = registered.get(suffix)
            snap = e.get("snapshot") or {}
            ctl = controls.get(str(reg["id"])) if reg is not None else None
            ok = (reg is not None and suffix != self_suffix and ctl is not None
                  and str(reg["broker"]) == "Deriv" and str(reg["environment"]).upper() == "DEMO"
                  and e.get("broker") == "Deriv" and e.get("environment") == "DEMO"
                  and e.get("connection_status") == "CONNECTED"
                  and e.get("broker_position_reconciliation_status") == OFF_SIBLING_STATUS
                  and e.get("requested_on") is False and e.get("effective_on") is False
                  and type(ctl[0]) is int and type(ctl[1]) is int
                  and ctl[0] == 0 and ctl[1] == 0
                  and snap.get("off_sibling_exemption") is True
                  and snap.get("positions_count") == 0
                  and snap.get("pending_orders_count") == 0
                  and snap.get("open_position_usd_stop_risk") == 0.0
                  and snap.get("execution_authorized") is False
                  and e.get("current_open_exposure_reconciled") is True)
            if not ok:
                _LOG.warning("OWNER_RISK_OFF_SIBLING_REJECTED account=****%s for=****%s", suffix, self_suffix)
                raise NativeOwnerRiskError("OWNER_NATIVE_CURRENT_INVENTORY_UNVERIFIED")
            _LOG.warning("OWNER_RISK_OFF_SIBLING_EXEMPTED account=****%s broker=Deriv env=DEMO "
                         "crm_desired=0 crm_effective=0 positions=0 pending=0 for=****%s",
                         suffix, self_suffix)

    def current_owner(self, connection_id: str) -> dict:
        if not isinstance(connection_id, str) or len(connection_id) != 32:
            raise NativeOwnerRiskError("CRM_CONNECTION_ID_INVALID")
        with sqlite3.connect(
            "file:" + str(self.crm_db) + "?mode=ro", uri=True) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                """SELECT id,account_id,broker,environment,account_reference,
                          status,worker_binding
                   FROM apex_mt5_connections WHERE id=?""", (connection_id,)
            ).fetchone()
            if (row is None or row["status"] != "CONNECTED"
                    or not row["worker_binding"]
                    or row["environment"] != "DEMO"):
                raise NativeOwnerRiskError("CRM_DEMO_BROKER_CONNECTION_NOT_ACTIVE")
            owner_id = str(row["account_id"])
            linked = list(conn.execute(
                """SELECT id,broker,environment,account_reference,status,
                          worker_binding
                   FROM apex_mt5_connections WHERE account_id=?""",
                (owner_id,)))
        if not linked:
            raise NativeOwnerRiskError("CRM_OWNER_HAS_NO_CONNECTIONS")
        registered = {}
        for item in linked:
            suffix = str(item["account_reference"])[-4:]
            if (len(suffix) != 4 or not suffix.isdigit() or suffix in registered
                    or item["status"] != "CONNECTED" or not item["worker_binding"]):
                raise NativeOwnerRiskError("CRM_OWNER_NATIVE_ACCOUNT_SET_INCOMPLETE")
            registered[suffix] = item
        report = self._source()
        groups = []
        for g in report.get("owners", {}).values():
            entries = g.get("connections", [])
            if any(str(e.get("account_masked","")).endswith(
                    str(row["account_reference"])[-4:]) for e in entries):
                groups.append(g)
        if len(groups) != 1:
            raise NativeOwnerRiskError("OWNER_NATIVE_GROUP_NOT_UNIQUE")
        group = groups[0]
        self._verify_off_siblings(group, registered, row)
        if (group.get("current_open_exposure_reconciled") is not True
                or group.get("unknown_connected_broker_position_sets") != 0
                or group.get("disconnected_or_error_accounts") != 0):
            raise NativeOwnerRiskError("OWNER_NATIVE_CURRENT_INVENTORY_UNVERIFIED")
        seen = set()
        equity = 0.0
        for e in group["connections"]:
            suffix = str(e.get("account_masked", ""))[-4:]
            if suffix not in registered or suffix in seen:
                raise NativeOwnerRiskError("OWNER_NATIVE_BROKER_SET_MISMATCH")
            reg = registered[suffix]
            if (str(reg["broker"]).lower() != str(e.get("broker","")).lower()
                    or str(reg["environment"]).upper() != str(e.get("environment","")).upper()):
                raise NativeOwnerRiskError("OWNER_NATIVE_ACCOUNT_BINDING_MISMATCH")
            snap = e.get("snapshot") or {}
            count = snap.get("positions_count")
            pending = snap.get("pending_orders_count")
            if type(count) is not int or count < 0 or type(pending) is not int or pending < 0:
                raise NativeOwnerRiskError("OWNER_BROKER_POSITION_COUNTS_UNKNOWN")
            value = _finite_nonnegative(snap.get("equity_usd"), "BROKER_EQUITY")
            if pending != 0:
                raise NativeOwnerRiskError("PENDING_BROKER_ORDER_RISK_NOT_INCLUDED")
            if value == 0.0 and count != 0:
                raise NativeOwnerRiskError("ZERO_EQUITY_ACCOUNT_NOT_FLAT")
            equity += value
            seen.add(suffix)
        if seen != set(registered):
            raise NativeOwnerRiskError("OWNER_NATIVE_ACCOUNT_SET_INCOMPLETE")
        if equity <= 0:
            raise NativeOwnerRiskError("OWNER_EQUITY_NOT_POSITIVE")
        risk = _finite_nonnegative(group["current_open_stop_risk_usd"],
                                    "BROKER_CURRENT_STOP_RISK")
        policy = report["risk_caps_policy_by_environment"]["DEMO"]
        drawdown_room = observed_demo_headroom(group, registered, policy["max_drawdown_pct"])
        pct = _finite_nonnegative(policy.get("aggregate_open_pct"), "OPEN_RISK_PCT") / 100.0
        if not (0 < pct <= 0.02):
            raise NativeOwnerRiskError("OWNER_AGGREGATE_RISK_POLICY_MISMATCH")
        cap = min(equity * pct, drawdown_room)
        return {
            "owner_id":owner_id,
            "aggregate_stop_risk_usd":risk,
            "aggregate_balance_usd":equity,
            "cap_pct":pct,
            "cap_usd":cap,
            "headroom_usd":cap-risk,
            "demo_observed_drawdown":group["demo_observed_drawdown"],
            "cap_exceeded":risk > cap,
            "owner_risk_certified":True,
            "owner_current_native_reconciled":True,
            "historical_research_not_trading_authority":True,
            "connection_count":len(seen),
        }