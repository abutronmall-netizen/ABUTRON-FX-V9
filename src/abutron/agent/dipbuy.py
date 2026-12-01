"""DIPBUY US index mean reversion for the V9 FP DEMO path (p21 DRAFT, 1 Dec 2026).

Spec: /workspace/edge-hunt/REPORT.md ("Rule spec: US Index Mean Reversion"), P2 = MR1 + MR2 on
US30 / US500 / US100 (FP names). Long only. Runs IN PARALLEL with TREND_H4_V6 (does not replace it).

  MR1 (Connors RSI2): at 15:55 New York, close > SMA200(close) and Wilder RSI(2) < 10 -> BUY.
      Hard stop entry - 3 x ATR20 (Wilder, cash bars). Exit at 15:55 NY on the first session whose
      close > SMA5, or after 10 sessions, or at the stop.
  MR2 (IBS): at 15:55 NY, IBS = (C-L)/(H-L) < 0.2 -> BUY. Exit at 15:55 NY on the next session.
  R = 2 x ATR20 at entry; risk 0.5 % equity per R (MR1 stop = 1.5R). One position per arm per symbol;
  an arm never re-enters on the session it exited (engine.py: i = j + 1).
  Skip US half-days and NYSE holidays. Skip if the spread is > 3x normal.

Daily "cash" bars are keyed by the New York date: history = H1 bars opened 09:00..15:00 NY (close =
16:00 NY, the cash close); today's live bar at 15:55 NY = H1 09:00..14:00 + M5 15:00..15:50 + live bid.
Seeded once from the TREND H4 store (H4 16:00+20:00 server = 09:00..17:00 NY) when no store exists.

ABUTRON_DIPBUY_MODE=off (default) | shadow | enforce. shadow: decisions + a virtual book, nothing sent.
enforce: candidates go through the normal gate -> native sizing -> dispatcher path, BUT only when the
account-native EA advertises the capabilities this strategy needs (ABUTRON_DIPBUY_EA_CAPS must contain
CLOSE and MAGIC). EA v1.16 has neither (no signed close request; one fixed magic, no comment), so
enforce fails closed with DIPBUY_EA_EXIT_PATH_MISSING until an EA that can do both is approved.
Every problem fails closed (no candidate). Decisions: dipbuy-decisions.jsonl; state: dipbuy-state.json.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from zoneinfo import ZoneInfo
    NY_TZ = ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001 - fail closed later (ny_clock raises)
    NY_TZ = None

STRATEGY = "DIPBUY"
ARMS = ("MR1", "MR2")
SCHEMA = "abutron.dipbuy.v1"
MAGIC = {"MR1": 7701001, "MR2": 7701002}       # EA v1.16 uses 20261120 for everything
COMMENT = {"MR1": "DIPBUY_MR1", "MR2": "DIPBUY_MR2"}
DEFAULT_SYMBOLS = ("US30", "US500", "US100")
NORMAL_SPREAD = {"US30": 2.0, "US500": 0.5, "US100": 1.5}   # REPORT.md cost model, index points
RSI_TH, SMA_N, XSMA_N, ATR_N, STOP_K, MAXHOLD, IBS_TH = 10.0, 200, 5, 20, 3.0, 10, 0.2
R_ATR = 2.0                      # R = 2 x ATR20
MR2_DISASTER_STOP_K = 3.0        # EA requires SL>0; spec MR2 has no stop (documented deviation)
TP_RR = 5.0                      # EA requires TP>0; RR bounded to [1.5, 5] -> far target, exits are rule-based
SERVER_MINUS_NY = 7 * 3600       # FP server = New York + 7h (checked every run)
SIGNAL_MIN_NY = 15 * 60 + 55     # 15:55 New York
WINDOW_MIN = 4                   # act 15:55:00 .. 15:58:59 NY only
Bar = Tuple[float, float, float, float]   # o, h, l, c


def mode() -> str:
    m = os.environ.get("ABUTRON_DIPBUY_MODE", "off").strip().lower()
    return m if m in ("shadow", "enforce") else "off"


def enabled() -> bool:
    return mode() != "off"


def symbols() -> Tuple[str, ...]:
    raw = os.environ.get("ABUTRON_DIPBUY_SYMBOLS", "")
    s = tuple(x.strip() for x in raw.split(",") if x.strip())
    return s or DEFAULT_SYMBOLS


def risk_per_r() -> float:
    """Fraction of equity per R (spec 0.005). Bounded to (0, 0.005]; invalid -> 0.005."""
    try:
        v = float(os.environ.get("ABUTRON_DIPBUY_RISK_PER_R_PCT", "0.5")) / 100.0
    except ValueError:
        v = 0.005
    return v if 0.0 < v <= 0.005 else 0.005


def ea_caps() -> set:
    return {x.strip().upper() for x in os.environ.get("ABUTRON_DIPBUY_EA_CAPS", "").split(",") if x.strip()}


def enforce_ready() -> Tuple[bool, str]:
    caps = ea_caps()
    if "CLOSE" not in caps:
        return False, "DIPBUY_EA_EXIT_PATH_MISSING"
    if "MAGIC" not in caps:
        return False, "DIPBUY_EA_MAGIC_TAGGING_MISSING"
    return True, ""


def is_db(cand: Any) -> bool:
    try:
        return str(cand.get("strategy", "")).startswith(STRATEGY)
    except AttributeError:
        return str(getattr(cand, "strategy", "")).startswith(STRATEGY)


# ------------------------------------------------------------------ NYSE calendar
def _easter(y: int) -> dt.date:
    a = y % 19; b = y // 100; c = y % 100; d = b // 4; e = b % 4
    f = (b + 8) // 25; g = (b - f + 1) // 3; h = (19 * a + b - d - g + 15) % 30
    i = c // 4; k = c % 4; l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31; day = (h + l - 7 * m + 114) % 31 + 1
    return dt.date(y, month, day)


def _nth_weekday(y: int, m: int, wd: int, n: int) -> dt.date:
    d = dt.date(y, m, 1)
    d += dt.timedelta(days=(wd - d.weekday()) % 7)
    return d + dt.timedelta(weeks=n - 1)


def _last_weekday(y: int, m: int, wd: int) -> dt.date:
    d = dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)
    return d - dt.timedelta(days=(d.weekday() - wd) % 7)


def _observed(d: dt.date) -> dt.date:
    if d.weekday() == 5:
        return d - dt.timedelta(days=1)
    if d.weekday() == 6:
        return d + dt.timedelta(days=1)
    return d


def nyse_holidays(y: int) -> set:
    h = {_nth_weekday(y, 1, 0, 3), _nth_weekday(y, 2, 0, 3), _easter(y) - dt.timedelta(days=2),
         _last_weekday(y, 5, 0), _nth_weekday(y, 9, 0, 1), _nth_weekday(y, 11, 3, 4),
         _observed(dt.date(y, 7, 4)), _observed(dt.date(y, 12, 25))}
    if y >= 2022:
        h.add(_observed(dt.date(y, 6, 19)))
    nyd = dt.date(y, 1, 1)
    if nyd.weekday() != 5:            # NYSE does not observe a Saturday New Year on Fri 31 Dec
        h.add(_observed(nyd))
    return h


def is_trading_day(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in nyse_holidays(d.year)


def is_half_day(d: dt.date) -> bool:
    """13:00 NY close: day after Thanksgiving, 24 Dec, 3 Jul (when trading days)."""
    if not is_trading_day(d):
        return False
    if d == _nth_weekday(d.year, 11, 3, 4) + dt.timedelta(days=1):
        return True
    if (d.month, d.day) == (12, 24):
        return True
    if (d.month, d.day) == (7, 3) and dt.date(d.year, 7, 4).weekday() not in (5, 6):
        return True
    return False


def ny_clock(now_utc: float) -> dt.datetime:
    if NY_TZ is None:
        raise RuntimeError("DIPBUY_NO_TZDATA")
    return dt.datetime.fromtimestamp(now_utc, dt.timezone.utc).astimezone(NY_TZ)


def offset_ok(broker_offset_s: int, now_utc: float) -> bool:
    """FP server must be exactly NY + 7h right now (DST-locked broker clock)."""
    ny = ny_clock(now_utc)
    return int(broker_offset_s) == int(ny.utcoffset().total_seconds()) + SERVER_MINUS_NY


def in_window(now_utc: float) -> bool:
    ny = ny_clock(now_utc)
    m = ny.hour * 60 + ny.minute
    return SIGNAL_MIN_NY <= m < SIGNAL_MIN_NY + WINDOW_MIN


# ------------------------------------------------------------------ indicators (engine.py parity)
def wilder(x: Sequence[float], n: int) -> List[float]:
    out, a, s = [], 1.0 / n, None
    for v in x:
        if v is None or (isinstance(v, float) and math.isnan(v)):
            out.append(float("nan")); continue
        s = v if s is None else s + a * (v - s)
        out.append(s)
    return out


def rsi2(c: Sequence[float]) -> List[float]:
    up = [float("nan")] + [max(c[i] - c[i - 1], 0.0) for i in range(1, len(c))]
    dn = [float("nan")] + [max(c[i - 1] - c[i], 0.0) for i in range(1, len(c))]
    u, d = wilder(up, 2), wilder(dn, 2)
    out = []
    for a, b in zip(u, d):
        if math.isnan(a) or math.isnan(b):
            out.append(float("nan")); continue
        out.append(100 - 100 / (1 + a / (b if b != 0 else 1e-12)))
    return out


def atr20(h: Sequence[float], l: Sequence[float], c: Sequence[float]) -> List[float]:
    tr = []
    for i in range(len(c)):
        pc = c[i - 1] if i else c[0]
        tr.append(max(h[i] - l[i], abs(h[i] - pc), abs(l[i] - pc)))
    return wilder(tr, ATR_N)


def sma(x: Sequence[float], n: int) -> float:
    return sum(x[-n:]) / n if len(x) >= n else float("nan")


def features(bars: Sequence[Bar]) -> Dict[str, float]:
    """bars: completed history + today's bar LAST (o,h,l,c)."""
    c = [b[3] for b in bars]; h = [b[1] for b in bars]; l = [b[2] for b in bars]
    rng = h[-1] - l[-1]
    return {"close": c[-1], "high": h[-1], "low": l[-1], "n": len(c),
            "rsi2": rsi2(c)[-1], "sma200": sma(c, SMA_N), "sma5": sma(c, XSMA_N),
            "atr20": atr20(h, l, c)[-1], "ibs": ((c[-1] - l[-1]) / rng) if rng > 0 else float("nan")}


