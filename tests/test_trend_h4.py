"""p20 TREND_H4_V6: pure signal, bar store / V307 merge, one decision per H4 bar, fail-closed, 5R sizing."""
import json
import time
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from abutron.agent import trend_h4 as T
from abutron.execution import native_agentic_sizing as s

OFF = 7200


def flat_bars(n, t0, price=100.0, rng=1.0):
    return [(t0 + i * T.H4, price, price + rng, price - rng, price) for i in range(n)]


def test_signal_needs_data():
    assert T.signal(flat_bars(121, 0), [90.0] * 200) is None
    assert T.signal(flat_bars(200, 0), [90.0] * 199) is None


def test_first_close_breakout_long_and_short():
    b = flat_bars(200, 0)
    up = b + [(200 * T.H4, 100.0, 103.0, 99.5, 102.5)]
    s1 = T.signal(up, [90.0] * 200)
    assert s1 and s1["side"] == 1.0 and s1["rr"] == 5.0
    assert s1["stop_dist"] == pytest.approx(3 * T._atr(up))
    # second consecutive close above the channel is not a new signal
    up2 = up + [(201 * T.H4, 102.5, 104.0, 102.0, 103.5)]
    assert T.signal(up2, [90.0] * 200) is None
    # SMA filter blocks a long below the D1 SMA200
    assert T.signal(up, [110.0] * 200) is None
    dn = b + [(200 * T.H4, 100.0, 100.5, 97.0, 97.5)]
    s2 = T.signal(dn, [110.0] * 200)
    assert s2 and s2["side"] == -1.0


def test_d1_closes_completed_days_only():
    bars = [(d * T.DAY + k * T.H4, 1, 1, 1, float(d)) for d in range(3) for k in range(6)]
    assert T.d1_closes_from_h4(bars, 2 * T.DAY + 3 * T.H4) == [0.0, 1.0]
    assert T.d1_closes_from_h4(bars, 3 * T.DAY) == [0.0, 1.0, 2.0]


class FakeAdapter:
    def __init__(self, files, now):
        self.files = files
        self.server = "FPMarketsSC-Demo"
        self.login = "123"
        self.cost = {"worker_nonce": "N1", "heartbeat_owner": "HB", "broker_clock_offset_seconds": OFF}
        self.now = now


def write_v307(path, now, rows):
    lines = ["ABUTRON_FP_BARS_V1", "N1", "HB", "FPMarketsSC-Demo", "123", "DEMO", str(int(now))]
    for sym, t, o, h, l, c in rows:
        lines.append("\t".join([sym, sym, "H4", str(t), str(o), str(h), str(l), str(c)]))
    lines.append("END\t" + str(len(lines) - 7))
    (path / "ABUTRON_FP_BARSX_V307_N1.txt").write_text("\n".join(lines))


def setup_env(tmp_path, monkeypatch, n_days=230, breakout=True, age=300):
    now = time.time()
    now_server = int(now) + OFF
    last_close = (now_server - age) // T.H4 * T.H4
    n = n_days * 6
    t0 = last_close - n * T.H4
    bars = flat_bars(n, t0, 100.0)
    if breakout:
        t, o, h, l, c = bars[-1]
        bars[-1] = (t, 100.0, 103.0, 99.5, 102.5)
    store = T.BarStore(tmp_path / "store")
    sym = "GER40"
    store.save(sym, {b[0]: list(b[1:]) for b in bars[:-30]}, "seed")
    files = tmp_path / "files"
    files.mkdir()
    write_v307(files, now, [(sym, *b) for b in bars[-120:]])
    monkeypatch.setenv("ABUTRON_TF_BARSTORE", str(tmp_path / "store"))
    monkeypatch.setenv("ABUTRON_STRATEGY", "TREND_H4_V6")
    monkeypatch.delenv("ABUTRON_TF_MODE", raising=False)
    specs = {sym: {"bid": 25399.5, "ask": 25400.0, "tick_size": 0.01}}
    root = tmp_path / "data"
    root.mkdir()
    return FakeAdapter(files, now), specs, root, now


def test_one_candidate_per_bar_then_already_decided(tmp_path, monkeypatch):
    ad, specs, root, now = setup_env(tmp_path, monkeypatch)
    c, info = T.trend_candidates(ad, specs, data_root=str(root), now=now)
    assert len(c) == 1, info
    k = c[0]
    assert k["strategy"] == "TREND_H4_V6" and k["direction"] == "BUY" and k["timeframe"] == "H4"
    assert k["price"] == 25400.0 and k["stop_loss"] < k["price"] and k["rr"] == 5.0
    assert k["agent_votes"]["signal_source"] == "TREND_H4_V6"
    assert T.mode() == "shadow"
    c2, info2 = T.trend_candidates(ad, specs, data_root=str(root), now=now + 60)
    assert c2 == [] and info2["symbols"]["GER40"]["decision"] == "ALREADY_DECIDED"
    recs = [json.loads(x) for x in (root / "trend-h4-decisions.jsonl").read_text().splitlines()]
    assert [r["decision"] for r in recs] == ["SIGNAL_BUY"]
    # store was extended by the V307 merge
    assert len(T.BarStore(tmp_path / "store").load("GER40")) == 230 * 6


