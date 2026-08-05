"""Scorer replay logic on synthetic bars — conservative assumptions verified."""

import datetime as dt
import pathlib
import sys
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast.data.base import Bar
from ballast.models import TradePlan
from ballast.scorer import (counterfactuals, no_trade_profile, score_plan,
                                 stale_at_window_open)

ET = ZoneInfo("America/New_York")


def bar(hh, mm, o, h, l, c):
    ts = int(dt.datetime(2026, 6, 12, hh, mm, tzinfo=ET).timestamp())
    return Bar(ts=ts, open=o, high=h, low=l, close=c)


def long_plan(**over) -> TradePlan:
    base = dict(
        date="2026-06-12", instrument="MES", direction="long",
        entry_low=6000.0, entry_high=6002.0, stop=5994.0, target=6014.0,
        contracts=3, valid_from="09:30", valid_until="15:30", rationale="test",
    )
    base.update(over)
    return TradePlan(**base)


class ScorePlan(unittest.TestCase):
    def test_target_hit(self):
        bars = [
            bar(9, 30, 6005, 6006, 6004, 6005),   # above zone, no fill
            bar(9, 31, 6004, 6005, 6001, 6002),   # touches zone -> filled at 6002
            bar(9, 45, 6002, 6015, 6002, 6014),   # target
        ]
        s = score_plan(long_plan(), bars)
        self.assertTrue(s.triggered)
        self.assertEqual(s.outcome, "target")
        self.assertAlmostEqual(s.r_multiple, 1.5)  # 12 pts reward / 8 pts risk

    def test_stop_wins_ties_in_same_bar(self):
        bars = [
            bar(9, 31, 6001, 6001, 6001, 6001),   # fill
            bar(9, 40, 6001, 6020, 5990, 6010),   # touches both -> stop, conservatively
        ]
        s = score_plan(long_plan(), bars)
        self.assertEqual(s.outcome, "stop")
        self.assertAlmostEqual(s.r_multiple, -1.0)

    def test_never_filled(self):
        bars = [bar(9, 30, 6010, 6012, 6008, 6011), bar(10, 0, 6011, 6013, 6009, 6012)]
        s = score_plan(long_plan(), bars)
        self.assertFalse(s.triggered)
        self.assertEqual(s.outcome, "no_fill")
        # counterfactual: nearest low 6008 vs band top 6002 -> 6 pts shy
        self.assertAlmostEqual(s.closest_approach, 6.0)

    def test_closest_approach_from_below_and_none_when_filled(self):
        below = [bar(10, 0, 5990, 5995.5, 5988, 5994)]  # high 5995.5 vs band low 6000
        s = score_plan(long_plan(), below)
        self.assertAlmostEqual(s.closest_approach, 4.5)
        filled = [bar(9, 31, 6001, 6001, 6001, 6001)]
        self.assertIsNone(score_plan(long_plan(), filled).closest_approach)

    def test_open_at_end_exits_at_close(self):
        bars = [
            bar(9, 31, 6001, 6001, 6001, 6001),
            bar(15, 30, 6001, 6007, 6000, 6006),  # validity ends, exit at close
        ]
        s = score_plan(long_plan(), bars)
        self.assertEqual(s.outcome, "flat_close")
        self.assertAlmostEqual(s.r_multiple, 0.5)  # +4 pts on 8 pts risk

    def test_bars_outside_validity_ignored(self):
        bars = [bar(9, 0, 6001, 6001, 6001, 6001)]  # premarket touch doesn't count
        s = score_plan(long_plan(), bars)
        self.assertEqual(s.outcome, "no_fill")

    def test_no_trade_scores_nothing(self):
        s = score_plan(TradePlan.none("2026-06-12", "chop"), [bar(10, 0, 1, 1, 1, 1)])
        self.assertFalse(s.triggered)


class FreshnessGuard(unittest.TestCase):
    """stale_at_window_open: void when (and only when) the window-open PRINT is
    at/past the target. HONEST COST, encoded deliberately: a fade-day plan that
    opens past its target and would have faded back for a profitable retrace fill
    (the real 06-22 plan #9: opened 7578.5 vs target 7574, later filled, +0.47R)
    IS voided — by design, the thesis had already paid before the window opened,
    and that retrace is a different trade than the one quoted. In-sample cost of
    the guard: -0.47R on 1 of 7 replayable fills, priced and accepted at the
    2026-07-07 human review."""

    def test_long_voided_when_open_at_or_past_target(self):
        bars = [bar(9, 30, 6014, 6016, 6013, 6015)]  # opens exactly at target 6014
        self.assertTrue(stale_at_window_open(long_plan(), bars))

    def test_fade_after_stale_open_is_voided_by_design(self):
        # the REAL #9 shape: opens past target, later fades back into the band —
        # old behavior filled it (+R); the guard voids it. Deliberate trade-off.
        bars = [bar(9, 30, 6015, 6016, 6013, 6014),   # first print past target 6014
                bar(11, 0, 6014, 6014, 6001, 6002)]   # fades back through the band
        self.assertTrue(stale_at_window_open(long_plan(), bars))
        self.assertTrue(score_plan(long_plan(), bars).triggered)  # what the void forgoes

    def test_open_below_target_never_voided(self):
        # opens BELOW target, runs past it later, then fades in and fills — a
        # later drift past target never voids; only the window-open print counts
        bars = [bar(9, 30, 6010, 6011, 6009, 6010),
                bar(10, 0, 6010, 6020, 6010, 6018),   # drifts past target later
                bar(11, 0, 6018, 6018, 6001, 6002)]   # fades back and fills
        self.assertFalse(stale_at_window_open(long_plan(), bars))
        self.assertTrue(score_plan(long_plan(), bars).triggered)

    def test_short_and_edge_cases(self):
        short = long_plan(direction="short", entry_low=6000.0, entry_high=6002.0,
                          stop=6008.0, target=5990.0)
        self.assertTrue(stale_at_window_open(short, [bar(9, 30, 5989, 5991, 5988, 5990)]))
        self.assertFalse(stale_at_window_open(short, [bar(9, 30, 5995, 5996, 5994, 5995)]))
        self.assertFalse(stale_at_window_open(TradePlan.none("2026-06-12", "x"),
                                              [bar(9, 30, 1, 1, 1, 1)]))
        self.assertFalse(stale_at_window_open(long_plan(), []))  # no window -> no void


