"""p18: prior-day value-area bias (demo pre-gate, env ABUTRON_VA_BIAS=1).

Rule (as backtested 27 Nov 2026, review/vp.py): build the PRIOR server day's
volume profile (server day = UTC+2 calendar day, i.e. (t_utc + 7200) // 86400),
POC = heaviest price bin, value area = 70% of volume expanded from the POC
(ties go up). Price = close of the last closed M5 bar.
  BUY  allowed only if price > prior VAH
  SELL allowed only if price < prior VAL
  inside the value area -> HOLD (no new entry)
Fail CLOSED: any missing / stale / malformed data or error -> HOLD.

Sources (ABUTRON_VA_SOURCE):
  M1_TICKVOL      prior-day M1 bars weighted by MT5 tick volume (the backtested arm).
                  p19: read from ABUTRON_FP_M1TV_V1.txt written by ApexNativeWriter v1.16 in the
                  account's MQL5/Files (env ABUTRON_FP_FEED_FILES); must be complete (END line)
                  and fresh (file mtime and export stamp <= ABUTRON_VA_M1TV_MAX_AGE_S, default 300).
  M5_TPO_ARCHIVE  prior-day closed M5 bars from the read-only broker M5 archive
                  (sqlite, opened mode=ro), each bar weight 1 (time-at-price proxy).
Nothing here sends, changes or closes orders; it can only add a HOLD.
"""
from __future__ import annotations

import math
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

OFFSET = 7200
BIN = {"GER40": 2.0, "US30": 5.0, "BTCUSD": 25.0}
MIN_BARS = {"M1_TICKVOL": 300, "M5_TPO_ARCHIVE": 60}
ARCHIVE = "/var/lib/abutron-fp-native-m5-archive/broker-closed-m5.sqlite3"
M1TV_FILE = "ABUTRON_FP_M1TV_V1.txt"
MAX_PRIOR_AGE_DAYS = 4          # Monday may use Friday; older -> stale -> HOLD
Bar = Tuple[int, float, float, float, float]


def enabled(env=None) -> bool:
    e = os.environ if env is None else env
    return str(e.get("ABUTRON_VA_BIAS", "0")).strip() == "1"


def source(env=None) -> str:
    e = os.environ if env is None else env
    s = str(e.get("ABUTRON_VA_SOURCE", "M1_TICKVOL")).strip().upper()
    return s if s in MIN_BARS else "INVALID"


def server_day(t_utc: float) -> int:
    return int((int(t_utc) + OFFSET) // 86400)


def profile(bars: Sequence[Bar], weights: Sequence[float], bw: float) -> Optional[Dict[str, float]]:
    """Identical algorithm to the backtest (review/vp.py profiles)."""
    if not bars or bw <= 0:
        return None
    lo = [float(b[3]) for b in bars]
    hi = [float(b[2]) for b in bars]
    if any(not (math.isfinite(x) and x > 0) for x in lo + hi) or any(h < l for h, l in zip(hi, lo)):
        return None
    b0 = math.floor(min(lo) / bw)
    nb = int(math.floor(max(hi) / bw) - b0) + 1
    if nb <= 0 or nb > 200000:
        return None
    hist = [0.0] * nb
    for L, H, V in zip(lo, hi, weights):
        i0 = int(math.floor(L / bw) - b0)
        i1 = int(math.floor(H / bw) - b0)
        share = float(V) / (i1 - i0 + 1)
        for k in range(i0, i1 + 1):
            hist[k] += share
    tot = sum(hist)
    if tot <= 0:
        return None
    poc = max(range(nb), key=lambda k: (hist[k], -k))   # first max, like numpy argmax
    i = j = poc
    acc = hist[poc]
    while acc < 0.7 * tot:
        up = hist[j + 1] if j + 1 < nb else -1
        dn = hist[i - 1] if i - 1 >= 0 else -1
        if up >= dn:
            j += 1; acc += up
        else:
            i -= 1; acc += dn
    return {"POC": (b0 + poc + 0.5) * bw, "VAL": (b0 + i) * bw, "VAH": (b0 + j + 1) * bw,
            "PDH": max(hi), "PDL": min(lo)}


def archive_prior_day(symbol: str, now_utc: float, path: str = ARCHIVE) -> Tuple[Optional[int], List[Bar]]:
    """Prior server day's closed M5 bars for `symbol` from the read-only archive (deduped by time)."""
    today = server_day(now_utc)
    start_lo = (today - MAX_PRIOR_AGE_DAYS) * 86400 - OFFSET
    end = today * 86400 - OFFSET
    con = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5)
    try:
        rows = con.execute(
            "SELECT start_time_utc, open, high, low, close FROM closed_m5 "
            "WHERE broker_symbol = ? AND start_time_utc >= ? AND start_time_utc < ? "
            "GROUP BY start_time_utc ORDER BY start_time_utc", (symbol, start_lo, end)).fetchall()
    finally:
        con.close()
    by_day: Dict[int, List[Bar]] = {}
    for t, o, h, l, c in rows:
        by_day.setdefault(server_day(t), []).append((int(t), float(o), float(h), float(l), float(c)))
    days = sorted(d for d, b in by_day.items() if len(b) >= MIN_BARS["M5_TPO_ARCHIVE"])
    if not days:
        return None, []
    return days[-1], by_day[days[-1]]


