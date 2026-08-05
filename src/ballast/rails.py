"""Hard rails — every limit that protects the accounts lives here, in pure code.

No I/O, no network, no model judgment. The planner's output is never shown
(Phase 1) or executed (Phase 2) without passing through check_plan(). Limits
come from config/rails.toml; broker-sourced numbers are documented there and
in CLAUDE.md (rules snapshot 2026-06-12).
"""

from __future__ import annotations

import datetime as dt
import math
from zoneinfo import ZoneInfo

from .models import POINT_VALUE, AccountState, TradePlan, Verdict


def _veto(account_id: str, reason: str) -> Verdict:
    return Verdict(account_id=account_id, status="vetoed", contracts=0, notes=[reason])


def loss_so_far(account: AccountState) -> float:
    return max(0.0, -account.realized_today)


def check_plan(
    plan: TradePlan,
    account: AccountState,
    rails: dict,
    now: dt.datetime | None = None,
    kill_switch: bool = False,
) -> Verdict:
    """Validate a plan against one account. Returns ok / clamped / vetoed.

    Checks are ordered cheapest-to-richest; the first hard failure vetoes.
    Sizing violations clamp downward rather than veto, with the binding
    constraint named in the verdict notes.
    """
    g = rails["global"]
    k = rails[account.kind]
    tz = ZoneInfo(g["timezone"])
    if now is None:
        now = dt.datetime.now(tz)
    else:
        now = now.astimezone(tz)

    if kill_switch:
        return _veto(account.id, "kill switch engaged")
    if plan.no_trade:
        return _veto(account.id, "planner declared no-trade")
    if not account.active:
        return _veto(account.id, "account inactive")
    if account.kind == "direct" and account.payout_pending:
        return _veto(account.id, "payout pending — frozen (a dip below the goal can void the request)")
    if plan.instrument not in g["instruments"]:
        return _veto(account.id, f"instrument {plan.instrument} not allowed")
    if plan.direction not in ("long", "short"):
        return _veto(account.id, f"bad direction {plan.direction!r}")
    if plan.entry_low > plan.entry_high:
        return _veto(account.id, "entry zone inverted")

    if plan.direction == "long":
        good_sides = plan.stop < plan.entry_low and plan.target > plan.entry_high
    else:
        good_sides = plan.stop > plan.entry_high and plan.target < plan.entry_low
    if not good_sides:
        return _veto(account.id, "stop/target on wrong side of entry zone")

    if plan.valid_until > g["flat_by"]:
        return _veto(account.id, f"plan validity runs past forced-flat {g['flat_by']} ET")
    if now.strftime("%H:%M") > g["entry_cutoff"]:
        return _veto(account.id, f"past entry cutoff {g['entry_cutoff']} ET")

    if account.open_direction and account.open_direction != plan.direction:
        return _veto(account.id, "opposes an open position — hedging is banned")
    if account.trades_today >= g["max_trades_per_day"]:
        return _veto(account.id, f"max {g['max_trades_per_day']} trades/day reached")
    if account.realized_today >= k["daily_profit_stop"]:
        return _veto(account.id, "daily profit stop reached — protect consistency")

    remaining_loss = k["daily_loss_stop"] - loss_so_far(account)
    if "hard_dll" in k:
        remaining_loss = min(remaining_loss, k["hard_dll"] - loss_so_far(account))
    if remaining_loss <= 0:
        return _veto(account.id, "daily loss stop hit")

    risk_pts = plan.risk_points()
    if risk_pts <= 0:
        return _veto(account.id, "no stop distance")
    risk_per_contract = risk_pts * POINT_VALUE[plan.instrument]

    mll_headroom = account.balance - (account.mll + g["mll_buffer"])
    if mll_headroom <= 0:
        return _veto(account.id, "no headroom above MLL buffer")

    caps = {
        "proposed size": plan.contracts,
        "per-trade contract cap": g["per_trade_max_contracts"],
        "the prop firm 40-micro cap": g["broker_max_contracts"],
        "per-trade risk cap": math.floor(k["per_trade_risk_max"] / risk_per_contract),
        "remaining daily loss budget": math.floor(remaining_loss / risk_per_contract),
        "MLL headroom": math.floor(mll_headroom / risk_per_contract),
    }
    allowed = min(caps.values())
    if allowed <= 0:
        binding = min(caps, key=caps.get)
        return _veto(account.id, f"stop too wide for {binding} (risk ${risk_per_contract:.0f}/contract)")

    if allowed < plan.contracts:
        binding = [name for name, v in caps.items() if v == allowed and name != "proposed size"]
        return Verdict(
            account_id=account.id, status="clamped", contracts=allowed,
            notes=[f"size {plan.contracts} -> {allowed} (binding: {', '.join(binding)})"],
        )
    return Verdict(account_id=account.id, status="ok", contracts=plan.contracts)


def daily_brief(account: AccountState, rails: dict) -> dict:
    """Per-account budget summary — feeds the planner prompt and `status`."""
    k = rails[account.kind]
    g = rails["global"]
    remaining_loss = k["daily_loss_stop"] - loss_so_far(account)
    if "hard_dll" in k:
        remaining_loss = min(remaining_loss, k["hard_dll"] - loss_so_far(account))
    return {
        "account": account.id,
        "kind": account.kind,
        "profit_progress": f"{account.profit_total:.0f}/{account.profit_target:.0f}",
        "remaining_profit_today": max(0.0, k["daily_profit_stop"] - account.realized_today),
        "remaining_loss_today": max(0.0, remaining_loss),
        "mll_headroom": account.balance - (account.mll + g["mll_buffer"]),
        "trades_left_today": max(0, g["max_trades_per_day"] - account.trades_today),
    }
