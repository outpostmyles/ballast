"""Scorer replay logic on synthetic bars — conservative assumptions verified."""

import datetime as dt
import pathlib
import sys
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast.data.base import Bar
from ballast.models import TradePlan
from ballast.scorer import score_plan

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


if __name__ == "__main__":
    unittest.main()
