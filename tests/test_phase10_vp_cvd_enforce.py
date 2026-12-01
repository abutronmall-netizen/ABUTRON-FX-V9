"""Phase 10: VP/CVD enforcement, per-account switchable, fail-open."""
import json

from abutron.agent import entry_quality_gate as g
from abutron.agent import vp_cvd_shadow as v

T0 = 1795600000 - 1795600000 % 300


def mk(closes, rng=2.0, start=T0, step=300):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append((start + i * step, prev, max(prev, c) + rng / 2, min(prev, c) - rng / 2, c))
        prev = c
    return out


class _Gate(g.EntryQualityGate):
    def __init__(self, root, closes, **cfgkw):
        super().__init__(g.GateConfig(mode="enforce", arm_when_flat=False, trend=False, **cfgkw),
                         connection_id="35b8abcd", feed_dir="", data_root=str(root))
        self._hist = {"offset": 7200, "balance": 100000.0, "deals": [], "positions": [],
                      "pending_orders": 0, "now_server": self.clock() + 7200,
                      "export_utc": int(self.clock())}
        st = int(self.clock()) - int(self.clock()) % 300 - 300 * 121
        self._bars = {("US30", "M5"): mk(closes, start=st),
                      ("US30", "M15"): mk(closes[::3], start=st, rng=4.0, step=900)}


DOWN = [200 - 0.3 * i for i in range(120)]
UP = [100 + 0.3 * i for i in range(120)]
ENV = {"ABUTRON_VP_CVD_SHADOW": "1", "ABUTRON_VP_CVD_ENFORCE": "1", "ABUTRON_VP_NEAR_ATR": "0.3",
       "ABUTRON_VP_HVN_MULT": "2.0", "ABUTRON_CVD_SLOPE_MIN": "0.3"}


def setenv(mp, **kw):
    for k, val in {**ENV, **kw}.items():
        mp.setenv(k, val)


def last(tmp):
    return json.loads((tmp / "vp-cvd-shadow.jsonl").read_text().splitlines()[-1])


def test_config_switches():
    assert not v.VPCVDConfig({"ABUTRON_VP_CVD_ENFORCE": "1"}).enforce      # needs SHADOW=1 too
    c = v.VPCVDConfig(ENV)
    assert c.enforce and c.enforce_vp and c.enforce_cvd
    c = v.VPCVDConfig({**ENV, "ABUTRON_CVD_ENFORCE": "0"})
    assert c.enforce_vp and not c.enforce_cvd


def test_cvd_divergence_blocks_when_enforced(tmp_path, monkeypatch):
    setenv(monkeypatch)
    gate = _Gate(tmp_path, DOWN)
    b, d, m = gate.check({"symbol": "US30", "direction": "BUY", "candidate_id": "x"})
    assert b and m == "enforce" and "CVD_DIVERGENCE_BLOCK" in d.reasons
    rec = last(tmp_path)
    assert rec["gate_blocked"] is True and "CVD_DIVERGENCE_BLOCK" in rec["vp_cvd_enforced_reasons"]
    assert rec["shadow_only"] is False and rec["features"]["status"] == "OK"
    rows = [json.loads(x) for x in (tmp_path / "entry-quality-decisions.jsonl").read_text().splitlines()]
    assert "CVD_DIVERGENCE_BLOCK" in rows[-1]["reasons"] and rows[-1]["blocked"] is True


def test_aligned_trade_not_blocked(tmp_path, monkeypatch):
    setenv(monkeypatch)
    gate = _Gate(tmp_path, UP)
    b, d, _ = gate.check({"symbol": "US30", "direction": "BUY", "candidate_id": "y"})
    assert "CVD_DIVERGENCE_BLOCK" not in d.reasons


def test_sub_switch_off_and_master_off(tmp_path, monkeypatch):
    setenv(monkeypatch, ABUTRON_CVD_ENFORCE="0")
    b, d, _ = _Gate(tmp_path, DOWN).check({"symbol": "US30", "direction": "BUY", "candidate_id": "z"})
    assert "CVD_DIVERGENCE_BLOCK" not in d.reasons
    assert any(r.startswith("CVD_") for r in last(tmp_path)["vp_cvd_reasons"])   # still logged
    setenv(monkeypatch, ABUTRON_VP_CVD_ENFORCE="0")
    b2, d2, _ = _Gate(tmp_path, DOWN).check({"symbol": "US30", "direction": "BUY", "candidate_id": "w"})
    assert not b2 and "CVD_DIVERGENCE_BLOCK" not in d2.reasons and last(tmp_path)["shadow_only"] is True


def test_vp_location_block_reason(tmp_path, monkeypatch):
    setenv(monkeypatch)
    sh = v.VPCVDShadow(str(tmp_path), None, v.VPCVDConfig(ENV))
    assert sh.gate_reasons({"status": "OK", "reasons": ["VP_BUY_UNDER_VAH"]}) == ["VP_LOCATION_BLOCK"]
    assert sh.gate_reasons({"status": "OK", "reasons": ["VP_SELL_ABOVE_VAL", "CVD_DIVERGES_FROM_SELL"]}) == \
        ["VP_LOCATION_BLOCK", "CVD_DIVERGENCE_BLOCK"]
    assert sh.gate_reasons({"status": "INSUFFICIENT_BARS", "reasons": []}) == []


def test_errors_fail_open(tmp_path, monkeypatch):
    setenv(monkeypatch)
    monkeypatch.setattr(v, "evaluate", lambda *a, **k: 1 / 0)
    b, d, _ = _Gate(tmp_path, DOWN).check({"symbol": "US30", "direction": "BUY", "candidate_id": "e"})
    assert not b and d.allow
    assert last(tmp_path)["features"]["status"] == "SHADOW_ERROR"
    monkeypatch.setattr(v.VPCVDShadow, "assess", lambda *a, **k: 1 / 0)
    b, d, _ = _Gate(tmp_path, DOWN).check({"symbol": "US30", "direction": "BUY", "candidate_id": "f"})
    assert not b and d.allow


def test_insufficient_bars_fail_open(tmp_path, monkeypatch):
    setenv(monkeypatch)
    b, d, _ = _Gate(tmp_path, DOWN[-40:]).check({"symbol": "US30", "direction": "BUY", "candidate_id": "i"})
    assert "CVD_DIVERGENCE_BLOCK" not in d.reasons
