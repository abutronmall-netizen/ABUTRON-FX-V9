"""Entry-quality gate for FP Markets DEMO V9 native dispatch.

Disabled unless ``ABUTRON_ENTRY_QUALITY_GATE=1``. It reads only the native
broker exports (V305 bars, V101 account history) and engine.db in read-only
mode. It never sends, modifies or closes orders.

Rules (approved 2026-11-25, demo only):
  1. ATR stop floor: stop distance >= max(K_M5*ATR14(M5), K_M15*ATR14(M15)).
     Sizing keeps the $ risk constant; TP stays at 2R.
  2. Trend: BUY only if the last closed M5 close is above the close 30 min
     (M15 proxy) and 60 min (H1 proxy) earlier; SELL mirrors that.
  3. Two strikes: 2 losing closes on symbol+direction today (server day)
     stop that symbol+direction for the rest of the day.
  4. One open position per symbol+direction (incl. in-flight reservations).
  5. Account daily realised loss cap: CAP% of start-of-day balance.

Rules v2 (approved 2026-11-25 15:58 SAST, demo only; each one is OFF unless
its env flag is set, so existing deployments are unchanged):
  6. HTF trend veto (ABUTRON_EQ_HTF_TREND_V2): on closed M15 bars, block a BUY
     when EMA20 < EMA50, EMA50 is falling and ADX(14) >= ABUTRON_EQ_HTF_ADX_MIN
     (default 20) with -DI > +DI; SELL mirrors that.
  7. Side brake (ABUTRON_EQ_SIDE_BRAKE): the last 3 closed trades on the same
     symbol+side were all losses and the last one closed < 2 h ago -> pause.
  8. Max entries per server day (ABUTRON_EQ_MAX_TRADES_DAY).
  9. Per-symbol cooldown in minutes after any entry (ABUTRON_EQ_SYMBOL_COOLDOWN_MIN).
 10. Max concurrent open positions incl. in-flight (ABUTRON_EQ_MAX_CONCURRENT).
Rules v3 / phase 8 (approved 2026-11-26 10:29 SAST, demo only; all OFF unless set):
 11. Watch-only symbols (ABUTRON_WATCH_ONLY_SYMBOLS): scored and logged, never
     ordered. Always blocks, even in shadow mode.
 12. FX late-session block (ABUTRON_EQ_FX_BLOCK_HOURS=1): no new entries on
     ABUTRON_FX_SYMBOLS in [ABUTRON_EQ_FX_BLOCK_START, _END) SAST (19:00-24:00).
 13. Group limits (ABUTRON_EQ_GROUP_LIMITS=1): CORE symbols
     (ABUTRON_EQ_CORE_SYMBOLS) get their own max concurrent
     (ABUTRON_EQ_CORE_MAX_CONCURRENT) and per-symbol entry cooldown
     (ABUTRON_EQ_CORE_COOLDOWN_MIN); FX symbols get ABUTRON_EQ_FX_MAX_CONCURRENT
     and keep ABUTRON_EQ_SYMBOL_COOLDOWN_MIN. ABUTRON_EQ_MAX_CONCURRENT stays
     the overall cap.
Phase 11 (approved 2026-11-26 20:37 SAST, demo only; OFF unless set):
 14. Account loss-streak pause (ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE=N): after N
     consecutive losing closed positions on the account today (server day, any
     symbol/side), no new entries until the next winning close. Uses the same
     V101 closed-position list as two strikes; net < 0 = loss, net > 0 = win,
     net == 0 ignored. Fails open (no block) when account history is missing.
     Phase 12 (approved 2026-11-27 08:17 CET, demo only): with
     ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE_HOURS=H (>0) the pause also expires H hours
     after the close time of the most recent losing position; on expiry the streak
     restarts from zero (N more consecutive losses pause again). 0/unset = all day.
Log-only (never block, never alter orders):
  - Volume profile / CVD (ABUTRON_VP_CVD_SHADOW=1, phase 9): features and would-block
    flags written to vp-cvd-shadow.jsonl. Phase 10: with ABUTRON_VP_CVD_ENFORCE=1 the
    gate adds VP_LOCATION_BLOCK / CVD_DIVERGENCE_BLOCK (enforce mode blocks; fails open).
  - Time-window shadow filters (ABUTRON_EQ_SHADOW_WINDOWS,
    "name=SYM1,SYM2@HH:MM-HH:MM;..." SAST): matches written to
    time-window-shadow.jsonl and to the decision record; never block.
  - Fill drift (ABUTRON_EQ_FILL_DRIFT_LOG=1): |fill - plan price| / stop distance.
  - Regime v2 (ABUTRON_REGIME_V2=shadow): M15 EMA/ADX + H1 EMA regime label.
  - Sniper shadow (ABUTRON_SNIPER_SHADOW=1): virtual confirmation-candle entry
    plan written to sniper-shadow.jsonl.

Modes: ``shadow`` logs would-block decisions and never changes orders;
``enforce`` blocks. With ``ABUTRON_EQ_ARM_WHEN_FLAT=1`` enforce only takes
effect after the account has been observed with 0 open positions (the arm
marker is persisted in ABUTRON_DATA_ROOT); until then it behaves as shadow.
Missing ATR/trend/account data: enforce blocks, shadow logs.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SCHEMA = "abutron.v9.entry_quality_gate.v1"
Bar = Tuple[int, float, float, float, float]  # open_epoch_utc, o, h, l, c


# ----------------------------------------------------------------- config
@dataclass
class GateConfig:
    mode: str = "shadow"            # shadow | enforce
    arm_when_flat: bool = True
    atr_k_m5: float = 1.0
    atr_k_m15: float = 0.6
    atr_n: int = 14
    trend: bool = True
    two_strikes: int = 2
    one_open: bool = True
    daily_loss_cap_pct: float = 2.0
    max_feed_age_s: float = 180.0
    inflight_window_s: float = 180.0
    # v2 (all off by default)
    htf_trend_v2: bool = False
    htf_adx_min: float = 20.0
    side_brake: bool = False
    side_brake_losses: int = 3
    side_brake_window_s: float = 7200.0
    max_trades_day: int = 0
    max_trades_since_utc: float = 0.0
    symbol_cooldown_min: float = 0.0
    max_concurrent: int = 0
    fill_drift_log: bool = False
    max_fill_drift_frac: float = 0.25
    regime_v2_shadow: bool = False
    sniper_shadow: bool = False
    asia_thin_session: bool = False
    asia_thin_symbols: tuple = ()
    asia_thin_start: str = "00:00"
    asia_thin_end: str = "06:00"
    asia_thin_tz: str = "Africa/Johannesburg"
    # v3 / phase 8 (all off by default)
    watch_only_symbols: tuple = ()
    fx_symbols: tuple = ()
    fx_block_hours: bool = False
    fx_block_start: str = "19:00"
    fx_block_end: str = "24:00"
    group_limits: bool = False
    core_symbols: tuple = ()
    core_max_concurrent: int = 0
    core_cooldown_min: float = -1.0     # <0: use symbol_cooldown_min
    fx_max_concurrent: int = 0
    shadow_windows: tuple = ()          # ((name, (syms...), start, end), ...)
    local_tz: str = "Africa/Johannesburg"
    # phase 11 (off by default)
    account_loss_streak_pause: int = 0
    # phase 12: pause expiry in hours (0 = until next win, i.e. old behaviour)
    account_loss_streak_pause_hours: float = 0.0

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> "GateConfig":
        e = os.environ if env is None else env
        mode = e.get("ABUTRON_EQ_MODE", "shadow").strip().lower()
        if mode not in ("shadow", "enforce"):
            mode = "shadow"
        f = lambda k, d: float(e.get(k, d))
        return cls(mode=mode,
                   arm_when_flat=e.get("ABUTRON_EQ_ARM_WHEN_FLAT", "1") == "1",
                   atr_k_m5=f("ABUTRON_EQ_ATR_K_M5", "1.0"),
                   atr_k_m15=f("ABUTRON_EQ_ATR_K_M15", "0.6"),
                   trend=e.get("ABUTRON_EQ_TREND", "1") == "1",
                   two_strikes=int(e.get("ABUTRON_EQ_TWO_STRIKES", "2")),
                   one_open=e.get("ABUTRON_EQ_ONE_OPEN", "1") == "1",
                   daily_loss_cap_pct=f("ABUTRON_EQ_DAILY_LOSS_CAP_PCT", "2.0"),
                   max_feed_age_s=f("ABUTRON_EQ_MAX_FEED_AGE_S", "180"),
                   htf_trend_v2=_on(e.get("ABUTRON_EQ_HTF_TREND_V2", "0")),
                   htf_adx_min=f("ABUTRON_EQ_HTF_ADX_MIN", "20"),
                   side_brake=_on(e.get("ABUTRON_EQ_SIDE_BRAKE", "0")),
                   side_brake_losses=int(e.get("ABUTRON_EQ_SIDE_BRAKE_LOSSES", "3")),
                   side_brake_window_s=60.0 * f("ABUTRON_EQ_SIDE_BRAKE_WINDOW_MIN", "120"),
                   max_trades_day=int(e.get("ABUTRON_EQ_MAX_TRADES_DAY", "0")),
                   max_trades_since_utc=_parse_utc_ts(e.get("ABUTRON_EQ_MAX_TRADES_SINCE_UTC", "")),
                   symbol_cooldown_min=f("ABUTRON_EQ_SYMBOL_COOLDOWN_MIN", "0"),
                   max_concurrent=int(e.get("ABUTRON_EQ_MAX_CONCURRENT", "0")),
                   fill_drift_log=_on(e.get("ABUTRON_EQ_FILL_DRIFT_LOG", "0")),
                   max_fill_drift_frac=f("ABUTRON_EQ_MAX_FILL_DRIFT_FRAC", "0.25"),
                   regime_v2_shadow=_on(e.get("ABUTRON_REGIME_V2", "0")),
                   sniper_shadow=_on(e.get("ABUTRON_SNIPER_SHADOW", "0")),
                   asia_thin_session=_on(e.get("ABUTRON_EQ_ASIA_THIN_SESSION", "0")),
                   asia_thin_symbols=tuple(
                       s.strip() for s in e.get(
                           "ABUTRON_EQ_ASIA_THIN_SYMBOLS",
                           "XAUUSD.r,EURUSD.r").split(",") if s.strip()),
                   asia_thin_start=e.get("ABUTRON_EQ_ASIA_THIN_START", "00:00").strip() or "00:00",
                   asia_thin_end=e.get("ABUTRON_EQ_ASIA_THIN_END", "06:00").strip() or "06:00",
                   asia_thin_tz=e.get("ABUTRON_EQ_ASIA_THIN_TZ", "Africa/Johannesburg").strip()
                   or "Africa/Johannesburg",
                   watch_only_symbols=_csv(e.get("ABUTRON_WATCH_ONLY_SYMBOLS", "")),
                   fx_symbols=_csv(e.get("ABUTRON_FX_SYMBOLS", "")),
                   fx_block_hours=_on(e.get("ABUTRON_EQ_FX_BLOCK_HOURS", "0")),
                   fx_block_start=e.get("ABUTRON_EQ_FX_BLOCK_START", "19:00").strip() or "19:00",
                   fx_block_end=e.get("ABUTRON_EQ_FX_BLOCK_END", "24:00").strip() or "24:00",
                   group_limits=_on(e.get("ABUTRON_EQ_GROUP_LIMITS", "0")),
                   core_symbols=_csv(e.get("ABUTRON_EQ_CORE_SYMBOLS", "")),
                   core_max_concurrent=int(e.get("ABUTRON_EQ_CORE_MAX_CONCURRENT", "0") or 0),
                   core_cooldown_min=f("ABUTRON_EQ_CORE_COOLDOWN_MIN", "-1") if
                   str(e.get("ABUTRON_EQ_CORE_COOLDOWN_MIN", "")).strip() else -1.0,
                   fx_max_concurrent=int(e.get("ABUTRON_EQ_FX_MAX_CONCURRENT", "0") or 0),
                   shadow_windows=parse_shadow_windows(e.get("ABUTRON_EQ_SHADOW_WINDOWS", "")),
                   local_tz=e.get("ABUTRON_EQ_LOCAL_TZ", "Africa/Johannesburg").strip()
                   or "Africa/Johannesburg",
                   account_loss_streak_pause=_int0(e.get("ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE", "0")),
                   account_loss_streak_pause_hours=_float0(
                       e.get("ABUTRON_EQ_ACCOUNT_LOSS_STREAK_PAUSE_HOURS", "0")))


def _float0(v) -> float:
    try:
        f = float(str(v).strip() or "0")
    except (TypeError, ValueError):
        return 0.0
    return f if f > 0 and f == f and f != float("inf") else 0.0


def _int0(v) -> int:
    try:
        return max(0, int(str(v).strip() or "0"))
    except (TypeError, ValueError):
        return 0


def account_loss_streak_state(closed, now_server: float, pause_n: int = 0,
                              expiry_s: float = 0.0) -> dict:
    """Walk today's (server day) closed positions in close-time order.
    loss -> streak+1, win -> streak 0, zero ignored. If pause_n>0 and expiry_s>0, a
    streak >= pause_n whose most recent loss is >= expiry_s old (checked before each
    later close and at now_server) restarts from zero."""
    today = server_day(now_server)
    seq = sorted((k for k in (closed or []) if k.get("t_out") is not None
                  and k["t_out"] <= now_server and server_day(k["t_out"]) == today),
                 key=lambda k: k["t_out"])
    use_expiry = pause_n > 0 and expiry_s > 0
    n, last_loss, expiries = 0, None, 0

    def _expired(t):
        return use_expiry and n >= pause_n and last_loss is not None and t - last_loss >= expiry_s

    for k in seq:
        t = float(k["t_out"])
        if _expired(t):
            n, expiries = 0, expiries + 1
        net = float(k.get("net") or 0.0)
        if net < 0:
            n += 1
            last_loss = t
        elif net > 0:
            n = 0
    if _expired(float(now_server)):
        n, expiries = 0, expiries + 1
    resume_server = (last_loss + expiry_s) if (use_expiry and n >= pause_n and last_loss is not None) else None
    return dict(streak=n, last_loss_server=last_loss, expiries=expiries, resume_server=resume_server)


def account_loss_streak(closed, now_server: float, pause_n: int = 0, expiry_s: float = 0.0) -> int:
    """Consecutive losing closed positions at the end of today's (server day) sequence
    (with optional phase-12 expiry, see account_loss_streak_state)."""
    return account_loss_streak_state(closed, now_server, pause_n, expiry_s)["streak"]


def _csv(v: str) -> tuple:
    return tuple(x.strip() for x in str(v or "").split(",") if x.strip())


def parse_shadow_windows(v: str) -> tuple:
    """"name=SYM1,SYM2@HH:MM-HH:MM;..." -> ((name, (syms), start, end), ...). Bad parts skipped."""
    out = []
    for part in str(v or "").split(";"):
        part = part.strip()
        if not part or "=" not in part or "@" not in part:
            continue
        name, rest = part.split("=", 1)
        syms, win = rest.rsplit("@", 1)
        if "-" not in win:
            continue
        start, end = win.split("-", 1)
        try:
            _hhmm_minutes(start); _hhmm_minutes(end)
        except (ValueError, IndexError):
            continue
        out.append((name.strip(), _csv(syms), start.strip(), end.strip()))
    return tuple(out)


def _on(v: str) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on", "enforce", "shadow")


def _parse_utc_ts(v: str) -> float:
    s = str(v or "").strip()
    if not s:
        return 0.0
    try:
        return max(0.0, float(s))
    except ValueError:
        pass
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return max(0.0, d.timestamp())
    except ValueError:
        return 0.0


# ------------------------------------------------------- pure indicators
def atr(bars: Sequence[Bar], n: int = 14) -> Optional[float]:
    """Simple mean of the last n true ranges over closed bars."""
    if len(bars) < n + 1:
        return None
    b = list(bars)[-(n + 1):]
    trs = []
    for i in range(1, len(b)):
        _, _, h, l, _ = b[i]
        pc = b[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    v = sum(trs) / n
    return v if math.isfinite(v) and v > 0 else None


def close_minutes_ago(m5: Sequence[Bar], minutes: int) -> Optional[float]:
    """Close of the last closed M5 bar that ended <= (last close - minutes)."""
    if not m5:
        return None
    last_end = m5[-1][0] + 300
    target = last_end - minutes * 60
    prior = [b for b in m5 if b[0] + 300 <= target]
    if not prior or prior[-1][0] + 300 < target - 300:
        return None  # gap in the series
    return prior[-1][4]


def trend_state(m5: Sequence[Bar]) -> Dict[str, Optional[str]]:
    if not m5:
        return {"m15": None, "h1": None}
    c0 = m5[-1][4]
    c30, c60 = close_minutes_ago(m5, 30), close_minutes_ago(m5, 60)
    tr = lambda c: None if c is None else ("UP" if c0 > c else "DOWN" if c0 < c else "FLAT")
    return {"m15": tr(c30), "h1": tr(c60)}


def trend_align_decision(side: str, m5: Optional[Sequence[Bar]], m15: Optional[Sequence[Bar]],
                         adx_min: float = 20.0) -> Dict[str, Any]:
    """p16 trend-follow pre-gate (demo, env-gated by ABUTRON_TREND_ALIGN=1).

    Uses the gate's own trend definition. If M5-derived M15 and H1 trend agree
    (UP or DOWN) and the brain side opposes it: FLIP to the trend side when the
    HTF M15 state (EMA20/50 + ADX) does not oppose the trend, else HOLD.
    Aligned / unclear trend: KEEP. The entry-quality gate still runs afterwards.
    """
    ts = trend_state(list(m5 or []))
    t = ts.get("m15")
    out: Dict[str, Any] = {"action": "KEEP", "trend": ts, "htf_m15": None}
    if t not in ("UP", "DOWN") or ts.get("h1") != t or side not in ("BUY", "SELL"):
        return out
    want = "BUY" if t == "UP" else "SELL"
    if side == want:
        return out
    st = htf_state(list(m15 or []), adx_min) if m15 else None
    hs = (st or {}).get("state")
    out["htf_m15"] = hs
    against = "DOWN" if t == "UP" else "UP"
    out["action"] = "HOLD" if hs == against else "FLIP"
    out["to"] = want if out["action"] == "FLIP" else None
    return out


def mirror_candidate(cand: Dict[str, Any], new_side: str) -> Dict[str, Any]:
    """Flip direction; mirror stop/target around the candidate price (same distances)."""
    c = dict(cand)
    price = float(c.get("price") or 0.0)
    c["direction"] = new_side
    for k in ("stop_loss", "take_profit"):
        v = c.get(k)
        if v not in (None, "") and price > 0:
            c[k] = 2.0 * price - float(v)
    c["trend_follow"] = {"flipped_from": cand.get("direction"), "to": new_side}
    return c


def ema_series(values: Sequence[float], n: int) -> List[float]:
    k = 2.0 / (n + 1)
    out: List[float] = []
    for v in values:
        out.append(v if not out else v * k + out[-1] * (1 - k))
    return out


def adx_dmi(bars: Sequence[Bar], n: int = 14) -> Optional[Tuple[float, float, float]]:
    """Wilder ADX(n), +DI, -DI over closed bars. None if too short."""
    if len(bars) < 2 * n + 2:
        return None
    h = [b[2] for b in bars]; l = [b[3] for b in bars]; c = [b[4] for b in bars]
    tr, pdm, ndm = [], [], []
    for i in range(1, len(bars)):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm.append(up if up > dn and up > 0 else 0.0)
        ndm.append(dn if dn > up and dn > 0 else 0.0)
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))

    def wilder(x: List[float]) -> List[float]:
        s = [sum(x[:n])]
        for v in x[n:]:
            s.append(s[-1] - s[-1] / n + v)
        return s
    a, p, m = wilder(tr), wilder(pdm), wilder(ndm)
    pdi = [100.0 * pp / aa if aa > 0 else 0.0 for pp, aa in zip(p, a)]
    ndi = [100.0 * mm / aa if aa > 0 else 0.0 for mm, aa in zip(m, a)]
    # (x + y) >= 1 guards the degenerate no-movement case (decayed DI ~0 -> DX 100)
    dx = [100.0 * abs(x - y) / (x + y) if (x + y) >= 1.0 else 0.0 for x, y in zip(pdi, ndi)]
    if len(dx) < n:
        return None
    adx = sum(dx[:n]) / n
    for v in dx[n:]:
        adx = (adx * (n - 1) + v) / n
    return adx, pdi[-1], ndi[-1]


def htf_state(m15: Sequence[Bar], adx_min: float = 20.0) -> Optional[Dict[str, Any]]:
    """M15 trend: UP / DOWN (EMA20 vs EMA50, EMA50 slope, ADX>=min, DI side) or NONE."""
    if not m15 or len(m15) < 55:
        return None
    closes = [b[4] for b in m15]
    e20, e50 = ema_series(closes, 20), ema_series(closes, 50)
    dmi = adx_dmi(m15, 14)
    if dmi is None:
        return None
    adx, pdi, ndi = dmi
    slope = e50[-1] - e50[-5]
    state = "NONE"
    if e20[-1] > e50[-1] and slope > 0 and adx >= adx_min and pdi > ndi:
        state = "UP"
    elif e20[-1] < e50[-1] and slope < 0 and adx >= adx_min and ndi > pdi:
        state = "DOWN"
    return {"state": state, "adx": round(adx, 2), "pdi": round(pdi, 2), "ndi": round(ndi, 2),
            "ema20": e20[-1], "ema50": e50[-1], "ema50_slope": slope}


def ema_bias(bars: Sequence[Bar]) -> Optional[str]:
    if not bars or len(bars) < 55:
        return None
    closes = [b[4] for b in bars]
    e20, e50 = ema_series(closes, 20), ema_series(closes, 50)
    slope = e50[-1] - e50[-5]
    if e20[-1] > e50[-1] and slope > 0:
        return "UP"
    if e20[-1] < e50[-1] and slope < 0:
        return "DOWN"
    return "FLAT"


def regime_v2(m15: Optional[Sequence[Bar]], h1: Optional[Sequence[Bar]],
              adx_min: float = 20.0) -> Dict[str, Any]:
    st = htf_state(m15 or [], adx_min)
    lab = None if st is None else {"UP": "trend_up", "DOWN": "trend_down"}.get(st["state"], "range")
    return {"label": lab, "m15": st, "h1_bias": ema_bias(h1 or [])}


def sniper_plan(side: str, m5: Optional[Sequence[Bar]], atr_m5: Optional[float],
                expiry_min: int = 30, target_r: float = 1.5) -> Optional[Dict[str, Any]]:
    """Virtual confirmation-candle entry (shadow only): enter when an M5 bar
    closes beyond the last closed bar's extreme; stop beyond the 6-bar swing
    extreme +0.1 ATR (spread added at evaluation time); target 1.5R."""
    if not m5 or len(m5) < 6 or not atr_m5:
        return None
    last = m5[-1]
    w = m5[-6:]
    if side == "BUY":
        trig = last[2]; stop = min(b[3] for b in w) - 0.1 * atr_m5
        dist = max(trig - stop, 0.5 * atr_m5); stop = trig - dist; tgt = trig + target_r * dist
    else:
        trig = last[3]; stop = max(b[2] for b in w) + 0.1 * atr_m5
        dist = max(stop - trig, 0.5 * atr_m5); stop = trig + dist; tgt = trig - target_r * dist
    return {"trigger_close_beyond": trig, "stop": stop, "target": tgt, "stop_distance": dist,
            "target_r": target_r, "valid_from_bar_open_utc": last[0] + 300,
            "expires_utc": last[0] + 300 + expiry_min * 60}


def server_day(epoch_server: float) -> str:
    return dt.datetime.fromtimestamp(int(epoch_server), dt.timezone.utc).strftime("%Y-%m-%d")


def _hhmm_minutes(value: str) -> int:
    parts = str(value or "0:0").split(":")
    return int(parts[0]) * 60 + int(parts[1] if len(parts) > 1 else 0)


def in_asia_thin_session(now_utc: float, start: str = "00:00", end: str = "06:00",
                         tz: str = "Africa/Johannesburg") -> bool:
    """True if wall-clock time in ``tz`` is in [start, end). Default 00:00-06:00 SAST."""
    try:
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(tz)
    except Exception:  # noqa: BLE001 - fallback to UTC+2 (SAST)
        zone = dt.timezone(dt.timedelta(hours=2))
    local = dt.datetime.fromtimestamp(float(now_utc), tz=dt.timezone.utc).astimezone(zone)
    minutes = local.hour * 60 + local.minute
    lo, hi = _hhmm_minutes(start), _hhmm_minutes(end)
    if lo == hi:
        return False
    if lo < hi:
        return lo <= minutes < hi
    return minutes >= lo or minutes < hi


# --------------------------------------------------------- pure decision
@dataclass
class AccountState:
    now_server: float                       # server-clock epoch
    closed: List[Dict[str, Any]]            # {sym, side, t_out(server), net}
    open_pairs: List[Tuple[str, str]]       # (symbol, side) open + in-flight
    sod_balance: Optional[float]
    today_realised: float
    entries: List[Dict[str, Any]] = field(default_factory=list)  # {sym, side, t(server)}
    n_open: Optional[int] = None            # open positions + in-flight after export
    offset: int = 7200                      # broker_clock_offset_seconds (server - utc)
    open_syms: Optional[List[str]] = None   # symbols of open positions + post-export entries


@dataclass
class Decision:
    allow: bool
    reasons: List[str] = field(default_factory=list)
    min_stop_distance: Optional[float] = None
    atr_m5: Optional[float] = None
    atr_m15: Optional[float] = None
    trend: Dict[str, Optional[str]] = field(default_factory=dict)
    data_missing: List[str] = field(default_factory=list)
    htf: Optional[Dict[str, Any]] = None
    counters: Dict[str, Any] = field(default_factory=dict)
    shadow_windows: List[str] = field(default_factory=list)  # log-only matches


def evaluate(symbol: str, side: str, m5: Optional[Sequence[Bar]],
             m15: Optional[Sequence[Bar]], acct: Optional[AccountState],
             cfg: GateConfig, h1: Optional[Sequence[Bar]] = None,
             now_utc: Optional[float] = None) -> Decision:
    d = Decision(allow=True)
    stamp0 = time.time() if now_utc is None else float(now_utc)
    # 11. Watch-only symbol: never ordered
    if symbol in (cfg.watch_only_symbols or ()):
        d.reasons.append("WATCH_ONLY_SYMBOL")
    # 12. FX late-session block (SAST wall clock)
    if cfg.fx_block_hours and symbol in (cfg.fx_symbols or ()):
        if in_asia_thin_session(stamp0, cfg.fx_block_start, cfg.fx_block_end, cfg.local_tz):
            d.reasons.append("FX_LATE_SESSION_BLOCK")
    # Log-only time-window shadow filters (never block)
    for name, syms, start, end in (cfg.shadow_windows or ()):
        if symbol in syms and in_asia_thin_session(stamp0, start, end, cfg.local_tz):
            d.shadow_windows.append(name)
    is_core = cfg.group_limits and symbol in (cfg.core_symbols or ())
    is_fx = cfg.group_limits and symbol in (cfg.fx_symbols or ())
    # 0. Thin Asian-session veto for selected symbols (SAST wall clock)
    if cfg.asia_thin_session and symbol in (cfg.asia_thin_symbols or ()):
        stamp = time.time() if now_utc is None else float(now_utc)
        if in_asia_thin_session(stamp, cfg.asia_thin_start, cfg.asia_thin_end,
                                cfg.asia_thin_tz):
            d.reasons.append("ASIA_THIN_SESSION")
    # 1. ATR stop floor (also a data requirement)
    a5 = atr(m5 or [], cfg.atr_n)
    a15 = atr(m15 or [], cfg.atr_n)
    d.atr_m5, d.atr_m15 = a5, a15
    if a5 is None or a15 is None:
        d.data_missing.append("ATR")
    else:
        d.min_stop_distance = max(cfg.atr_k_m5 * a5, cfg.atr_k_m15 * a15)
    # 2. Trend alignment
    if cfg.trend:
        t = trend_state(m5 or [])
        d.trend = t
        if t["m15"] is None or t["h1"] is None:
            d.data_missing.append("TREND")
        else:
            want = "UP" if side == "BUY" else "DOWN"
            if not (t["m15"] == want and t["h1"] == want):
                d.reasons.append("TREND_MISALIGNED")
    if acct is None:
        d.data_missing.append("ACCOUNT_HISTORY")
    else:
        today = server_day(acct.now_server)
        # 3. Two strikes
        if cfg.two_strikes > 0:
            losses = sum(1 for k in acct.closed
                         if k["sym"] == symbol and k["side"] == side and k["net"] <= 0
                         and k["t_out"] <= acct.now_server and server_day(k["t_out"]) == today)
            if losses >= cfg.two_strikes:
                d.reasons.append("TWO_STRIKES_SYMBOL_SIDE_OFF_TODAY")
        # 4. One open per symbol+direction
        if cfg.one_open and (symbol, side) in acct.open_pairs:
            d.reasons.append("SAME_SYMBOL_SIDE_ALREADY_OPEN")
        # 5. Account daily loss cap
        if cfg.daily_loss_cap_pct > 0:
            if acct.sod_balance is None or acct.sod_balance <= 0:
                d.data_missing.append("SOD_BALANCE")
            elif acct.today_realised <= -cfg.daily_loss_cap_pct / 100.0 * acct.sod_balance:
                d.reasons.append("ACCOUNT_DAILY_LOSS_CAP")
        # 7. Side brake: last N closed on symbol+side all losses, last within window
        if cfg.side_brake and cfg.side_brake_losses > 0:
            mine = sorted((k for k in acct.closed if k["sym"] == symbol and k["side"] == side
                           and k["t_out"] <= acct.now_server), key=lambda k: k["t_out"])
            tail = mine[-cfg.side_brake_losses:]
            if (len(tail) == cfg.side_brake_losses and all(k["net"] <= 0 for k in tail)
                    and acct.now_server - tail[-1]["t_out"] < cfg.side_brake_window_s):
                d.reasons.append("SIDE_BRAKE_%d_LOSSES" % cfg.side_brake_losses)
        # 14. Account loss-streak pause (fails open on any error)
        if cfg.account_loss_streak_pause > 0:
            try:
                exp_s = cfg.account_loss_streak_pause_hours * 3600.0
                st_ = account_loss_streak_state(acct.closed, acct.now_server,
                                                cfg.account_loss_streak_pause, exp_s)
                streak = st_["streak"]
                d.counters["account_loss_streak_today"] = streak
                if exp_s > 0:
                    d.counters["account_loss_streak_pause_hours"] = cfg.account_loss_streak_pause_hours
                    d.counters["account_loss_streak_pause_expiries_today"] = st_["expiries"]
                    if st_["resume_server"] is not None:
                        d.counters["account_loss_streak_resume_in_min"] = round(
                            (st_["resume_server"] - acct.now_server) / 60.0, 1)
                if streak >= cfg.account_loss_streak_pause:
                    d.reasons.append("ACCOUNT_LOSS_STREAK_PAUSE")
            except Exception:  # noqa: BLE001 - fail open
                d.counters["account_loss_streak_today"] = None
        # 8. Max entries per server day (with optional same-day reset timestamp;
        # after midnight SAST day_start overtakes since_s automatically)
        if cfg.max_trades_day > 0:
            day_start = int(acct.now_server) - (int(acct.now_server) % 86400)
            since_s = (cfg.max_trades_since_utc + acct.offset) if cfg.max_trades_since_utc > 0 else 0.0
            cutoff = max(day_start, since_s)
            n_today = sum(1 for x in acct.entries if cutoff <= x["t"] < day_start + 86400)
            d.counters["entries_today"] = n_today
            if n_today >= cfg.max_trades_day:
                d.reasons.append("MAX_TRADES_PER_DAY")
        # 9. Per-symbol cooldown after any entry on the symbol
        cool = cfg.symbol_cooldown_min
        if is_core and cfg.core_cooldown_min >= 0:
            cool = cfg.core_cooldown_min
        if cool > 0:
            d.counters["cooldown_min_applied"] = cool
            ts = [x["t"] for x in acct.entries if x["sym"] == symbol and x["t"] <= acct.now_server + 60]
            if ts:
                since = acct.now_server - max(ts)
                d.counters["symbol_minutes_since_entry"] = round(since / 60.0, 1)
                if since < cool * 60:
                    d.reasons.append("SYMBOL_COOLDOWN")
        # 13. Group concurrency (CORE / FX), on top of the overall cap
        if cfg.group_limits and (is_core or is_fx):
            syms = acct.open_syms if acct.open_syms is not None else [s for s, _ in acct.open_pairs]
            grp = cfg.core_symbols if is_core else cfg.fx_symbols
            cap = cfg.core_max_concurrent if is_core else cfg.fx_max_concurrent
            n_grp = sum(1 for s in syms if s in grp)
            d.counters["group"] = "CORE" if is_core else "FX"
            d.counters["group_open_incl_inflight"] = n_grp
            d.counters["group_max_concurrent"] = cap
            if cap > 0 and n_grp >= cap:
                d.reasons.append("MAX_CONCURRENT_CORE_GROUP" if is_core else "MAX_CONCURRENT_FX_GROUP")
        # 10. Max concurrent positions (open + in flight)
        if cfg.max_concurrent > 0:
            n_open = acct.n_open if acct.n_open is not None else len(acct.open_pairs)
            d.counters["open_incl_inflight"] = n_open
            if n_open >= cfg.max_concurrent:
                d.reasons.append("MAX_CONCURRENT_POSITIONS")
    # 6. HTF trend veto (M15 EMA20/50 + ADX)
    if cfg.htf_trend_v2 or cfg.regime_v2_shadow:
        d.htf = regime_v2(m15, h1, cfg.htf_adx_min)
    if cfg.htf_trend_v2:
        st = (d.htf or {}).get("m15")
        if st is None:
            d.data_missing.append("HTF")
        elif (side == "BUY" and st["state"] == "DOWN") or (side == "SELL" and st["state"] == "UP"):
            d.reasons.append("HTF_TREND_V2_AGAINST")
    for m in d.data_missing:
        d.reasons.append("DATA_MISSING_" + m)
    d.allow = not d.reasons
    return d


# ---------------------------------------------------- native file parsing
def parse_v305_bars(text: str, offset: int, now_utc: float,
                    max_age_s: float) -> Dict[Tuple[str, str], List[Bar]]:
    lines = text.splitlines()
    if len(lines) < 9 or lines[0] != "ABUTRON_FP_BARS_V1" or lines[5] != "DEMO":
        raise ValueError("EQ_BARS_HEADER_INVALID")
    if not lines[-1].startswith("END\t") or int(lines[-1].split("\t")[1]) != len(lines) - 8:
        raise ValueError("EQ_BARS_COUNT_MISMATCH")
    if not 0 <= now_utc - int(lines[6]) <= max_age_s:
        raise ValueError("EQ_BARS_STALE")
    period = {"M5": 300, "M15": 900, "H1": 3600, "H4": 14400}
    out: Dict[Tuple[str, str], Dict[int, Bar]] = {}
    for line in lines[7:-1]:
        p = line.split("\t")
        if len(p) != 8 or p[2] not in period:
            continue
        opened = int(p[3]) - offset
        if opened + period[p[2]] > now_utc:
            continue  # still forming
        o, h, l, c = map(float, p[4:])
        if not all(math.isfinite(v) for v in (o, h, l, c)) or not 0 < l <= min(o, c) <= max(o, c) <= h:
            continue
        out.setdefault((p[1], p[2]), {})[opened] = (opened, o, h, l, c)
    return {k: [v[t] for t in sorted(v)] for k, v in out.items()}


def parse_v101_history(text: str, now_utc: float, max_age_s: float) -> Dict[str, Any]:
    lines = text.splitlines()
    # 0 name, 1 nonce, 2 owner, 3 server, 4 login (never logged), 5 DEMO,
    # 6 export epoch (UTC), 7 broker clock offset, 8 currency, 9 balance,
    # 10 equity, 11 margin, 12 free margin, 13 floating, 14 positions,
    # 15 orders, 16 deals, 17 from, 18 to, 19 producer flag, then P/D rows, END.
    if (len(lines) < 21 or lines[0] != "ABUTRON_FP_ACCOUNT_HISTORY_V1" or lines[5] != "DEMO"
            or lines[8] != "USD" or lines[19] != "BROKER_NATIVE_NO_ORDER_FUNCTIONS"):
        raise ValueError("EQ_HISTORY_HEADER_INVALID")
    if not 0 <= now_utc - int(lines[6]) <= max_age_s:
        raise ValueError("EQ_HISTORY_STALE")
    offset = int(lines[7])
    balance = float(lines[9])
    n_pos, n_ord = int(lines[14]), int(lines[15])
    end = lines[-1].split("\t")
    deals, positions = [], []
    for line in lines[20:-1]:
        p = line.split("\t")
        if p[0] == "D" and len(p) == 15:
            deals.append(dict(pos=p[3], t=int(p[4]), type=int(p[5]), entry=int(p[6]), sym=p[8],
                              vol=float(p[9]), net=sum(float(x) for x in p[11:15])))
        elif p[0] == "P" and len(p) >= 11:
            positions.append(dict(pos=p[1], sym=p[2], side="BUY" if p[3] == "0" else "SELL"))
    if (end[0] != "END" or int(end[1]) != len(positions) or int(end[1]) != n_pos
            or int(end[3]) != len(deals) or int(lines[16]) != len(deals)):
        raise ValueError("EQ_HISTORY_COUNTS_INCONSISTENT")
    return dict(offset=offset, balance=balance, deals=deals, positions=positions,
                pending_orders=n_ord, now_server=now_utc + offset, export_utc=int(lines[6]))


def round_trips(deals: Iterable[Dict[str, Any]], open_ids: Iterable[str]) -> List[Dict[str, Any]]:
    open_ids = set(open_ids)
    by: Dict[str, Dict[str, Any]] = {}
    for d in deals:
        if d["type"] not in (0, 1):
            continue
        r = by.setdefault(d["pos"], dict(pos=d["pos"], sym=d["sym"], side=None, net=0.0, t_out=None))
        r["net"] += d["net"]
        if d["entry"] == 0 and r["side"] is None:
            r["side"] = "BUY" if d["type"] == 0 else "SELL"
        if d["entry"] in (1, 3):
            r["t_out"] = max(r["t_out"] or 0, d["t"])
    return [r for k, r in by.items() if r["side"] and r["t_out"] and k not in open_ids]


def account_state_from_history(h: Dict[str, Any], inflight: Iterable[Tuple[str, str]] = (),
                               new_entries: Iterable[Dict[str, Any]] = ()) -> AccountState:
    """new_entries: reservations not yet visible in the export ({sym, side, t(server)})."""
    new_entries = list(new_entries)
    now_s = h["now_server"]
    today = server_day(now_s)
    today_deals = [d for d in h["deals"] if server_day(d["t"]) == today]
    realised = sum(d["net"] for d in today_deals if d["type"] in (0, 1))
    other = sum(d["net"] for d in today_deals if d["type"] not in (0, 1))
    pairs = [(p["sym"], p["side"]) for p in h["positions"]] + list(inflight)
    return AccountState(now_server=now_s,
                        closed=round_trips(h["deals"], [p["pos"] for p in h["positions"]]),
                        open_pairs=pairs, sod_balance=h["balance"] - realised - other,
                        today_realised=realised,
                        entries=[dict(sym=d["sym"], side="BUY" if d["type"] == 0 else "SELL", t=d["t"])
                                 for d in h["deals"] if d["entry"] == 0 and d["type"] in (0, 1)]
                        + list(new_entries),
                        n_open=len(h["positions"]) + len(new_entries),
                        offset=int(h.get("offset", 7200)),
                        open_syms=[p["sym"] for p in h["positions"]] + [x["sym"] for x in new_entries])


# ----------------------------------------------------------- runtime gate
class EntryQualityGate:
    def __init__(self, cfg: GateConfig, *, connection_id: str, feed_dir: str,
                 data_root: str, nonce: str = "", event_log: Any = None,
                 clock=time.time) -> None:
        self.cfg, self.cid, self.clock = cfg, connection_id, clock
        self.feed = Path(feed_dir) if feed_dir else None
        self.root = Path(data_root)
        self.nonce = nonce
        self.log = event_log
        self.batch: List[Tuple[str, str]] = []
        self.batch_t: List[Dict[str, Any]] = []
        self._bars = None
        self._hist = None
        self._errors: List[str] = []
        self.bars_source = ""
        self._vp: Any = None

    @classmethod
    def from_env(cls, *, connection_id: str, adapter: Any = None, event_log: Any = None) -> "EntryQualityGate":
        cost = getattr(adapter, "cost", None) or {}
        return cls(GateConfig.from_env(), connection_id=connection_id,
                   feed_dir=os.environ.get("ABUTRON_FP_FEED_FILES", ""),
                   data_root=os.environ["ABUTRON_DATA_ROOT"],
                   nonce=str(cost.get("worker_nonce", "")), event_log=event_log)

    # ---- files
    def _pick(self, prefix: str) -> Optional[Path]:
        if self.feed is None:
            return None
        if self.nonce:
            p = self.feed / (prefix + self.nonce + ".txt")
            return p if p.is_file() else None
        c = sorted(self.feed.glob(prefix + "*.txt"), key=lambda p: p.stat().st_mtime)
        return c[-1] if c else None

    def _load(self) -> None:
        if self._hist is not None or self._errors:
            return
        now = self.clock()
        try:
            p = self._pick("ABUTRON_FP_ACCOUNT_HISTORY_V101_")
            if p is None:
                raise ValueError("EQ_HISTORY_FILE_MISSING")
            self._hist = parse_v101_history(p.read_text(encoding="utf-8-sig", errors="strict"),
                                            now, self.cfg.max_feed_age_s)
        except Exception as exc:  # noqa: BLE001 - fail-safe handled by caller
            self._errors.append("history:" + str(exc)[:120])
        try:
            off = self._hist["offset"] if self._hist else 7200
            self._bars = None
            if os.environ.get("ABUTRON_FP_DEEP_BARS", "0") == "1":
                # Prefer the V3.07 deep export (real M15/H1/H4 history).
                p = self._pick("ABUTRON_FP_BARSX_V307_")
                if p is not None:
                    try:
                        self._bars = parse_v305_bars(p.read_text(encoding="utf-8-sig"), off,
                                                     now, self.cfg.max_feed_age_s)
                        self.bars_source = "V307_DEEP"
                    except Exception:  # noqa: BLE001 - fall back to V305 export
                        self._bars = None
            if self._bars is None:
                p = self._pick("ABUTRON_FP_BARS_V305_")
                if p is None:
                    raise ValueError("EQ_BARS_FILE_MISSING")
                self._bars = parse_v305_bars(p.read_text(encoding="utf-8-sig"), off, now,
                                             self.cfg.max_feed_age_s)
                self.bars_source = "V305"
        except Exception as exc:  # noqa: BLE001
            self._errors.append("bars:" + str(exc)[:120])
            self._bars = {}

    def _inflight(self) -> List[Tuple[str, str]]:
        db = self.root / "engine.db"
        if not db.is_file():
            return []
        cutoff = dt.datetime.fromtimestamp(self.clock() - self.cfg.inflight_window_s,
                                           dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        con = sqlite3.connect("file:" + str(db) + "?mode=ro", uri=True, timeout=2)
        try:
            rows = con.execute(
                "select symbol, direction from candidates where connection_id=? and "
                "created_at>=? and execution_state not in ('REJECTED','HOLD','EXPIRED')",
                (self.cid, cutoff)).fetchall()
        finally:
            con.close()
        return [(str(s), str(d)) for s, d in rows]

    def _since_export(self) -> List[Dict[str, Any]]:
        """Reservations created after the history export (not yet in deals/positions)."""
        db = self.root / "engine.db"
        if not db.is_file() or self._hist is None:
            return []
        cutoff = dt.datetime.fromtimestamp(self._hist["export_utc"], dt.timezone.utc
                                           ).strftime("%Y-%m-%dT%H:%M:%SZ")
        con = sqlite3.connect("file:" + str(db) + "?mode=ro", uri=True, timeout=2)
        try:
            rows = con.execute(
                "select symbol, direction, created_at from candidates where connection_id=? and "
                "created_at>? and execution_state not in ('REJECTED','HOLD','EXPIRED')",
                (self.cid, cutoff)).fetchall()
        finally:
            con.close()
        out = []
        for s, d, c in rows:
            try:
                t = dt.datetime.strptime(str(c)[:19], "%Y-%m-%dT%H:%M:%S").replace(
                    tzinfo=dt.timezone.utc).timestamp()
            except ValueError:
                t = self.clock()
            out.append(dict(sym=str(s), side=str(d), t=t + self._hist["offset"]))
        return out

    # ---- log-only observers
    def _vp_shadow(self) -> Any:
        """Phase 9 VP/CVD shadow writer (lazy). Any failure -> disabled, never raises."""
        if self._vp is None:
            try:
                from .vp_cvd_shadow import VPCVDConfig, VPCVDShadow
                cfg = VPCVDConfig()
                self._vp = VPCVDShadow(str(self.root), str(self.feed) if self.feed else None,
                                       cfg, connection_tag=self.cid) if cfg.enabled else False
            except Exception:  # noqa: BLE001
                self._vp = False
        return self._vp

    def _vp_observe(self, cand: Dict[str, Any], atr_m5: Any, blocked: bool,
                    reasons: Sequence[str], event: str = "CANDIDATE") -> None:
        try:
            vp = self._vp_shadow()
            if not vp:
                return
            sym = str(cand.get("symbol"))
            m5 = list((self._bars or {}).get((sym, "M5")) or [])
            off = int(self._hist["offset"]) if self._hist else 7200
            vp.observe(dict(cand), m5, atr_m5, bool(blocked), list(reasons or []), off,
                       float(self.clock()), event=event)
        except Exception:  # noqa: BLE001 - shadow logging never affects dispatch
            pass

    def log_fill_drift(self) -> None:
        """Log |fill - plan price| / planned stop distance for new receipts. Read-only."""
        if not self.cfg.fill_drift_log:
            return
        db = self.root / "engine.db"
        if not db.is_file():
            return
        seen_p = self.root / "entry-quality-filldrift-seen.json"
        try:
            seen = set(json.loads(seen_p.read_text()))
        except Exception:  # noqa: BLE001
            seen = set()
        cutoff = dt.datetime.fromtimestamp(self.clock() - 86400, dt.timezone.utc
                                           ).strftime("%Y-%m-%dT%H:%M:%SZ")
        con = sqlite3.connect("file:" + str(db) + "?mode=ro", uri=True, timeout=2)
        try:
            rows = con.execute(
                "select r.receipt_id, r.symbol, r.direction, r.fill_price, r.stop_loss, "
                "c.price, c.stop_loss from order_receipts r join candidates c "
                "on c.candidate_id=r.candidate_id where r.connection_id=? and r.received_at>=?",
                (self.cid, cutoff)).fetchall()
        finally:
            con.close()
        new = False
        for rid, sym, side, fill, rsl, plan_px, plan_sl in rows:
            if rid in seen:
                continue
            seen.add(rid); new = True
            try:
                dist = abs(float(plan_px) - float(plan_sl))
                drift = abs(float(fill) - float(plan_px))
                frac = drift / dist if dist > 0 else None
                real = abs(float(fill) - float(rsl)) / dist if dist > 0 else None
            except (TypeError, ValueError):
                frac = real = None
            self._write({"event": "FILL_DRIFT", "log_only": True, "symbol": sym, "side": side,
                         "receipt_id": rid, "drift_frac_of_stop": frac,
                         "real_stop_frac_of_plan": real,
                         "over_threshold": (frac is not None and frac > self.cfg.max_fill_drift_frac)})
        if new:
            tmp = seen_p.with_suffix(".tmp")
            tmp.write_text(json.dumps(sorted(seen)[-2000:]))
            os.replace(tmp, seen_p)

    def _shadow_window_write(self, rec: Dict[str, Any]) -> None:
        try:
            p = self.root / "time-window-shadow.jsonl"
            if p.exists() and p.stat().st_size > 20_000_000:
                os.replace(p, p.with_suffix(".jsonl.1"))
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        except Exception:  # noqa: BLE001 - shadow logging never affects dispatch
            pass

    def watch_only_hold(self, cand: Dict[str, Any]) -> None:
        """Record a watch-only candidate that runtime held before sizing."""
        self._vp_observe(cand, None, True, ["WATCH_ONLY_SYMBOL"], event="WATCH_ONLY_HOLD")
        self._write({"event": "WATCH_ONLY_HOLD", "symbol": str(cand.get("symbol")),
                     "side": str(cand.get("direction")), "candidate_id": cand.get("candidate_id"),
                     "would_block": True, "blocked": True, "reasons": ["WATCH_ONLY_SYMBOL"],
                     "model_conviction": cand.get("conviction"), "market_price": cand.get("price")})

    def _sniper_write(self, rec: Dict[str, Any]) -> None:
        try:
            p = self.root / "sniper-shadow.jsonl"
            if p.exists() and p.stat().st_size > 20_000_000:
                os.replace(p, p.with_suffix(".jsonl.1"))
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        except Exception:  # noqa: BLE001
            pass

    # ---- arming
    @property
    def arm_path(self) -> Path:
        return self.root / "entry-quality-arm.json"

    def armed(self) -> bool:
        try:
            return json.loads(self.arm_path.read_text()).get("armed") is True
        except Exception:  # noqa: BLE001
            return False

    def effective_mode(self) -> str:
        if self.cfg.mode != "enforce":
            return "shadow"
        if self.cfg.arm_when_flat and not self.armed():
            return "shadow_pending_flat"
        return "enforce"

    def observe(self) -> str:
        """Arm enforce once the account is seen flat. Never touches positions."""
        try:
            self.log_fill_drift()
        except Exception as exc:  # noqa: BLE001 - log-only
            self._write({"event": "FILL_DRIFT_UNAVAILABLE", "error": type(exc).__name__})
        if self.cfg.mode == "enforce" and self.cfg.arm_when_flat and not self.armed():
            self._load()
            if self._hist is not None and not self._hist["positions"]:
                body = {"schema": SCHEMA, "armed": True,
                        "armed_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "observed_open_positions": 0}
                tmp = self.arm_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(body))
                os.replace(tmp, self.arm_path)
                self._write({"event": "ARMED_ENFORCE_ACCOUNT_FLAT"})
        return self.effective_mode()

    # ---- p16 trend-follow pre-gate (does not loosen the gate; gate runs after)
    def trend_align(self, cand: Dict[str, Any]) -> Dict[str, Any]:
        sym, side = str(cand.get("symbol")), str(cand.get("direction"))
        try:
            self._load()
            m5 = (self._bars or {}).get((sym, "M5"))
            m15 = (self._bars or {}).get((sym, "M15"))
            now = self.clock()
            if m5 and now - (m5[-1][0] + 300) > 900:
                m5 = None
            if m15 and now - (m15[-1][0] + 900) > 1800:
                m15 = None
            res = trend_align_decision(side, m5, m15, self.cfg.htf_adx_min)
        except Exception as exc:  # noqa: BLE001 - fail to KEEP (gate still decides)
            res = {"action": "KEEP", "error": type(exc).__name__}
        if res.get("action") != "KEEP":
            self._write({"event": "TREND_ALIGN", "symbol": sym, "side": side,
                         "candidate_id": cand.get("candidate_id"), **res})
        return res

    # ---- p18 prior-day value-area bias pre-gate (can only HOLD; fails closed)
    def va_bias(self, cand: Dict[str, Any]) -> Dict[str, Any]:
        from . import va_bias as _va
        sym, side = str(cand.get("symbol")), str(cand.get("direction"))
        try:
            self._load()
            m5 = (self._bars or {}).get((sym, "M5"))
            now = self.clock()
            price = None
            if m5 and now - (m5[-1][0] + 300) <= 900:
                price = float(m5[-1][4])
            res = _va.decide(sym, side, price, now)
        except Exception as exc:  # noqa: BLE001 - fail CLOSED
            res = {"symbol": sym, "side": side, "action": "HOLD",
                   "reason": "VA_BIAS_ERROR_" + type(exc).__name__}
        try:
            self._write({"event": "VA_BIAS", "candidate_id": cand.get("candidate_id"), **res})
        except Exception:  # noqa: BLE001 - logging only
            pass
        return res

    # ---- decision
    def check(self, cand: Dict[str, Any]) -> Tuple[bool, Decision, str]:
        """Return (block, decision, effective_mode)."""
        mode = self.effective_mode()
        sym, side = str(cand.get("symbol")), str(cand.get("direction"))
        try:
            self._load()
            acct = None
            if self._hist is not None:
                newer = (self._since_export() if (self.cfg.max_trades_day or self.cfg.max_concurrent
                                                  or self.cfg.symbol_cooldown_min
                                                  or self.cfg.group_limits) else [])
                extra = list(newer)
                for b in self.batch_t:   # this pass's reservations may already be in engine.db
                    if not any(x["sym"] == b["sym"] and x["side"] == b["side"]
                               and abs(x["t"] - b["t"]) < 120 for x in newer):
                        extra.append(b)
                acct = account_state_from_history(self._hist, self._inflight() + self.batch, extra)
            m5 = (self._bars or {}).get((sym, "M5"))
            m15 = (self._bars or {}).get((sym, "M15"))
            h1 = (self._bars or {}).get((sym, "H1"))
            now = self.clock()
            if m5 and now - (m5[-1][0] + 300) > 900:
                m5 = None   # symbol not trading / stale series: treat as missing
            if m15 and now - (m15[-1][0] + 900) > 1800:
                m15 = None
            if h1 and now - (h1[-1][0] + 3600) > 7200:
                h1 = None
            dec = evaluate(sym, side, m5, m15, acct, self.cfg, h1=h1)
        except Exception as exc:  # noqa: BLE001
            dec = Decision(allow=False, reasons=["GATE_ERROR"], data_missing=[type(exc).__name__])
        # Phase 9/10: volume profile + CVD (log-only unless ABUTRON_VP_CVD_ENFORCE=1; fails open)
        vp_feat, vp_enf = None, []
        try:
            vp = self._vp_shadow()
            if vp:
                off = int(self._hist["offset"]) if self._hist else 7200
                vp_feat = vp.assess(dict(cand), list((self._bars or {}).get((sym, "M5")) or []),
                                    dec.atr_m5, off, float(self.clock()))
                vp_enf = vp.gate_reasons(vp_feat)
                if vp_enf:
                    dec.reasons.extend(vp_enf)
                    dec.allow = False
        except Exception:  # noqa: BLE001 - VP/CVD never breaks the gate
            vp_feat, vp_enf = None, []
        if cand.get("strategy") == "TREND_H4_V6":
            # p20: the H4 trend strategy carries its own trend/stop logic. Drop only the
            # M5/M15 signal filters; ALL account guards and session blocks stay.
            _tf_drop = {"TREND_MISALIGNED", "HTF_TREND_V2_AGAINST", "DATA_MISSING_ATR",
                        "DATA_MISSING_TREND", "DATA_MISSING_HTF"} | set(vp_enf or [])
            dec.reasons = [r for r in dec.reasons if r not in _tf_drop]
            dec.min_stop_distance = None
            dec.allow = not dec.reasons
        _db_cand = str(cand.get("strategy", "")).startswith("DIPBUY")
        if _db_cand:
            # p21: DIPBUY carries its own daily rules. Drop the M5/M15 signal filters and the
            # watch-only list of the other strategies; ALL account guards stay (2 % daily cap,
            # max trades/day, max concurrent, core group cap, loss-streak pause, two strikes, side brake).
            # One-open / cooldown are relaxed ONLY to let the other DIPBUY arm stack on its own
            # symbol (the module knows it holds that arm): REPORT.md allows one MR1 + one MR2.
            from . import dipbuy as _dbm
            _db_drop = {"TREND_MISALIGNED", "HTF_TREND_V2_AGAINST", "DATA_MISSING_ATR",
                        "DATA_MISSING_TREND", "DATA_MISSING_HTF"} | set(vp_enf or [])
            if sym in set(_dbm.symbols()):
                _db_drop.add("WATCH_ONLY_SYMBOL")
            if cand.get("dipbuy_stack_ok"):
                _db_drop |= {"SAME_SYMBOL_SIDE_ALREADY_OPEN", "SYMBOL_COOLDOWN"}
            dec.reasons = [r for r in dec.reasons if r not in _db_drop]
            dec.min_stop_distance = None
            dec.allow = not dec.reasons
        block = (not dec.allow) and mode == "enforce"
        if sym in (self.cfg.watch_only_symbols or ()) and not (
                _db_cand and sym in set(_dbm.symbols())):
            block = True   # watch-only: never ordered, whatever the mode
            if "WATCH_ONLY_SYMBOL" not in dec.reasons:
                dec.reasons.append("WATCH_ONLY_SYMBOL")
                dec.allow = False
        self._write({"event": "DECISION", "symbol": sym, "side": side,
                     "candidate_id": cand.get("candidate_id"),
                     "would_block": not dec.allow, "blocked": block,
                     "reasons": dec.reasons, "atr_m5": dec.atr_m5, "atr_m15": dec.atr_m15,
                     "min_stop_distance": dec.min_stop_distance,
                     "atr_floor_applied": mode == "enforce" and dec.allow,
                     "trend": dec.trend, "source_errors": self._errors,
                     "htf": dec.htf, "counters": dec.counters,
                     "regime_v2": (dec.htf or {}).get("label") if dec.htf else None,
                     "bars_source": self.bars_source,
                     "shadow_windows": dec.shadow_windows,
                     "model_regime": cand.get("regime", ""),
                     "strategy": cand.get("strategy", ""), "tf_mode": cand.get("tf_mode", "")})
        if dec.shadow_windows:
            self._shadow_window_write({
                "schema": SCHEMA + ".time_window_shadow", "shadow_only": True,
                "ts_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                "connection_tag": self.cid[:4], "candidate_id": cand.get("candidate_id"),
                "symbol": sym, "side": side, "windows": dec.shadow_windows,
                "gate_blocked": block, "gate_reasons": dec.reasons,
                "would_have_been_ordered": not block,
                "market_price": cand.get("price"), "bar_open": cand.get("bar_open")})
        if self.cfg.sniper_shadow:
            try:
                m5s = (self._bars or {}).get((sym, "M5"))
                self._sniper_write({"schema": SCHEMA + ".sniper_shadow", "shadow_only": True,
                                    "ts_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
                                    "candidate_id": cand.get("candidate_id"), "symbol": sym,
                                    "side": side, "gate_blocked": block,
                                    "gate_reasons": dec.reasons,
                                    "market_price": cand.get("price"),
                                    "plan": sniper_plan(side, m5s, dec.atr_m5)})
            except Exception:  # noqa: BLE001 - shadow logging never affects dispatch
                pass
        if vp_feat is not None:
            try:
                self._vp.log(dict(cand), vp_feat, block, list(dec.reasons), float(self.clock()),
                             enforced_reasons=vp_enf)
            except Exception:  # noqa: BLE001
                pass
        return block, dec, mode

    def reserved(self, cand: Dict[str, Any]) -> None:
        try:
            vp = self._vp_shadow()
            if vp:
                vp.reserved(dict(cand), float(self.clock()))
        except Exception:  # noqa: BLE001 - shadow logging never affects dispatch
            pass
        self.batch.append((str(cand.get("symbol")), str(cand.get("direction"))))
        off = self._hist["offset"] if self._hist else 7200
        self.batch_t.append(dict(sym=str(cand.get("symbol")), side=str(cand.get("direction")),
                                 t=self.clock() + off))

    def _write(self, body: Dict[str, Any]) -> None:
        rec = {"schema": SCHEMA, "ts_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
               "connection_tag": self.cid[:4], "mode_configured": self.cfg.mode,
               "mode_effective": self.effective_mode(), **body}
        try:
            p = self.root / "entry-quality-decisions.jsonl"
            if p.exists() and p.stat().st_size > 20_000_000:
                os.replace(p, p.with_suffix(".jsonl.1"))
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        except Exception:  # noqa: BLE001 - logging must never break dispatch
            pass
        if self.log is not None:
            try:
                from ..events import make_event
                self.log.append(make_event(
                    "agentic.entry_quality", connection_id=self.cid,
                    execution_state=("BLOCKED" if body.get("blocked") else "EVALUATED"),
                    reason_code=(",".join(body.get("reasons") or []) or body.get("event", "")),
                    payload=rec))
            except Exception:  # noqa: BLE001
                pass
