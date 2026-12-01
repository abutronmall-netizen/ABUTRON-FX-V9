"""Phase 9: volume profile + CVD watch-only shadow. Must never change gate outcomes."""
import json
import os
import time

import pytest

from abutron.agent import entry_quality_gate as g
from abutron.agent import vp_cvd_shadow as v

T0 = 1795600000 - 1795600000 % 300


def mk(closes, rng=2.0, start=T0):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        out.append((start + i * 300, prev, max(prev, c) + rng / 2, min(prev, c) - rng / 2, c))
        prev = c
    return out


RANGE = mk([100 + (i % 10) * 0.5 for i in range(120)])     # oscillates 100..104.5
UP = mk([100 + 0.3 * i for i in range(120)])
DOWN = mk([200 - 0.3 * i for i in range(120)])


def cfg(**kw):
    e = {"ABUTRON_VP_CVD_SHADOW": "1"}
    e.update(kw)
    return v.VPCVDConfig(e)


def test_profile_poc_and_value_area():
    vp = v.volume_profile(RANGE, [1.0] * len(RANGE), 48, 0.70)
    assert vp["val"] <= vp["poc"] <= vp["vah"]
    assert vp["lo"] <= vp["val"] < vp["vah"] <= vp["hi"]
    inside = sum(w for c, w in zip(vp["centres"], vp["hist"]) if vp["val"] <= c <= vp["vah"])
    assert inside >= 0.70 * vp["total"] - 1e-9


def test_weights_shift_poc():
    bars = [(T0, 10, 11, 9, 10), (T0 + 300, 20, 21, 19, 20)]
    assert v.volume_profile(bars, [1, 100], 10)["poc"] > 15
    assert v.volume_profile(bars, [100, 1], 10)["poc"] < 15


def test_cvd_slope_sign():
    w = [1.0] * 120
    assert v.slope(v.cvd_series(UP, w)[-12:]) > 0
    assert v.slope(v.cvd_series(DOWN, w)[-12:]) < 0


def test_cvd_divergence_rules():
    c = cfg()
    d = v.evaluate("US30", "BUY", None, DOWN, 1.0, c)
    assert d["status"] == "OK" and "CVD_DIVERGES_FROM_BUY" in d["reasons"] and d["would_block"]
    d = v.evaluate("US30", "SELL", None, UP, 1.0, c)
    assert "CVD_DIVERGES_FROM_SELL" in d["reasons"]
    assert "CVD_DIVERGES_FROM_BUY" not in v.evaluate("US30", "BUY", None, UP, 1.0, c)["reasons"]


def test_vp_location_rules():
    c = cfg()
    vp = v.volume_profile(RANGE, [1.0] * len(RANGE), c.n_bins, c.value_area)
    atr = 1.0
    d = v.evaluate("US30", "BUY", vp["vah"] - 0.2, RANGE, atr, c)
    assert "VP_BUY_UNDER_VAH" in d["reasons"] and d["location"] == "inside_VA"
    d = v.evaluate("US30", "SELL", vp["val"] + 0.2, RANGE, atr, c)
    assert "VP_SELL_ABOVE_VAL" in d["reasons"]
    d = v.evaluate("US30", "BUY", vp["hi"] + 5, RANGE, atr, c)
    assert d["location"] == "above_VA" and "VP_BUY_UNDER_VAH" not in d["reasons"]
    assert v.evaluate("US30", "BUY", vp["lo"] - 5, RANGE, atr, c)["location"] == "below_VA"


def test_insufficient_bars_and_volume_source():
    c = cfg()
    assert v.evaluate("US30", "BUY", None, RANGE[:10], 1.0, c)["status"] == "INSUFFICIENT_BARS"
    d = v.evaluate("US30", "BUY", None, RANGE, 1.0, c)
    assert d["volume_source"] == "TPO_TIME_PROXY_NO_VOLUME"
    tv = {b[0]: 100.0 + i for i, b in enumerate(RANGE)}
    assert v.evaluate("EURUSD.r", "BUY", None, RANGE, 1.0, c, tick_volume=tv)["volume_source"] == "MT5_TICK_VOLUME"


def test_load_tick_volume(tmp_path):
    f = tmp_path / "ABUTRON_NATIVE_BARS_V2_X_1.txt"
    f.write_text(json.dumps({"bars": [
        {"symbol": "EURUSD.r", "timeframe": "M5", "open_time": "2026.11.26 12:10:00", "volume": 146.0, "closed": True},
        {"symbol": "EURUSD.r", "timeframe": "M5", "open_time": "2026.11.26 12:15:00", "volume": 0, "closed": True}]}))
    tv = v.load_tick_volume(str(tmp_path), 7200, time.time())
    k = v.parse_open_time("2026.11.26 12:10:00", 7200)
    assert tv == {"EURUSD.r": {k: 146.0}}
    assert v.load_tick_volume(str(tmp_path), 7200, time.time() + 99999) == {}
    assert v.load_tick_volume(None, 7200, time.time()) == {}


