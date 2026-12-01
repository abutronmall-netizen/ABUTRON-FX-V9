"""2026-11-27: publisher fallback flat proof for OFF Deriv DEMO siblings (fail-closed)."""
import importlib.util, os, sys, time
from pathlib import Path
import pytest

PUB = os.environ.get("OFFSIB_PUBLISHER", str(Path(__file__).resolve().parent.parent / "native_owner_risk_publisher.py"))
spec = importlib.util.spec_from_file_location("pub_offsib", PUB)
pub = importlib.util.module_from_spec(spec); spec.loader.exec_module(pub)

CID = "d" * 32
NONCE = "e" * 32
LOGIN = "88887593"


def _setup(tmp_path, pending=0, positions=0, age=0, login=LOGIN):
    files = tmp_path / ("abutron-client-mt5-" + CID) / "terminal/MQL5/Files"
    files.mkdir(parents=True)
    now = time.time()
    ready = ["APEX_NATIVE_BRIDGE_READY_V3", NONCE, login, "Deriv-Demo", "DERIV_DEMO",
             str(int(now - age)), str(pending), str(positions), "x", "y", "z"]
    acct = ["ABUTRON_NATIVE_ACCOUNT_V2", NONCE, login, "10000.5", "10000.5", "USD", str(positions)]
    for name, lines in (("ABUTRON_APEX_BRIDGE_READY_V3_", ready), ("ABUTRON_NATIVE_ACCOUNT_V2_", acct)):
        f = files / (name + NONCE + ".txt"); f.write_text("\n".join(lines)); f.chmod(0o600)
        os.utime(f, (now - age, now - age))
    worker = {"nonce": NONCE, "id": CID, "broker": "Deriv", "mode": "DEMO", "server": "Deriv-Demo",
              "status": "CONNECTED", "heartbeat_fresh": True, "verified_at": now}
    return worker, now


def call(tmp_path, worker, now, **kw):
    args = dict(cid=CID, login=LOGIN, broker="Deriv", environment="DEMO", status="CONNECTED",
                desired=0, effective=0, worker=worker, now=now, private=tmp_path)
    args.update(kw)
    return pub.deriv_off_sibling_flat_snapshot(**args)


def test_off_flat_gives_exempt_snapshot(tmp_path):
    w, now = _setup(tmp_path)
    s = call(tmp_path, w, now)
    assert s["positions_count"] == 0 and s["pending_orders_count"] == 0 and s["off_sibling_exemption"] is True
    assert s["equity_usd"] == 10000.5 and s["execution_authorized"] is False
    rec = {"broker": "Deriv", "environment": "DEMO", "connection_status": "CONNECTED",
           "requested_on": False, "effective_on": False,
           "broker_position_reconciliation_status": pub.OFF_SIBLING_STATUS, "snapshot": s}
    assert pub.verified_current_flat_exposure(rec) is True
    rec["requested_on"] = True
    assert pub.verified_current_flat_exposure(rec) is False


@pytest.mark.parametrize("kw,err", [
    (dict(desired=1), "OFF_SIBLING_NOT_SWITCHED_OFF"),
    (dict(effective=1), "OFF_SIBLING_NOT_SWITCHED_OFF"),
    (dict(environment="LIVE"), "OFF_SIBLING_NOT_DERIV_DEMO"),
    (dict(broker="FP Markets"), "OFF_SIBLING_NOT_DERIV_DEMO"),
    (dict(status="DISCONNECTED"), "OFF_SIBLING_NOT_SWITCHED_OFF"),
    (dict(login="99997593"), "OFF_SIBLING_BRIDGE_IDENTITY_INVALID"),
])
def test_refusals(tmp_path, kw, err):
    w, now = _setup(tmp_path)
    with pytest.raises(ValueError, match=err):
        call(tmp_path, w, now, **kw)


def test_open_position_or_pending_refused(tmp_path):
    w, now = _setup(tmp_path, positions=1)
    with pytest.raises(ValueError, match="OFF_SIBLING_NOT_FLAT"):
        call(tmp_path, w, now)


def test_pending_refused(tmp_path):
    w, now = _setup(tmp_path, pending=1)
    with pytest.raises(ValueError, match="OFF_SIBLING_NOT_FLAT"):
        call(tmp_path, w, now)


def test_stale_files_refused(tmp_path):
    w, now = _setup(tmp_path, age=120)
    with pytest.raises(ValueError):
        call(tmp_path, w, now)


def test_stale_worker_refused(tmp_path):
    w, now = _setup(tmp_path)
    w["verified_at"] = now - 300
    with pytest.raises(ValueError, match="OFF_SIBLING_PRIMARY_WORKER_NOT_CURRENT"):
        call(tmp_path, w, now)


def test_missing_files_refused(tmp_path):
    w, now = _setup(tmp_path)
    for f in (tmp_path / ("abutron-client-mt5-" + CID) / "terminal/MQL5/Files").iterdir():
        f.unlink()
    with pytest.raises((OSError, ValueError)):
        call(tmp_path, w, now)


def test_dual_verified_paths_unchanged(tmp_path):
    rec = {"broker": "Deriv", "environment": "DEMO", "connection_status": "CONNECTED",
           "requested_on": True, "effective_on": True,
           "broker_position_reconciliation_status": "ZERO_EXPOSURE_DUAL_NATIVE_VERIFIED",
           "snapshot": {"positions_count": 0, "pending_orders_count": 0,
                        "all_current_position_counts_verified": True,
                        "all_current_positions_sl_tp_usd_risk_verified": True,
                        "open_position_usd_stop_risk": 0.0}}
    assert pub.verified_current_flat_exposure(rec) is True
