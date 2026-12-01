"""Phase 6: 13-instrument FP demo universe — every asset class.

Covers ATR-aware tick-quantized geometry (R:R >= 1.5 before the RiskGate),
native lot sizing incl. per-symbol OrderCalcProfit probe_ticks (indices and
crypto) and the fail-closed minimum-lot check, the calibrated low-edge floor,
the eff-confidence log, and the V3.07 deep-bars export/preference.
"""
import json
import math
from pathlib import Path
from types import SimpleNamespace

import pytest

from abutron.agent.agents.orchestrator_agent import OrchestratorAgent
from abutron.agent.interfaces import AgentContext, Direction, Signal
from abutron.agent.reasoning import RuleReasoningBackend, edge_floor_for
from abutron.agent.risk_gate import RiskGate
from abutron.execution.native_agentic_sizing import (
    NativeSizingError, plan_native_agentic_order)

ROOT = Path(__file__).resolve().parents[1]

# symbol: (price, tick, contract, loss per lot per tick USD, probe_ticks, typical M5 ATR)
ASSETS = {
    "EURUSD.r": (1.05321, 1e-5, 100000, 1.0, 10, 0.00045),
    "GBPUSD.r": (1.26012, 1e-5, 100000, 1.0, 10, 0.00055),
    "AUDUSD.r": (0.65012, 1e-5, 100000, 1.0, 10, 0.00030),
    "NZDUSD.r": (0.58731, 1e-5, 100000, 1.0, 10, 0.00028),
    "USDCHF.r": (0.88123, 1e-5, 100000, 1.13, 10, 0.00035),
    "USDJPY.r": (154.321, 1e-3, 100000, 0.648, 10, 0.065),
    "XAUUSD.r": (2650.55, 1e-2, 100, 1.0, 10, 3.2),
    "XTIUSD": (69.123, 1e-3, 1000, 1.0, 10, 0.09),
    "BTCUSD": (87000.12, 1e-2, 1, 0.01, 1000, 140.0),
    "US100": (20800.55, 1e-2, 1, 0.01, 1000, 22.0),
    "US30": (44100.25, 1e-2, 1, 0.01, 1000, 30.0),
    "US500": (5980.12, 1e-2, 1, 0.01, 1000, 4.5),
    "GER40": (19300.5, 1e-2, 1, 0.0116, 1000, 12.0),
}


@pytest.fixture
def atr_env(monkeypatch):
    monkeypatch.setenv("ABUTRON_ATR_GEOMETRY", "1")
    monkeypatch.delenv("ABUTRON_ATR_SL_MULT", raising=False)
    monkeypatch.delenv("ABUTRON_ATR_RR", raising=False)


def _context(symbol, price, tick, atr, n=160, spread_ticks=10):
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
                          "point": tick}})


def _signal(symbol, direction=Direction.BUY, size=0.5):
    return Signal(symbol=symbol, direction=direction, conviction=0.8,
                  confidence=0.8, uncertainty=0.1, position_size=size,
                  brain_source="test")


def _on_grid(value, tick):
    return abs(value / tick - round(value / tick)) < 1e-6


@pytest.mark.parametrize("symbol", sorted(ASSETS))
@pytest.mark.parametrize("direction", [Direction.BUY, Direction.SELL])
def test_atr_geometry_every_asset_class(atr_env, symbol, direction):
    price, tick, _, _, _, atr = ASSETS[symbol]
    ctx = _context(symbol, price, tick, atr)
    orch = OrchestratorAgent(RuleReasoningBackend())
    act = orch._build_action(ctx, _signal(symbol, direction), direction, 0.6)
    assert act.payload["geometry"].startswith("atr14_m5")
    for v in (act.price, act.stop_loss, act.take_profit):
        assert _on_grid(v, tick)
    risk = abs(act.price - act.stop_loss)
    reward = abs(act.take_profit - act.price)
    assert risk >= atr * 0.99
    assert reward / risk >= 1.5
    if direction is Direction.BUY:
        assert act.stop_loss < act.price < act.take_profit
    else:
        assert act.take_profit < act.price < act.stop_loss
    gate = RiskGate()
    assert gate._check_reward_risk(act).verdict.value == "APPROVE"
    assert gate._check_geometry(act).verdict.value == "APPROVE"


