"""Entry-quality gate: deterministic, file-only, no MT5 connections or orders."""
import json
from dataclasses import dataclass

import pytest

from abutron.agent import entry_quality_gate as g
from abutron.execution.native_agentic_sizing import plan_native_agentic_order

T0 = 1795600000 - 1795600000 % 300  # aligned M5 open (UTC)


def bars(closes, step=300, rng=2.0, start=T0):
    out = []
    prev = closes[0]
    for i, c in enumerate(closes):
        o = prev
        out.append((start + i * step, o, max(o, c) + rng / 2, min(o, c) - rng / 2, c))
        prev = c
    return out


def cfg(**kw):
    return g.GateConfig(**kw)


def acct(now, closed=(), open_pairs=(), sod=100000.0, realised=0.0):
    return g.AccountState(now_server=now, closed=list(closed), open_pairs=list(open_pairs),
                          sod_balance=sod, today_realised=realised)


UP = bars([3500 + i for i in range(30)])
DOWN = bars([3600 - i for i in range(30)])
UP15 = bars([3500 + 3 * i for i in range(20)], step=900, rng=6.0)
NOW_S = T0 + 30 * 300 + 7200


def test_atr_simple_mean_true_range():
    b = [(0, 10, 11, 9, 10)] * 16
    assert g.atr(b, 14) == pytest.approx(2.0)
    assert g.atr(b[:10], 14) is None


def test_trend_with_trend_allows_and_against_blocks():
    assert g.evaluate("XAUUSD.r", "BUY", UP, UP15, acct(NOW_S), cfg()).allow
    d = g.evaluate("XAUUSD.r", "BUY", DOWN, UP15, acct(NOW_S), cfg())
    assert not d.allow and "TREND_MISALIGNED" in d.reasons
    assert g.evaluate("XAUUSD.r", "SELL", DOWN, UP15, acct(NOW_S), cfg()).allow


def test_atr_floor_value():
    d = g.evaluate("XAUUSD.r", "BUY", UP, UP15, acct(NOW_S), cfg())
    assert d.min_stop_distance == pytest.approx(max(1.0 * d.atr_m5, 0.6 * d.atr_m15))


def test_missing_data_is_reported_not_allowed():
    d = g.evaluate("XAUUSD.r", "BUY", UP[:5], None, acct(NOW_S), cfg())
    assert not d.allow
    assert "DATA_MISSING_ATR" in d.reasons and "DATA_MISSING_TREND" in d.reasons
    d = g.evaluate("XAUUSD.r", "BUY", UP, UP15, None, cfg())
    assert "DATA_MISSING_ACCOUNT_HISTORY" in d.reasons


def test_two_strikes_same_symbol_side_today_only():
    loss = lambda t, side="BUY", sym="XAUUSD.r": {"sym": sym, "side": side, "t_out": t, "net": -100.0}
    a = acct(NOW_S, closed=[loss(NOW_S - 600), loss(NOW_S - 300)])
    assert "TWO_STRIKES_SYMBOL_SIDE_OFF_TODAY" in g.evaluate("XAUUSD.r", "BUY", UP, UP15, a, cfg()).reasons
    assert g.evaluate("XAUUSD.r", "SELL", DOWN, UP15, a, cfg()).allow
    yday = acct(NOW_S, closed=[loss(NOW_S - 86400), loss(NOW_S - 86400 - 60)])
    assert g.evaluate("XAUUSD.r", "BUY", UP, UP15, yday, cfg()).allow


def test_one_open_per_symbol_side():
    a = acct(NOW_S, open_pairs=[("XAUUSD.r", "BUY")])
    assert "SAME_SYMBOL_SIDE_ALREADY_OPEN" in g.evaluate("XAUUSD.r", "BUY", UP, UP15, a, cfg()).reasons


def test_daily_loss_cap_two_percent():
    a = acct(NOW_S, sod=100000.0, realised=-2000.0)
    assert "ACCOUNT_DAILY_LOSS_CAP" in g.evaluate("XAUUSD.r", "BUY", UP, UP15, a, cfg()).reasons
    a = acct(NOW_S, sod=100000.0, realised=-1999.0)
    assert g.evaluate("XAUUSD.r", "BUY", UP, UP15, a, cfg()).allow


