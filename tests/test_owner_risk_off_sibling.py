"""2026-11-27 owner-approved: OFF Deriv DEMO sibling exemption in owner-risk check (fail-closed)."""
import datetime as dt
import json
import sqlite3

import pytest

from abutron.risk.owner_native_authority import (
    CurrentBrokerOwnerRisk, NativeOwnerRiskError, OFF_SIBLING_STATUS)

FP = "a" * 31 + "1"
DV = "b" * 31 + "2"
LV = "c" * 31 + "3"
OWNER = "owner-1"


def _crm(tmp_path, rows, controls):
    p = tmp_path / "crm.sqlite3"
    db = sqlite3.connect(p)
    db.execute("CREATE TABLE apex_mt5_connections(id TEXT, account_id TEXT, broker TEXT, environment TEXT,"
               " account_reference TEXT, status TEXT, worker_binding TEXT)")
    db.execute("CREATE TABLE apex_trade_controls(connection_id TEXT, desired_enabled INTEGER, effective_enabled INTEGER)")
    for r in rows:
        db.execute("INSERT INTO apex_mt5_connections VALUES (?,?,?,?,?,?,?)", r)
    for c in controls:
        db.execute("INSERT INTO apex_trade_controls VALUES (?,?,?)", c)
    db.commit(); db.close()
    return p


def _fp_entry(equity=1000.0):
    return {"account_masked": "\u2022\u2022\u2022\u20221622", "broker": "FP Markets", "environment": "DEMO",
            "connection_status": "CONNECTED", "requested_on": True, "effective_on": False,
            "current_open_exposure_reconciled": True, "current_open_stop_risk_usd": 0.0,
            "broker_position_reconciliation_status": "POSITIONS_COUNT_VERIFIED_READONLY",
            "snapshot": {"positions_count": 0, "pending_orders_count": 0, "equity_usd": equity}}


def _deriv_entry(env="DEMO", status=OFF_SIBLING_STATUS, requested=False, effective=False,
                 positions=0, equity=500.0, exempt=True):
    snap = {"positions_count": positions, "pending_orders_count": 0, "equity_usd": equity,
            "open_position_usd_stop_risk": 0.0, "execution_authorized": False}
    if exempt:
        snap["off_sibling_exemption"] = True
    return {"account_masked": "\u2022\u2022\u2022\u20227593", "broker": "Deriv", "environment": env,
            "connection_status": "CONNECTED", "requested_on": requested, "effective_on": effective,
            "current_open_exposure_reconciled": True, "current_open_stop_risk_usd": 0.0,
            "broker_position_reconciliation_status": status, "snapshot": snap}


def _report(tmp_path, entries):
    demo = [e for e in entries if e["environment"] == "DEMO"]
    cents = sum(round(e["snapshot"]["equity_usd"] * 100) for e in demo)
    group = {"connections": entries, "current_open_exposure_reconciled": True,
             "unknown_connected_broker_position_sets": 0, "disconnected_or_error_accounts": 0,
             "current_open_stop_risk_usd": 0.0,
             "demo_observed_drawdown": {"account_suffixes": sorted(e["account_masked"][-4:] for e in demo),
                                        "current_equity_cents": cents, "peak_equity_cents": cents,
                                        "ceiling_pct": 30.0, "cashflow_adjustment_verified": False}}
    doc = {"checked_utc": dt.datetime.now(dt.timezone.utc).isoformat(), "owners": {"o": group},
           "risk_caps_policy_by_environment": {"DEMO": {"max_drawdown_pct": 30.0, "aggregate_open_pct": 2.0}},
           "pad": "x" * 200}
    p = tmp_path / "report.json"
    p.write_text(json.dumps(doc))
    p.chmod(0o600)
    return p


def _auth(crm, rep):
    return CurrentBrokerOwnerRisk(crm_db=str(crm), native_risk_report=str(rep), require_root_owned=False)


FP_ROW = (FP, OWNER, "FP Markets", "DEMO", "9991622", "CONNECTED", "w-fp")
DV_ROW = (DV, OWNER, "Deriv", "DEMO", "8887593", "CONNECTED", "w-dv")


def test_off_flat_sibling_exempted(tmp_path, caplog):
    crm = _crm(tmp_path, [FP_ROW, DV_ROW], [(FP, 1, 0), (DV, 0, 0)])
    rep = _report(tmp_path, [_fp_entry(), _deriv_entry()])
    with caplog.at_level("WARNING"):
        out = _auth(crm, rep).current_owner(FP)
    assert out["owner_risk_certified"] is True and out["connection_count"] == 2
    assert out["aggregate_balance_usd"] == 1500.0
    assert "OWNER_RISK_OFF_SIBLING_EXEMPTED account=****7593" in caplog.text


def test_requested_on_sibling_still_blocks(tmp_path):
    crm = _crm(tmp_path, [FP_ROW, DV_ROW], [(FP, 1, 0), (DV, 1, 0)])
    rep = _report(tmp_path, [_fp_entry(), _deriv_entry()])
    with pytest.raises(NativeOwnerRiskError, match="OWNER_NATIVE_CURRENT_INVENTORY_UNVERIFIED"):
        _auth(crm, rep).current_owner(FP)