def mr1_entry(f: Dict[str, float]) -> bool:
    return (f["n"] >= SMA_N and math.isfinite(f["sma200"]) and math.isfinite(f["rsi2"])
            and f["close"] > f["sma200"] and f["rsi2"] < RSI_TH)


def mr2_entry(f: Dict[str, float]) -> bool:
    return math.isfinite(f["ibs"]) and f["ibs"] < IBS_TH


def exit_due(arm: str, pos: Dict[str, Any], f: Dict[str, float], sessions_held: int) -> Optional[str]:
    """Exit reason at today's 15:55 NY bar, or None. Mirrors engine.sim_trades order: stop, rule, time."""
    if arm == "MR1":
        if f["low"] <= pos["stop"]:
            return "STOP"
        if f["close"] > f["sma5"]:
            return "CLOSE_GT_SMA5"
        if sessions_held >= MAXHOLD:
            return "TIME_10"
        return None
    if arm == "MR2":
        if pos.get("stop") and f["low"] <= pos["stop"]:
            return "DISASTER_STOP"
        return "NEXT_CLOSE" if sessions_held >= 1 else None
    return None


# ------------------------------------------------------------------ daily cash-bar store
def _safe(sym: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in sym)


class DailyStore:
    def __init__(self, root: str | os.PathLike):
        self.root = Path(root)

    def path(self, sym: str) -> Path:
        return self.root / ("D1CASH_" + _safe(sym) + ".json")

    def load(self, sym: str) -> Dict[str, List[Any]]:
        p = self.path(sym)
        if not p.exists():
            return {}
        body = json.loads(p.read_text())
        if body.get("schema") != SCHEMA or body.get("symbol") != sym:
            raise ValueError("DIPBUY_STORE_SCHEMA")
        return {k: list(v) for k, v in body["days"].items()}

    def save(self, sym: str, days: Dict[str, List[Any]]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        keep = sorted(days)[-600:]
        body = {"schema": SCHEMA, "symbol": sym, "key": "new_york_date", "cash": "09:00-16:00 NY (H1)",
                "updated_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                "days": {k: days[k] for k in keep}}
        p = self.path(sym)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(body, separators=(",", ":")))
        os.replace(tmp, p)


def _ny_of_server(t_server: int, off: int) -> dt.datetime:
    """NY wall clock of a server-time bar stamp. FP server = NY + 7h at ALL times (DST-locked),
    so this is offset-independent; using today's offset for history mis-maps every NY-summer bar.
    `off` is kept for the call signature only (offset_ok() checks the live offset every run)."""
    return dt.datetime.fromtimestamp(int(t_server) - SERVER_MINUS_NY, dt.timezone.utc).replace(tzinfo=None)


def seed_from_h4(h4: Sequence[Tuple[int, float, float, float, float]], off: int) -> Dict[str, List[Any]]:
    """Proxy cash days from H4 bars opening 09:00 and 13:00 NY (16:00/20:00 server)."""
    tmp: Dict[str, Dict[int, Tuple[float, float, float, float]]] = {}
    for t, o, h, l, c in h4:
        ny = _ny_of_server(int(t), off)
        if ny.hour in (9, 13) and ny.minute == 0:
            tmp.setdefault(ny.date().isoformat(), {})[ny.hour] = (o, h, l, c)
    out = {}
    for d, parts in tmp.items():
        if set(parts) == {9, 13} and is_trading_day(dt.date.fromisoformat(d)):
            a, b = parts[9], parts[13]
            out[d] = [a[0], max(a[1], b[1]), min(a[2], b[2]), b[3], "H4"]
    return out


def days_from_h1(h1: Sequence[Tuple[int, float, float, float, float]], off: int) -> Dict[str, List[Any]]:
    """Completed cash days: all seven H1 bars opening 09:00..15:00 NY present."""
    tmp: Dict[str, Dict[int, Tuple[float, float, float, float]]] = {}
    for t, o, h, l, c in h1:
        ny = _ny_of_server(int(t), off)
        if 9 <= ny.hour <= 15 and ny.minute == 0:
            tmp.setdefault(ny.date().isoformat(), {})[ny.hour] = (o, h, l, c)
    out = {}
    for d, parts in tmp.items():
        if set(parts) == set(range(9, 16)) and is_trading_day(dt.date.fromisoformat(d)):
            hs = [parts[k] for k in range(9, 16)]
            out[d] = [hs[0][0], max(x[1] for x in hs), min(x[2] for x in hs), hs[-1][3], "H1"]
    return out


def live_bar(h1, m5, off: int, now_utc: float, bid: float) -> Optional[Bar]:
    """Today's bar at 15:55 NY: H1 09:00..14:00 + M5 15:00..15:50 (closed) + live bid as close."""
    today = ny_clock(now_utc).date()
    hs, ls_, opens = [], [], {}
    got_h1 = set()
    for t, o, h, l, c in h1:
        ny = _ny_of_server(int(t), off)
        if ny.date() == today and 9 <= ny.hour <= 14 and ny.minute == 0 and int(t) + 3600 <= now_utc + off:
            got_h1.add(ny.hour); hs.append(h); ls_.append(l); opens[ny.hour] = o
    got_m5 = 0
    for t, o, h, l, c in m5:
        ny = _ny_of_server(int(t), off)
        if ny.date() == today and ny.hour == 15 and ny.minute <= 50 and int(t) + 300 <= now_utc + off:
            got_m5 += 1; hs.append(h); ls_.append(l)
    if got_h1 != set(range(9, 15)) or got_m5 < 10 or not (bid > 0):
        return None
    hs.append(bid); ls_.append(bid)
    return (opens[9], max(hs), min(ls_), bid)


def parse_v307_rows(text: str, syms: Sequence[str], tfs=("H1", "M5")) -> Dict[Tuple[str, str], List[Tuple[int, float, float, float, float]]]:
    out: Dict[Tuple[str, str], List[Tuple[int, float, float, float, float]]] = {}
    want = set(syms)
    for line in text.splitlines()[7:-1]:
        p = line.split("\t")
        if len(p) != 8:
            raise ValueError("DIPBUY_V307_ROW_MALFORMED")
        if p[1] not in want or p[2] not in tfs:
            continue
        o, h, l, c = map(float, p[4:])
        if not (all(math.isfinite(v) for v in (o, h, l, c)) and 0 < l <= min(o, c) <= max(o, c) <= h):
            raise ValueError("DIPBUY_V307_BAR_INVALID")
        out.setdefault((p[1], p[2]), []).append((int(p[3]), o, h, l, c))
    for k in out:
        out[k].sort()
    return out


# ------------------------------------------------------------------ the pass
def _append_jsonl(p: Path, rec: Dict[str, Any]) -> None:
    try:
        if p.exists() and p.stat().st_size > 20_000_000:
            os.replace(p, p.with_suffix(".jsonl.1"))
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
    except Exception:  # noqa: BLE001 - logging never breaks the pass
        pass


def _data_root() -> Path:
    return Path(os.environ.get("ABUTRON_DATA_ROOT") or os.environ.get("ABUTRON_FP_DATA_ROOT") or ".")


def _sessions_between(d0: str, d1: str) -> int:
    """Trading sessions after d0 up to and including d1."""
    a, b = dt.date.fromisoformat(d0), dt.date.fromisoformat(d1)
    n, d = 0, a + dt.timedelta(days=1)
    while d <= b:
        n += is_trading_day(d); d += dt.timedelta(days=1)
    return n


def decide_symbol(sym: str, bars: Sequence[Bar], today: str, book: Dict[str, Any],
                  spread: Optional[float]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, Any]]:
    """Pure per-symbol decision at 15:55 NY. Mutates book[sym] (virtual/actual DIPBUY positions).
    Returns (entries, exits, features)."""
    f = features(bars)
    sb = book.setdefault(sym, {})
    entries: List[Dict[str, Any]] = []
    exits: List[Dict[str, Any]] = []
    exited_today = set()
    for arm in ARMS:
        pos = sb.get(arm)
        if pos and pos.get("entry_date") != today:
            held = _sessions_between(pos["entry_date"], today)
            why = exit_due(arm, pos, f, held)
            if why:
                px = pos["stop"] if why in ("STOP", "DISASTER_STOP") else f["close"]
                exits.append({"arm": arm, "reason": why, "price": px, "entry_price": pos["entry_price"],
                              "entry_date": pos["entry_date"], "sessions_held": held,
                              "R_points": pos["R_points"],
                              "R": (px - pos["entry_price"]) / pos["R_points"] if pos["R_points"] else None,
                              "candidate_id": pos.get("candidate_id")})
                sb.pop(arm, None)
                exited_today.add(arm)
    if not (math.isfinite(f["atr20"]) and f["atr20"] > 0):
        return entries, exits, f
    if spread is not None and spread > 3 * NORMAL_SPREAD.get(sym, float("inf")):
        f["skip"] = "SPREAD_GT_3X_NORMAL"
        return entries, exits, f
    for arm, ok in (("MR1", mr1_entry(f)), ("MR2", mr2_entry(f))):
        if not ok or arm in sb or arm in exited_today:
            continue
        stop_k = STOP_K if arm == "MR1" else MR2_DISASTER_STOP_K
        entries.append({"arm": arm, "price": f["close"], "atr20": f["atr20"],
                        "R_points": R_ATR * f["atr20"], "stop_dist": stop_k * f["atr20"]})
    return entries, exits, f