def _history(now_utc, positions=(), deals=()):
    head = ["ABUTRON_FP_ACCOUNT_HISTORY_V1", "a" * 32, "owner", "FPMarketsSC-Demo", "0",
            "DEMO", str(int(now_utc)), "7200", "USD", "100000", "100000", "0", "100000", "0",
            str(len(positions)), "0", str(len(deals)), "0", str(int(now_utc) + 7200),
            "BROKER_NATIVE_NO_ORDER_FUNCTIONS"]
    rows = list(positions) + list(deals)
    return "\n".join(head + rows + ["END\t%d\t0\t%d" % (len(positions), len(deals))]) + "\n"


def _bars_file(now_utc):
    head = ["ABUTRON_FP_BARS_V1", "a" * 32, "owner", "FPMarketsSC-Demo", "0", "DEMO", str(int(now_utc))]
    rows = []
    for b in UP:
        rows.append("XAUUSD\tXAUUSD.r\tM5\t%d\t%f\t%f\t%f\t%f" % ((b[0] + 7200,) + b[1:]))
    for b in UP15:
        rows.append("XAUUSD\tXAUUSD.r\tM15\t%d\t%f\t%f\t%f\t%f" % ((b[0] - 9000 + 7200,) + b[1:]))
    return "\n".join(head + rows + ["END\t%d" % len(rows)]) + "\n"


class _Log:
    def __init__(self):
        self.events = []

    def append(self, e):
        self.events.append(e)


def _gate(tmp_path, mode, positions=(), arm=True):
    now = T0 + 30 * 300 + 5
    feed = tmp_path / "files"
    feed.mkdir(exist_ok=True)
    (feed / ("ABUTRON_FP_ACCOUNT_HISTORY_V101_" + "a" * 32 + ".txt")).write_text(_history(now, positions))
    (feed / ("ABUTRON_FP_BARS_V305_" + "a" * 32 + ".txt")).write_text(_bars_file(now))
    root = tmp_path / "state"
    root.mkdir(exist_ok=True)
    c = g.GateConfig(mode=mode, arm_when_flat=arm)
    return g.EntryQualityGate(c, connection_id="cid0", feed_dir=str(feed), data_root=str(root),
                              nonce="a" * 32, event_log=_Log(), clock=lambda: now)


POS = "P\t1\tXAUUSD.r\t0\t0.39\t3524.8\t3524.5\t3521.5\t3532.1\t-8.9\t0\t1\t1"


def test_enforce_waits_until_flat_then_arms(tmp_path):
    gate = _gate(tmp_path, "enforce", positions=[POS])
    assert gate.observe() == "shadow_pending_flat"
    block, dec, mode = gate.check({"symbol": "XAUUSD.r", "direction": "BUY"})
    assert mode == "shadow_pending_flat" and not block and not dec.allow
    flat = _gate(tmp_path, "enforce")
    assert flat.observe() == "enforce"
    assert json.loads((tmp_path / "state" / "entry-quality-arm.json").read_text())["armed"] is True


def test_shadow_never_blocks_but_logs(tmp_path):
    gate = _gate(tmp_path, "shadow", positions=[POS])
    block, dec, mode = gate.check({"symbol": "XAUUSD.r", "direction": "BUY"})
    assert mode == "shadow" and block is False
    assert "SAME_SYMBOL_SIDE_ALREADY_OPEN" in dec.reasons
    lines = (tmp_path / "state" / "entry-quality-decisions.jsonl").read_text().splitlines()
    assert json.loads(lines[-1])["would_block"] is True


def test_enforce_blocks_missing_data(tmp_path):
    gate = _gate(tmp_path, "enforce")
    gate.observe()
    block, dec, _ = gate.check({"symbol": "EURUSD.r", "direction": "BUY"})
    assert block and "DATA_MISSING_ATR" in dec.reasons


def test_enforce_allows_aligned_flat_and_in_batch_dedupe(tmp_path):
    gate = _gate(tmp_path, "enforce")
    gate.observe()
    block, dec, mode = gate.check({"symbol": "XAUUSD.r", "direction": "BUY"})
    assert mode == "enforce" and not block and dec.min_stop_distance > 0
    gate.reserved({"symbol": "XAUUSD.r", "direction": "BUY"})
    block, dec, _ = gate.check({"symbol": "XAUUSD.r", "direction": "BUY"})
    assert block and "SAME_SYMBOL_SIDE_ALREADY_OPEN" in dec.reasons


