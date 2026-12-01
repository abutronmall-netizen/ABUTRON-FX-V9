"""Account-bound read of the project indices from the active demo MT5 session."""
from __future__ import annotations
import hashlib
import json
import math
import os
import stat
import time
from pathlib import Path

from .market_data import MarketDataError
from ..feeds.feed_quality import Candle, candle_source_hash

# All thirteen native history sources remain preserved for historical
# reconciliation and owner learning. Crash 300 is no longer an executable
# V9 project symbol, by owner request (2026-11-22).
NATIVE_SOURCE_SYMBOLS = frozenset(
    [f"Volatility {n} Index.0" for n in (10,25,50,75,100)] +
    [f"{kind} {n} Index.0" for kind in ("Boom","Crash") for n in (150,300,600,1000)]
)
PROJECT_SYMBOLS = NATIVE_SOURCE_SYMBOLS - {"Crash 300 Index.0"}

def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime(epoch))

class DerivProjectMarket:
    def __init__(self, writer_adapter, root):
        self.writer = writer_adapter
        path = Path(root) / "deriv-native-market.json"
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid or st.st_mode & 0o022 or st.st_size > 2_000_000:
                raise MarketDataError("untrusted Deriv market snapshot")
            raw = f.read()
        data = json.loads(raw)
        now = time.time()
        self.sample = float(data["sample_epoch"])
        if (data["schema"] != 1 or not data["connected"] or
                data["connection_id"] != self.writer.connection_id or
                data["login"] != self.writer.login or data["server"] != self.writer.server or
                not -1 <= now - self.sample <= 10):
            raise MarketDataError("Deriv market snapshot identity or freshness failed")
        if set(data["instruments"]) - NATIVE_SOURCE_SYMBOLS:
            raise MarketDataError("unexpected Deriv symbol")
        self.digest = hashlib.sha256(raw).hexdigest()
        self.specs = {}
        self.candles = []
        self.skipped = {symbol: reason for symbol, reason in
                        data.get("errors", {}).items() if symbol in PROJECT_SYMBOLS}
        for symbol, item in data["instruments"].items():
            if symbol not in PROJECT_SYMBOLS:
                continue  # Never generate Crash 300 quotes/candidates/orders.
            bars = item.pop("bars")
            tick_age = round(now*1000 - item["tick_ms"])
            if not -1000 <= tick_age <= 3000:
                self.skipped[symbol] = "STALE_TICK"
                continue
            if not 30 <= len(bars) <= 120:
                self.skipped[symbol] = "INSUFFICIENT_CLOSED_BARS"
                continue
            stamps = [r[0] for r in bars]
            if (stamps[-1] != int(now//300)*300-300 or any(
                    t % 300 or j and t != stamps[j-1]+300 for j,t in enumerate(stamps))):
                self.skipped[symbol] = "INCOMPLETE_M5_HISTORY"
                continue
            if any(not all(math.isfinite(v) for v in (o,h,l,c,vv)) or
                   not 0 < l <= min(o,c) <= max(o,c) <= h or vv < 0 for _,o,h,l,c,vv in bars):
                raise MarketDataError("invalid native OHLC for "+symbol)
            if item["trade_mode"] != 4 or not all(
                    item[k] is not None and math.isfinite(item[k]) and item[k] < 0
                    for k in ("buy_probe_native_ordercalcprofit_usd","sell_probe_native_ordercalcprofit_usd")):
                self.skipped[symbol] = "NATIVE_TRADE_TERMS_UNAVAILABLE"
                continue
            item.update(symbol=symbol, tick_age_ms=max(0,tick_age), observed_at=iso(item["tick_ms"]/1000))
            self.specs[symbol] = item
            for t,o,h,l,c,v in bars:
                # Preserve the deployed chart feed's historical replay key.
                opened = (time.strftime("%Y.%m.%d %H:%M:%S",time.gmtime(t))
                          if symbol == "Volatility 50 Index.0" else iso(t))
                bar = Candle(symbol,"M5",opened,iso(t+300),o,h,l,c,volume=v)
                bar.source_hash = candle_source_hash(bar)
                self.candles.append(bar)
        if not self.specs:
            raise MarketDataError("no current Deriv project contracts: "+str(self.skipped))

    def read(self, *, connection_id=None, since=None):
        # Preserve the authenticated EA identity and native order-flow read.
        base = self.writer.read(connection_id=connection_id, since=since)
        if since is not None and self.sample < since:
            raise MarketDataError("Deriv market snapshot predates requested window")
        base.candles = self.candles
        base.quotes = self.writer._build_quotes_from_snapshot(
            {"quotes":list(self.specs.values())},self.candles,connection_id)
        base.evaluated_symbols = sorted(self.specs)
        base.symbol_count = len(self.specs)
        base.source_hash = self.digest
        base.source_ts = self.sample
        return base
