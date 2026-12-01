"""Phase 6: RiskGuard / RiskGate use OrderCalcProfit broker dollars.

Per-trade cap is 0.20% * 0.75 of equity. Concentration and the portfolio
ceiling use the same stop-risk dollars (not lots * price). Missing broker
dollar values fail closed. Covers every FP asset class.
"""
import math
from types import SimpleNamespace

import pytest

from abutron.agent.agents.orchestrator_agent import OrchestratorAgent
from abutron.agent.interfaces import AgentContext, Direction, Signal, Verdict
from abutron.agent.reasoning import RuleReasoningBackend
from abutron.agent.risk_gate import RiskGate
from abutron.risk.riskguard import PortfolioState, RiskGuard, TradeProposal

import importlib.util
from pathlib import Path as _P
_spec_mod = importlib.util.spec_from_file_location(
    "_p6assets", _P(__file__).resolve().parent / "test_phase6_13sym_asset_classes.py")
_p6 = importlib.util.module_from_spec(_spec_mod)
_spec_mod.loader.exec_module(_p6)
ASSETS, _context, _signal, _spec = _p6.ASSETS, _p6._context, _p6._signal, _p6._spec

PER_TRADE = 0.002
FRACTION = 0.75
PORTFOLIO = 0.30
EQUITY = 100_000.0
CAP = EQUITY * PER_TRADE * FRACTION  # $150


@pytest.fixture
def dollar_env(monkeypatch):
    monkeypatch.setenv("ABUTRON_BROKER_DOLLAR_RISK", "1")
    monkeypatch.setenv("ABUTRON_RISK_FRACTION_FLAT", "0.75")
    monkeypatch.setenv("ABUTRON_ATR_GEOMETRY", "1")
    monkeypatch.delenv("ABUTRON_ATR_SL_MULT", raising=False)
    monkeypatch.delenv("ABUTRON_ATR_RR", raising=False)


def _gate():
    return RiskGate(per_trade_pct=PER_TRADE, portfolio_cap_pct=PORTFOLIO)


def _action(symbol, direction=Direction.BUY, size=0.5):
    price, tick, _, _, _, atr = ASSETS[symbol]
    ctx = _context(symbol, price, tick, atr)
    act = OrchestratorAgent(RuleReasoningBackend())._build_action(
        ctx, _signal(symbol, direction, size=size), direction, 0.6)
    return act, ctx


def _evaluate(gate, symbol, *, equity=EQUITY, specs=None, direction=Direction.BUY,
              open_risk=0.0, exposure_by_symbol=None, owner_equity=None, size=0.5):
    act, ctx = _action(symbol, direction, size=size)
    ctx.portfolio = {"equity": equity, "risk_used_usd": open_risk,
                     "owner_equity_usd": owner_equity if owner_equity is not None else equity,
                     "exposure_by_symbol": dict(exposure_by_symbol or {})}
    ctx.extras["native_specs"] = {symbol: (specs or _spec(symbol))}
    ctx.extras["per_trade_risk_pct"] = PER_TRADE
    ctx.extras["owner_equity_usd"] = ctx.portfolio["owner_equity_usd"]
    ctx.extras["owner_open_risk_usd"] = open_risk
    result = gate.evaluate(act, ctx)
    return result, act


@pytest.mark.parametrize("symbol", sorted(ASSETS))
def test_broker_dollars_approve_every_asset_class(dollar_env, symbol):
    result, act = _evaluate(_gate(), symbol)
    assert result.verdict is Verdict.APPROVE, (symbol, result.reason, result.details)
    risk = act.payload["stop_risk_usd"]
    exposure = act.payload["broker_exposure_usd"]
    assert 0 < risk <= CAP + 1e-9
    assert exposure == risk
    assert 0.01 <= act.payload["broker_volume"] <= 100
    # lots * price would be a huge "exposure" on indices; dollar risk is not.
    if symbol in ("GER40", "US100", "US500", "BTCUSD"):
        notional = act.payload["broker_notional_usd"]
        assert notional > PORTFOLIO * EQUITY
        assert exposure <= PORTFOLIO * EQUITY


@pytest.mark.parametrize("symbol", ["GER40", "US100", "BTCUSD"])
def test_index_crypto_no_false_riskguard_rejection(dollar_env, symbol):
    # Live false rejects used a ~0.97 model size fraction.
    result, act = _evaluate(_gate(), symbol, size=0.97)
    assert result.verdict is Verdict.APPROVE, (symbol, result.reason, result.details)
    risk = act.payload["stop_risk_usd"]
    vol = act.payload["broker_volume"]
    legacy_notional = act.quantity * act.price
    assert risk <= CAP + 1e-9
    if symbol in ("GER40", "US100"):
        # concentration used quantity * price vs the 20% default cap
        assert legacy_notional / EQUITY > 0.18
        assert act.payload["broker_exposure_usd"] / EQUITY < 0.01
    assert result.reason == "all_invariants_passed"
    assert vol * act.price > PORTFOLIO * EQUITY  # lots*price notional still large
    assert risk <= act.payload["max_per_trade_risk_usd"] <= CAP + 1e-6


