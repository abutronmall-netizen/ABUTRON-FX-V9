"""Phase 7: FX geometry, Asia thin-session, M5 freshness, quote age, trailing policy."""
from __future__ import annotations

import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from abutron.agent import entry_quality_gate as g
from abutron.agent.agents.orchestrator_agent import OrchestratorAgent
from abutron.agent.interfaces import Direction
from abutron.agent.production_fp_demo import closed_m5_window_ok, m5_closed_grace_s, m5_file_ttl_s
from abutron.agent.reasoning import RuleReasoningBackend, edge_floor_for
from abutron.agent.risk_gate import RiskGate
from abutron.execution.native_agentic_sizing import NativeSizingError, plan_native_agentic_order

SAST = ZoneInfo("Africa/Johannesburg")


def _utc(sast_iso: str) -> float:
    local = dt.datetime.fromisoformat(sast_iso).replace(tzinfo=SAST)
    return local.astimezone(dt.timezone.utc).timestamp()


def bars(closes, step=300, rng=2.0, start=1_795_600_000):
    out, prev = [], closes[0]
    for i, c in enumerate(closes):
        o = prev
        out.append((start + i * step, o, max(o, c) + rng / 2, min(o, c) - rng / 2, c))
        prev = c
    return out


def cfg(**kw):
    base = dict(trend=False, asia_thin_session=True,
                asia_thin_symbols=("XAUUSD.r", "EURUSD.r"),
                asia_thin_start="00:00", asia_thin_end="06:00",
                asia_thin_tz="Africa/Johannesburg")
    base.update(kw)
    return g.GateConfig(**base)


def acct(now):
    return g.AccountState(now_server=now, closed=[], open_pairs=[], sod_balance=100000.0, today_realised=0.0)


UP = bars([3500 + i for i in range(30)])
UP15 = bars([3500 + 3 * i for i in range(20)], step=900, rng=6.0)
EUR_UP = bars([1.10 + i * 0.0001 for i in range(30)], rng=0.0002)


def _signal(symbol, direction=Direction.BUY):
    from abutron.agent.interfaces import Signal
    return Signal(symbol=symbol, direction=direction, conviction=0.8,
                  confidence=0.8, uncertainty=0.1, position_size=0.1,
                  brain_source="test")


def _ctx(symbol, price, tick, atr, n=160, spread_ticks=10):
    from abutron.agent.interfaces import AgentContext
    closes, highs, lows = [], [], []
    for i in range(n):
        c = price + (atr * 0.3 if i % 2 else -atr * 0.3)
        closes.append(c)
        highs.append(c + atr / 2)
        lows.append(c - atr / 2)
    closes[-1] = price
    return AgentContext(
        symbol=symbol, bar_close=price, spread=spread_ticks * tick,
        closes=closes, highs=highs, lows=lows,
        extras={"quote": {"bid": price, "ask": price + spread_ticks * tick,
                          "spread": spread_ticks * tick, "tick_size": tick,
                          "point": tick}},
    )


@pytest.fixture
def atr_env(monkeypatch):
    monkeypatch.setenv("ABUTRON_ATR_GEOMETRY", "1")
    monkeypatch.setenv("ABUTRON_ATR_SL_MULT", "1.0")
    monkeypatch.setenv("ABUTRON_ATR_SL_MULT_FX", "2.0")
    monkeypatch.setenv("ABUTRON_ATR_RR", "2.0")
    monkeypatch.setenv("ABUTRON_FX_MIN_STOP_PIPS", "8")
    monkeypatch.setenv("ABUTRON_FX_MIN_STOP_COST_MULT", "3")


