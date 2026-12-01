"""TREND_H4_V6 entry strategy for the V9 FP DEMO path (p20, 1 Dec 2026).

Replaces the brain/M15 candidates for NEW entries when ABUTRON_STRATEGY=TREND_H4_V6.
Rules (pre-declared research TF-A, DEPLOYMENT_SPEC.md):
  long  if the just-closed H4 close > max(high of the prior 120 H4 bars), the previous H4 close
        was not already a breakout the same way, and close > SMA200 of completed D1 closes;
  short mirror. Stop = 3 x ATR20(H4) (simple mean TR incl. signal bar). Target = 5R.
Bars are keyed by FP SERVER time (MT5 H4/D1 alignment). D1 = server day, built from the H4 store.

Bar store: ABUTRON_TF_BARSTORE/H4_<symbol>.json, seeded read-only from the terminal M1 history
cache, then merged every run from the EA V307 deep export (closed H4 bars; V307 wins on overlap).
ABUTRON_TF_MODE=shadow (default) logs candidates only; =enforce lets them through the normal
gate -> native sizing -> dispatcher path. Every problem fails closed (no candidate).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

STRATEGY = "TREND_H4_V6"
SCHEMA = "abutron.trend_h4.v1"
H4 = 14400
DAY = 86400
DON_N, ATR_N, SMA_N, STOP_K, RR = 120, 20, 200, 3.0, 5.0
Bar = Tuple[int, float, float, float, float]  # (open_server_epoch, o, h, l, c), closed, ascending


def enabled() -> bool:
    return os.environ.get("ABUTRON_STRATEGY", "").strip().upper() == STRATEGY


def mode() -> str:
    return "enforce" if os.environ.get("ABUTRON_TF_MODE", "shadow").strip().lower() in (
        "enforce", "execute") else "shadow"


def is_tf(cand: Any) -> bool:
    try:
        return cand.get("strategy") == STRATEGY
    except AttributeError:
        return getattr(cand, "strategy", "") == STRATEGY


# ------------------------------------------------------------------ pure signal
def _atr(bars: Sequence[Bar], n: int = ATR_N) -> Optional[float]:
    if len(bars) < n + 1:
        return None
    trs = []
    for i in range(len(bars) - n, len(bars)):
        _, o, h, l, c = bars[i]
        pc = bars[i - 1][4]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs) / n


def _breakout(bars: Sequence[Bar], i: int) -> int:
    if i < DON_N:
        return 0
    win = bars[i - DON_N:i]
    hi = max(b[2] for b in win)
    lo = min(b[3] for b in win)
    c = bars[i][4]
    return 1 if c > hi else (-1 if c < lo else 0)


def signal(h4: Sequence[Bar], d1_closes: Sequence[float]) -> Optional[Dict[str, float]]:
    """Evaluate the LAST closed H4 bar. None = no signal / not enough data (fail closed)."""
    if len(h4) < DON_N + 2 or len(d1_closes) < SMA_N:
        return None
    i = len(h4) - 1
    s = _breakout(h4, i)
    if s == 0 or _breakout(h4, i - 1) == s:
        return None
    sma = sum(d1_closes[-SMA_N:]) / SMA_N
    c = h4[i][4]
    if (s > 0 and not c > sma) or (s < 0 and not c < sma):
        return None
    a = _atr(h4)
    if not a or a <= 0:
        return None
    return {"side": float(s), "stop_dist": STOP_K * a, "rr": RR, "atr": a}


def features(h4: Sequence[Bar], d1_closes: Sequence[float]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"n_h4": len(h4), "n_d1": len(d1_closes)}
    if len(h4) > DON_N:
        win = h4[-DON_N - 1:-1]
        out.update(close=h4[-1][4], hi120=max(b[2] for b in win), lo120=min(b[3] for b in win))
    if len(d1_closes) >= SMA_N:
        out["sma200_d1"] = sum(d1_closes[-SMA_N:]) / SMA_N
    out["atr20_h4"] = _atr(h4)
    return out


def d1_closes_from_h4(h4: Sequence[Bar], upto_server: int) -> List[float]:
    """Close of each server day whose end <= upto_server (completed days only)."""
    last: Dict[int, float] = {}
    for t, o, h, l, c in h4:
        last[t // DAY] = c
    lim = upto_server // DAY
    return [last[k] for k in sorted(last) if k < lim]


# ------------------------------------------------------------------ bar store
def _safe(sym: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in sym)


class BarStore:
    def __init__(self, root: str | os.PathLike):
        self.root = Path(root)

    def path(self, sym: str) -> Path:
        return self.root / ("H4_" + _safe(sym) + ".json")

    def load(self, sym: str) -> Dict[int, List[float]]:
        body = json.loads(self.path(sym).read_text())
        if body.get("schema") != SCHEMA or body.get("symbol") != sym:
            raise ValueError("TF_STORE_SCHEMA")
        out: Dict[int, List[float]] = {}
        for r in body["bars"]:
            t, o, h, l, c = int(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4])
            out[t] = [o, h, l, c]
        return out

    def save(self, sym: str, bars: Dict[int, List[float]], source: str) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        keep = sorted(bars)[-3000:]
        body = {"schema": SCHEMA, "symbol": sym, "tf": "H4", "time": "server_epoch",
                "updated_utc": dt.datetime.now(dt.timezone.utc).isoformat(), "last_source": source,
                "bars": [[t] + list(bars[t]) for t in keep]}
        p = self.path(sym)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(body, separators=(",", ":")))
        os.replace(tmp, p)


def valid_bar(o: float, h: float, l: float, c: float) -> bool:
    return all(math.isfinite(v) for v in (o, h, l, c)) and 0 < l <= min(o, c) <= max(o, c) <= h


def parse_v307_h4(text: str, symbols: Sequence[str], now_server: int) -> Dict[str, Dict[int, List[float]]]:
    """Closed H4 rows from the V307 deep export. Raises ValueError on a malformed row."""
    lines = text.splitlines()
    out: Dict[str, Dict[int, List[float]]] = {s: {} for s in symbols}
    for line in lines[7:-1]:
        parts = line.split("\t")
        if len(parts) != 8:
            raise ValueError("TF_V307_ROW_MALFORMED")
        sym, tf = parts[1], parts[2]
        if tf != "H4" or sym not in out:
            continue
        t = int(parts[3])
        if t % H4 or t + H4 > now_server:
            continue
        o, h, l, c = map(float, parts[4:])
        if not valid_bar(o, h, l, c):
            raise ValueError("TF_V307_BAR_INVALID")
        out[sym][t] = [o, h, l, c]
    return out


def read_v307(adapter: Any, max_age_s: int = 600) -> Tuple[str, str, int]:
    """Read and validate the V307 deep export for this session. Returns (text, sha256, offset)."""
    cost = adapter.cost
    nonce = cost["worker_nonce"]
    p = Path(adapter.files) / f"ABUTRON_FP_BARSX_V307_{nonce}.txt"
    raw = p.read_bytes()
    if len(raw) > 4_000_000:
        raise ValueError("TF_V307_TOO_LARGE")
    text = raw.decode("utf-8")
    dl = text.splitlines()
    dh = ["ABUTRON_FP_BARS_V1", nonce, cost["heartbeat_owner"], adapter.server, str(adapter.login), "DEMO"]
    if len(dl) < 9 or dl[:6] != dh or dl[-1] != "END\t" + str(len(dl) - 8):
        raise ValueError("TF_V307_SESSION_OR_COUNT_MISMATCH")
    if not 0 <= time.time() - int(dl[6]) <= max_age_s:
        raise ValueError("TF_V307_STALE")
    off = int(cost["broker_clock_offset_seconds"])
    if not -14 * 3600 <= off <= 14 * 3600:
        raise ValueError("TF_BROKER_OFFSET_INVALID")
    return text, hashlib.sha256(raw).hexdigest(), off


def merge(store_bars: Dict[int, List[float]], v307: Dict[int, List[float]], tick: float) -> Dict[str, Any]:
    """Merge V307 into the store in place (V307 wins). Returns parity / gap info."""
    tol = max(abs(tick) * 1.01, 1e-12)
    overlap = mism = 0
    for t, b in v307.items():
        if t in store_bars:
            overlap += 1
            if any(abs(x - y) > tol for x, y in zip(store_bars[t], b)):
                mism += 1
    gap = bool(v307) and bool(store_bars) and max(store_bars) < min(v307) and \
        (min(v307) - max(store_bars)) > 4 * DAY
    store_bars.update(v307)
    return {"overlap": overlap, "mismatch": mism, "v307_bars": len(v307), "gap": gap}


def contiguous_ok(h4: Sequence[Bar], n: int = DON_N + 2) -> bool:
    """No hole > 4 days (weekend/holiday ok) in the last n bars."""
    tail = h4[-n:]
    return all(b[0] - a[0] <= 4 * DAY for a, b in zip(tail, tail[1:]))


# ------------------------------------------------------------------ candidates
def _data_root() -> Path:
    return Path(os.environ.get("ABUTRON_DATA_ROOT") or os.environ.get("ABUTRON_FP_DATA_ROOT") or ".")


def _append_jsonl(p: Path, rec: Dict[str, Any]) -> None:
    try:
        if p.exists() and p.stat().st_size > 20_000_000:
            os.replace(p, p.with_suffix(".jsonl.1"))
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, default=str) + "\n")
    except Exception:  # noqa: BLE001 - logging never breaks the pass
        pass


def trend_candidates(adapter: Any, native_specs: Dict[str, Dict[str, Any]], *,
                     data_root: Optional[str] = None, now: Optional[float] = None) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Return (candidates, info). One decision per closed H4 bar per symbol."""
    now = time.time() if now is None else float(now)
    root = Path(data_root) if data_root else _data_root()
    store_dir = os.environ.get("ABUTRON_TF_BARSTORE", "").strip()
    max_age = int(os.environ.get("ABUTRON_TF_MAX_SIGNAL_AGE_S", "1800") or 1800)
    info: Dict[str, Any] = {"strategy": STRATEGY, "mode": mode(), "symbols": {}}
    if not store_dir:
        info["error"] = "TF_BARSTORE_UNSET"
        return [], info
    store = BarStore(store_dir)
    text, sha, off = read_v307(adapter)
    now_server = int(now) + off
    syms = sorted(native_specs)
    v307 = parse_v307_h4(text, syms, now_server)
    state_p = root / "trend-h4-state.json"
    try:
        state = json.loads(state_p.read_text())
    except Exception:  # noqa: BLE001 - first run
        state = {"schema": SCHEMA, "last_decided": {}}
    last_decided = state.setdefault("last_decided", {})
    cands: List[Dict[str, Any]] = []
    for sym in syms:
        spec = native_specs.get(sym) or {}
        si: Dict[str, Any] = {}
        info["symbols"][sym] = si
        try:
            bars = store.load(sym)
        except Exception as exc:  # noqa: BLE001
            si["decision"] = "FAIL_CLOSED_STORE_" + type(exc).__name__
            continue
        try:
            tick = float(spec.get("tick_size") or 0.0)
        except (TypeError, ValueError):
            tick = 0.0
        m = merge(bars, v307.get(sym, {}), tick)
        si.update(parity=m)
        h4 = [(t, *bars[t]) for t in sorted(bars) if t + H4 <= now_server]
        if not h4:
            si["decision"] = "FAIL_CLOSED_NO_BARS"
            continue
        if v307.get(sym):
            try:
                store.save(sym, bars, "V307")
            except Exception as exc:  # noqa: BLE001
                si["store_save_error"] = type(exc).__name__
        last_t = h4[-1][0]
        si["last_bar_open_server"] = last_t
        if str(last_decided.get(sym, "")) and int(last_decided[sym]) >= last_t:
            si["decision"] = "ALREADY_DECIDED"
            continue
        age = now_server - (last_t + H4)
        d1 = d1_closes_from_h4(h4, last_t + H4)
        feat = features(h4, d1)
        rec = {"schema": SCHEMA, "ts_utc": dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(),
               "symbol": sym, "mode": mode(), "bar_open_server": last_t,
               "bar_open_utc": dt.datetime.fromtimestamp(last_t - off, dt.timezone.utc).isoformat(),
               "bar_close_age_s": age, "v307_sha256": sha, "parity": m, **feat}
        if m["gap"] or not contiguous_ok(h4):
            rec["decision"] = si["decision"] = "FAIL_CLOSED_STORE_GAP"
        elif m["v307_bars"] and m["mismatch"] > 2:
            rec["decision"] = si["decision"] = "FAIL_CLOSED_V307_PARITY"
        elif len(h4) < DON_N + 2 or len(d1) < SMA_N:
            rec["decision"] = si["decision"] = "FAIL_CLOSED_INSUFFICIENT_BARS"
        elif age > max_age:
            rec["decision"] = si["decision"] = "STALE_BAR_SKIPPED"
            last_decided[sym] = last_t
        else:
            last_decided[sym] = last_t
            s = signal(h4, d1)
            if s is None:
                rec["decision"] = si["decision"] = "NO_SIGNAL"
            else:
                direction = "BUY" if s["side"] > 0 else "SELL"
                try:
                    price = float(spec["ask"] if direction == "BUY" else spec["bid"])
                    if not (math.isfinite(price) and price > 0):
                        raise ValueError
                except (KeyError, TypeError, ValueError):
                    rec["decision"] = si["decision"] = "FAIL_CLOSED_NO_QUOTE"
                    del last_decided[sym]
                    _append_jsonl(root / "trend-h4-decisions.jsonl", rec)
                    continue
                dist = s["stop_dist"]
                sgn = 1.0 if direction == "BUY" else -1.0
                cid = uuid.uuid4().hex
                bar_iso = dt.datetime.fromtimestamp(last_t - off, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                cand = {
                    "symbol": sym, "direction": direction, "conviction": 1.0,
                    "reason_code": "TREND_H4_V6_BREAKOUT", "candidate_id": cid,
                    "timeframe": "H4", "bar_open": bar_iso, "price": price,
                    "stop_loss": price - sgn * dist, "take_profit": price + sgn * RR * dist,
                    "model_quantity_raw": 0.0, "risk_fraction": 1.0, "regime": "TREND_H4",
                    "agent_votes": {"signal_source": STRATEGY, "intent": direction,
                                    "confidence": 1.0, "gate_reason": "H4_DONCHIAN120_FIRST_CLOSE+D1_SMA200",
                                    "reasoning_backend": "rules",
                                    "trace": [{k: feat.get(k) for k in ("close", "hi120", "lo120", "sma200_d1", "atr20_h4", "n_h4", "n_d1")}]},
                    "native_market_source_sha256": sha, "closed_bar_source_hash": "",
                    "strategy": STRATEGY, "rr": RR, "stop_dist": dist, "atr20_h4": s["atr"],
                    "tf_mode": mode(),
                }
                cands.append(cand)
                rec.update(decision="SIGNAL_" + direction, candidate_id=cid, price=price,
                           stop_dist=dist, stop_loss=cand["stop_loss"], take_profit=cand["take_profit"])
                si["decision"] = rec["decision"]
        _append_jsonl(root / "trend-h4-decisions.jsonl", rec)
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