@dataclass
class Cand:
    symbol: str = "XAUUSD.r"
    direction: str = "BUY"
    price: float = 3525.00
    stop_loss: float = 3521.47
    risk_fraction: float = 1.0


def _spec():
    return {"symbol": "XAUUSD.r", "bid": 3524.80, "ask": 3525.00, "tick_age_ms": 500,
            "tick_size": 0.01, "point": 0.01, "min_lots": 0.01, "max_lots": 100.0,
            "volume_step": 0.01, "stops_level_points": 0, "freeze_level_points": 0,
            "broker_tick_value_loss": 1.0, "pnl_probe_displacement_ticks": 100,
            "buy_probe_native_ordercalcprofit_usd": -1.0,
            "sell_probe_native_ordercalcprofit_usd": -1.0}


def test_sizing_default_unchanged_without_floor():
    a = plan_native_agentic_order(Cand(), _spec(), equity_usd=98000, per_trade_risk_pct=0.002,
                                  owner_equity_usd=98000, aggregate_open_risk_pct=0.3)
    b = plan_native_agentic_order(Cand(), _spec(), equity_usd=98000, per_trade_risk_pct=0.002,
                                  owner_equity_usd=98000, aggregate_open_risk_pct=0.3,
                                  min_stop_distance=None)
    assert a == b


def test_sizing_atr_floor_constant_risk_and_2r():
    kw = dict(equity_usd=98000, per_trade_risk_pct=0.002, owner_equity_usd=98000,
              aggregate_open_risk_pct=0.3)
    base = plan_native_agentic_order(Cand(), _spec(), **kw)
    wide = plan_native_agentic_order(Cand(), _spec(), min_stop_distance=7.83, **kw)
    d = wide["price"] - wide["stop_loss"]
    assert d == pytest.approx(7.83, abs=0.011)
    assert wide["take_profit"] - wide["price"] == pytest.approx(2 * d, abs=0.011)
    assert wide["volume"] < base["volume"]
    cap = 98000 * 0.002
    assert wide["estimated_stop_risk_usd"] <= cap
    assert wide["estimated_stop_risk_usd"] == pytest.approx(cap, rel=0.05)
    assert base["estimated_stop_risk_usd"] == pytest.approx(cap, rel=0.05)


def test_stale_symbol_series_is_missing(tmp_path):
    gate = _gate(tmp_path, "enforce")
    gate.observe()
    gate.clock = lambda: T0 + 30 * 300 + 5 + 3600
    gate._bars = {k: v for k, v in gate._bars.items()} if gate._bars else None
    gate._load()
    block, dec, _ = gate.check({"symbol": "XAUUSD.r", "direction": "BUY"})
    assert block and "DATA_MISSING_ATR" in dec.reasons


# ------------------------------------------------------------------ v2 rules
def _m15_trend(direction, n=70, step_pts=4.0):
    base = 3500.0
    closes = [base + (step_pts * i if direction == "UP" else -step_pts * i) for i in range(n)]
    return bars(closes, step=900, rng=3.0, start=T0 - n * 900)


DOWN15 = _m15_trend("DOWN")
UPTREND15 = _m15_trend("UP")
FLAT15 = bars([3500 + (1 if i % 2 else -1) for i in range(70)], step=900, rng=3.0, start=T0 - 70 * 900)


def test_htf_state_detects_trends_and_range():
    assert g.htf_state(DOWN15)["state"] == "DOWN"
    assert g.htf_state(UPTREND15)["state"] == "UP"
    assert g.htf_state(FLAT15)["state"] == "NONE"
    import math
    sine = bars([3500 + 10 * math.sin(i / 2.5) for i in range(70)], step=900, rng=3.0, start=T0 - 70 * 900)
    assert g.htf_state(sine)["state"] == "NONE"
    assert g.htf_state(DOWN15[:30]) is None