class _Gate(g.EntryQualityGate):
    def __init__(self, cfg_, root):
        super().__init__(cfg_, connection_id="35b8abcd", feed_dir="", data_root=str(root))
        self._hist = {"offset": 7200, "balance": 100000.0, "deals": [], "positions": [],
                      "pending_orders": 0, "now_server": self.clock() + 7200,
                      "export_utc": int(self.clock())}
        now = int(self.clock()) - int(self.clock()) % 300 - 300 * 121
        self._bars = {("US30", "M5"): mk([100 + 0.3 * i for i in range(120)], start=now),
                      ("US30", "M15"): mk([100 + 0.9 * i for i in range(60)], start=now)}


CANDS = [{"symbol": "US30", "direction": "BUY", "candidate_id": "a", "price": 136.0},
         {"symbol": "US30", "direction": "SELL", "candidate_id": "b", "price": 136.0},
         {"symbol": "GER40", "direction": "BUY", "candidate_id": "c"}]


def _run(tmp, monkeypatch, on):
    monkeypatch.setenv("ABUTRON_VP_CVD_SHADOW", "1" if on else "0")
    gate = _Gate(g.GateConfig(mode="enforce", arm_when_flat=False), tmp)
    res = []
    for cnd in CANDS:
        b, d, m = gate.check(dict(cnd))
        res.append((b, list(d.reasons), d.allow, d.min_stop_distance, m))
    rows = [json.loads(x) for x in (tmp / "entry-quality-decisions.jsonl").read_text().splitlines()]
    for r in rows:
        r.pop("ts_utc", None)
    return res, rows


def test_shadow_does_not_change_gate_outcome(tmp_path, monkeypatch):
    (tmp_path / "off").mkdir(); (tmp_path / "on").mkdir()
    off = _run(tmp_path / "off", monkeypatch, False)
    on = _run(tmp_path / "on", monkeypatch, True)
    assert off == on
    assert not (tmp_path / "off" / "vp-cvd-shadow.jsonl").exists()
    lines = [json.loads(x) for x in (tmp_path / "on" / "vp-cvd-shadow.jsonl").read_text().splitlines()]
    assert len(lines) == 3 and all(x["shadow_only"] for x in lines)
    assert lines[0]["features"]["status"] == "OK" and "volume_note" in lines[0]
    assert lines[0]["gate_blocked"] == on[0][0][0]
    assert "mt5_login" not in json.dumps(lines)


def test_shadow_errors_never_break_check(tmp_path, monkeypatch):
    monkeypatch.setenv("ABUTRON_VP_CVD_SHADOW", "1")
    monkeypatch.setattr(v, "evaluate", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    gate = _Gate(g.GateConfig(mode="enforce", arm_when_flat=False), tmp_path)
    b, d, m = gate.check(dict(CANDS[0]))
    rec = json.loads((tmp_path / "vp-cvd-shadow.jsonl").read_text().splitlines()[-1])
    assert rec["features"]["status"] == "SHADOW_ERROR" and rec["vp_cvd_would_block"] is False
    monkeypatch.setattr(v.VPCVDShadow, "observe", lambda *a, **k: 1 / 0)
    gate2 = _Gate(g.GateConfig(mode="enforce", arm_when_flat=False), tmp_path)
    b2, d2, _ = gate2.check(dict(CANDS[0]))
    assert (b2, d2.reasons) == (b, d.reasons)
    gate2.reserved(dict(CANDS[0]))   # must not raise


def test_reserved_and_watch_only_lines(tmp_path, monkeypatch):
    monkeypatch.setenv("ABUTRON_VP_CVD_SHADOW", "1")
    gate = _Gate(g.GateConfig(mode="enforce", arm_when_flat=False, watch_only_symbols=("XTIUSD",)), tmp_path)
    gate.reserved({"symbol": "US30", "direction": "BUY", "candidate_id": "z"})
    gate.watch_only_hold({"symbol": "XTIUSD", "direction": "BUY", "candidate_id": "o"})
    ev = [json.loads(x)["event"] for x in (tmp_path / "vp-cvd-shadow.jsonl").read_text().splitlines()]
    assert ev == ["RESERVED", "WATCH_ONLY_HOLD"]
    assert gate.batch == [("US30", "BUY")]


def test_disabled_by_default():
    assert not v.VPCVDConfig({}).enabled