def test_effective_on_sibling_still_blocks(tmp_path):
    crm = _crm(tmp_path, [FP_ROW, DV_ROW], [(FP, 1, 0), (DV, 0, 1)])
    rep = _report(tmp_path, [_fp_entry(), _deriv_entry()])
    with pytest.raises(NativeOwnerRiskError, match="OWNER_NATIVE_CURRENT_INVENTORY_UNVERIFIED"):
        _auth(crm, rep).current_owner(FP)


def test_report_marks_requested_sibling_blocks(tmp_path):
    crm = _crm(tmp_path, [FP_ROW, DV_ROW], [(FP, 1, 0), (DV, 0, 0)])
    rep = _report(tmp_path, [_fp_entry(), _deriv_entry(requested=True)])
    with pytest.raises(NativeOwnerRiskError, match="OWNER_NATIVE_CURRENT_INVENTORY_UNVERIFIED"):
        _auth(crm, rep).current_owner(FP)


def test_live_sibling_still_blocks(tmp_path):
    lv_row = (DV, OWNER, "Deriv", "LIVE", "8887593", "CONNECTED", "w-dv")
    crm = _crm(tmp_path, [FP_ROW, lv_row], [(FP, 1, 0), (DV, 0, 0)])
    rep = _report(tmp_path, [_fp_entry(), _deriv_entry(env="LIVE")])
    with pytest.raises(NativeOwnerRiskError, match="OWNER_NATIVE_CURRENT_INVENTORY_UNVERIFIED"):
        _auth(crm, rep).current_owner(FP)


def test_missing_crm_controls_still_blocks(tmp_path):
    crm = _crm(tmp_path, [FP_ROW, DV_ROW], [(FP, 1, 0)])
    rep = _report(tmp_path, [_fp_entry(), _deriv_entry()])
    with pytest.raises(NativeOwnerRiskError, match="OWNER_NATIVE_CURRENT_INVENTORY_UNVERIFIED"):
        _auth(crm, rep).current_owner(FP)


def test_null_crm_controls_still_blocks(tmp_path):
    crm = _crm(tmp_path, [FP_ROW, DV_ROW], [(FP, 1, 0), (DV, None, None)])
    rep = _report(tmp_path, [_fp_entry(), _deriv_entry()])
    with pytest.raises(NativeOwnerRiskError, match="OWNER_NATIVE_CURRENT_INVENTORY_UNVERIFIED"):
        _auth(crm, rep).current_owner(FP)


def test_not_flat_or_unmarked_snapshot_blocks(tmp_path):
    crm = _crm(tmp_path, [FP_ROW, DV_ROW], [(FP, 1, 0), (DV, 0, 0)])
    for entry in (_deriv_entry(positions=1), _deriv_entry(exempt=False)):
        rep = _report(tmp_path, [_fp_entry(), entry])
        with pytest.raises(NativeOwnerRiskError, match="OWNER_NATIVE_CURRENT_INVENTORY_UNVERIFIED"):
            _auth(crm, rep).current_owner(FP)


def test_non_deriv_sibling_with_marker_blocks(tmp_path):
    fp2 = (DV, OWNER, "FP Markets", "DEMO", "8887593", "CONNECTED", "w-dv")
    crm = _crm(tmp_path, [FP_ROW, fp2], [(FP, 1, 0), (DV, 0, 0)])
    e = _deriv_entry(); e["broker"] = "FP Markets"
    rep = _report(tmp_path, [_fp_entry(), e])
    with pytest.raises(NativeOwnerRiskError):
        _auth(crm, rep).current_owner(FP)


def test_unknown_sibling_without_exemption_still_blocks(tmp_path):
    crm = _crm(tmp_path, [FP_ROW, DV_ROW], [(FP, 1, 0), (DV, 0, 0)])
    rep = _report(tmp_path, [_fp_entry(), _deriv_entry(exempt=False, status="UNKNOWN")])
    doc = json.loads(rep.read_text())
    g = doc["owners"]["o"]
    g["current_open_exposure_reconciled"] = False
    g["unknown_connected_broker_position_sets"] = 1
    g["connections"][1].pop("snapshot")
    rep.write_text(json.dumps(doc))
    with pytest.raises(NativeOwnerRiskError, match="OWNER_NATIVE_CURRENT_INVENTORY_UNVERIFIED"):
        _auth(crm, rep).current_owner(FP)


def test_no_siblings_unchanged(tmp_path, caplog):
    crm = _crm(tmp_path, [FP_ROW], [(FP, 1, 0)])
    rep = _report(tmp_path, [_fp_entry()])
    with caplog.at_level("WARNING"):
        out = _auth(crm, rep).current_owner(FP)
    assert out["connection_count"] == 1 and out["aggregate_balance_usd"] == 1000.0
    assert "OFF_SIBLING" not in caplog.text