class Counterfactuals(unittest.TestCase):
    """The frozen shadow policies: immediacy (window-open entry, plan's distances,
    house tie-breaks) and no-stop (actual fill held to the close, diagnostic only)."""

    def test_immediacy_target_hit(self):
        bars = [bar(9, 30, 6003, 6004, 6002, 6003),   # cf entry at open 6003
                bar(10, 0, 6003, 6016, 6003, 6015)]   # cf target 6003+12=6015 touched
        cf = counterfactuals(long_plan(), bars)
        self.assertAlmostEqual(cf["cf_immediacy_r"], 1.5)  # 12 pts reward / 8 pts risk

    def test_immediacy_stop_and_flat(self):
        stop_bars = [bar(9, 30, 6003, 6004, 6002, 6003),
                     bar(10, 0, 6003, 6004, 5994, 5996)]  # cf stop 6003-8=5995 hit
        self.assertAlmostEqual(counterfactuals(long_plan(), stop_bars)["cf_immediacy_r"], -1.0)
        flat_bars = [bar(9, 30, 6003, 6004, 6002, 6004)]
        self.assertAlmostEqual(counterfactuals(long_plan(), flat_bars)["cf_immediacy_r"], 0.125)

    def test_no_trade_profile_windows_and_atr(self):
        bars = [bar(9, 30, 6000, 6010, 5995, 6005),   # morning
                bar(13, 0, 6005, 6030, 6005, 6028),   # afternoon push
                bar(16, 30, 6028, 6040, 6028, 6035)]  # after the bell — excluded
        pre = no_trade_profile("premarket", bars, atr=100.0)
        self.assertEqual(pre["range_pts"], 35.0)      # 6030 high - 5995 low, RTH only
        self.assertEqual(pre["drift_pts"], 28.0)      # 6000 open -> 6028 close
        self.assertEqual(pre["range_atr"], 0.35)
        mid = no_trade_profile("midday", bars, atr=None)
        self.assertEqual(mid["range_pts"], 25.0)      # afternoon window only
        self.assertNotIn("range_atr", mid)            # no ATR -> no ATR fields
        self.assertIsNone(no_trade_profile("premarket", [], 100.0))

    def test_nostop_only_when_filled(self):
        filled = [bar(9, 31, 6004, 6005, 6001, 6002),   # fills at worst edge 6002
                  bar(15, 30, 6002, 6011, 6001, 6010)]  # held stopless to close 6010
        cf = counterfactuals(long_plan(), filled)
        self.assertAlmostEqual(cf["cf_nostop_r"], 1.0)   # +8 pts on 8 pts risk
        self.assertAlmostEqual(cf["cf_immediacy_r"], 0.75)  # entry 6004 -> close 6010
        never = [bar(10, 0, 6010, 6012, 6008, 6011)]
        self.assertIsNone(counterfactuals(long_plan(), never)["cf_nostop_r"])

    def test_fixed_target_replays_bars_not_mfe(self):
        # long_plan: fill 6002, risk 8 -> 0.75R target = 6008, 1.0R target = 6010.
        # A bar that stops (low<=5994) AND prints a high past both targets must count
        # the STOP, not the target — the whole reason we replay instead of thresholding MFE.
        both = [bar(9, 31, 6002, 6002, 6002, 6002),      # fill at 6002
                bar(9, 40, 6002, 6020, 5990, 6001)]      # high 6020 past target, low 5990 stops
        cf = counterfactuals(long_plan(), both)
        self.assertAlmostEqual(cf["cf_fixed_075_r"], -1.0)   # stop wins the tie
        self.assertAlmostEqual(cf["cf_fixed_100_r"], -1.0)

    def test_fixed_target_hit_and_flat(self):
        hit = [bar(9, 31, 6002, 6002, 6002, 6002),
               bar(9, 45, 6002, 6009, 6002, 6006)]       # high 6009 >= 0.75R (6008), < 1.0R (6010)
        cf = counterfactuals(long_plan(), hit)
        self.assertAlmostEqual(cf["cf_fixed_075_r"], 0.75)   # 0.75R target reached
        self.assertAlmostEqual(cf["cf_fixed_100_r"], 0.5)    # 1.0R not reached -> flat at close 6006
        # never filled -> both None
        never = [bar(10, 0, 6010, 6012, 6008, 6011)]
        self.assertIsNone(counterfactuals(long_plan(), never)["cf_fixed_075_r"])


if __name__ == "__main__":
    unittest.main()
