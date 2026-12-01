"""Volume profile + CVD entry filters for FP demos.

Phase 9 (approved 2026-11-26 12:18 SAST): watch-only shadow logging.
Phase 10 (approved 2026-11-26 12:29 SAST): optional ENFORCEMENT per account via
ABUTRON_VP_CVD_ENFORCE=1 (sub-switches ABUTRON_VP_ENFORCE / ABUTRON_CVD_ENFORCE, default 1).
When enforcing, the gate adds VP_LOCATION_BLOCK and/or CVD_DIVERGENCE_BLOCK to its reasons;
missing data or any error here FAILS OPEN (no block) and is logged. With enforcement off
the module stays log-only exactly as in phase 9.

Log-only. Nothing here may change an order decision, size, SL/TP or gate outcome:
callers pass copies of data, every entry point is wrapped in try/except, and the only
side effect is appending to ``vp-cvd-shadow.jsonl`` in ABUTRON_DATA_ROOT.

Data honesty: MT5/FP Markets CFDs expose TICK volume only (count of price changes),
not exchange volume, and the V307/V305 bar exports carry no volume at all. So:
  - volume_source = "MT5_TICK_VOLUME" when the native V2 bar export has tick volume
    for the symbol (currently EURUSD.r only), aligned by bar open time;
  - otherwise volume_source = "TPO_TIME_PROXY_NO_VOLUME" (each closed M5 bar weighs 1,
    i.e. a time-at-price profile).
CVD is a bar-based delta approximation: delta_i = w_i * (close-open)/(high-low), where
w_i is tick volume (or 1). It is NOT true bid/ask aggressor delta.

Shadow rules (would_block only, never enforced):
  VP_BUY_UNDER_VAH        BUY with price below VAH and VAH-price <= near_atr*ATR
  VP_BUY_UNDER_HEAVY_NODE BUY with a high-volume node above price within near_atr*ATR
  VP_SELL_ABOVE_VAL       SELL with price above VAL and price-VAL <= near_atr*ATR
  VP_SELL_ABOVE_HEAVY_NODE SELL with a high-volume node below price within near_atr*ATR
  CVD_DIVERGES_FROM_BUY / CVD_DIVERGES_FROM_SELL
                          normalised CVD slope over the last N bars opposes the trade
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import math
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

SCHEMA = "abutron.v9.vp_cvd_shadow.v1"
Bar = Tuple[int, float, float, float, float]
VOLUME_NOTE = ("MT5 provides tick volume only (not exchange volume); bars without tick "
               "volume use a time-at-price proxy; CVD is a bar-based approximation")


def _f(env, k, d):
    try:
        return float(env.get(k, d))
    except (TypeError, ValueError):
        return float(d)


class VPCVDConfig:
    def __init__(self, env: Optional[Dict[str, str]] = None) -> None:
        e = os.environ if env is None else env
        self.enabled = str(e.get("ABUTRON_VP_CVD_SHADOW", "0")).strip().lower() in ("1", "true", "yes", "on")
        self.window_bars = int(_f(e, "ABUTRON_VP_WINDOW_BARS", 288))
        self.min_bars = int(_f(e, "ABUTRON_VP_MIN_BARS", 48))
        self.n_bins = int(_f(e, "ABUTRON_VP_BINS", 48))
        self.value_area = _f(e, "ABUTRON_VP_VALUE_AREA", 0.70)
        self.near_atr = _f(e, "ABUTRON_VP_NEAR_ATR", 0.5)
        self.poc_near_atr = _f(e, "ABUTRON_VP_POC_NEAR_ATR", 0.25)
        self.hvn_mult = _f(e, "ABUTRON_VP_HVN_MULT", 1.5)
        self.cvd_n = int(_f(e, "ABUTRON_CVD_N", 12))
        self.cvd_slope_min = _f(e, "ABUTRON_CVD_SLOPE_MIN", 0.10)
        self.tickvol_max_age_s = _f(e, "ABUTRON_VP_TICKVOL_MAX_AGE_S", 1800)
        on = lambda k, d: str(e.get(k, d)).strip().lower() in ("1", "true", "yes", "on")
        self.enforce = self.enabled and on("ABUTRON_VP_CVD_ENFORCE", "0")
        self.enforce_vp = self.enforce and on("ABUTRON_VP_ENFORCE", "1")
        self.enforce_cvd = self.enforce and on("ABUTRON_CVD_ENFORCE", "1")


# ------------------------------------------------------------ pure maths
def volume_profile(bars: Sequence[Bar], weights: Sequence[float], n_bins: int = 48,
                   value_area: float = 0.70) -> Optional[Dict[str, Any]]:
    if not bars or len(bars) != len(weights) or n_bins < 3:
        return None
    lo = min(b[3] for b in bars); hi = max(b[2] for b in bars)
    if not (math.isfinite(lo) and math.isfinite(hi)) or hi <= lo:
        return None
    step = (hi - lo) / n_bins
    hist = [0.0] * n_bins
    for (_, o, h, l, c), w in zip(bars, weights):
        if w <= 0:
            continue
        i0 = min(n_bins - 1, max(0, int((l - lo) / step)))
        i1 = min(n_bins - 1, max(0, int((h - lo) / step)))
        share = w / (i1 - i0 + 1)
        for i in range(i0, i1 + 1):
            hist[i] += share
    total = sum(hist)
    if total <= 0:
        return None
    poc_i = max(range(n_bins), key=lambda i: hist[i])
    a = b = poc_i
    acc = hist[poc_i]
    while acc < value_area * total and (a > 0 or b < n_bins - 1):
        up = hist[b + 1] if b < n_bins - 1 else -1.0
        dn = hist[a - 1] if a > 0 else -1.0
        if up >= dn:
            b += 1; acc += hist[b]
        else:
            a -= 1; acc += hist[a]
    centre = lambda i: lo + (i + 0.5) * step
    return {"lo": lo, "hi": hi, "step": step, "hist": hist, "poc": centre(poc_i),
            "vah": lo + (b + 1) * step, "val": lo + a * step, "total": total,
            "centres": [centre(i) for i in range(n_bins)]}


def heavy_nodes(vp: Dict[str, Any], mult: float = 1.5) -> List[float]:
    mean = vp["total"] / len(vp["hist"])
    return [c for c, w in zip(vp["centres"], vp["hist"]) if w >= mult * mean]


def cvd_series(bars: Sequence[Bar], weights: Sequence[float]) -> List[float]:
    out, run = [], 0.0
    for (_, o, h, l, c), w in zip(bars, weights):
        rng = h - l
        run += (w * (c - o) / rng) if rng > 0 else 0.0
        out.append(run)
    return out


def slope(ys: Sequence[float]) -> float:
    n = len(ys)
    if n < 2:
        return 0.0
    mx = (n - 1) / 2.0; my = sum(ys) / n
    den = sum((i - mx) ** 2 for i in range(n))
    return sum((i - mx) * (y - my) for i, y in enumerate(ys)) / den if den else 0.0


def evaluate(symbol: str, side: str, price: Optional[float], m5: Sequence[Bar],
             atr_m5: Optional[float], cfg: VPCVDConfig,
             tick_volume: Optional[Dict[int, float]] = None) -> Dict[str, Any]:
    """Features + would_block for one candidate. Pure; never raises on bad data (returns status)."""
    bars = list(m5 or [])[-cfg.window_bars:]
    out: Dict[str, Any] = {"n_bars": len(bars)}
    if len(bars) < cfg.min_bars:
        out.update(status="INSUFFICIENT_BARS", would_block=False, reasons=[])
        return out
    tv = tick_volume or {}
    matched = sum(1 for b in bars if b[0] in tv)
    if tv and matched >= 0.8 * min(len(bars), len(tv)) and matched >= cfg.min_bars // 2:
        # use tick volume only on the overlapping span so weights are comparable
        bars = [b for b in bars if b[0] in tv]
        weights = [float(tv[b[0]]) for b in bars]
        out["volume_source"] = "MT5_TICK_VOLUME"
    else:
        weights = [1.0] * len(bars)
        out["volume_source"] = "TPO_TIME_PROXY_NO_VOLUME"
    out["n_bars_used"] = len(bars)
    px = price if (isinstance(price, (int, float)) and math.isfinite(price) and price > 0) else bars[-1][4]
    atr = atr_m5 if (atr_m5 and atr_m5 > 0) else None
    if atr is None:
        trs = [b[2] - b[3] for b in bars[-14:]]
        atr = sum(trs) / len(trs) if trs else None
    vp = volume_profile(bars, weights, cfg.n_bins, cfg.value_area)
    reasons: List[str] = []
    if vp is None or not atr:
        out.update(status="PROFILE_UNAVAILABLE", would_block=False, reasons=[])
        return out
    poc, vah, val = vp["poc"], vp["vah"], vp["val"]
    loc = "above_VA" if px > vah else "below_VA" if px < val else "inside_VA"
    near_poc = abs(px - poc) <= cfg.poc_near_atr * atr
    hv = heavy_nodes(vp, cfg.hvn_mult)
    half = vp["step"] / 2.0
    hv_above = [c for c in hv if c - half > px]
    hv_below = [c for c in hv if c + half < px]
    near = cfg.near_atr * atr
    nxt_up = min(hv_above) if hv_above else None
    nxt_dn = max(hv_below) if hv_below else None
    if side == "BUY":
        if px < vah and vah - px <= near:
            reasons.append("VP_BUY_UNDER_VAH")
        if nxt_up is not None and nxt_up - px <= near:
            reasons.append("VP_BUY_UNDER_HEAVY_NODE")
    elif side == "SELL":
        if px > val and px - val <= near:
            reasons.append("VP_SELL_ABOVE_VAL")
        if nxt_dn is not None and px - nxt_dn <= near:
            reasons.append("VP_SELL_ABOVE_HEAVY_NODE")
    cvd = cvd_series(bars, weights)
    tail = cvd[-cfg.cvd_n:]
    mean_abs = sum(abs(w * (b[4] - b[1]) / (b[2] - b[3])) if b[2] > b[3] else 0.0
                   for b, w in zip(bars, weights)) / len(bars)
    s = slope(tail)
    s_norm = s / mean_abs if mean_abs > 0 else 0.0
    if side == "BUY" and s_norm <= -cfg.cvd_slope_min:
        reasons.append("CVD_DIVERGES_FROM_BUY")
    if side == "SELL" and s_norm >= cfg.cvd_slope_min:
        reasons.append("CVD_DIVERGES_FROM_SELL")
    price_slope = slope([b[4] for b in bars[-cfg.cvd_n:]])
    out.update(status="OK", price_used=px, atr_m5=atr, poc=poc, vah=vah, val=val,
               location=loc, near_poc=near_poc,
               dist_vah_atr=round((vah - px) / atr, 3), dist_val_atr=round((px - val) / atr, 3),
               dist_poc_atr=round((px - poc) / atr, 3),
               next_heavy_node_above=nxt_up, next_heavy_node_below=nxt_dn,
               heavy_nodes=len(hv), cvd_last=round(cvd[-1], 4), cvd_n=cfg.cvd_n,
               cvd_slope_norm=round(s_norm, 4),
               price_slope_atr=round(price_slope / atr, 4),
               price_cvd_divergence=(price_slope > 0 > s) or (price_slope < 0 < s),
               would_block=bool(reasons), reasons=reasons)
    return out


# ------------------------------------------------------- native tick volume
def parse_open_time(s: str, offset: int) -> int:
    t = dt.datetime.strptime(s, "%Y.%m.%d %H:%M:%S").replace(tzinfo=dt.timezone.utc).timestamp()
    return int(t) - int(offset)


def load_tick_volume(feed_dir: Optional[str], offset: int, now_utc: float,
                     max_age_s: float = 1800) -> Dict[str, Dict[int, float]]:
    """Newest ABUTRON_NATIVE_BARS_V2_*.txt -> {symbol: {open_epoch_utc: tick_volume}} (M5, closed).
    Read-only; returns {} on any problem or if the export is older than max_age_s."""
    if not feed_dir:
        return {}
    try:
        files = glob.glob(os.path.join(feed_dir, "ABUTRON_NATIVE_BARS_V2_*.txt"))
        if not files:
            return {}
        f = max(files, key=os.path.getmtime)
        if now_utc - os.path.getmtime(f) > max_age_s:
            return {}
        j = json.loads(Path(f).read_text(encoding="utf-8-sig"))
        out: Dict[str, Dict[int, float]] = {}
        for b in j.get("bars", []):
            if b.get("timeframe") != "M5" or not b.get("closed", True):
                continue
            v = float(b.get("volume", 0) or 0)
            if v > 0:
                out.setdefault(str(b["symbol"]), {})[parse_open_time(b["open_time"], offset)] = v
        return out
    except Exception:  # noqa: BLE001 - shadow only
        return {}


# ------------------------------------------------------------- writer
class VPCVDShadow:
    def __init__(self, data_root: str, feed_dir: Optional[str], cfg: Optional[VPCVDConfig] = None,
                 connection_tag: str = "") -> None:
        self.cfg = cfg or VPCVDConfig()
        self.root = Path(data_root)
        self.feed_dir = feed_dir
        self.tag = connection_tag[:4]
        self._tv: Optional[Dict[str, Dict[int, float]]] = None

    def _tickvol(self, offset: int, now_utc: float) -> Dict[str, Dict[int, float]]:
        if self._tv is None:
            self._tv = load_tick_volume(self.feed_dir, offset, now_utc, self.cfg.tickvol_max_age_s)
        return self._tv

    def write(self, rec: Dict[str, Any]) -> None:
        try:
            p = self.root / "vp-cvd-shadow.jsonl"
            if p.exists() and p.stat().st_size > 20_000_000:
                os.replace(p, p.with_suffix(".jsonl.1"))
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, default=str) + "\n")
        except Exception:  # noqa: BLE001
            pass

    def assess(self, cand: Dict[str, Any], m5: Optional[Sequence[Bar]], atr_m5: Optional[float],
               offset: int, now_utc: float) -> Dict[str, Any]:
        """Features + would_block. Never raises (status SHADOW_ERROR on failure)."""
        try:
            sym, side = str(cand.get("symbol")), str(cand.get("direction"))
            price = cand.get("price")
            try:
                price = float(price) if price is not None else None
            except (TypeError, ValueError):
                price = None
            tv = self._tickvol(offset, now_utc).get(sym)
            return evaluate(sym, side, price, list(m5 or []), atr_m5, self.cfg, tick_volume=tv)
        except Exception as exc:  # noqa: BLE001
            return {"status": "SHADOW_ERROR", "error": type(exc).__name__, "would_block": False, "reasons": []}

    def gate_reasons(self, feat: Dict[str, Any]) -> List[str]:
        """Enforced gate reasons for these features (empty unless enforcing and status OK)."""
        if not self.cfg.enforce or not feat or feat.get("status") != "OK":
            return []
        rs = feat.get("reasons") or []
        out = []
        if self.cfg.enforce_vp and any(r.startswith("VP_") for r in rs):
            out.append("VP_LOCATION_BLOCK")
        if self.cfg.enforce_cvd and any(r.startswith("CVD_") for r in rs):
            out.append("CVD_DIVERGENCE_BLOCK")
        return out

    def log(self, cand: Dict[str, Any], feat: Dict[str, Any], gate_blocked: Optional[bool],
            gate_reasons: Sequence[str], now_utc: float, event: str = "CANDIDATE",
            enforced_reasons: Sequence[str] = ()) -> None:
        try:
            rec = {"schema": SCHEMA, "shadow_only": not self.cfg.enforce, "event": event,
                   "enforce": {"on": self.cfg.enforce, "vp": self.cfg.enforce_vp, "cvd": self.cfg.enforce_cvd},
                   "ts_utc": dt.datetime.fromtimestamp(now_utc, dt.timezone.utc).isoformat(),
                   "connection_tag": self.tag, "candidate_id": cand.get("candidate_id"),
                   "symbol": str(cand.get("symbol")), "side": str(cand.get("direction")),
                   "bar_open": cand.get("bar_open"),
                   "gate_blocked": gate_blocked, "gate_reasons": list(gate_reasons or []),
                   "vp_cvd_enforced_reasons": list(enforced_reasons or []),
                   "would_have_been_ordered": (gate_blocked is False),
                   "vp_cvd_would_block": bool(feat.get("would_block")),
                   "vp_cvd_reasons": feat.get("reasons", []),
                   "volume_note": VOLUME_NOTE, "features": feat}
            self.write(rec)
        except Exception:  # noqa: BLE001
            pass

    def observe(self, cand: Dict[str, Any], m5: Optional[Sequence[Bar]], atr_m5: Optional[float],
                gate_blocked: Optional[bool], gate_reasons: Sequence[str], offset: int,
                now_utc: float, event: str = "CANDIDATE") -> None:
        """Never raises. Takes copies; returns nothing."""
        if not self.cfg.enabled:
            return
        try:
            sym, side = str(cand.get("symbol")), str(cand.get("direction"))
            price = cand.get("price")
            try:
                price = float(price) if price is not None else None
            except (TypeError, ValueError):
                price = None
            tv = self._tickvol(offset, now_utc).get(sym)
            feat = evaluate(sym, side, price, list(m5 or []), atr_m5, self.cfg, tick_volume=tv)
        except Exception as exc:  # noqa: BLE001
            sym, side = str(cand.get("symbol")), str(cand.get("direction"))
            feat = {"status": "SHADOW_ERROR", "error": type(exc).__name__, "would_block": False, "reasons": []}
        rec = {"schema": SCHEMA, "shadow_only": True, "event": event,
               "ts_utc": dt.datetime.fromtimestamp(now_utc, dt.timezone.utc).isoformat(),
               "connection_tag": self.tag, "candidate_id": cand.get("candidate_id"),
               "symbol": sym, "side": side, "bar_open": cand.get("bar_open"),
               "gate_blocked": gate_blocked, "gate_reasons": list(gate_reasons or []),
               "would_have_been_ordered": (gate_blocked is False),
               "vp_cvd_would_block": bool(feat.get("would_block")),
               "vp_cvd_reasons": feat.get("reasons", []),
               "volume_note": VOLUME_NOTE, "features": feat}
        self.write(rec)

    def reserved(self, cand: Dict[str, Any], now_utc: float) -> None:
        if not self.cfg.enabled:
            return
        try:
            self.write({"schema": SCHEMA, "shadow_only": True, "event": "RESERVED",
                        "ts_utc": dt.datetime.fromtimestamp(now_utc, dt.timezone.utc).isoformat(),
                        "connection_tag": self.tag, "candidate_id": cand.get("candidate_id"),
                        "symbol": str(cand.get("symbol")), "side": str(cand.get("direction"))})
        except Exception:  # noqa: BLE001
            pass