def test_stale_bar_skipped(tmp_path, monkeypatch):
    ad, specs, root, now = setup_env(tmp_path, monkeypatch, age=3 * 3600)
    c, info = T.trend_candidates(ad, specs, data_root=str(root), now=now)
    assert c == [] and info["symbols"]["GER40"]["decision"] == "STALE_BAR_SKIPPED"


def test_insufficient_d1_fails_closed(tmp_path, monkeypatch):
    ad, specs, root, now = setup_env(tmp_path, monkeypatch, n_days=150)
    c, info = T.trend_candidates(ad, specs, data_root=str(root), now=now)
    assert c == [] and info["symbols"]["GER40"]["decision"] == "FAIL_CLOSED_INSUFFICIENT_BARS"


def test_missing_store_fails_closed(tmp_path, monkeypatch):
    ad, specs, root, now = setup_env(tmp_path, monkeypatch)
    specs["US100"] = {"bid": 1, "ask": 1, "tick_size": 0.01}
    c, info = T.trend_candidates(ad, specs, data_root=str(root), now=now)
    assert info["symbols"]["US100"]["decision"].startswith("FAIL_CLOSED_STORE")


def test_stale_v307_raises(tmp_path, monkeypatch):
    ad, specs, root, now = setup_env(tmp_path, monkeypatch)
    write_v307(ad.files, now - 3600, [])
    with pytest.raises(ValueError):
        T.trend_candidates(ad, specs, data_root=str(root), now=now)


@dataclass
class Cand:
    symbol: str = "GER40"
    direction: str = "BUY"
    price: float = 25400.0
    stop_loss: float = 25300.0
    risk_fraction: float = 1.0


def spec():
    return {"symbol": "GER40", "bid": 25399.5, "ask": 25400.0, "tick_age_ms": 500,
            "tick_size": 0.01, "point": 0.01, "min_lots": 0.01, "max_lots": 200.0,
            "volume_step": 0.01, "stops_level_points": 0, "freeze_level_points": 0,
            "broker_tick_value_loss": 0.0109729, "pnl_probe_displacement_ticks": 1000,
            "buy_probe_native_ordercalcprofit_usd": -10.97,
            "sell_probe_native_ordercalcprofit_usd": -10.97}


def test_sizing_rr5_and_bounds(monkeypatch):
    monkeypatch.setenv("ABUTRON_ATR_RR", "3.0")
    r = s.plan_native_agentic_order(Cand(), spec(), equity_usd=100000.0, per_trade_risk_pct=0.0015, rr=5.0)
    assert abs(r["take_profit"] - r["price"]) / abs(r["price"] - r["stop_loss"]) == pytest.approx(5.0, abs=1e-3)
    assert r["estimated_stop_risk_usd"] <= 150.0
    r3 = s.plan_native_agentic_order(Cand(), spec(), equity_usd=100000.0, per_trade_risk_pct=0.0015)
    assert abs(r3["take_profit"] - r3["price"]) / abs(r3["price"] - r3["stop_loss"]) == pytest.approx(3.0, abs=1e-3)
    with pytest.raises(s.NativeSizingError):
        s.plan_native_agentic_order(Cand(), spec(), equity_usd=100000.0, per_trade_risk_pct=0.0015, rr=6)


# ---- entry-quality gate TF profile (reuses the gate test fixtures)
import importlib.util as _ilu
import pathlib as _pl
_spec = _ilu.spec_from_file_location("_eqg_t", _pl.Path(__file__).with_name("test_entry_quality_gate.py"))
_eqg = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_eqg)


def test_gate_tf_profile_drops_signal_filters_only(tmp_path):
    gate = _eqg._gate(tmp_path, "enforce", arm=False)
    block, dec, mode = gate.check({"symbol": "XAUUSD.r", "direction": "SELL"})
    assert mode == "enforce" and block and "TREND_MISALIGNED" in dec.reasons
    block, dec, mode = gate.check({"symbol": "XAUUSD.r", "direction": "SELL", "strategy": "TREND_H4_V6"})
    assert not block and dec.allow and dec.min_stop_distance is None
    block, dec, _ = gate.check({"symbol": "EURUSD.r", "direction": "BUY", "strategy": "TREND_H4_V6"})
    assert not any(r.startswith("DATA_MISSING_ATR") or r == "DATA_MISSING_TREND" for r in dec.reasons)


def test_gate_tf_profile_keeps_account_guards(tmp_path):
    gate = _eqg._gate(tmp_path, "enforce", positions=[_eqg.POS], arm=False)
    block, dec, _ = gate.check({"symbol": "XAUUSD.r", "direction": "BUY", "strategy": "TREND_H4_V6"})
    assert block and "SAME_SYMBOL_SIDE_ALREADY_OPEN" in dec.reasons
