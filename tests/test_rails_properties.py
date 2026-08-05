"""Property-based proof of the rail-safety invariants — the money-protecting layer.

Stdlib only (a seeded `random.Random`, no Hypothesis dependency). Across thousands
of randomized account states and plans we PROVE the guarantees that check_plan
otherwise only documents in prose:

  1. SAFETY      — an allowed position's worst-case loss never exceeds ANY live
                   budget (MLL headroom above the buffer, remaining daily-loss
                   budget incl. the Direct hard DLL, and the per-trade risk cap),
                   and never exceeds the contract caps or the proposed size.
  2. MAXIMALITY  — when a trade is allowed, the size is the LARGEST that is still
                   safe; the clamp is never more conservative than necessary.
  3. VETO        — if no positive size is safe, the plan is vetoed, never allowed.
  4. MONOTONICITY— widening the stop, or degrading the account, never permits a
                   LARGER position (no perverse non-monotone sizing).

The budgets here are recomputed from the prop-firm RULES, independently of how
check_plan happens to compute them, so a refactor that (say) forgets the MLL
buffer, swaps floor for ceil, or drops a cap from the min() fails these tests.
Coverage assertions guarantee the generators actually exercise ok / clamped /
vetoed, so the suite can never pass vacuously.
"""

import datetime as dt
import math
import pathlib
import random
import sys
import tomllib
import unittest
from dataclasses import replace
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast.models import POINT_VALUE, AccountState, TradePlan
from ballast.rails import check_plan, loss_so_far

CONFIG = pathlib.Path(__file__).resolve().parents[1] / "config" / "rails.toml"
with open(CONFIG, "rb") as f:
    RAILS = tomllib.load(f)

ET = ZoneInfo("America/New_York")
MORNING = dt.datetime(2026, 6, 12, 10, 0, tzinfo=ET)  # well before the 14:30 entry cutoff
PV = POINT_VALUE["MES"]
EPS = 1e-6


# --- budgets recomputed from the prop-firm rules, NOT from check_plan internals ---

def _budgets(plan: TradePlan, acct: AccountState) -> dict:
    g, k = RAILS["global"], RAILS[acct.kind]
    rpc = plan.risk_points() * POINT_VALUE[plan.instrument]
    headroom = acct.balance - (acct.mll + g["mll_buffer"])
    rem_loss = k["daily_loss_stop"] - loss_so_far(acct)
    if "hard_dll" in k:
        rem_loss = min(rem_loss, k["hard_dll"] - loss_so_far(acct))
    return {"rpc": rpc, "headroom": headroom, "rem_loss": rem_loss,
            "risk_max": k["per_trade_risk_max"],
            "per_trade_cap": g["per_trade_max_contracts"],
            "broker_cap": g["broker_max_contracts"]}


def _max_safe_size(plan: TradePlan, acct: AccountState) -> int:
    """Largest contract count whose worst-case loss respects every budget and cap,
    capped by the proposed size. 0 means no safe trade exists."""
    b = _budgets(plan, acct)
    if b["rpc"] <= 0 or b["headroom"] <= 0 or b["rem_loss"] <= 0:
        return 0
    return min(plan.contracts, b["per_trade_cap"], b["broker_cap"],
               math.floor(b["risk_max"] / b["rpc"]),
               math.floor(b["rem_loss"] / b["rpc"]),
               math.floor(b["headroom"] / b["rpc"]))


def _allowed_size(plan: TradePlan, acct: AccountState) -> int:
    v = check_plan(plan, acct, RAILS, now=MORNING)
    return v.contracts if v.status in ("ok", "clamped") else 0


# --- generators -------------------------------------------------------------

def _gen_plan(rng: random.Random) -> TradePlan:
    """A plan that always passes every NON-sizing gate (MES, correct sides, valid
    time window). Stop distance ranges wide enough to drive both clamps and vetoes."""
    direction = rng.choice(["long", "short"])
    base = rng.uniform(5000, 7000)
    width = rng.uniform(0.25, 4.0)             # entry band width
    stop_dist = rng.uniform(1.0, 60.0)         # points -> risk/contract $5..$300+
    tgt_dist = rng.uniform(2.0, 90.0)
    if direction == "long":
        entry_low, entry_high = base, base + width
        stop, target = entry_low - stop_dist, entry_high + tgt_dist
    else:
        entry_low, entry_high = base, base + width
        stop, target = entry_high + stop_dist, entry_low - tgt_dist
    return TradePlan(
        date="2026-06-12", instrument="MES", direction=direction,
        entry_low=round(entry_low, 2), entry_high=round(entry_high, 2),
        stop=round(stop, 2), target=round(target, 2),
        contracts=rng.randint(1, 50), valid_from="09:30", valid_until="15:30",
        rationale="prop")


def _gen_account(rng: random.Random) -> AccountState:
    """Broad random account — MAY trip non-sizing gates (profit stop, loss stop,
    no headroom). Used where we only assert on the allowed outcomes."""
    kind = rng.choice(["flex_eval", "direct"])
    balance = rng.uniform(48000.0, 52000.0)
    mll = balance - rng.uniform(0.0, 3000.0)   # headroom (minus buffer) may go <= 0
    return AccountState(
        id="T", kind=kind, balance=round(balance, 2), mll=round(mll, 2),
        profit_total=rng.uniform(0, 2000), profit_target=3000.0,
        best_day=rng.uniform(0, 800), trading_days=rng.randint(1, 20),
        realized_today=round(rng.uniform(-1500, 1500), 2), trades_today=0,
        open_direction=None, payout_pending=False, active=True)


