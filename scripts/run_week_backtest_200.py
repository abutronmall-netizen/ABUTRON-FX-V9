#!/usr/bin/env python3
"""One-week backtest starting with $200 initial equity.

Generates a realistic synthetic M5 candle series for 7 days (24/5 forex
sessions — 7 days × 288 bars = 2016 candles), loads the trained unified
NexusBrain, and runs the full BacktestEngine pipeline (brain decision ->
sniper entry -> trailing stop -> lot sizing) with $200 starting capital.

Usage:
    PYTHONPATH=src python3 scripts/run_week_backtest_200.py
"""
from __future__ import annotations

import json
import math
import os
import random
import sys
import time
from datetime import datetime, timedelta, timezone

# Ensure repo root is importable
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from abutron.brain.unified import load_unified, unified_brain_dir
from abutron.backtest.engine import BacktestEngine
from abutron.feeds.feed_quality import Candle, Quote


# -----------------------------------------------------------------------
# Synthetic M5 data generator
# -----------------------------------------------------------------------

def generate_week_candles(
    symbol: str = "EURUSD",
    days: int = 7,
    bars_per_day: int = 288,        # 24h × 12 bars/hr = 288 M5 bars
    start_price: float = 1.0850,
    daily_volatility: float = 0.006,  # ~0.6% daily range
    seed: int = 42,
) -> list[Candle]:
    """Generate a realistic random-walk M5 candle series for N days.

    Uses a geometric Brownian motion model with session-based volatility
    variation (lower overnight, higher during London/NY overlap).
    """
    rng = random.Random(seed)
    candles: list[Candle] = []
    price = start_price
    # Start at a Monday 00:00 UTC
    start_dt = datetime(2026, 11, 2, 0, 0, 0, tzinfo=timezone.utc)

    for day in range(days):
        for bar in range(bars_per_day):
            hour = bar // 12  # 0-23
            # Volatility profile: lower 00-06, higher 08-16, medium 17-23
            if 0 <= hour <= 6:
                vol_mult = 0.6
            elif 8 <= hour <= 16:
                vol_mult = 1.4
            else:
                vol_mult = 1.0

            bar_vol = daily_volatility * vol_mult / math.sqrt(bars_per_day)
            # Random walk step
            drift = 0.0
            shock = rng.gauss(0.0, bar_vol)
            open_price = price
            close_price = max(open_price * (1.0 + drift + shock), 0.0001)
            # High/low within the bar
            intrabar_range = abs(shock) * 1.5 + bar_vol * 0.5
            high = max(open_price, close_price) + rng.uniform(0, intrabar_range)
            low = min(open_price, close_price) - rng.uniform(0, intrabar_range)
            low = max(low, 0.0001)
            volume = rng.uniform(50, 500) * vol_mult

            open_dt = start_dt + timedelta(minutes=5 * (day * bars_per_day + bar))
            close_dt = open_dt + timedelta(minutes=5)

            candles.append(Candle(
                symbol=symbol,
                timeframe="M5",
                open_time=open_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                close_time=close_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                open=round(open_price, 5),
                high=round(high, 5),
                low=round(low, 5),
                close=round(close_price, 5),
                volume=round(volume, 1),
                point=0.00001,
                tick_size=0.00001,
                closed=True,
            ))
            price = close_price

    return candles


def generate_quotes(candles: list[Candle], spread: float = 0.00002) -> list[Quote]:
    """Generate synthetic bid/ask quotes for each candle close."""
    quotes = []
    for c in candles:
        quotes.append(Quote(
            symbol=c.symbol,
            bid=round(c.close - spread / 2, 5),
            ask=round(c.close + spread / 2, 5),
            spread=spread,
            tick_size=c.tick_size,
            point=c.point,
            volume_min=0.01,
            volume_max=50.0,
            point_value=1.0,
            commission=7.0,
            observed_at=c.close_time,
        ))
    return quotes


# -----------------------------------------------------------------------
# Backtest runner
# -----------------------------------------------------------------------

