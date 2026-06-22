"""Scores a plan against what the market actually did — mechanically, conservatively.

Assumptions (all bias the score AGAINST the plan, so good numbers are earned):
- Fill at the worst edge of the entry zone (farthest from target).
- If stop and target are both touched within the same 1-minute bar, count the stop.
- Anything still open at the end of validity exits at that bar's close.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from .data.base import Bar
from .models import TradePlan

_ET = ZoneInfo("America/New_York")


@dataclass
class Score:
    triggered: bool
    outcome: str  # "target" | "stop" | "flat_close" | "no_fill"
    entry: float | None = None
    exit: float | None = None
    r_multiple: float | None = None
    mae: float | None = None  # worst adverse excursion, in R
    mfe: float | None = None  # best favorable excursion, in R


def _in_window(bar: Bar, plan: TradePlan) -> bool:
    hhmm = dt.datetime.fromtimestamp(bar.ts, _ET).strftime("%H:%M")
    return plan.valid_from <= hhmm <= plan.valid_until


def score_plan(plan: TradePlan, bars: list[Bar]) -> Score:
    window = [b for b in bars if _in_window(b, plan)]
    if plan.no_trade or not window:
        return Score(triggered=False, outcome="no_fill")

    sign = 1.0 if plan.direction == "long" else -1.0
    entry_px = plan.entry_high if plan.direction == "long" else plan.entry_low
    risk = abs(entry_px - plan.stop)

    entered_at = None
    for i, b in enumerate(window):
        if b.low <= plan.entry_high and b.high >= plan.entry_low:
            entered_at = i
            break
    if entered_at is None:
        return Score(triggered=False, outcome="no_fill")

    mae = mfe = 0.0
    for b in window[entered_at:]:
        mae = min(mae, sign * (b.low if sign > 0 else b.high) - sign * entry_px)
        mfe = max(mfe, sign * (b.high if sign > 0 else b.low) - sign * entry_px)
        stopped = b.low <= plan.stop if sign > 0 else b.high >= plan.stop
        targeted = b.high >= plan.target if sign > 0 else b.low <= plan.target
        if stopped:  # conservative: stop wins ties within a bar
            return Score(True, "stop", entry_px, plan.stop, -1.0, mae / risk, mfe / risk)
        if targeted:
            r = sign * (plan.target - entry_px) / risk
            return Score(True, "target", entry_px, plan.target, r, mae / risk, mfe / risk)

    last = window[-1].close
    r = sign * (last - entry_px) / risk
    return Score(True, "flat_close", entry_px, last, r, mae / risk, mfe / risk)