def test_atr_geometry_fallback_short_series(atr_env):
    ctx = _context("US30", 44100.25, 0.01, 30.0, n=5)
    act = OrchestratorAgent(RuleReasoningBackend())._build_action(
        ctx, _signal("US30"), Direction.BUY, 0.5)
    assert act.payload["geometry"] == "fallback_10bp"
    assert abs(act.take_profit - act.price) / abs(act.price - act.stop_loss) >= 1.5


def test_atr_geometry_spread_floor(atr_env):
    ctx = _context("EURUSD.r", 1.05321, 1e-5, 0.00001, spread_ticks=20)
    act = OrchestratorAgent(RuleReasoningBackend())._build_action(
        ctx, _signal("EURUSD.r"), Direction.SELL, 0.5)
    assert act.stop_loss - act.price >= 2 * 20e-5 - 1e-12


def test_legacy_geometry_when_flag_off(monkeypatch):
    monkeypatch.delenv("ABUTRON_ATR_GEOMETRY", raising=False)
    ctx = _context("XAUUSD.r", 2650.55, 0.01, 3.2)
    act = OrchestratorAgent(RuleReasoningBackend())._build_action(
        ctx, _signal("XAUUSD.r"), Direction.BUY, 0.5)
    assert "geometry" not in act.payload
    assert act.stop_loss == round(2650.55 * 0.999, 6)


def _spec(symbol):
    price, tick, contract, tv, probe_ticks, _ = ASSETS[symbol]
    probe = -tv * probe_ticks * 0.01
    return {"symbol": symbol, "bid": price, "ask": price + 5 * tick,
            "tick_age_ms": 500, "tick_size": tick, "point": tick,
            "min_lots": 0.01, "max_lots": 100.0, "volume_step": 0.01,
            "stops_level_points": 0, "freeze_level_points": 0,
            "pnl_probe_displacement_ticks": probe_ticks,
            "buy_probe_native_ordercalcprofit_usd": probe,
            "sell_probe_native_ordercalcprofit_usd": probe,
            "broker_tick_value_loss": tv, "contract_size": contract}


@pytest.mark.parametrize("symbol", sorted(ASSETS))
def test_native_lot_and_dollar_risk_every_asset_class(atr_env, symbol):
    price, tick, _, tv, _, atr = ASSETS[symbol]
    ctx = _context(symbol, price, tick, atr)
    act = OrchestratorAgent(RuleReasoningBackend())._build_action(
        ctx, _signal(symbol), Direction.BUY, 0.6)
    trade = SimpleNamespace(symbol=symbol, direction="BUY", price=act.price,
                            stop_loss=act.stop_loss, risk_fraction=0.75)
    # 100k demo equity, 0.20% per trade, owner risk fraction 0.75 -> $150 cap
    plan = plan_native_agentic_order(trade, _spec(symbol), equity_usd=100000,
                                     per_trade_risk_pct=0.002,
                                     min_stop_distance=atr)
    assert 0.01 <= plan["volume"] <= 100
    assert 0 < plan["estimated_stop_risk_usd"] <= plan["max_per_trade_risk_usd"] == pytest.approx(150)
    # $ risk matches ticks * per-tick value * lots
    ticks = abs(plan["price"] - plan["stop_loss"]) / tick
    assert plan["estimated_stop_risk_usd"] == pytest.approx(ticks * tv * plan["volume"], rel=1e-6)
    assert abs(plan["take_profit"] - plan["price"]) >= 2 * abs(plan["price"] - plan["stop_loss"]) - tick


@pytest.mark.parametrize("symbol", ["BTCUSD", "US30", "XAUUSD.r", "EURUSD.r"])
def test_min_lot_exceeding_budget_fails_closed(symbol):
    price, tick, _, _, _, atr = ASSETS[symbol]
    trade = SimpleNamespace(symbol=symbol, direction="BUY", price=price + 5 * tick,
                            stop_loss=price - 400 * atr, risk_fraction=0.75)
    with pytest.raises(NativeSizingError, match="BROKER_MINIMUM_LOT_EXCEEDS_ACCOUNT_RISK"):
        plan_native_agentic_order(trade, _spec(symbol), equity_usd=1000,
                                  per_trade_risk_pct=0.002)