def test_fx_min_stop_is_at_least_8_pips_when_atr_is_tiny(atr_env):
    # Last night's EURUSD stops were 1.9-3.4 pips; floor must lift them to 8.
    ctx = _ctx("EURUSD.r", 1.09610, 0.00001, 0.00004, spread_ticks=8)
    act = OrchestratorAgent(RuleReasoningBackend())._build_action(
        ctx, _signal("EURUSD.r", Direction.SELL), Direction.SELL, 0.5)
    risk = abs(act.stop_loss - act.price)
    assert risk >= 0.0008 - 1e-12
    assert abs(act.take_profit - act.price) / risk >= 1.99
    assert act.payload["sl_mult"] == 2.0
    assert "fx_floor" in act.payload["geometry"]
    assert RiskGate()._check_reward_risk(act).verdict.value == "APPROVE"


def test_fx_atr_mult_two_when_atr_already_wide(atr_env):
    atr = 0.00060  # 6 pips; 2*ATR = 12 pips beats the 8-pip floor
    ctx = _ctx("GBPUSD.r", 1.31000, 0.00001, atr, spread_ticks=8)
    act = OrchestratorAgent(RuleReasoningBackend())._build_action(
        ctx, _signal("GBPUSD.r"), Direction.BUY, 0.5)
    assert abs(act.price - act.stop_loss) >= 2 * atr - 1e-12


def test_non_fx_keeps_atr_mult_one(atr_env):
    atr = 8.6
    ctx = _ctx("XAUUSD.r", 3580.88, 0.01, atr, spread_ticks=10)
    act = OrchestratorAgent(RuleReasoningBackend())._build_action(
        ctx, _signal("XAUUSD.r"), Direction.BUY, 0.5)
    # 8-pip FX floor must not apply to gold (synthetic ATR may exceed the seed).
    assert abs(act.price - act.stop_loss) >= atr * 0.99
    assert abs(act.price - act.stop_loss) < atr * 1.5
    assert act.payload["sl_mult"] == 1.0
    assert "fx_floor" not in act.payload["geometry"]


def test_wider_fx_stop_keeps_dollar_risk_cap(atr_env):
    price, tick, tv = 1.09610, 0.00001, 1.0
    ctx = _ctx("EURUSD.r", price, tick, 0.00004, spread_ticks=8)
    act = OrchestratorAgent(RuleReasoningBackend())._build_action(
        ctx, _signal("EURUSD.r"), Direction.BUY, 0.6)
    trade = SimpleNamespace(symbol="EURUSD.r", direction="BUY", price=act.price,
                            stop_loss=act.stop_loss, risk_fraction=0.75)
    probe = -tv * 10 * 0.01
    spec = {"symbol": "EURUSD.r", "bid": price, "ask": price + 2 * tick,
            "tick_age_ms": 500, "tick_size": tick, "point": tick,
            "min_lots": 0.01, "max_lots": 100.0, "volume_step": 0.01,
            "stops_level_points": 0, "freeze_level_points": 0,
            "pnl_probe_displacement_ticks": 10,
            "buy_probe_native_ordercalcprofit_usd": probe,
            "sell_probe_native_ordercalcprofit_usd": probe,
            "broker_tick_value_loss": tv}
    plan = plan_native_agentic_order(trade, spec, equity_usd=100000,
                                     per_trade_risk_pct=0.002)
    assert plan["max_per_trade_risk_usd"] == pytest.approx(150)
    assert 0 < plan["estimated_stop_risk_usd"] <= 150
    # Wider stop -> fewer lots than the old ~2 pip / 7 lot shape
    assert plan["volume"] < 7.0


def test_eurusd_edge_floor_stays_017_without_replay_support(monkeypatch):
    monkeypatch.setenv("ABUTRON_EDGE_FLOOR", "0.20")
    monkeypatch.setenv("ABUTRON_EDGE_FLOOR_BY_SYMBOL", "EURUSD.r=0.17,GBPUSD.r=0.15")
    assert edge_floor_for("EURUSD.r") == 0.17
    assert edge_floor_for("GBPUSD.r") == 0.15
    assert edge_floor_for("BTCUSD") == 0.20


