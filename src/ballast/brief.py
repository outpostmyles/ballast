"""Deterministic premarket brief: regime, volatility, level map, calendar.

Everything in this module is computed, never judged. The planner anchors its
judgment to these numbers, which makes every plan auditable ("which level is
the stop leaning on?") and lets the scorer attribute results to setup
features once history accumulates.
"""

from __future__ import annotations

import datetime as dt
import math

from .data.base import Bar


def atr(daily: list[Bar], n: int = 14) -> float | None:
    """Average true range over the last n completed sessions."""
    if len(daily) < n + 1:
        return None
    trs = []
    for prev, cur in zip(daily[-n - 1:-1], daily[-n:]):
        trs.append(max(cur.high - cur.low,
                       abs(cur.high - prev.close),
                       abs(cur.low - prev.close)))
    return round(sum(trs) / n, 2)


def third_friday(today: dt.date) -> dt.date:
    first = today.replace(day=1)
    offset = (4 - first.weekday()) % 7  # Friday = 4
    return first + dt.timedelta(days=offset + 14)


def calendar_view(today: dt.date, calendar_cfg: dict) -> dict:
    events = calendar_cfg.get("events", {})
    upcoming = []
    for i in range(1, 8):
        d = today + dt.timedelta(days=i)
        if str(d) in events:
            upcoming.append({"date": str(d), "event": events[str(d)]})
    return {
        "weekday": today.strftime("%A"),
        "today": events.get(str(today)),
        "is_opex": today == third_friday(today),
        "upcoming": upcoming,
    }


def build(completed_daily: list[Bar], overnight: dict | None, last_price: float,
          today: dt.date, calendar_cfg: dict | None = None,
          morning: dict | None = None) -> dict:
    """Assemble the brief from completed daily bars (today's partial excluded)."""
    if len(completed_daily) < 6:
        raise ValueError("not enough daily history for a brief")
    closes = [b.close for b in completed_daily]
    prior = completed_daily[-1]
    week = completed_daily[-5:]
    look = completed_daily[-20:]

    ma20 = round(sum(closes[-20:]) / min(len(closes), 20), 2)
    hi20 = max(b.high for b in look)
    lo20 = min(b.low for b in look)
    pos = (last_price - lo20) / (hi20 - lo20) if hi20 > lo20 else 0.5

    a = atr(completed_daily)
    gap = round(last_price - prior.close, 2)

    pivot = round((prior.high + prior.low + prior.close) / 3, 2)
    prange = prior.high - prior.low
    levels = {
        "prior_high": prior.high,
        "prior_low": prior.low,
        "prior_close": prior.close,
        "week_high": max(b.high for b in week),
        "week_low": min(b.low for b in week),
        "pivot": pivot,
        "pivot_r1": round(2 * pivot - prior.low, 2),
        "pivot_s1": round(2 * pivot - prior.high, 2),
        "pivot_r2": round(pivot + prange, 2),
        "pivot_s2": round(pivot - prange, 2),
        "round_below": math.floor(last_price / 25) * 25,
        "round_above": math.ceil(last_price / 25) * 25,
    }
    if overnight:
        levels["overnight_high"] = overnight["high"]
        levels["overnight_low"] = overnight["low"]
    if morning:  # today's RTH range so far — present on midday-slot briefs
        levels["morning_high"] = morning["high"]
        levels["morning_low"] = morning["low"]

    return {
        "date": str(today),
        "last_price": last_price,
        "delayed_data": True,
        "regime": {
            "price_vs_ma20": "above" if last_price >= ma20 else "below",
            "ma20": ma20,
            "five_day_change_pts": round(closes[-1] - closes[-6], 2),
            "range20_position_pct": round(100 * max(0.0, min(1.0, pos))),
            "twenty_day_high": hi20,
            "twenty_day_low": lo20,
        },
        "volatility": {
            "atr14_pts": a,
            "prior_day_range_pts": round(prange, 2),
            "prior_range_vs_atr": round(prange / a, 2) if a else None,
            "gap_from_prior_close_pts": gap,
            "gap_vs_atr": round(gap / a, 2) if a else None,
            "sane_stop_band_pts": [round(0.15 * a, 1), round(0.35 * a, 1)] if a else None,
        },
        "levels": sorted(
            ({"name": k, "price": round(float(v), 2),
              "dist_pts": round(float(v) - last_price, 2)} for k, v in levels.items()),
            key=lambda x: x["price"],
        ),
        "calendar": calendar_view(today, calendar_cfg or {}),
    }
