"""OrchestratorAgent — the *think* stage of the agentic cycle.

Calls the pluggable reasoning backend to synthesise a decision intent
from the signal + context, then builds a concrete ``AgentAction``. The
reasoning layer decides *what* to do; this agent translates that into a
gate-able action. It never executes — execution is the ExecutionAgent's
job, and only after the RiskAgent approves.
"""
from __future__ import annotations

import math
import os
from typing import Any, Dict, Optional

from ..base import Agent
from ..interfaces import (
    AgentAction,
    AgentContext,
    AgentDecision,
    AgentResult,
    AgentRole,
    Direction,
    Signal,
    Verdict,
)
from ..reasoning import ReasoningBackend



_DEFAULT_FX_MAJORS = (
    "EURUSD.r", "GBPUSD.r", "AUDUSD.r", "NZDUSD.r", "USDJPY.r", "USDCHF.r",
    "EURUSD", "GBPUSD", "AUDUSD", "NZDUSD", "USDJPY", "USDCHF",
)


def _is_fx_major(symbol: str) -> bool:
    raw = (os.environ.get("ABUTRON_FX_SYMBOLS") or "").strip()
    names = tuple(s.strip() for s in raw.split(",") if s.strip()) or _DEFAULT_FX_MAJORS
    return str(symbol or "") in names


def _fx_pip_size(symbol: str, tick: float, point=None) -> float:
    """Standard FX pip: 0.01 for JPY pairs, 0.0001 otherwise."""
    name = str(symbol or "").replace(".r", "").upper()
    if name.endswith("JPY"):
        return 0.01
    if point:
        try:
            pt = float(point)
            if pt > 0:
                return 0.01 if name.endswith("JPY") else (0.0001 if pt <= 0.0001 else pt)
        except (TypeError, ValueError):
            pass
    return 0.0001 if tick <= 0.0001 else max(tick, 0.0001)


