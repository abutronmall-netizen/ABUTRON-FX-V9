#!/usr/bin/env python3
"""Live DEMO test runner for V9 — consumes real MT5-exported M5 candles.

Instead of synthetic random-walk data, this script reads real candle
exports from MT5 terminal Files (JSON or CSV format), runs the full
BacktestEngine pipeline with a configurable starting equity, and reports
performance metrics. This gives a realistic assessment of how V9 performs
on actual market data.

## MT5 Export Format

Export M5 candles from your MT5 terminal (Tools → Strategy Tester, or the
ApexMarketFeedV3 EA's Files output). The script accepts two formats:

### JSON format (preferred)
```json
{
  "bars": [
    {"symbol": "EURUSD", "timeframe": "M5", "open_time": "2026-11-02T00:00:00Z",
     "close_time": "2026-11-02T00:05:00Z", "open": 1.0850, "high": 1.0855,
     "low": 1.0848, "close": 1.0852, "volume": 100.0, "point": 0.00001}
  ]
}
```

### CSV format
```
symbol,timeframe,open_time,close_time,open,high,low,close,volume,point
EURUSD,M5,2026-11-02T00:00:00Z,2026-11-02T00:05:00Z,1.0850,1.0855,1.0848,1.0852,100.0,0.00001
```

## Usage

```bash
# Basic: $200 equity, auto-detect format
PYTHONPATH=src python3 scripts/run_live_demo_test.py \
    --data /path/to/mt5_export.json \
    --equity 200

# Specify CSV format and risk settings
PYTHONPATH=src python3 scripts/run_live_demo_test.py \
    --data /path/to/candles.csv \
    --equity 200 \
    --risk-pct 0.05 \
    --symbol EURUSD

# Multiple symbols
PYTHONPATH=src python3 scripts/run_live_demo_test.py \
    --data /path/to/candles.json \
    --equity 200 \
    --symbol EURUSD USDJPY
```

## Output

Results are printed to stdout and saved as JSON to
`data/results/live_demo_test_<timestamp>.json`.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from abutron.brain.unified import load_unified, unified_brain_dir
from abutron.backtest.engine import BacktestEngine
from abutron.feeds.feed_quality import Candle, Quote


# -----------------------------------------------------------------------
# Data loaders
# -----------------------------------------------------------------------

def load_candles_json(path: str) -> list[Candle]:
    """Load candles from MT5 JSON export."""
    with open(path) as fh:
        data = json.load(fh)
    bars = data.get("bars", data if isinstance(data, list) else [])
    candles = []
    for r in bars:
        candles.append(Candle(
            symbol=r.get("symbol", "UNKNOWN"),
            timeframe=r.get("timeframe", "M5"),
            open_time=r["open_time"],
            close_time=r.get("close_time", r["open_time"]),
            open=float(r["open"]),
            high=float(r["high"]),
            low=float(r["low"]),
            close=float(r["close"]),
            volume=float(r.get("volume", 0.0)),
            point=float(r.get("point", 0.00001)),
            tick_size=float(r.get("tick_size", 0.00001)),
            closed=True,
        ))
    return candles


def load_candles_csv(path: str) -> list[Candle]:
    """Load candles from MT5 CSV export."""
    candles = []
    with open(path, newline="") as fh:
        reader = csv.DictReader(fh)
        for r in reader:
            candles.append(Candle(
                symbol=r.get("symbol", "UNKNOWN"),
                timeframe=r.get("timeframe", "M5"),
                open_time=r["open_time"],
                close_time=r.get("close_time", r["open_time"]),
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                close=float(r["close"]),
                volume=float(r.get("volume", 0.0)),
                point=float(r.get("point", 0.00001)),
                tick_size=float(r.get("tick_size", 0.00001)),
                closed=True,
            ))
    return candles


def load_candles(path: str) -> list[Candle]:
    """Auto-detect JSON or CSV format."""
    with open(path) as fh:
        first = fh.read(1).strip()
    if first == "{":
        return load_candles_json(path)
    return load_candles_csv(path)


def generate_quotes(candles: list[Candle], spread: float = 0.00002) -> list[Quote]:
    """Generate bid/ask quotes from candle closes."""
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
# Main
# -----------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Live DEMO test: run V9 backtest on real MT5-exported candles")
    parser.add_argument("--data", required=True,
                        help="Path to MT5 candle export (JSON or CSV)")
    parser.add_argument("--equity", type=float, default=200.0,
                        help="Starting equity (default: 200)")
    parser.add_argument("--risk-pct", type=float, default=0.05,
                        help="Risk per trade as fraction of equity (default: 0.05 = 5%%)")
    parser.add_argument("--symbol", nargs="*", default=None,
                        help="Symbol(s) to trade (default: all in data)")
    parser.add_argument("--commission", type=float, default=7.0,
                        help="USD commission per standard lot round-trip (default: 7)")
    parser.add_argument("--mc-samples", type=int, default=1,
                        help="MC dropout samples (default: 1 = disabled for speed)")
    parser.add_argument("--brain-dir", default=None,
                        help="Override brain directory (default: data/brains/unified_m5)")
    parser.add_argument("--no-compound", action="store_true",
                        help="Disable equity compounding")

    args = parser.parse_args()

    if not os.path.exists(args.data):
        print(f"ERROR: data file not found: {args.data}")
        sys.exit(1)

    print("=" * 70)
    print("ABUTRON FX V9 — LIVE DEMO TEST (REAL MT5 DATA)")
    print("=" * 70)

    # --- Load real candles ----------------------------------------------
    print(f"\n[1/5] Loading candles from {args.data}")
    candles = load_candles(args.data)
    print(f"      Total candles: {len(candles)}")

    symbols = args.symbol or sorted(set(c.symbol for c in candles))
    print(f"      Symbols: {symbols}")

    if not candles:
        print("ERROR: No candles loaded. Check your export format.")
        sys.exit(1)

    # Sort by symbol then time
    candles.sort(key=lambda c: (c.symbol, c.open_time))

    # --- Load brain ------------------------------------------------------
    brain_dir = args.brain_dir or unified_brain_dir()
    print(f"\n[2/5] Loading trained brain from {brain_dir}")
    brain = load_unified(brain_dir, mc_samples=args.mc_samples)
    print(f"      Brain: {brain.VERSION}")
    print(f"      Ensemble members: {len(brain.ensemble.members) if brain.ensemble else 0}")
    print(f"      MC samples: {args.mc_samples}")

    # --- Build quotes ------------------------------------------------------
    quotes = generate_quotes(candles)

    # --- Run per-symbol backtest ------------------------------------------
    print(f"\n[3/5] Configuring BacktestEngine")
    print(f"      Equity: ${args.equity:.2f}")
    print(f"      Risk per trade: {args.risk_pct * 100:.1f}%")
    print(f"      Commission: ${args.commission:.2f}/lot round-trip")
    print(f"      Compounding: {'ON' if not args.no_compound else 'OFF'}")

    engine = BacktestEngine(
        brain=brain,
        equity=args.equity,
        risk_pct=args.risk_pct,
        point=0.00001,
        point_value=1.0,
        lot_step=0.01,
        lot_min=0.01,
        lot_max=50.0,
        commission_per_lot=args.commission,
        history_len=120,
        warmup=30,
        compound=not args.no_compound,
        mtf_confluence=True,
    )

    # --- Run backtest per symbol ------------------------------------------
    print(f"\n[4/5] Running backtest per symbol...")
    all_results = []
    t0 = time.time()

    for sym in symbols:
        sym_candles = [c for c in candles if c.symbol == sym]
        if not sym_candles:
            print(f"      [SKIP] {sym}: no candles")
            continue

        sym_quotes = [q for q in quotes if q.symbol == sym]
        sym_t0 = time.time()
        result = engine.run(
            sym_candles, sym_quotes,
            symbol=sym, timeframe="M5"
        )
        elapsed = time.time() - sym_t0

        all_results.append({
            "symbol": sym,
            "bars": len(sym_candles),
            "equity_start": result.equity_start,
            "equity_end": result.equity_end,
            "total_pnl": result.total_pnl,
            "return_pct": result.return_pct,
            "trades": result.trades,
            "wins": result.wins,
            "losses": result.losses,
            "win_rate": result.win_rate,
            "avg_win": result.avg_win,
            "avg_loss": result.avg_loss,
            "profit_factor": result.profit_factor,
            "max_drawdown": result.max_drawdown,
            "max_consecutive_losses": result.max_consecutive_losses,
            "days_traded": result.days_traded,
            "elapsed_sec": elapsed,
        })
        print(f"      [{sym}] {len(sym_candles)} bars → "
              f"${result.equity_start:.2f} → ${result.equity_end:.2f} "
              f"({result.return_pct:+.1f}%) | {result.trades} trades | "
              f"{result.win_rate:.1f}% win | PF {result.profit_factor:.2f} "
              f"| {elapsed:.2f}s")

    total_elapsed = time.time() - t0

    # --- Aggregate results ------------------------------------------------
    print(f"\n[5/5] Aggregating results")
    total_pnl = sum(r["total_pnl"] for r in all_results)
    total_trades = sum(r["trades"] for r in all_results)
    total_wins = sum(r["wins"] for r in all_results)
    total_bars = sum(r["bars"] for r in all_results)

    print("\n" + "=" * 70)
    print("LIVE DEMO TEST RESULTS — REAL MT5 DATA")
    print("=" * 70)
    print(f"  Starting equity:      ${args.equity:.2f}")
    print(f"  Total P&L:            ${total_pnl:.2f}")
    if args.equity > 0:
        print(f"  Return:               {(total_pnl / args.equity) * 100:.2f}%")
    print(f"  Total bars:           {total_bars}")
    print(f"  Total trades:         {total_trades}")
    print(f"  Total wins:           {total_wins}")
    print(f"  Total losses:         {total_trades - total_wins}")
    if total_trades > 0:
        print(f"  Overall win rate:     {(total_wins / total_trades) * 100:.1f}%")
    print(f"  Execution time:       {total_elapsed:.2f}s")
    print(f"  Bars per second:      {total_bars / total_elapsed:.0f}")
    print(f"  Symbols tested:       {len(all_results)}")
    print()
    print("  Per-symbol breakdown:")
    for r in all_results:
        print(f"    {r['symbol']:>10s}  ${r['equity_start']:>10.2f} → "
              f"${r['equity_end']:>10.2f}  ({r['return_pct']:+8.1f}%)  "
              f"{r['trades']:>4d} trades  {r['win_rate']:.1f}% win  "
              f"PF {r['profit_factor']:.2f}")

    # --- Save report ------------------------------------------------------
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report_path = os.path.join("data", "results", f"live_demo_test_{ts}.json")
    os.makedirs(os.path.dirname(report_path), exist_ok=True)
    report = {
        "test": "live_demo_test_real_mt5_data",
        "timestamp": ts,
        "data_file": args.data,
        "equity": args.equity,
        "risk_pct": args.risk_pct,
        "commission_per_lot": args.commission,
        "mc_samples": args.mc_samples,
        "compound": not args.no_compound,
        "brain_version": brain.VERSION,
        "summary": {
            "total_bars": total_bars,
            "total_trades": total_trades,
            "total_wins": total_wins,
            "total_pnl": total_pnl,
            "return_pct": (total_pnl / args.equity) * 100 if args.equity > 0 else 0,
            "execution_sec": total_elapsed,
        },
        "symbols": all_results,
    }
    with open(report_path, "w") as fh:
        json.dump(report, fh, indent=2, default=str)
    print(f"\n  Full report saved:    {report_path}")
    print("=" * 70)


if __name__ == "__main__":
    main()
