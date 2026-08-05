"""Every the prop firm rule and house cutoff, encoded as a test against the real config."""

import datetime as dt
import pathlib
import sys
import tomllib
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast.models import AccountState, TradePlan
from ballast.rails import check_plan

CONFIG = pathlib.Path(__file__).resolve().parents[1] / "config" / "rails.toml"
with open(CONFIG, "rb") as f:
    RAILS = tomllib.load(f)

ET = ZoneInfo("America/New_York")
MORNING = dt.datetime(2026, 6, 12, 10, 0, tzinfo=ET)


def eval_account(**over) -> AccountState:
    base = dict(
        id="EVAL000000000001", kind="flex_eval", balance=50600.0, mll=48600.0,
        profit_total=600.0, profit_target=3000.0, best_day=360.0, trading_days=12,
    )
    base.update(over)
    return AccountState(**base)


def direct_account(**over) -> AccountState:
    base = dict(
        id="DRCT000000000001", kind="direct", balance=50000.0, mll=48000.0,
        profit_total=0.0, profit_target=3000.0, best_day=300.0, trading_days=12,
    )
    base.update(over)
    return AccountState(**base)


def plan(**over) -> TradePlan:
    base = dict(
        date="2026-06-12", instrument="MES", direction="long",
        entry_low=6000.0, entry_high=6002.0, stop=5994.0, target=6014.0,
        contracts=3, valid_from="09:30", valid_until="15:30", rationale="test",
    )
    base.update(over)
    return TradePlan(**base)


class ConfigSanity(unittest.TestCase):
    """Guards against config edits that would silently break the prop firm's rules."""

    def test_eval_profit_stop_under_consistency_ceiling(self):
        # 50% of the $3,000 eval target = $1,500 max useful day
        self.assertLessEqual(RAILS["flex_eval"]["daily_profit_stop"], 1500)
        self.assertEqual(RAILS["flex_eval"]["consistency_threshold"], 0.50)

    def test_direct_profit_stop_under_consistency_ceiling(self):
        # 20% of the $3,000 cycle goal = $600 max useful day
        self.assertLessEqual(RAILS["direct"]["daily_profit_stop"], 600)
        self.assertEqual(RAILS["direct"]["consistency_threshold"], 0.20)

    def test_direct_loss_stop_inside_ballast_hard_dll(self):
        self.assertLess(RAILS["direct"]["daily_loss_stop"], RAILS["direct"]["hard_dll"])
        self.assertEqual(RAILS["direct"]["hard_dll"], 1200)

    def test_ballast_contract_cap(self):
        self.assertEqual(RAILS["global"]["broker_max_contracts"], 40)
        self.assertLessEqual(RAILS["global"]["per_trade_max_contracts"], 40)