def dipbuy_candidates(adapter: Any, native_specs: Dict[str, Dict[str, Any]], *,
                      data_root: Optional[str] = None, now: Optional[float] = None,
                      v307_reader=None) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Return (candidates, info). One decision per symbol per New York session at 15:55 NY."""
    now = time.time() if now is None else float(now)
    root = Path(data_root) if data_root else _data_root()
    m = mode()
    info: Dict[str, Any] = {"strategy": STRATEGY, "mode": m, "symbols": {}}
    if m == "off":
        return [], info
    ny = ny_clock(now)
    today = ny.date()
    info["ny_time"] = ny.isoformat()
    if not in_window(now):
        info["decision"] = "OUTSIDE_1555_NY_WINDOW"
        return [], info
    if not is_trading_day(today):
        info["decision"] = "NYSE_HOLIDAY_SKIP"
        return [], info
    if is_half_day(today):
        info["decision"] = "US_HALF_DAY_SKIP"
        return [], info
    store_dir = os.environ.get("ABUTRON_DIPBUY_STORE", "").strip()
    if not store_dir:
        info["error"] = "DIPBUY_STORE_UNSET"
        return [], info
    if v307_reader is None:
        from .trend_h4 import read_v307 as v307_reader  # same validated session export
    text, sha, off = v307_reader(adapter)
    if not offset_ok(off, now):
        info["error"] = "DIPBUY_SERVER_NOT_NY_PLUS_7"
        return [], info
    syms = [s for s in symbols() if s in (native_specs or {})]
    rows = parse_v307_rows(text, syms)
    store = DailyStore(store_dir)
    state_p = root / "dipbuy-state.json"
    try:
        state = json.loads(state_p.read_text())
    except Exception:  # noqa: BLE001 - first run
        state = {"schema": SCHEMA, "last_decided": {}, "book": {}}
    last = state.setdefault("last_decided", {})
    book = state.setdefault("book", {})
    cands: List[Dict[str, Any]] = []
    tday = today.isoformat()
    for sym in syms:
        si: Dict[str, Any] = {}
        info["symbols"][sym] = si
        if last.get(sym) == tday:
            si["decision"] = "ALREADY_DECIDED"
            continue
        rec: Dict[str, Any] = {"schema": SCHEMA, "ts_utc": dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(),
                               "ny_date": tday, "symbol": sym, "mode": m, "v307_sha256": sha}
        try:
            days = store.load(sym)
            if len(days) < SMA_N + 5:   # empty OR short (self-heals a short seed); stored days win
                tf_dir = os.environ.get("ABUTRON_TF_BARSTORE", "").strip()
                if tf_dir:
                    from .trend_h4 import BarStore as _H4
                    h4 = _H4(tf_dir).load(sym)
                    days = {**seed_from_h4([(t, *v) for t, v in sorted(h4.items())], off), **days}
            days.update(days_from_h1(rows.get((sym, "H1"), []), off))
            days.pop(tday, None)
            store.save(sym, days)
        except Exception as exc:  # noqa: BLE001
            rec["decision"] = si["decision"] = "FAIL_CLOSED_STORE_" + type(exc).__name__
            _append_jsonl(root / "dipbuy-decisions.jsonl", rec)
            continue
        spec = native_specs.get(sym) or {}
        try:
            bid, ask = float(spec["bid"]), float(spec["ask"])
        except (KeyError, TypeError, ValueError):
            rec["decision"] = si["decision"] = "FAIL_CLOSED_NO_QUOTE"
            _append_jsonl(root / "dipbuy-decisions.jsonl", rec)
            continue
        lb = live_bar(rows.get((sym, "H1"), []), rows.get((sym, "M5"), []), off, now, bid)
        hist = [tuple(days[k][:4]) for k in sorted(days) if k < tday]
        if lb is None:
            rec["decision"] = si["decision"] = "FAIL_CLOSED_NO_LIVE_BAR"
        elif len(hist) < SMA_N + 5:
            rec["decision"] = si["decision"] = "FAIL_CLOSED_INSUFFICIENT_DAYS"
            rec["n_days"] = len(hist)
        else:
            last[sym] = tday
            entries, exits, f = decide_symbol(sym, hist + [lb], tday, book, ask - bid)
            rec.update({k: f.get(k) for k in ("close", "high", "low", "rsi2", "sma200", "sma5", "atr20", "ibs", "n", "skip")})
            rec["spread"] = ask - bid
            rec["exits"] = exits
            for x in exits:
                x.update(symbol=sym, magic=MAGIC[x["arm"]], comment=COMMENT[x["arm"]],
                         action=("SHADOW_VIRTUAL_CLOSE" if m == "shadow" else "CLOSE_REQUIRED"))
            info.setdefault("exits", []).extend(exits)
            rec["entries"] = []
            for e in entries:
                cid = uuid.uuid4().hex
                price = ask
                stop = price - e["stop_dist"]
                cand = {"symbol": sym, "direction": "BUY", "conviction": 1.0,
                        "reason_code": "DIPBUY_" + e["arm"], "candidate_id": cid,
                        "timeframe": "D1CASH", "bar_open": tday + "T15:55-NY:" + e["arm"], "price": price,
                        "stop_loss": stop, "take_profit": price + TP_RR * e["stop_dist"],
                        "model_quantity_raw": 0.0, "risk_fraction": 1.0, "regime": "DIPBUY",
                        "agent_votes": {"signal_source": STRATEGY + "_" + e["arm"], "intent": "BUY",
                                        "confidence": 1.0, "reasoning_backend": "rules",
                                        "gate_reason": ("RSI2<10&C>SMA200" if e["arm"] == "MR1" else "IBS<0.2"),
                                        "trace": [{k: f.get(k) for k in ("close", "rsi2", "sma200", "sma5", "atr20", "ibs", "n")}]},
                        "native_market_source_sha256": sha, "closed_bar_source_hash": "",
                        "strategy": STRATEGY + "_" + e["arm"], "dipbuy_arm": e["arm"],
                        "magic": MAGIC[e["arm"]], "comment": COMMENT[e["arm"]],
                        "rr": TP_RR, "stop_dist": e["stop_dist"], "R_points": e["R_points"],
                        "atr20": e["atr20"], "dipbuy_mode": m,
                        # stop risk in R: MR1 1.5R, MR2 disaster stop 1.5R
                        "stop_R": e["stop_dist"] / e["R_points"],
                        "dipbuy_stack_ok": any(a in book.get(sym, {}) for a in ARMS if a != e["arm"])}
                cands.append(cand)
                # virtual book (shadow) / pending book (enforce, confirmed by the runtime on reserve)
                book.setdefault(sym, {})[e["arm"]] = {"entry_date": tday, "entry_price": price, "stop": stop,
                                                      "R_points": e["R_points"], "candidate_id": cid,
                                                      "virtual": m == "shadow"}
                rec["entries"].append({"arm": e["arm"], "candidate_id": cid, "price": price, "stop": stop,
                                       "R_points": e["R_points"]})
            rec["decision"] = si["decision"] = ("SIGNAL_" + "+".join(x["arm"] for x in entries)) if entries else (
                "EXIT_ONLY" if exits else "NO_SIGNAL")
        _append_jsonl(root / "dipbuy-decisions.jsonl", rec)
    try:
        state["updated_utc"] = dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat()
        tmp = state_p.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        os.replace(tmp, state_p)
    except Exception as exc:  # noqa: BLE001 - without state we must not act
        info["state_error"] = type(exc).__name__
        return [], info
    info["candidates"] = len(cands)
    return cands, info


def drop_unsent(data_root: Optional[str], cand: Dict[str, Any], reason: str) -> None:
    """A candidate that was NOT reserved/sent (blocked, sizing error) must not stay in the book
    as a real position. In shadow the virtual position is kept (it measures the rule, not the fill)."""
    if cand.get("dipbuy_mode") == "shadow":
        return
    root = Path(data_root) if data_root else _data_root()
    p = root / "dipbuy-state.json"
    try:
        st = json.loads(p.read_text())
        pos = st.get("book", {}).get(cand["symbol"], {}).get(cand["dipbuy_arm"])
        if pos and pos.get("candidate_id") == cand["candidate_id"]:
            del st["book"][cand["symbol"]][cand["dipbuy_arm"]]
            st.setdefault("unsent", []).append({"candidate_id": cand["candidate_id"], "reason": reason})
            st["unsent"] = st["unsent"][-200:]
            tmp = p.with_suffix(".tmp"); tmp.write_text(json.dumps(st)); os.replace(tmp, p)
    except Exception:  # noqa: BLE001
        pass


# p21 has NO Python close dispatcher: EA v1.16 cannot close a position on request. Enforce therefore
# stays impossible in p21 even if ABUTRON_DIPBUY_EA_CAPS is set; it needs p22 + an approved EA.
CLOSE_DISPATCH_IMPLEMENTED = False


def enforce_ready_full() -> Tuple[bool, str]:
    ok, why = enforce_ready()
    if not ok:
        return ok, why
    if not CLOSE_DISPATCH_IMPLEMENTED:
        return False, "DIPBUY_CLOSE_DISPATCH_NOT_IMPLEMENTED"
    return True, ""


def sizing_pct(cand: Dict[str, Any], crm_cap: float, flat: Optional[float] = None) -> Tuple[float, bool]:
    """Stop-risk fraction for a DIPBUY order: risk_per_r x stop_R (MR1 = 0.5 % x 1.5 = 0.75 %),
    never above the account's effective per-trade cap = CRM per-trade cap x ABUTRON_RISK_FRACTION_FLAT
    (the same 0.15 % every other V9 demo order gets; EA v1.16 also rejects stop risk above its
    InpRiskFraction). Returns (fraction, capped)."""
    want = risk_per_r() * float(cand.get("stop_R", 1.5))
    cap = crm_cap * (flat if flat is not None and 0.0 < flat <= 1.0 else 1.0)
    return (min(want, cap), want > cap)