def test_htf_v2_vetoes_buy_against_strong_m15_downtrend_only_when_enabled():
    c_on = cfg(trend=False, htf_trend_v2=True)
    d = g.evaluate("XAUUSD.r", "BUY", UP, DOWN15, acct(NOW_S), c_on)
    assert "HTF_TREND_V2_AGAINST" in d.reasons
    assert g.evaluate("XAUUSD.r", "SELL", DOWN, DOWN15, acct(NOW_S), c_on).allow
    assert g.evaluate("XAUUSD.r", "BUY", UP, UPTREND15, acct(NOW_S), c_on).allow
    assert g.evaluate("XAUUSD.r", "BUY", UP, FLAT15, acct(NOW_S), c_on).allow
    # flag off: unchanged behaviour
    assert "HTF_TREND_V2_AGAINST" not in g.evaluate("XAUUSD.r", "BUY", UP, DOWN15, acct(NOW_S),
                                                    cfg(trend=False)).reasons


def test_htf_v2_missing_data_reported():
    d = g.evaluate("XAUUSD.r", "BUY", UP, UP15, acct(NOW_S), cfg(trend=False, htf_trend_v2=True))
    assert "DATA_MISSING_HTF" in d.reasons


def _loss(t, side="BUY", sym="XAUUSD.r", net=-100.0):
    return {"sym": sym, "side": side, "t_out": t, "net": net}


def test_side_brake_three_losses_within_two_hours():
    c = cfg(trend=False, two_strikes=0, side_brake=True)
    a = acct(NOW_S, closed=[_loss(NOW_S - 5000), _loss(NOW_S - 4000), _loss(NOW_S - 3000)])
    assert "SIDE_BRAKE_3_LOSSES" in g.evaluate("XAUUSD.r", "BUY", UP, UP15, a, c).reasons
    assert g.evaluate("XAUUSD.r", "SELL", DOWN, UP15, a, c).allow          # other side free
    old = acct(NOW_S, closed=[_loss(NOW_S - 9000), _loss(NOW_S - 8000), _loss(NOW_S - 7300)])
    assert g.evaluate("XAUUSD.r", "BUY", UP, UP15, old, c).allow           # > 2 h ago
    broken = acct(NOW_S, closed=[_loss(NOW_S - 5000), _loss(NOW_S - 4000, net=50.0), _loss(NOW_S - 3000)])
    assert g.evaluate("XAUUSD.r", "BUY", UP, UP15, broken, c).allow        # streak broken


def _entries(times, sym="XAUUSD.r", side="BUY"):
    return [{"sym": sym, "side": side, "t": t} for t in times]


def test_max_trades_per_day_counts_today_only():
    c = cfg(trend=False, max_trades_day=8)
    a = g.AccountState(now_server=NOW_S, closed=[], open_pairs=[], sod_balance=1e5, today_realised=0.0,
                       entries=_entries([NOW_S - 3600 * k - 4000 for k in range(8)], sym="EURUSD.r"))
    today = sum(1 for x in a.entries if g.server_day(x["t"]) == g.server_day(NOW_S))
    d = g.evaluate("XAUUSD.r", "BUY", UP, UP15, a, c)
    assert ("MAX_TRADES_PER_DAY" in d.reasons) == (today >= 8)
    a2 = g.AccountState(now_server=NOW_S, closed=[], open_pairs=[], sod_balance=1e5, today_realised=0.0,
                        entries=_entries([NOW_S - 60 * k - 60 for k in range(8)], sym="EURUSD.r"))
    if all(g.server_day(x["t"]) == g.server_day(NOW_S) for x in a2.entries):
        assert "MAX_TRADES_PER_DAY" in g.evaluate("XAUUSD.r", "BUY", UP, UP15, a2, c).reasons
    a3 = g.AccountState(now_server=NOW_S, closed=[], open_pairs=[], sod_balance=1e5, today_realised=0.0,
                        entries=_entries([NOW_S - 86400 - 60 * k for k in range(20)]))
    assert g.evaluate("XAUUSD.r", "BUY", UP, UP15, a3, c).allow


def test_symbol_cooldown_thirty_minutes_any_side():
    c = cfg(trend=False, symbol_cooldown_min=30)
    a = g.AccountState(now_server=NOW_S, closed=[], open_pairs=[], sod_balance=1e5, today_realised=0.0,
                       entries=_entries([NOW_S - 20 * 60], side="SELL"))
    assert "SYMBOL_COOLDOWN" in g.evaluate("XAUUSD.r", "BUY", UP, UP15, a, c).reasons
    assert g.evaluate("EURUSD.r", "BUY", UP, UP15, a, c).allow or \
        "SYMBOL_COOLDOWN" not in g.evaluate("EURUSD.r", "BUY", UP, UP15, a, c).reasons
    a2 = g.AccountState(now_server=NOW_S, closed=[], open_pairs=[], sod_balance=1e5, today_realised=0.0,
                        entries=_entries([NOW_S - 31 * 60]))
    assert g.evaluate("XAUUSD.r", "BUY", UP, UP15, a2, c).allow