class CheckPlan(unittest.TestCase):
    def test_clean_plan_passes_untouched(self):
        v = check_plan(plan(), eval_account(), RAILS, now=MORNING)
        self.assertEqual(v.status, "ok")
        self.assertEqual(v.contracts, 3)

    def test_kill_switch_vetoes_everything(self):
        v = check_plan(plan(), eval_account(), RAILS, now=MORNING, kill_switch=True)
        self.assertEqual(v.status, "vetoed")

    def test_no_trade_plan_never_passes(self):
        v = check_plan(TradePlan.none("2026-06-12", "chop"), eval_account(), RAILS, now=MORNING)
        self.assertEqual(v.status, "vetoed")

    def test_only_allowed_instruments(self):
        v = check_plan(plan(instrument="MNQ"), eval_account(), RAILS, now=MORNING)
        self.assertEqual(v.status, "vetoed")

    def test_stop_on_wrong_side(self):
        v = check_plan(plan(stop=6005.0), eval_account(), RAILS, now=MORNING)
        self.assertEqual(v.status, "vetoed")

    def test_short_sides_validated_too(self):
        ok = plan(direction="short", entry_low=6000.0, entry_high=6002.0,
                  stop=6008.0, target=5990.0)
        self.assertEqual(check_plan(ok, eval_account(), RAILS, now=MORNING).status, "ok")
        bad = plan(direction="short", stop=5995.0, target=5990.0)
        self.assertEqual(check_plan(bad, eval_account(), RAILS, now=MORNING).status, "vetoed")

    def test_payout_pending_freezes_direct(self):
        v = check_plan(plan(), direct_account(payout_pending=True), RAILS, now=MORNING)
        self.assertEqual(v.status, "vetoed")
        self.assertIn("payout", v.notes[0])

    def test_opposing_open_position_is_hedging(self):
        v = check_plan(plan(direction="long"), eval_account(open_direction="short"),
                       RAILS, now=MORNING)
        self.assertEqual(v.status, "vetoed")
        self.assertIn("hedging", v.notes[0])

    def test_daily_profit_stop_protects_consistency(self):
        v = check_plan(plan(), eval_account(realized_today=1400.0), RAILS, now=MORNING)
        self.assertEqual(v.status, "vetoed")
        self.assertIn("consistency", v.notes[0])

    def test_daily_loss_stop(self):
        v = check_plan(plan(), eval_account(realized_today=-650.0), RAILS, now=MORNING)
        self.assertEqual(v.status, "vetoed")

    def test_entry_cutoff(self):
        late = dt.datetime(2026, 6, 12, 15, 0, tzinfo=ET)
        v = check_plan(plan(), eval_account(), RAILS, now=late)
        self.assertEqual(v.status, "vetoed")

    def test_validity_may_not_outlive_forced_flat(self):
        v = check_plan(plan(valid_until="16:30"), eval_account(), RAILS, now=MORNING)
        self.assertEqual(v.status, "vetoed")

    def test_max_trades_per_day(self):
        v = check_plan(plan(), eval_account(trades_today=2), RAILS, now=MORNING)
        self.assertEqual(v.status, "vetoed")

    def test_oversize_clamps_to_per_trade_cap(self):
        v = check_plan(plan(contracts=10), eval_account(), RAILS, now=MORNING)
        self.assertEqual(v.status, "clamped")
        self.assertEqual(v.contracts, RAILS["global"]["per_trade_max_contracts"])
        self.assertIn("per-trade contract cap", v.notes[0])

    def test_mll_headroom_clamps_size(self):
        # $50 of buffered headroom / $40 risk per contract -> 1 contract max
        v = check_plan(plan(), eval_account(balance=48750.0), RAILS, now=MORNING)
        self.assertEqual(v.status, "clamped")
        self.assertEqual(v.contracts, 1)
        self.assertIn("MLL headroom", v.notes[0])

    def test_no_mll_headroom_vetoes(self):
        v = check_plan(plan(), eval_account(balance=48650.0), RAILS, now=MORNING)
        self.assertEqual(v.status, "vetoed")

    def test_direct_loss_budget_blocks_wide_stop(self):
        # loss so far $380 leaves $20 of the $400 budget; $40/contract risk -> veto
        v = check_plan(plan(), direct_account(realized_today=-380.0), RAILS, now=MORNING)
        self.assertEqual(v.status, "vetoed")


class PlanGeometry(unittest.TestCase):
    """Plan-construction metrics captured at creation time for the weekly
    reflection (fill-rate / stop-width analysis). Pure math, never a rail."""

    def test_spot_outside_band_gap_and_ratios(self):
        # plan(): long, entry 6000-6002, stop 5994, target 6014
        g = plan().geometry(spot=6005.0, atr=10.0)
        self.assertFalse(g["spot_in_band"])
        self.assertEqual(g["gap_to_band_pts"], 3.0)    # 6005 -> nearest edge 6002
        self.assertEqual(g["stop_pts"], 8.0)           # 6002 - 5994
        self.assertEqual(g["target_pts"], 12.0)        # 6014 - 6002
        self.assertEqual(g["rr_ratio"], 1.5)
        self.assertEqual(g["gap_to_band_atr"], 0.3)
        self.assertEqual(g["stop_vs_atr"], 0.8)
        self.assertEqual(g["target_vs_atr"], 1.2)

    def test_spot_inside_band_zero_gap_and_atr_optional(self):
        g = plan().geometry(spot=6001.0)               # inside 6000-6002, no ATR
        self.assertTrue(g["spot_in_band"])
        self.assertEqual(g["gap_to_band_pts"], 0.0)
        self.assertNotIn("stop_vs_atr", g)             # ATR omitted -> no ATR fields

    def test_short_uses_low_edge_as_worst_fill(self):
        p = plan(direction="short", entry_low=6000.0, entry_high=6002.0,
                 stop=6008.0, target=5990.0)
        g = p.geometry(spot=5995.0, atr=8.0)           # below band
        self.assertEqual(g["gap_to_band_pts"], 5.0)    # 6000 - 5995
        self.assertEqual(g["stop_pts"], 8.0)           # 6008 - 6000 (worst fill = entry_low)
        self.assertEqual(g["target_pts"], 10.0)        # 6000 - 5990


if __name__ == "__main__":
    unittest.main()
