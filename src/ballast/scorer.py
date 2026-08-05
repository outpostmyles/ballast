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
    closest_approach: float | None = None  # no_fill only: how near price came to the
    #   entry band inside the window, in points — the fill-rate counterfactual
    cf_immediacy_r: float | None = None  # shadow policy (see counterfactuals())
    cf_nostop_r: float | None = None     # shadow policy, DIAGNOSTIC ONLY
    cf_fixed_075_r: float | None = None  # actual fill exited at a 0.75R fixed target
    cf_fixed_100_r: float | None = None  # actual fill exited at a 1.0R fixed target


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
        # counterfactual: the nearest any in-window bar came to the entry band —
        # distinguishes "band missed by a tick" from "band was never in play"
        gap = min(
            (b.low - plan.entry_high) if b.low > plan.entry_high
            else (plan.entry_low - b.high)
            for b in window
        )
        return Score(triggered=False, outcome="no_fill",
                     closest_approach=round(gap, 2))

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


def no_trade_profile(slot: str, bars: list[Bar], atr: float | None) -> dict | None:
    """Opportunity profile of a DECLINED slot — what the session actually offered
    (realized range, open-to-close drift; in ATRs when the plan's brief carried
    one). No fake P&L: with no direction there is nothing honest to grade. Pure
    bar math, surfaced ONLY in the weekly reflection, n-gated like everything
    else. Premarket declines are measured over the full RTH day; midday declines
    over the afternoon they passed on."""
    start = "12:30" if slot == "midday" else "09:30"
    window = [b for b in bars
              if start <= dt.datetime.fromtimestamp(b.ts, _ET).strftime("%H:%M") <= "15:55"]
    if not window:
        return None
    hi = max(b.high for b in window)
    lo = min(b.low for b in window)
    drift = window[-1].close - window[0].open
    prof = {"range_pts": round(hi - lo, 2), "drift_pts": round(drift, 2)}
    if atr:
        prof["range_atr"] = round((hi - lo) / atr, 2)
        prof["drift_atr"] = round(drift / atr, 2)
    return prof


def stale_at_window_open(plan: TradePlan, bars: list[Bar]) -> bool:
    """The freshness guard (adopted 2026-07-07, human-gated): a plan quoted
    premarket is dead on arrival if the tape has already MET ITS TARGET when the
    entry window opens — the desk would be bidding for a retrace to a move that
    has finished. Judged on the FIRST in-window print only; drifting past the
    target later does not void (the band may still fill first). Config-gated by
    [plan] void_if_target_met_at_window_open in settings.toml."""
    window = [b for b in bars if _in_window(b, plan)]
    if plan.no_trade or not window:
        return False
    first_print = window[0].open
    return (first_print >= plan.target if plan.direction == "long"
            else first_print <= plan.target)


def counterfactuals(plan: TradePlan, bars: list[Bar]) -> dict:
    """The FROZEN canonical shadow policies (defined 2026-07-07 — one scorer-
    integrated implementation so ad-hoc replays can never silently disagree
    again). Computed for every live plan, surfaced ONLY in the weekly reflection:

    - cf_immediacy_r: enter at the first in-window bar's OPEN, keep the plan's
      stop/target DISTANCES, replay under the house rules (stop wins ties),
      flat at window end. Prices "what if we joined instead of waiting".
    - cf_nostop_r: the plan's ACTUAL fill held with no stop and no target to the
      window-end close. DIAGNOSTIC ONLY: a stopless policy violates the
      rail-safety identity and can never be adopted — it exists to price what
      the stop costs. None when the plan never filled.
    """
    out = {"cf_immediacy_r": None, "cf_nostop_r": None}
    window = [b for b in bars if _in_window(b, plan)]
    risk = plan.risk_points()
    if plan.no_trade or not window or risk <= 0:
        return out

    sign = 1.0 if plan.direction == "long" else -1.0
    entry = window[0].open
    stop = entry - sign * risk
    target = entry + sign * plan.reward_points()
    r = None
    for b in window:
        stopped = b.low <= stop if sign > 0 else b.high >= stop
        targeted = b.high >= target if sign > 0 else b.low <= target
        if stopped:  # same conservative tie-break as the house scorer
            r = -1.0
            break
        if targeted:
            r = sign * (target - entry) / risk
            break
    if r is None:
        r = sign * (window[-1].close - entry) / risk
    out["cf_immediacy_r"] = round(r, 4)

    s = score_plan(plan, bars)
    if s.triggered:
        out["cf_nostop_r"] = round(sign * (window[-1].close - s.entry) / risk, 4)
    out["cf_fixed_075_r"] = _fixed_target_r(plan, bars, 0.75)
    out["cf_fixed_100_r"] = _fixed_target_r(plan, bars, 1.0)
    return out


def _fixed_target_r(plan: TradePlan, bars: list[Bar], target_r: float) -> float | None:
    """Read-only exit counterfactual (H-EXIT's deciding metric, frozen 2026-07-27):
    the plan's ACTUAL fill, but exited at a fixed `target_r` multiple of risk instead
    of the next-level target. Replays the 1m bars under the house stop-wins-ties rule
    — NOT a threshold on stored MFE, because MFE >= target_r does not guarantee a
    limit fills before an intrabar stop fires. None when the plan never filled."""
    window = [b for b in bars if _in_window(b, plan)]
    if plan.no_trade or not window:
        return None
    sign = 1.0 if plan.direction == "long" else -1.0
    entry_px = plan.entry_high if plan.direction == "long" else plan.entry_low
    risk = abs(entry_px - plan.stop)
    if risk <= 0:
        return None
    entered_at = next((i for i, b in enumerate(window)
                       if b.low <= plan.entry_high and b.high >= plan.entry_low), None)
    if entered_at is None:
        return None
    target = entry_px + sign * target_r * risk
    for b in window[entered_at:]:
        stopped = b.low <= plan.stop if sign > 0 else b.high >= plan.stop
        targeted = b.high >= target if sign > 0 else b.low <= target
        if stopped:  # stop wins ties, exactly like score_plan
            return -1.0
        if targeted:
            return round(target_r, 4)
    return round(sign * (window[-1].close - entry_px) / risk, 4)