def test_index_probe_ticks_scale_per_tick_value():
    """1000-tick probe at 0.01 lot = $0.10 -> $0.01/lot/tick (US30)."""
    spec = _spec("US30")
    spec["broker_tick_value_loss"] = 1e-9  # only the probe informs value
    trade = SimpleNamespace(symbol="US30", direction="SELL", price=44100.25,
                            stop_loss=44130.25, risk_fraction=1.0)
    plan = plan_native_agentic_order(trade, spec, equity_usd=100000,
                                     per_trade_risk_pct=0.002)
    ticks = abs(plan["stop_loss"] - plan["price"]) / 0.01
    assert plan["estimated_stop_risk_usd"] == pytest.approx(ticks * 0.01 * plan["volume"], rel=1e-6)


def test_edge_floor_default_unchanged(monkeypatch):
    monkeypatch.delenv("ABUTRON_EDGE_FLOOR", raising=False)
    monkeypatch.delenv("ABUTRON_EDGE_FLOOR_BY_SYMBOL", raising=False)
    assert edge_floor_for("EURUSD.r") == 0.20


def test_edge_floor_env_and_clamp(monkeypatch):
    monkeypatch.setenv("ABUTRON_EDGE_FLOOR", "0.15")
    monkeypatch.setenv("ABUTRON_EDGE_FLOOR_BY_SYMBOL", "XAUUSD.r=0.2, US30=0.01,BAD=x")
    assert edge_floor_for("EURUSD.r") == 0.15
    assert edge_floor_for("XAUUSD.r") == 0.20
    assert edge_floor_for("US30") == 0.10  # clamped, never below 0.10
    monkeypatch.setenv("ABUTRON_EDGE_FLOOR", "nan")
    assert edge_floor_for("EURUSD.r") == 0.20


def test_rule_reasoning_uses_symbol_floor_and_logs(monkeypatch, tmp_path):
    log = tmp_path / "edge.jsonl"
    monkeypatch.setenv("ABUTRON_EDGE_FLOOR", "0.15")
    monkeypatch.setenv("ABUTRON_EDGE_LOG_PATH", str(log))
    sig = Signal(symbol="GER40", direction=Direction.SELL, conviction=0.4,
                 confidence=0.42, uncertainty=0.3, position_size=0.4,
                 brain_source="t")
    ctx = AgentContext(symbol="GER40", bar_close=19300.5, spread=1.0)
    out = RuleReasoningBackend().reason(ctx, sig)  # eff 0.168
    assert out["signal"] is Direction.SELL
    monkeypatch.setenv("ABUTRON_EDGE_FLOOR_BY_SYMBOL", "GER40=0.2")
    out = RuleReasoningBackend().reason(ctx, sig)
    assert out["signal"] is Direction.HOLD and "low_edge_hold" in out["considerations"]
    rows = [json.loads(x) for x in log.read_text().splitlines()]
    assert [r["pass"] for r in rows] == [True, False]
    assert rows[0]["symbol"] == "GER40" and rows[0]["eff"] == pytest.approx(0.168)


def test_uncertainty_veto_still_applies(monkeypatch):
    monkeypatch.setenv("ABUTRON_EDGE_FLOOR", "0.10")
    sig = Signal(symbol="US500", direction=Direction.BUY, conviction=0.9,
                 confidence=0.9, uncertainty=0.96, position_size=0.4,
                 brain_source="t")
    out = RuleReasoningBackend().reason(AgentContext(symbol="US500", bar_close=5980.0), sig)
    assert out["signal"] is Direction.HOLD


