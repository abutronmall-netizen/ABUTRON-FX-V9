"""Gemma LLM advisory layer (optional, advisory-only).

Gemma provides narrative context and a confidence overlay for the APEX
decision journal. It is explicitly NOT on the order path: the blueprint's
signal-only bridge keeps LLM paths out of production decision authority.
A Gemma outage, refusal, or low-confidence answer degrades to NO_ADVISORY
and changes nothing about execution.
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

import requests

from ..config import (GEMMA_ENABLED, GEMMA_BASE_URL, GEMMA_MODEL,
                      GEMMA_TIMEOUT_S, GEMMA_MAX_RETRIES)


def _score_cache_key(context: Dict[str, Any]) -> Optional[str]:
    """Build a stable cache key from the compact score context.

    Only the fields that affect the Gemma output are hashed; volatile
    fields (bar counts, raw close arrays) are summarised so that
    consecutive ticks with minor data additions still hit the cache.
    Returns None if the context lacks a symbol (non-cacheable).
    """
    sym = str(context.get("symbol", ""))
    if not sym:
        return None
    parts = [
        sym,
        str(context.get("bars", 0)),
        str(context.get("last_close", 0.0)),
        str(list(context.get("recent_closes", []))[-5:]),
        str(context.get("regime_counts", {})),
    ]
    raw = "|".join(parts)
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


@dataclass
class GemmaAdvisory:
    available: bool
    signal: str               # 'BUY' | 'SELL' | 'NEUTRAL' | 'NO_ADVISORY'
    confidence: float         # 0..1
    narrative: str
    model: str
    latency_ms: float = 0.0
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"available": self.available, "signal": self.signal,
                "confidence": self.confidence, "narrative": self.narrative,
                "model": self.model, "latency_ms": self.latency_ms,
                "reason": self.reason}


SYSTEM_PROMPT = (
    "You are the Gemma advisory layer of APEX, a FX/CFD trading decision "
    "engine. You receive closed-candle market context, order-flow and "
    "footprint features, and the deterministic agents' opinions. You do NOT "
    "place orders. Respond with a JSON object: "
    '{"signal":"BUY|SELL|NEUTRAL","confidence":0.0-1.0,"narrative":"2-4 sentence rationale"}. '
    "Never invent broker state. If evidence is contradictory, say NEUTRAL "
    "with low confidence."
)


class GemmaAdvisor:
    def __init__(self, base_url: str = GEMMA_BASE_URL,
                 model: str = GEMMA_MODEL,
                 enabled: bool = GEMMA_ENABLED,
                 timeout: float = GEMMA_TIMEOUT_S,
                 max_retries: int = GEMMA_MAX_RETRIES):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.enabled = enabled
        self.timeout = timeout
        self.max_retries = max_retries

    def is_configured(self) -> bool:
        return self.enabled and bool(self.base_url)

    def advise(self, context: Dict[str, Any]) -> GemmaAdvisory:
        if not self.is_configured():
            return GemmaAdvisory(False, "NO_ADVISORY", 0.0,
                                 "Gemma advisory disabled or not configured.",
                                 self.model, reason="GEMMA_DISABLED")
        user_prompt = self._render_prompt(context)
        payload = {
            "model": self.model,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                         {"role": "user", "content": user_prompt}],
            "temperature": 0.2,
            "max_tokens": 300,
        }
        for attempt in range(self.max_retries + 1):
            try:
                import time
                t0 = time.time()
                r = requests.post(f"{self.base_url}/chat/completions",
                                  json=payload, timeout=self.timeout,
                                  headers={"Content-Type": "application/json"})
                latency = (time.time() - t0) * 1000.0
                if r.status_code != 200:
                    if attempt < self.max_retries:
                        continue
                    return GemmaAdvisory(False, "NO_ADVISORY", 0.0,
                                         "Gemma gateway error.",
                                         self.model, latency_ms=latency,
                                         reason=f"GEMMA_HTTP_{r.status_code}")
                content = r.json()["choices"][0]["message"]["content"]
                parsed = self._parse(content)
                return GemmaAdvisory(
                    True, parsed["signal"], parsed["confidence"],
                    parsed["narrative"], self.model, latency_ms=latency)
            except (requests.RequestException, KeyError, ValueError,
                    json.JSONDecodeError) as e:
                if attempt < self.max_retries:
                    continue
                return GemmaAdvisory(False, "NO_ADVISORY", 0.0,
                                     "Gemma unavailable.", self.model,
                                     reason=f"GEMMA_ERROR:{type(e).__name__}")
        return GemmaAdvisory(False, "NO_ADVISORY", 0.0,
                             "Gemma unavailable after retries.", self.model,
                             reason="GEMMA_RETRIES_EXHAUSTED")

    def _render_prompt(self, ctx: Dict[str, Any]) -> str:
        opinions = ctx.get("opinions", [])
        regime = ctx.get("regime", "")
        of = ctx.get("orderflow", {})
        fp = ctx.get("footprint", {})
        return json.dumps({
            "symbol": ctx.get("symbol"),
            "regime": regime,
            "agent_opinions": [
                {"agent": o.get("agent"), "direction": o.get("direction"),
                 "conviction": o.get("conviction"),
                 "reasons": o.get("reasons", [])}
                for o in opinions
            ],
            "orderflow": {k: v for k, v in of.items() if k in
                          ("delta", "imbalance", "buy_ratio",
                           "absorption_bias")},
            "footprint": {k: v for k, v in fp.items() if k in
                          ("poc_price", "value_area_low", "value_area_high",
                           "va_imbalance")},
            "timeframe_alignment": ctx.get("alignment", "aligned"),
        }, indent=2)

    @staticmethod
    def _parse(content: str) -> Dict[str, Any]:
        # Extract the first JSON object from the model's response.
        start = content.find("{")
        end = content.rfind("}")
        if start == -1 or end == -1:
            raise ValueError("no JSON in Gemma response")
        obj = json.loads(content[start:end + 1])
        signal = str(obj.get("signal", "NEUTRAL")).upper()
        if signal not in ("BUY", "SELL", "NEUTRAL"):
            signal = "NEUTRAL"
        confidence = float(obj.get("confidence", 0.0))
        confidence = max(0.0, min(1.0, confidence))
        narrative = str(obj.get("narrative", ""))
        return {"signal": signal, "confidence": confidence,
                "narrative": narrative}


SCORE_SYSTEM_PROMPT = (
    "You are Gemma, scoring four trading-agent feature channels for a "
    "closed-candle FX/CFD model. You do not place orders. Use only the "
    "provided candle summary and deterministic score magnitudes. Return one "
    "JSON object and nothing else: "
    '{"weights":{"trend":0.5-1.5,"meanrev":0.5-1.5,"breakout":0.5-1.5,'
    '"carry":0.5-1.5},"scores":{"trend":-1..1,"meanrev":-1..1,'
    '"breakout":-1..1,"carry":-1..1},"reason":"short"}. '
    "Weights adjust trust in the deterministic channels; scores are bounded "
    "market-direction biases. If evidence is weak, use weights near 1.0 and "
    "scores near 0.0."
)


class GemmaScoreAdvisor:
    """Optional Gemma link that produces agent-score trust weights offline.

    The training pipeline calls this once per symbol window, not once per
    bar: deterministic APEX-style agents produce the causal per-bar shape,
    while Gemma supplies bounded per-channel trust/bias. If the gateway is
    disabled or fails, the caller keeps deterministic scores and records
    ``deterministic_apex`` provenance. Gemma is never on the order path.

    Results are cached with a short TTL (60 s) keyed by the compact
    context signature so that repeated ``build_signal_bundle`` calls for
    the same symbol window within a tick do not re-issue an HTTP request.
    This keeps the decision path non-blocking in practice: the worst-case
    cost is one cached lookup, not a 20-second HTTP round-trip.
    """

    _CACHE_TTL_S = 60.0

    def __init__(self, base_url: str = GEMMA_BASE_URL,
                 model: str = GEMMA_MODEL, enabled: bool = GEMMA_ENABLED,
                 timeout: float = GEMMA_TIMEOUT_S,
                 max_retries: int = GEMMA_MAX_RETRIES):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.enabled = enabled
        self.timeout = timeout
        self.max_retries = max_retries
        self._cache: Dict[str, tuple] = {}
        self._cache_lock = threading.Lock()

    def is_configured(self) -> bool:
        return self.enabled and bool(self.base_url)

    def score_window(self, context: Dict[str, Any]) -> Dict[str, Any]:
        fallback = {
            "source": "deterministic_apex", "model": self.model,
            "reason": "GEMMA_DISABLED",
            "weights": {k: 1.0 for k in
                        ("trend", "meanrev", "breakout", "carry")},
            "scores": {k: 0.0 for k in
                       ("trend", "meanrev", "breakout", "carry")},
        }
        if not self.is_configured():
            return fallback

        # Check cache first — avoids repeated HTTP calls for the same
        # symbol window within the TTL.
        cache_key = _score_cache_key(context)
        if cache_key is not None:
            with self._cache_lock:
                cached = self._cache.get(cache_key)
                if cached is not None:
                    ts, result = cached
                    if time.time() - ts < self._CACHE_TTL_S:
                        return result
        else:
            cache_key = ""  # non-cacheable context (e.g. missing symbol)
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SCORE_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(context, default=str)},
            ],
            "temperature": 0.1,
            "max_tokens": 240,
        }
        for attempt in range(self.max_retries + 1):
            try:
                r = requests.post(f"{self.base_url}/chat/completions",
                                  json=payload, timeout=self.timeout,
                                  headers={"Content-Type": "application/json"})
                if r.status_code != 200:
                    if attempt < self.max_retries:
                        continue
                    return self._store_result(
                        cache_key, {**fallback,
                                    "reason": f"GEMMA_HTTP_{r.status_code}"})
                content = r.json()["choices"][0]["message"]["content"]
                parsed = self._parse_scores(content)
                result = {"source": "gemma_gateway", "model": self.model,
                          "reason": str(parsed.get("reason", "OK")),
                          "weights": parsed["weights"],
                          "scores": parsed["scores"]}
                return self._store_result(cache_key, result)
            except (requests.RequestException, KeyError, ValueError,
                    json.JSONDecodeError, TypeError) as exc:
                if attempt < self.max_retries:
                    continue
                return self._store_result(
                    cache_key, {**fallback,
                                "reason": f"GEMMA_ERROR:{type(exc).__name__}"})
        return self._store_result(cache_key, {**fallback,
                                             "reason": "GEMMA_RETRIES_EXHAUSTED"})

    def _store_result(self, cache_key: str,
                      result: Dict[str, Any]) -> Dict[str, Any]:
        """Store a result in the TTL cache and return it."""
        if cache_key:
            with self._cache_lock:
                self._cache[cache_key] = (time.time(), result)
        return result

    @staticmethod
    def _bounded(value: Any, lo: float, hi: float, default: float) -> float:
        try:
            v = float(value)
        except (TypeError, ValueError):
            v = default
        if not math.isfinite(v):
            v = default
        return float(max(lo, min(hi, v)))

    @classmethod
    def _parse_scores(cls, content: str) -> Dict[str, Any]:
        start, end = content.find("{"), content.rfind("}")
        if start < 0 or end < start:
            raise ValueError("no JSON in Gemma score response")
        obj = json.loads(content[start:end + 1])
        raw_w = obj.get("weights", {}) or {}
        raw_s = obj.get("scores", {}) or {}
        keys = ("trend", "meanrev", "breakout", "carry")
        return {
            "weights": {k: cls._bounded(raw_w.get(k, 1.0), 0.5, 1.5, 1.0)
                        for k in keys},
            "scores": {k: cls._bounded(raw_s.get(k, 0.0), -1.0, 1.0, 0.0)
                       for k in keys},
            "reason": str(obj.get("reason", ""))[:160],
        }


gemma_advisor = GemmaAdvisor()
gemma_score_advisor = GemmaScoreAdvisor()
