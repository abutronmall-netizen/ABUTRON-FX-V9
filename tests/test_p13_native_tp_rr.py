"""p13 (2026-11-27): native take-profit multiple from ABUTRON_ATR_RR (fail-open 2x)."""
from dataclasses import dataclass, replace
from decimal import Decimal as D
import pytest
from abutron.execution import native_agentic_sizing as s


@dataclass
class Candidate:
    symbol: str = "GER40"
    direction: str = "BUY"
    price: float = 25400.00
    stop_loss: float = 25373.00
    risk_fraction: float = 0.75


def spec(**o):
    b = {"symbol": "GER40", "bid": 25399.5, "ask": 25400.0, "tick_age_ms": 500,
         "tick_size": 0.01, "point": 0.01, "min_lots": 0.01, "max_lots": 200.0,
         "volume_step": 0.01, "stops_level_points": 0, "freeze_level_points": 0,
         "broker_tick_value_loss": 0.0109729, "pnl_probe_displacement_ticks": 1000,
         "buy_probe_native_ordercalcprofit_usd": -10.97,
         "sell_probe_native_ordercalcprofit_usd": -10.97}
    b.update(o)
    return b


def plan(c=None, **kw):
    return s.plan_native_agentic_order(c or Candidate(), spec(), equity_usd=100000.0,
                                       per_trade_risk_pct=0.002, **kw)


def ratio(r):
    return abs(r["take_profit"] - r["price"]) / abs(r["price"] - r["stop_loss"])


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ABUTRON_ATR_RR", raising=False)


def test_unset_is_2x():
    r = plan()
    assert ratio(r) == pytest.approx(2.0, abs=1e-3)
    assert s.target_rr() == D("2")


def test_2_identical_to_unset(monkeypatch):
    a = plan()
    monkeypatch.setenv("ABUTRON_ATR_RR", "2.0")
    assert plan() == a


def test_3_applied_buy_and_sell(monkeypatch):
    monkeypatch.setenv("ABUTRON_ATR_RR", "3.0")
    r = plan()
    assert r["take_profit"] > r["price"] > r["stop_loss"]
    assert ratio(r) == pytest.approx(3.0, abs=1e-3)
    r = plan(replace(Candidate(), direction="SELL", stop_loss=25427.0))
    assert r["take_profit"] < r["price"] < r["stop_loss"]
    assert ratio(r) == pytest.approx(3.0, abs=1e-3)


@pytest.mark.parametrize("bad", ["", "x", "nan", "inf", "-3", "0", "1.2", "5.5", "100"])
def test_invalid_or_out_of_range_falls_back_to_2(monkeypatch, bad):
    monkeypatch.setenv("ABUTRON_ATR_RR", bad)
    assert s.target_rr() == D("2")
    assert ratio(plan()) == pytest.approx(2.0, abs=1e-3)


def test_bounds_accepted(monkeypatch):
    for v, want in (("1.5", 1.5), ("5", 5.0), (" 2.5 ", 2.5)):
        monkeypatch.setenv("ABUTRON_ATR_RR", v)
        assert ratio(plan()) == pytest.approx(want, abs=1e-3)


def test_stop_and_lots_unaffected(monkeypatch):
    base = plan()
    monkeypatch.setenv("ABUTRON_ATR_RR", "3.0")
    r = plan()
    for k in ("stop_loss", "volume", "price", "estimated_stop_risk_usd", "max_per_trade_risk_usd"):
        assert r[k] == base[k], k
    assert r["take_profit"] != base["take_profit"]
    # $ risk still within budget and lots shrink when the stop widens
    wide = s.plan_native_agentic_order(Candidate(), spec(), equity_usd=100000.0,
                                       per_trade_risk_pct=0.002, min_stop_distance=40.5)
    assert wide["volume"] < r["volume"]
    assert wide["estimated_stop_risk_usd"] <= wide["max_per_trade_risk_usd"]
    assert ratio(wide) == pytest.approx(3.0, abs=1e-3)