def main():
    print("=" * 70)
    print("ABUTRON FX V9 — ONE-WEEK BACKTEST ($200 STARTING EQUITY)")
    print("=" * 70)

    # --- Generate one week of M5 candles --------------------------------
    days = 7
    bars_per_day = 288
    total_bars = days * bars_per_day
    print(f"\n[1/4] Generating synthetic M5 data: {days} days × {bars_per_day} bars = {total_bars} candles")
    candles = generate_week_candles(days=days, bars_per_day=bars_per_day)
    quotes = generate_quotes(candles)
    print(f"      Symbol: {candles[0].symbol}")
    print(f"      Range: {candles[0].open_time} → {candles[-1].close_time}")
    print(f"      Start price: {candles[0].open}  End price: {candles[-1].close}")

    # --- Load trained brain ---------------------------------------------
    print(f"\n[2/4] Loading trained unified brain from {unified_brain_dir()}")
    brain = load_unified(unified_brain_dir(), mc_samples=1)
    print(f"      Brain loaded: {brain.VERSION}")
    print(f"      Ensemble members: {len(brain.ensemble.members) if brain.ensemble else 0}")
    print(f"      MC samples: 1 (disabled for speed)")

    # --- Configure and run backtest -------------------------------------
    print(f"\n[3/4] Configuring BacktestEngine: $200 equity, risk 5% per trade")
    engine = BacktestEngine(
        brain=brain,
        equity=200.0,           # $200 starting capital
        risk_pct=0.05,          # 5% risk per trade (standard)
        point=0.00001,
        point_value=1.0,        # $1 per pip for EURUSD-like
        lot_step=0.01,
        lot_min=0.01,
        lot_max=10.0,
        commission_per_lot=7.0,  # $7 commission per standard lot round-trip
        history_len=120,
        warmup=30,
        compound=True,          # let equity grow/shrink with P&L
        mtf_confluence=True,
    )

    print(f"\n[4/4] Running backtest over {len(candles)} candles...")
    t0 = time.time()
    result = engine.run(candles, quotes, symbol=candles[0].symbol, timeframe="M5")
    elapsed = time.time() - t0

    # --- Print results ---------------------------------------------------
    print("\n" + "=" * 70)
    print("BACKTEST RESULTS")
    print("=" * 70)
    print(f"  Initial equity:       ${result.equity_start:.2f}")
    print(f"  Final equity:         ${result.equity_end:.2f}")
    print(f"  Total P&L:            ${result.total_pnl:.2f}")
    print(f"  Return:               {result.return_pct:.2f}%")
    print(f"  Trades taken:         {result.trades}")
    print(f"  Wins:                 {result.wins}")
    print(f"  Losses:               {result.losses}")
    print(f"  Win rate:             {result.win_rate:.1f}%")
    print(f"  Avg win:              ${result.avg_win:.2f}")
    print(f"  Avg loss:             ${result.avg_loss:.2f}")
    print(f"  Avg trade P&L:        ${result.avg_trade_pnl:.2f}")
    print(f"  Profit factor:        {result.profit_factor:.2f}")
    print(f"  Max drawdown:         ${result.max_drawdown:.2f}")
    print(f"  Max open drawdown:    ${result.max_open_drawdown:.2f}")
    print(f"  Max consecutive loss: {result.max_consecutive_losses}")
    print(f"  Days traded:          {result.days_traded}")
    print(f"  Mode:                 {result.mode}")
    print(f"  Execution time:       {elapsed:.2f}s")
    print(f"  Bars per second:      {total_bars / elapsed:.0f}")

    # --- Save full report ------------------------------------------------
    report_path = os.path.join("data", "results", "week_backtest_200.json")
    os.makedirs(os.path.dirname(report_path), exist_ok=True)
    report = {
        "test": "one-week backtest $200",
        "symbol": candles[0].symbol,
        "bars": total_bars,
        "date_range": [candles[0].open_time, candles[-1].close_time],
        "brain_version": brain.VERSION,
        "equity": {
            "start": result.equity_start,
            "end": result.equity_end,
            "total_pnl": result.total_pnl,
            "return_pct": result.return_pct,
            "trades": result.trades,
            "wins": result.wins,
            "losses": result.losses,
            "win_rate": result.win_rate,
            "avg_win": result.avg_win,
            "avg_loss": result.avg_loss,
            "avg_trade_pnl": result.avg_trade_pnl,
            "profit_factor": result.profit_factor,
            "max_drawdown": result.max_drawdown,
            "max_open_drawdown": result.max_open_drawdown,
            "max_consecutive_losses": result.max_consecutive_losses,
            "days_traded": result.days_traded,
            "mode": result.mode,
        },
    }
    with open(report_path, "w") as fh:
        json.dump(report, fh, indent=2, default=str)
    print(f"\n  Full report saved:    {report_path}")
    print("=" * 70)


if __name__ == "__main__":
    main()