def test_v307_feed_source_probe_escalation_and_deep_bars():
    s = (ROOT / "mql5/AbutronFPMarketsNativeFeedParallelV305.mq5").read_text()
    assert '#property version "3.07"' in s
    assert "OrderSend(" not in s and "TRADE_ACTION" not in s
    assert "probe_ticks*=10;" in s
    assert "buy_loss<=-0.05 && sell_loss<=-0.05" in s
    assert '"\\"probe_ticks\\":"+IntegerToString(probe_ticks)' in s
    assert "ABUTRON_FP_BARSX_V307_" in s
    assert "const int DEEP_COUNT[4]={220,200,150,120};" in s
    assert 'if(FP_MODE=="DEMO")BarsDeep(' in s
    # 70-bar V305 export unchanged for existing consumers
    assert "ABUTRON_FP_BARS_V305_" in s


def _bars_text(nonce, owner, server, login, now, offset, symbol, frames):
    lines = ["ABUTRON_FP_BARS_V1", nonce, owner, server, login, "DEMO", str(now)]
    for tf, sec, count in frames:
        last = (now // sec) * sec - sec
        for i in range(count):
            t = last - (count - 1 - i) * sec
            p = 100.0 + 0.01 * (i % 7)
            lines.append(f"{symbol}\t{symbol}\t{tf}\t{t + offset}\t{p:.2f}\t{p + 0.05:.2f}\t{p - 0.05:.2f}\t{p + 0.01:.2f}")
    lines.append(f"END\t{len(lines) - 7}")
    return "\n".join(lines) + "\n"


def test_fp_native_market_prefers_deep_bars(monkeypatch, tmp_path):
    import time
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_v305fx", ROOT / "tests" / "test_fp_v305_native_cost_import.py")
    fx = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fx)
    LOGIN, NONCE, OWNER, SERVER, fixture = fx.LOGIN, fx.NONCE, fx.OWNER, fx.SERVER, fx.fixture
    from abutron.agent.production_fp_demo import FPNativeMarket
    folder, _, _, report, read = fixture(tmp_path)
    cost = read()
    now = int(time.time())
    off = cost["broker_clock_offset_seconds"]
    sym = "XAUUSD.r"
    (folder / f"ABUTRON_FP_BARS_V305_{NONCE}.txt").write_text(
        _bars_text(NONCE, OWNER, SERVER, LOGIN, now, off, sym, [("M5", 300, 70)]))
    (folder / f"ABUTRON_FP_BARSX_V307_{NONCE}.txt").write_text(
        _bars_text(NONCE, OWNER, SERVER, LOGIN, now, off, sym,
                   [("M5", 300, 220), ("M15", 900, 200), ("H1", 3600, 150), ("H4", 14400, 120)]))
    market = FPNativeMarket(folder, cost, "b" * 32, LOGIN, SERVER)
    monkeypatch.setenv("ABUTRON_FP_DEEP_BARS", "1")
    res = market.read(connection_id="b" * 32)
    assert market.bars_source == "V307_DEEP"
    assert len([c for c in res.candles if c.symbol == sym]) == 220
    monkeypatch.setenv("ABUTRON_FP_DEEP_BARS", "0")
    res = market.read(connection_id="b" * 32)
    assert market.bars_source == "V305"
    assert len([c for c in res.candles if c.symbol == sym]) == 70
    # corrupt deep file -> falls back to the V305 export
    monkeypatch.setenv("ABUTRON_FP_DEEP_BARS", "1")
    (folder / f"ABUTRON_FP_BARSX_V307_{NONCE}.txt").write_text("garbage\n" * 3)
    res = market.read(connection_id="b" * 32)
    assert market.bars_source == "V305"


def test_decision_log_env_gated(monkeypatch, tmp_path):
    from abutron.agent.interfaces import AgentDecision, Verdict
    from abutron.agent.production import _log_decision
    d = AgentDecision.new("US30", 0.0)
    d.verdict = Verdict.REJECT
    d.gate_reason = "PER_TRADE_RISK_EXCEEDED:1>0"
    monkeypatch.delenv("ABUTRON_DECISION_LOG_PATH", raising=False)
    _log_decision(d)  # no path -> no-op
    log = tmp_path / "d.jsonl"
    monkeypatch.setenv("ABUTRON_DECISION_LOG_PATH", str(log))
    _log_decision(d)
    rec = json.loads(log.read_text())
    assert rec["symbol"] == "US30" and rec["verdict"] == "REJECT"
    assert rec["gate_reason"].startswith("PER_TRADE_RISK_EXCEEDED")