def m1tv_prior_day(symbol: str, now_utc: float, feed_dir: str, max_age_s: float = 300.0
                   ) -> Tuple[Optional[int], List[Bar], List[float], str]:
    """Prior server day's closed M1 bars + tick volume from the v1.16 export file."""
    if not feed_dir:
        return None, [], [], "VA_BIAS_DATA_MISSING_M1TV_FEED_DIR"
    p = os.path.join(feed_dir, M1TV_FILE)
    if not os.path.isfile(p):
        return None, [], [], "VA_BIAS_DATA_MISSING_M1TV_FILE"
    if now_utc - os.path.getmtime(p) > max_age_s:
        return None, [], [], "VA_BIAS_M1TV_STALE_FILE"
    with open(p, encoding="utf-8-sig", errors="strict") as fh:
        lines = fh.read().splitlines()
    if len(lines) < 5 or lines[0].strip() != "ABUTRON_FP_M1TV_V1" or lines[-1].strip() != "END":
        return None, [], [], "VA_BIAS_M1TV_MALFORMED"
    offset = int(round(int(lines[1]) / 1800.0)) * 1800
    exported = int(lines[2])
    if abs(now_utc - exported) > max_age_s:
        return None, [], [], "VA_BIAS_M1TV_STALE_EXPORT"
    today = server_day(now_utc)
    by_day: Dict[int, Dict[int, Tuple[Bar, float]]] = {}
    for ln in lines[4:-1]:
        f = ln.split("\t")
        if len(f) != 7 or f[0] != symbol:
            continue
        t = int(f[1]) - offset
        b = (t, float(f[2]), float(f[3]), float(f[4]), float(f[5]))
        d = server_day(t)
        if today - MAX_PRIOR_AGE_DAYS <= d < today:
            by_day.setdefault(d, {})[t] = (b, float(f[6]))
    days = sorted(d for d, m in by_day.items() if len(m) >= MIN_BARS["M1_TICKVOL"])
    if not days:
        return None, [], [], "VA_BIAS_DATA_MISSING_PRIOR_DAY"
    rows = [by_day[days[-1]][t] for t in sorted(by_day[days[-1]])]
    return days[-1], [r[0] for r in rows], [r[1] for r in rows], "OK"


def prior_levels(symbol: str, now_utc: float, src: str, archive: str = ARCHIVE,
                 env=None) -> Tuple[Optional[Dict[str, Any]], str]:
    if symbol not in BIN:
        return None, "VA_BIAS_NO_BIN_FOR_SYMBOL"
    if src == "M1_TICKVOL":
        e = os.environ if env is None else env
        try:
            max_age = float(e.get("ABUTRON_VA_M1TV_MAX_AGE_S", "300"))
        except (TypeError, ValueError):
            max_age = 300.0
        day, bars, w, why = m1tv_prior_day(symbol, now_utc, str(e.get("ABUTRON_FP_FEED_FILES", "")), max_age)
        if day is None:
            return None, why
        lv = profile(bars, w, BIN[symbol])
        if lv is None:
            return None, "VA_BIAS_PROFILE_INVALID"
        return dict(lv, prior_server_day=day, bars=len(bars), source=src), "OK"
    if src != "M5_TPO_ARCHIVE":
        return None, "VA_BIAS_INVALID_SOURCE"
    if not os.path.exists(archive):
        return None, "VA_BIAS_DATA_MISSING_ARCHIVE"
    day, bars = archive_prior_day(symbol, now_utc, archive)
    if day is None:
        return None, "VA_BIAS_DATA_MISSING_PRIOR_DAY"
    lv = profile(bars, [1.0] * len(bars), BIN[symbol])
    if lv is None:
        return None, "VA_BIAS_PROFILE_INVALID"
    lv = dict(lv, prior_server_day=day, bars=len(bars), source=src)
    return lv, "OK"


def decide(symbol: str, side: str, price: Optional[float], now_utc: Optional[float] = None,
           env=None, archive: Optional[str] = None) -> Dict[str, Any]:
    now = time.time() if now_utc is None else float(now_utc)
    src = source(env)
    out: Dict[str, Any] = {"symbol": symbol, "side": side, "price": price, "source": src}
    try:
        if side not in ("BUY", "SELL"):
            return dict(out, action="HOLD", reason="VA_BIAS_BAD_SIDE")
        if price is None or not math.isfinite(float(price)) or float(price) <= 0:
            return dict(out, action="HOLD", reason="VA_BIAS_DATA_MISSING_PRICE")
        lv, why = prior_levels(symbol, now, src, archive or (env or os.environ).get("ABUTRON_VA_ARCHIVE", ARCHIVE), env)
        if lv is None:
            return dict(out, action="HOLD", reason=why)
        out.update({k: lv[k] for k in ("VAH", "VAL", "POC", "PDH", "PDL", "prior_server_day", "bars")})
        p = float(price)
        bias = "BUY" if p > lv["VAH"] else ("SELL" if p < lv["VAL"] else None)
        out["bias"] = bias or "INSIDE_VA"
        if bias is None:
            return dict(out, action="HOLD", reason="VA_BIAS_INSIDE_VA")
        if bias != side:
            return dict(out, action="HOLD", reason="VA_BIAS_AGAINST_" + bias)
        return dict(out, action="ALLOW", reason="VA_BIAS_ALLOW_" + bias)
    except Exception as exc:  # noqa: BLE001 - fail closed
        return dict(out, action="HOLD", reason="VA_BIAS_ERROR_" + type(exc).__name__)