def test_legacy_lots_times_price_still_rejects_without_exposure_field():
    """Unchanged RiskGuard default: volume * price concentration."""
    # GER40 2.28 lots * ~19300 is well over a 30% cap on $100k.
    guard = RiskGuard(max_risk_per_trade_pct=0.0015,
                      max_concentration_pct=0.30,
                      max_total_exposure_pct=0.30)
    proposal = TradeProposal(
        symbol="GER40", direction="BUY", volume_lots=2.28,
        price=19300.5, stop_loss=19240.0, take_profit=19421.0,
        stop_risk_usd=150.0)
    r = guard.check_trade(proposal, PortfolioState(equity=EQUITY))
    assert r.approved is False and r.reason == "RISKGUARD_CONCENTRATION"
    # Same trade with broker-dollar exposure (= stop risk) is approved.
    proposal.exposure_usd = 150.0
    r = guard.check_trade(proposal, PortfolioState(equity=EQUITY))
    assert r.approved is True


def test_true_over_cap_still_rejected(dollar_env):
    guard = RiskGuard(max_risk_per_trade_pct=0.0015,
                      max_concentration_pct=0.30,
                      max_total_exposure_pct=0.30)
    r = guard.check_trade(
        TradeProposal(symbol="US100", direction="BUY", volume_lots=1.0,
                      price=20800.0, stop_loss=20600.0, take_profit=21200.0,
                      stop_risk_usd=200.0, exposure_usd=200.0),
        PortfolioState(equity=EQUITY))
    assert r.approved is False and r.reason == "RISKGUARD_RISK_CAP"


def test_concentration_uses_open_broker_dollar_exposure(dollar_env):
    # 30% of $100k = $30,000. $29,900 already on GER40 + $150 new > cap.
    guard = RiskGuard(max_risk_per_trade_pct=0.0015,
                      max_concentration_pct=0.30,
                      max_total_exposure_pct=0.30)
    r = guard.check_trade(
        TradeProposal(symbol="GER40", direction="BUY", volume_lots=2.28,
                      price=19300.5, stop_loss=19240.0, take_profit=19421.0,
                      stop_risk_usd=150.0, exposure_usd=150.0),
        PortfolioState(equity=EQUITY, risk_used_usd=29900,
                       exposure_by_symbol={"GER40": 29900}))
    assert r.approved is False and r.reason == "RISKGUARD_CONCENTRATION"


def test_fail_closed_when_spec_missing(dollar_env):
    gate = _gate()
    act, ctx = _action("US30")
    ctx.portfolio = {"equity": EQUITY, "risk_used_usd": 0.0}
    ctx.extras["native_specs"] = {}
    result = gate.evaluate(act, ctx)
    assert result.verdict is Verdict.REJECT
    assert result.reason == "BROKER_DOLLAR_SPEC_MISSING"


def test_fail_closed_when_dollars_missing_on_proposal():
    guard = RiskGuard(max_risk_per_trade_pct=0.0015)
    r = guard.check_trade(
        TradeProposal(symbol="BTCUSD", direction="SELL", volume_lots=0.36,
                      price=87000.0, stop_loss=87419.0, take_profit=86162.0,
                      stop_risk_usd=0.0, exposure_usd=0.0),
        PortfolioState(equity=EQUITY))
    assert r.approved is False and r.reason == "RISKGUARD_INVALID_RISK"


def test_fail_closed_min_lot_exceeds_budget(dollar_env):
    result, act = _evaluate(_gate(), "BTCUSD", equity=1000.0)
    assert result.verdict is Verdict.REJECT
    assert "BROKER_MINIMUM_LOT_EXCEEDS_ACCOUNT_RISK" in result.reason


def test_legacy_path_unchanged_when_flag_off(monkeypatch):
    monkeypatch.delenv("ABUTRON_BROKER_DOLLAR_RISK", raising=False)
    monkeypatch.setenv("ABUTRON_ATR_GEOMETRY", "1")
    gate = _gate()
    result, act = _evaluate(gate, "GER40")
    # Without the flag the gate still runs; GER40 may be rejected by the
    # default concentration (lots*price is not used because quantity is
    # the model fraction). The payload must not be stamped.
    assert "broker_exposure_usd" not in act.payload
