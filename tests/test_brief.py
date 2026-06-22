"""The deterministic premarket brief: level math, regime, ATR, calendar."""

import datetime as dt
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast.brief import atr, build, calendar_view, third_friday
from ballast.data.base import Bar


def make_daily(n=25):
    """Steady uptrend: close = 7000 + 10i, high = close+20, low = close-30."""
    bars = []
    for i in range(n):
        c = 7000.0 + 10 * i
        bars.append(Bar(ts=i, open=c - 5, high=c + 20, low=c - 30, close=c))
    return bars


class BriefMath(unittest.TestCase):
    DAILY = make_daily()
    TODAY = dt.date(2026, 6, 12)

    def brief(self, **over):
        kw = dict(completed_daily=self.DAILY, overnight={"high": 7270.0, "low": 7235.0},
                  last_price=7260.0, today=self.TODAY, calendar_cfg={})
        kw.update(over)
        return build(**kw)

    def test_atr_on_constant_range(self):
        # every TR is high-low = 50 (gaps are smaller), so ATR = 50
        self.assertEqual(atr(self.DAILY), 50.0)

    def test_pivot_levels(self):
        b = self.brief()
        lv = {x["name"]: x["price"] for x in b["levels"]}
        # prior session: close 7240, high 7260, low 7210 -> pivot 7236.67
        self.assertAlmostEqual(lv["pivot"], 7236.67, places=2)
        # r1/s1 derive from the rounded pivot — standard floor-trader convention
        self.assertAlmostEqual(lv["pivot_r1"], 7263.34, places=2)
        self.assertAlmostEqual(lv["pivot_s1"], 7213.34, places=2)
        self.assertEqual(lv["prior_high"], 7260.0)
        self.assertEqual(lv["prior_low"], 7210.0)
        self.assertEqual(lv["round_below"], 7250.0)
        self.assertEqual(lv["round_above"], 7275.0)
        self.assertEqual(lv["overnight_high"], 7270.0)

    def test_levels_sorted_with_distances(self):
        b = self.brief()
        prices = [x["price"] for x in b["levels"]]
        self.assertEqual(prices, sorted(prices))
        on_low = next(x for x in b["levels"] if x["name"] == "overnight_low")
        self.assertAlmostEqual(on_low["dist_pts"], -25.0)

    def test_regime_and_volatility(self):
        b = self.brief()
        self.assertEqual(b["regime"]["price_vs_ma20"], "above")  # uptrend
        self.assertEqual(b["regime"]["five_day_change_pts"], 50.0)
        self.assertGreaterEqual(b["regime"]["range20_position_pct"], 90)
        self.assertEqual(b["volatility"]["gap_from_prior_close_pts"], 20.0)
        self.assertAlmostEqual(b["volatility"]["gap_vs_atr"], 0.4)
        self.assertEqual(b["volatility"]["sane_stop_band_pts"], [7.5, 17.5])

    def test_overnight_optional(self):
        names = {x["name"] for x in self.brief(overnight=None)["levels"]}
        self.assertNotIn("overnight_high", names)

    def test_needs_history(self):
        with self.assertRaises(ValueError):
            build(make_daily(4), None, 7000.0, self.TODAY, {})


class Calendar(unittest.TestCase):
    CFG = {"events": {"2026-06-17": "FOMC", "2026-06-19": "Juneteenth"}}

    def test_third_friday_june_2026(self):
        self.assertEqual(third_friday(dt.date(2026, 6, 12)), dt.date(2026, 6, 19))

    def test_opex_flag(self):
        self.assertFalse(calendar_view(dt.date(2026, 6, 12), self.CFG)["is_opex"])
        self.assertTrue(calendar_view(dt.date(2026, 6, 19), self.CFG)["is_opex"])

    def test_today_and_upcoming(self):
        c = calendar_view(dt.date(2026, 6, 12), self.CFG)
        self.assertIsNone(c["today"])
        self.assertEqual([u["event"] for u in c["upcoming"]], ["FOMC", "Juneteenth"])
        on_fomc = calendar_view(dt.date(2026, 6, 17), self.CFG)
        self.assertEqual(on_fomc["today"], "FOMC")


if __name__ == "__main__":
    unittest.main()