def _gen_gate_clear_account(rng: random.Random) -> AccountState:
    """Guaranteed to pass EVERY hard gate and reach the sizing logic, with headroom
    and remaining-loss budgets that range from tiny to ample (so both veto-by-size
    and allowed outcomes occur)."""
    kind = rng.choice(["flex_eval", "direct"])
    k = RAILS[kind]
    balance = rng.uniform(48000.0, 52000.0)
    headroom = rng.uniform(1.0, 2500.0)        # strictly > 0
    mll = balance - RAILS["global"]["mll_buffer"] - headroom
    loss_used = rng.uniform(0.0, k["daily_loss_stop"] - 1.0)   # keeps rem_loss > 0
    realized = -loss_used if rng.random() < 0.7 else rng.uniform(0, k["daily_profit_stop"] - 1.0)
    return AccountState(
        id="T", kind=kind, balance=round(balance, 2), mll=round(mll, 2),
        profit_total=500.0, profit_target=3000.0, best_day=100.0, trading_days=5,
        realized_today=round(realized, 2), trades_today=0, open_direction=None,
        payout_pending=False, active=True)


def _widen_stop(plan: TradePlan, extra: float) -> TradePlan:
    stop = plan.stop - extra if plan.direction == "long" else plan.stop + extra
    return replace(plan, stop=round(stop, 2))


# --- the properties ---------------------------------------------------------

class RailSafety(unittest.TestCase):

    def test_allowed_position_never_exceeds_any_budget(self):
        """SAFETY + MAXIMALITY: every allowed size respects all budgets/caps AND is
        exactly the largest safe size. The money guarantee."""
        rng = random.Random(20260612)
        seen = {"ok": 0, "clamped": 0, "vetoed": 0}
        for _ in range(8000):
            plan, acct = _gen_plan(rng), _gen_account(rng)
            v = check_plan(plan, acct, RAILS, now=MORNING)
            seen[v.status] += 1
            if v.status in ("ok", "clamped"):
                b = _budgets(plan, acct)
                worst = v.contracts * b["rpc"]
                self.assertGreaterEqual(v.contracts, 1)
                self.assertLessEqual(v.contracts, plan.contracts)
                self.assertLessEqual(worst, b["headroom"] + EPS, "worst-case loss breached MLL headroom")
                self.assertLessEqual(worst, b["rem_loss"] + EPS, "worst-case loss breached daily-loss budget")
                self.assertLessEqual(worst, b["risk_max"] + EPS, "worst-case loss breached per-trade risk cap")
                self.assertLessEqual(v.contracts, b["per_trade_cap"])
                self.assertLessEqual(v.contracts, b["broker_cap"])
                self.assertEqual(v.contracts, _max_safe_size(plan, acct),
                                 "clamp was not the maximal safe size")
        # the generator must genuinely exercise all three branches
        self.assertGreater(seen["ok"], 50, seen)
        self.assertGreater(seen["clamped"], 50, seen)
        self.assertGreater(seen["vetoed"], 50, seen)

    def test_unsafe_size_vetoed_safe_size_allowed(self):
        """VETO completeness, isolated from the hard gates: when every gate passes,
        the plan is allowed iff a safe size >= 1 exists, and vetoed otherwise."""
        rng = random.Random(7777)
        saw_veto = saw_allowed = 0
        for _ in range(8000):
            plan, acct = _gen_plan(rng), _gen_gate_clear_account(rng)
            v = check_plan(plan, acct, RAILS, now=MORNING)
            ms = _max_safe_size(plan, acct)
            if ms >= 1:
                self.assertIn(v.status, ("ok", "clamped"))
                self.assertEqual(v.contracts, ms)
                saw_allowed += 1
            else:
                self.assertEqual(v.status, "vetoed", "an unsafe size was allowed through")
                saw_veto += 1
        self.assertGreater(saw_veto, 50)
        self.assertGreater(saw_allowed, 50)

    def test_widening_the_stop_never_increases_size(self):
        """MONOTONICITY (unconditional): a wider stop raises risk/contract, so the
        allowed size can only stay the same or shrink — never grow."""
        rng = random.Random(31415)
        for _ in range(6000):
            plan, acct = _gen_plan(rng), _gen_account(rng)
            s0 = _allowed_size(plan, acct)
            s1 = _allowed_size(_widen_stop(plan, rng.uniform(0.5, 40.0)), acct)
            self.assertLessEqual(s1, s0, "widening the stop increased the allowed size")

    def test_degrading_the_account_never_increases_size(self):
        """MONOTONICITY: from a gate-clear account, taking on more loss today and/or
        cutting the MLL headroom never permits a larger position."""
        rng = random.Random(2718)
        for _ in range(6000):
            plan, acct = _gen_plan(rng), _gen_gate_clear_account(rng)
            s0 = _allowed_size(plan, acct)
            worse = replace(
                acct,
                realized_today=acct.realized_today - rng.uniform(0.0, 250.0),  # more loss
                balance=acct.balance - rng.uniform(0.0, 250.0),                # less headroom
            )
            s1 = _allowed_size(plan, worse)
            self.assertLessEqual(s1, s0, "a strictly worse account permitted a larger size")


if __name__ == "__main__":
    unittest.main()
