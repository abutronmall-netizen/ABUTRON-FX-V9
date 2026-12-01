"""p17 pilot (FP DEMO, env-gated by ABUTRON_ENTRY_TF=M15): M15 entry bars.

The brain and its ATR stop run on CLOSED M15 bars from the V3.07 deep export,
one decision per symbol per M15 close. Sanity checks fail closed (symbol is
not evaluated = HOLD): deep export missing, malformed/invalid rows, fewer than
``min_bars`` closed M15 bars, gappy history, or a latest closed M15 bar that
is not the current one (stale). Never touches orders or positions.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
from typing import Any, Dict, Iterable, List, Optional, Tuple

M15_S = 900


def entry_tf_m15() -> bool:
    return os.environ.get("ABUTRON_ENTRY_TF", "M5").strip().upper() == "M15"


def _iso(epoch: int) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_m15_rows(rows: Iterable[str], offset: int, now: float,
                   symbols: Iterable[str]) -> Tuple[Dict[str, Dict[int, Tuple[float, float, float, float]]], Dict[str, str]]:
    """Closed M15 rows per symbol (UTC open epoch -> OHLC). Invalid symbol -> error reason."""
    want = set(symbols)
    out: Dict[str, Dict[int, Tuple[float, float, float, float]]] = {s: {} for s in want}
    bad: Dict[str, str] = {}
    for line in rows:
        parts = line.split("\t")
        if len(parts) != 8 or parts[2] != "M15" or parts[1] not in want:
            continue
        sym = parts[1]
        try:
            opened = int(parts[3]) - int(offset)
            o, h, l, c = map(float, parts[4:])
        except ValueError:
            bad[sym] = "M15_ROW_MALFORMED"
            continue
        if opened + M15_S > now:
            continue  # forming bar: never used
        if (opened % M15_S or opened in out[sym]
                or not all(math.isfinite(v) for v in (o, h, l, c))
                or not 0 < l <= min(o, c) <= max(o, c) <= h):
            bad[sym] = "M15_BAR_INVALID"
            continue
        out[sym][opened] = (o, h, l, c)
    return out, bad


def check_m15_series(bars: Dict[int, Tuple[float, float, float, float]], now: float,
                     min_bars: int = 160, grace_s: float = 90.0) -> Optional[str]:
    """None if usable, else the fail-closed reason."""
    if len(bars) < min_bars:
        return "M15_INSUFFICIENT_BARS"
    keys = sorted(bars)
    last = keys[-1]
    if now - (last + M15_S) > M15_S + grace_s:
        return "M15_STALE"
    window = keys[-min_bars:]
    if window[-1] - window[0] > min_bars * M15_S * 6:
        return "M15_GAPPY_HISTORY"
    return None


def load_state(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(path: str, state: Dict[str, Any]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, sort_keys=True)
    os.replace(tmp, path)


def log_event(path: str, row: Dict[str, Any]) -> None:
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def select_m15_entry(rows: Optional[List[str]], offset: int, now: float, symbols: List[str],
                     state: Dict[str, Any], min_bars: int = 160) -> Tuple[Dict[str, List[Tuple[int, Tuple[float, float, float, float]]]], Dict[str, str]]:
    """Return ({symbol: [(open, ohlc), ...last min_bars]} for symbols with a NEW closed M15 bar,
    {symbol: reason} for every symbol). Pure: does not write state."""
    reasons: Dict[str, str] = {}
    chosen: Dict[str, List[Tuple[int, Tuple[float, float, float, float]]]] = {}
    if rows is None:
        return chosen, {s: "M15_DEEP_EXPORT_UNAVAILABLE" for s in symbols}
    parsed, bad = parse_m15_rows(rows, offset, now, symbols)
    decided = state.get("last_decided_open") or {}
    for s in symbols:
        if s in bad:
            reasons[s] = bad[s]
            continue
        why = check_m15_series(parsed.get(s) or {}, now, min_bars)
        if why:
            reasons[s] = why
            continue
        keys = sorted(parsed[s])
        if int(decided.get(s, 0) or 0) >= keys[-1]:
            reasons[s] = "M15_ALREADY_DECIDED"
            continue
        reasons[s] = "M15_NEW_CLOSED_BAR"
        chosen[s] = [(k, parsed[s][k]) for k in keys[-min_bars:]]
    return chosen, reasons