def test_max_concurrent_two():
    c = cfg(trend=False, one_open=False, max_concurrent=2)
    mk = lambda n: g.AccountState(now_server=NOW_S, closed=[], open_pairs=[], sod_balance=1e5,
                                  today_realised=0.0, n_open=n)
    assert g.evaluate("XAUUSD.r", "BUY", UP, UP15, mk(1), c).allow
    assert "MAX_CONCURRENT_POSITIONS" in g.evaluate("XAUUSD.r", "BUY", UP, UP15, mk(2), c).reasons


def test_v2_rules_default_off_from_empty_env():
    c = g.GateConfig.from_env({})
    assert not c.htf_trend_v2 and not c.side_brake and c.max_trades_day == 0
    assert c.symbol_cooldown_min == 0 and c.max_concurrent == 0
    assert not c.fill_drift_log and not c.regime_v2_shadow and not c.sniper_shadow
    c2 = g.GateConfig.from_env({"ABUTRON_EQ_HTF_TREND_V2": "1", "ABUTRON_EQ_SIDE_BRAKE": "1",
                                "ABUTRON_EQ_MAX_TRADES_DAY": "8", "ABUTRON_EQ_SYMBOL_COOLDOWN_MIN": "30",
                                "ABUTRON_EQ_MAX_CONCURRENT": "2", "ABUTRON_REGIME_V2": "shadow",
                                "ABUTRON_SNIPER_SHADOW": "1", "ABUTRON_EQ_FILL_DRIFT_LOG": "1"})
    assert c2.htf_trend_v2 and c2.side_brake and c2.max_trades_day == 8
    assert c2.symbol_cooldown_min == 30 and c2.max_concurrent == 2
    assert c2.regime_v2_shadow and c2.sniper_shadow and c2.fill_drift_log


def test_regime_v2_shadow_never_blocks():
    d = g.evaluate("XAUUSD.r", "BUY", UP, DOWN15, acct(NOW_S), cfg(trend=False, regime_v2_shadow=True))
    assert d.allow and d.htf["label"] == "trend_down"


def test_sniper_plan_geometry():
    p = g.sniper_plan("BUY", UP, 2.0)
    assert p["stop"] < p["trigger_close_beyond"] < p["target"]
    assert p["target"] - p["trigger_close_beyond"] == pytest.approx(1.5 * p["stop_distance"])
    s = g.sniper_plan("SELL", DOWN, 2.0)
    assert s["target"] < s["trigger_close_beyond"] < s["stop"]
    assert g.sniper_plan("BUY", UP[:3], 2.0) is None


def test_account_state_entries_and_open_count():
    h = {"now_server": NOW_S, "balance": 1e5, "positions": [{"pos": "9", "sym": "XAUUSD.r", "side": "BUY"}],
         "deals": [dict(pos="9", t=NOW_S - 600, type=0, entry=0, sym="XAUUSD.r", vol=0.1, net=0.0)]}
    a = g.account_state_from_history(h, [], [{"sym": "EURUSD.r", "side": "SELL", "t": NOW_S - 5}])
    assert a.n_open == 2 and len(a.entries) == 2


def test_fill_drift_log_only(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / "engine.db")
    db.execute("create table candidates (candidate_id text, price real, stop_loss real)")
    db.execute("create table order_receipts (receipt_id text, candidate_id text, connection_id text, "
               "symbol text, direction text, fill_price real, stop_loss real, received_at text)")
    db.execute("insert into candidates values ('c1', 3500.0, 3496.0)")
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    db.execute("insert into order_receipts values ('r1','c1','cid1','XAUUSD.r','BUY',3498.0,3496.0,?)", (now,))
    db.commit(); db.close()
    gate = g.EntryQualityGate(cfg(fill_drift_log=True), connection_id="cid1", feed_dir="",
                              data_root=str(tmp_path))
    gate.log_fill_drift(); gate.log_fill_drift()
    recs = [json.loads(l) for l in (tmp_path / "entry-quality-decisions.jsonl").read_text().splitlines()]
    fd = [r for r in recs if r["event"] == "FILL_DRIFT"]
    assert len(fd) == 1 and fd[0]["log_only"] is True
    assert fd[0]["drift_frac_of_stop"] == pytest.approx(0.5) and fd[0]["over_threshold"] is True
    assert fd[0]["real_stop_frac_of_plan"] == pytest.approx(0.5)