class OrchestratorAgent(Agent):
    role = AgentRole.ORCHESTRATOR
    name = "orchestrator"

    def __init__(self, reasoning: ReasoningBackend) -> None:
        super().__init__()
        self.capability("reason", "synthesise decision intent from signal/context")
        self.capability("build_action", "translate intent into a gate-able action")
        self.reasoning = reasoning

    def act(self, context: AgentContext) -> AgentResult:
        signal = context.signal
        reasoning = self.reasoning.reason(context, signal)

        intent_direction = reasoning.get("signal", Direction.HOLD)
        confidence = float(reasoning.get("confidence", 0.0))

        # Only build a money action when the intent is a real direction
        # with enough confidence. Otherwise record a HOLD / no-action.
        action: Optional[AgentAction] = None
        if intent_direction is not Direction.HOLD and confidence > 0.0 and signal:
            action = self._build_action(context, signal, intent_direction,
                                        confidence)
        elif intent_direction is Direction.HOLD:
            # Explicit hold: a record-only action the gate passes through.
            action = AgentAction.new("record", context.symbol,
                                     Direction.HOLD,
                                     rationale=reasoning.get("narrative", "hold"))
            action.requires_gate = False

        context.extras["reasoning"] = reasoning
        context.extras["action"] = action
        return AgentResult(
            agent=self.name, role=self.role, ok=True,
            summary=f"intent={intent_direction.value} conf={confidence:.3f} "
                    f"backend={reasoning.get('backend', '?')}",
            data={"reasoning": reasoning,
                  "action": action.to_dict() if action else None},
        )

    def _build_action(self, context: AgentContext, signal: Signal,
                      direction: Direction, confidence: float) -> AgentAction:
        """Translate a reasoned intent into a concrete, gate-able action.

        Stop/target geometry is derived from the bar context. A real
        runtime would source ATR-based levels from the V9 geometry module;
        here we compute a conservative default so the action is complete
        and gate-able. The RiskAgent is the authority on whether it passes.
        """
        price = context.bar_close or context.extras.get("price", 0.0)
        if os.environ.get("ABUTRON_ATR_GEOMETRY", "0") == "1" and price > 0:
            return self._build_atr_action(context, signal, direction,
                                          confidence, float(price))
        # Conservative default geometry; the gate validates R:R.
        if direction is Direction.BUY:
            stop_loss = price * 0.999  # ~10 bp
            take_profit = price * 1.0015  # ~15 bp  -> R:R 1.5
        else:
            stop_loss = price * 1.001
            take_profit = price * 0.9985
        quantity = max(0.01, signal.position_size)
        return AgentAction.new(
            "submit_order", context.symbol, direction,
            quantity=quantity,
            stop_loss=round(stop_loss, 6),
            take_profit=round(take_profit, 6),
            price=round(price, 6),
            rationale=signal.brain_source + ":intent",
            payload={"stop_risk_usd": 0.0, "confidence": confidence,
                     "source": signal.brain_source},
        )

    @staticmethod
    def _atr14(context: AgentContext) -> float:
        h, l, c = list(context.highs), list(context.lows), list(context.closes)
        n = min(len(h), len(l), len(c))
        if n < 15:
            return 0.0
        h, l, c = h[-n:], l[-n:], c[-n:]
        trs = [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1]))
               for i in range(n - 14, n)]
        atr = sum(trs) / 14.0
        return atr if math.isfinite(atr) and atr > 0 else 0.0

    def _build_atr_action(self, context: AgentContext, signal: Signal,
                          direction: Direction, confidence: float,
                          price: float) -> AgentAction:
        """ATR-aware, tick-quantized geometry (owner-approved phase 6).

        SL distance = max(k * ATR14(M5), 2*spread + 2*tick), fallback 10 bp
        when the series is too short. Distances are rounded *up* to the
        broker tick and TP = rr * SL (rr >= 1.6) so the gate's R:R >= 1.5
        floor is met with margin after quantization. Downstream native
        sizing still applies broker stops/freeze/spread floors and the
        fail-closed minimum-lot risk check.
        """
        quote = context.extras.get("quote") or {}
        tick = float(quote.get("tick_size") or 0.0)
        if not (math.isfinite(tick) and tick > 0):
            tick = 1e-5 if price < 1000 else 0.01
        spread = float(quote.get("spread") or context.spread or 0.0)
        k = float(os.environ.get("ABUTRON_ATR_SL_MULT", "1.0") or 1.0)
        rr = max(1.6, float(os.environ.get("ABUTRON_ATR_RR", "2.0") or 2.0))
        atr = self._atr14(context)
        basis = "atr14_m5" if atr > 0 else "fallback_10bp"
        if _is_fx_major(context.symbol):
            k = float(os.environ.get("ABUTRON_ATR_SL_MULT_FX", "2.0") or 2.0)
        dist = k * atr if atr > 0 else price * 0.001
        dist = max(dist, 2.0 * max(spread, 0.0) + 2.0 * tick)
        # FX majors: never tighter than ~8 pips or 3x (spread + commission).
        if _is_fx_major(context.symbol):
            pip = _fx_pip_size(context.symbol, tick, quote.get("point"))
            min_pips = float(os.environ.get("ABUTRON_FX_MIN_STOP_PIPS", "8") or 8)
            cost_mult = float(os.environ.get("ABUTRON_FX_MIN_STOP_COST_MULT", "3") or 3)
            commission = float(quote.get("commission_price") or 0.0)
            dist = max(dist, min_pips * pip, cost_mult * (max(spread, 0.0) + max(commission, 0.0)))
            basis = basis + "+fx_floor"
        ticks_sl = max(1, math.ceil(dist / tick - 1e-9))
        ticks_tp = max(ticks_sl + 1, math.ceil(rr * ticks_sl - 1e-9))
        decimals = max(0, min(10, -int(math.floor(math.log10(tick) + 1e-9))))
        entry_ticks = round(price / tick)
        sign = 1 if direction is Direction.BUY else -1
        q = lambda t: round(t * tick, decimals)  # noqa: E731
        entry = q(entry_ticks)
        stop_loss = q(entry_ticks - sign * ticks_sl)
        take_profit = q(entry_ticks + sign * ticks_tp)
        risk = abs(entry - stop_loss)
        reward = abs(take_profit - entry)
        while risk > 0 and reward / risk < 1.5 + 1e-6:
            ticks_tp += 1
            take_profit = q(entry_ticks + sign * ticks_tp)
            reward = abs(take_profit - entry)
        quantity = max(0.01, signal.position_size)
        return AgentAction.new(
            "submit_order", context.symbol, direction,
            quantity=quantity,
            stop_loss=stop_loss,
            take_profit=take_profit,
            price=entry,
            rationale=signal.brain_source + ":intent",
            payload={"stop_risk_usd": 0.0, "confidence": confidence,
                     "source": signal.brain_source,
                     "geometry": basis, "atr14": round(atr, 8),
                     "tick_size": tick, "sl_ticks": ticks_sl,
                     "tp_ticks": ticks_tp,
                     "sl_mult": k,
                     "rr": round(reward / risk, 4) if risk > 0 else 0.0},
        )