def test_asia_window_helper_half_open():
    assert g.in_asia_thin_session(_utc("2026-11-26 00:00:00")) is True
    assert g.in_asia_thin_session(_utc("2026-11-26 05:59:59")) is True
    assert g.in_asia_thin_session(_utc("2026-11-26 06:00:00")) is False
    assert g.in_asia_thin_session(_utc("2026-11-25 23:59:00")) is False
    # last night's 03:16 XAU cluster and 00:19 EUR stops sit inside
    assert g.in_asia_thin_session(_utc("2026-11-26 00:19:27")) is True
    assert g.in_asia_thin_session(_utc("2026-11-26 03:16:00")) is True


def test_asia_filter_blocks_eur_and_xau_only_in_window():
    thin = _utc("2026-11-26 03:16:00")
    open_ = _utc("2026-11-26 06:11:00")
    c = cfg()
    assert "ASIA_THIN_SESSION" in g.evaluate(
        "EURUSD.r", "SELL", EUR_UP, EUR_UP, acct(thin), c, now_utc=thin).reasons
    assert "ASIA_THIN_SESSION" in g.evaluate(
        "XAUUSD.r", "BUY", UP, UP15, acct(thin), c, now_utc=thin).reasons
    # US30 is not in the symbol list
    d = g.evaluate("US30", "BUY", UP, UP15, acct(thin), c, now_utc=thin)
    assert "ASIA_THIN_SESSION" not in d.reasons
    # after 06:00 SAST, EUR/XAU may enter
    d2 = g.evaluate("EURUSD.r", "SELL", EUR_UP, EUR_UP, acct(open_), c, now_utc=open_)
    assert "ASIA_THIN_SESSION" not in d2.reasons


def test_asia_filter_off_by_default():
    c = g.GateConfig.from_env({})
    assert c.asia_thin_session is False
    thin = _utc("2026-11-26 03:16:00")
    d = g.evaluate("EURUSD.r", "SELL", EUR_UP, EUR_UP, acct(thin), c, now_utc=thin)
    assert "ASIA_THIN_SESSION" not in d.reasons


def test_two_strikes_three_on_third_loss_only():
    loss = lambda t: {"sym": "BTCUSD", "side": "BUY", "t_out": t, "net": -100.0}
    now = 1_795_670_000
    a = acct(now)
    a.closed = [loss(now - 600), loss(now - 300)]
    c = g.GateConfig(trend=False, two_strikes=3)
    assert "TWO_STRIKES_SYMBOL_SIDE_OFF_TODAY" not in g.evaluate(
        "BTCUSD", "BUY", UP, UP15, a, c).reasons
    a.closed.append(loss(now - 60))
    assert "TWO_STRIKES_SYMBOL_SIDE_OFF_TODAY" in g.evaluate(
        "BTCUSD", "BUY", UP, UP15, a, c).reasons


def test_closed_m5_usable_for_full_five_minutes_plus_grace():
    open_ = 1_795_675_200  # a :00 boundary
    # just after close (5:00 later)
    assert closed_m5_window_ok(open_ + 300 + 1, open_) is True
    # end of the next 5-minute slot
    assert closed_m5_window_ok(open_ + 300 + 300, open_) is True
    # default grace 60s still ok
    assert closed_m5_window_ok(open_ + 300 + 300 + 60, open_) is True
    # beyond grace, stale
    assert closed_m5_window_ok(open_ + 300 + 300 + 61, open_) is False
    assert m5_file_ttl_s() >= 300
    assert m5_closed_grace_s() >= 60


def test_writer_source_disables_trailing():
    src = Path("/opt/abutron-v9-fp13-p7-20261126/mql5/ApexNativeWriter.mq5").read_text()
    assert "InpTrailingEnabled = false" in src
    assert "kPreserveOriginalStopUntilExit" in src or "keep the original" in src.lower() or "Keep the original" in src
    # The manager must return before any OrderSend of TRADE_ACTION_SLTP for trailing
    start = src.find("void ManageAgenticTrailingStops()")
    assert start > 0
    body = src[start:start + 800]
    assert "return;" in body
    # first executable action after the opening brace is return or a hard off switch
    assert "TRADE_ACTION_SLTP" not in body.split("return;", 1)[0]