def test_flat_risk_fraction_sizes_constant_dollar_risk():
    spec = dict(symbol="XAUUSD.r", bid=3500.0, ask=3500.1, tick_age_ms=100, tick_size=0.01, point=0.01,
                min_lots=0.01, max_lots=100, volume_step=0.01, stops_level_points=0,
                freeze_level_points=0, pnl_probe_displacement_ticks=10,
                buy_probe_native_ordercalcprofit_usd=-0.1, sell_probe_native_ordercalcprofit_usd=-0.1,
                broker_tick_value_loss=1.0)
    from types import SimpleNamespace as NS
    risks = []
    for rf in (0.55, 0.55):
        for stop in (3496.0, 3490.0):
            c = NS(symbol="XAUUSD.r", direction="BUY", price=3500.1, stop_loss=stop, risk_fraction=rf)
            p = plan_native_agentic_order(c, spec, equity_usd=100000.0, per_trade_risk_pct=0.002)
            risks.append(p["max_per_trade_risk_usd"])
            assert p["estimated_stop_risk_usd"] <= 110.0 + 1e-9
    assert all(r == pytest.approx(110.0) for r in risks)


def test_max_trades_reset_since_utc_and_midnight_rollover():
    # NOW_S is aligned to server day; build entries earlier today + after reset
    day_start = int(NOW_S) - (int(NOW_S) % 86400)
    now_s = day_start + 16 * 3600 + 30 * 60   # 16:30 SAST
    reset_s = day_start + 16 * 3600           # 16:00 SAST (14:00 UTC)
    reset_utc_iso = "2026-11-25T14:00:00Z"
    import datetime as _dt
    reset_utc = (reset_s - 7200)
    reset_iso = _dt.datetime.fromtimestamp(reset_utc, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    c = g.GateConfig.from_env({"ABUTRON_EQ_TREND": "0", "ABUTRON_EQ_MAX_TRADES_DAY": "12",
                               "ABUTRON_EQ_MAX_TRADES_SINCE_UTC": reset_iso})
    assert c.max_trades_since_utc == pytest.approx(reset_utc)
    # 15 pre-reset entries + 2 post-reset entries -> only 2 count (< 12 -> allow)
    pre = _entries([day_start + 3600 + 60 * k for k in range(15)])
    post = _entries([reset_s + 60, reset_s + 120])
    a = g.AccountState(now_server=now_s, closed=[], open_pairs=[], sod_balance=1e5, today_realised=0.0,
                       entries=pre + post, offset=7200)
    d = g.evaluate("XAUUSD.r", "BUY", UP, UP15, a, c)
    assert d.counters["entries_today"] == 2 and d.allow
    # 12 post-reset entries -> blocks
    a_full = g.AccountState(now_server=now_s, closed=[], open_pairs=[], sod_balance=1e5, today_realised=0.0,
                            entries=pre + _entries([reset_s + 60 * (k + 1) for k in range(12)]), offset=7200)
    assert "MAX_TRADES_PER_DAY" in g.evaluate("XAUUSD.r", "BUY", UP, UP15, a_full, c).reasons
    # Next day after midnight SAST: today's pre-midnight entries do not carry over and day_start > since
    tmrw = day_start + 86400 + 600
    a_tmrw = g.AccountState(now_server=tmrw, closed=[], open_pairs=[], sod_balance=1e5, today_realised=0.0,
                            entries=pre + _entries([reset_s + 60 * (k + 1) for k in range(12)]), offset=7200)
    d_tmrw = g.evaluate("XAUUSD.r", "BUY", UP, UP15, a_tmrw, c)
    assert d_tmrw.counters["entries_today"] == 0 and d_tmrw.allow
