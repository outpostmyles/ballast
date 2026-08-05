"""Deterministic replay harness: re-score an archived day without ever mutating the
original score. Proves reproducibility, the non-rewrite guarantee, and mismatch
detection — all offline (archived bars, no network)."""

import datetime as dt
import json
import pathlib
import sys
import tempfile
import unittest
from dataclasses import asdict
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast import jobs, ledger
from ballast.data.base import Bar
from ballast.models import TradePlan
from ballast.scorer import Score

ET = ZoneInfo("America/New_York")
DATE = "2026-06-12"


def _bar(hh, mm, o, h, l, c) -> Bar:
    ts = int(dt.datetime(2026, 6, 12, hh, mm, tzinfo=ET).timestamp())
    return Bar(ts=ts, open=o, high=h, low=l, close=c)


def _plan() -> TradePlan:
    return TradePlan(date=DATE, instrument="MES", direction="long",
                     entry_low=6000.0, entry_high=6002.0, stop=5994.0, target=6014.0,
                     contracts=2, valid_from="09:30", valid_until="15:30", rationale="t")


# bars that fill the long at 6002 then tag the 6014 target -> Score(target, +1.5R)
BARS = [_bar(9, 31, 6004, 6005, 6001, 6002), _bar(10, 0, 6002, 6015, 6002, 6014)]


class ReplayHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = ledger.connect(pathlib.Path(self.tmp.name) / "t.db")
        self.cfg = jobs.Configs(
            root=pathlib.Path(self.tmp.name), accounts_doc={}, rails={},
            settings={"data": {"symbol": "MES"}, "paths": {"db": "t.db"}})

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _plan_id(self) -> int:
        return ledger.record_plan(self.conn, DATE, json.dumps(asdict(_plan())), "[]")

    def test_replay_reproduces_from_archive_and_never_mutates_original(self):
        pid = self._plan_id()
        ledger.record_score(self.conn, pid,
                            Score(True, "target", 6002.0, 6014.0, 1.5, -0.1, 1.6),
                            "2026-06-12T16:10:00")
        ledger.archive_bars(self.conn, "MES", "1m", DATE, BARS)

        r = jobs.run_replay(self.cfg, self.conn, DATE)
        self.assertTrue(r["ok"])
        self.assertEqual(r["bars_source"], "archive")     # read from the DB, not the network
        self.assertEqual(r["mismatches"], 0)              # reproduced the original exactly
        self.assertTrue(r["code_version"])                # attributable to a code fingerprint

        rep = self.conn.execute("SELECT * FROM replays WHERE plan_id=?", (pid,)).fetchone()
        self.assertEqual(rep["outcome"], "target")
        self.assertAlmostEqual(rep["r_multiple"], 1.5)
        self.assertEqual(rep["bars_source"], "archive")

        # the integrity guarantee: the original scores row is untouched
        orig = self.conn.execute(
            "SELECT outcome, r_multiple FROM scores WHERE plan_id=?", (pid,)).fetchone()
        self.assertEqual(orig["outcome"], "target")
        self.assertAlmostEqual(orig["r_multiple"], 1.5)

    def test_mismatch_is_flagged_and_original_is_preserved(self):
        pid = self._plan_id()
        # a stale/wrong original score on the books
        ledger.record_score(self.conn, pid,
                            Score(True, "stop", 6002.0, 5994.0, -1.0, -1.0, 0.2),
                            "2026-06-12T16:10:00")
        ledger.archive_bars(self.conn, "MES", "1m", DATE, BARS)

        r = jobs.run_replay(self.cfg, self.conn, DATE)
        self.assertEqual(r["mismatches"], 1)              # replay 'target' != original 'stop'
        # the original is NOT overwritten to match the replay
        self.assertEqual(self.conn.execute(
            "SELECT outcome FROM scores WHERE plan_id=?", (pid,)).fetchone()["outcome"], "stop")

        # replays accumulate — a second run appends, never replaces
        jobs.run_replay(self.cfg, self.conn, DATE)
        n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM replays WHERE plan_id=?", (pid,)).fetchone()["n"]
        self.assertEqual(n, 2)

    def test_no_live_plans_is_a_clean_noop(self):
        r = jobs.run_replay(self.cfg, self.conn, "2099-01-01")  # no plans, no network touched
        self.assertTrue(r["ok"])
        self.assertIn("no live plans", r["detail"])


class ScoreCaptures(unittest.TestCase):
    """run_score's evidence capture: no-trade days still archive the session's bars
    (they'd otherwise be lost to Yahoo's ~7-day window before any counterfactual
    could use them), a no-fill's closest_approach round-trips to the DB, and the
    freshness guard voids dead-on-arrival plans."""

    class _StubYahoo:
        bars = BARS  # per-test override via type(...).bars

        def intraday_1m(self, symbol, date):
            return type(self).bars

    def setUp(self):
        import os
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = ledger.connect(pathlib.Path(self.tmp.name) / "t.db")
        self.cfg = jobs.Configs(
            root=pathlib.Path(self.tmp.name), accounts_doc={}, rails={},
            settings={"data": {"symbol": "MES"}, "paths": {"db": "t.db"},
                      "plan": {"void_if_target_met_at_window_open": True}})
        import ballast.data.yahoo as ymod
        self._real = ymod.YahooData
        self._StubYahoo.bars = BARS
        ymod.YahooData = self._StubYahoo
        self._key = os.environ.pop("ANTHROPIC_API_KEY", None)  # no live lesson calls

    def tearDown(self):
        import os
        import ballast.data.yahoo as ymod
        ymod.YahooData = self._real
        self._StubYahoo.bars = BARS
        if self._key:
            os.environ["ANTHROPIC_API_KEY"] = self._key
        self.conn.close()
        self.tmp.cleanup()

    def test_no_trade_day_still_archives_bars_and_profiles_the_decline(self):
        pid = ledger.record_plan(self.conn, DATE,
                                 json.dumps(asdict(TradePlan.none(DATE, "chop"))), "[]")
        r = jobs.run_score(self.cfg, self.conn, DATE)
        self.assertTrue(r["ok"])
        self.assertEqual(r["detail"], "no-trade day")
        n = self.conn.execute(
            "SELECT COUNT(*) AS n FROM bars WHERE session_date=?", (DATE,)).fetchone()["n"]
        self.assertEqual(n, len(BARS))  # the session's truth survives the early return
        prof = self.conn.execute(
            "SELECT range_pts, drift_pts FROM notrade_days WHERE plan_id=?",
            (pid,)).fetchone()
        self.assertIsNotNone(prof)      # the declined slot got its opportunity profile
        # BARS: highs 6005/6015, lows 6001/6002 -> range 6015-6001=14;
        # drift = last close 6014 - first open 6004 = 10
        self.assertEqual(prof["range_pts"], 14.0)
        self.assertEqual(prof["drift_pts"], 10.0)

    def test_closest_approach_and_cf_roundtrip_via_record_score(self):
        pid = ledger.record_plan(self.conn, DATE, json.dumps(asdict(_plan())), "[]")
        ledger.record_score(self.conn, pid,
                            Score(False, "no_fill", closest_approach=6.25,
                                  cf_immediacy_r=0.5, cf_nostop_r=None),
                            "2026-06-12T16:10:00")
        row = self.conn.execute(
            "SELECT closest_approach, cf_immediacy_r, cf_nostop_r FROM scores"
            " WHERE plan_id=?", (pid,)).fetchone()
        self.assertAlmostEqual(row["closest_approach"], 6.25)
        self.assertAlmostEqual(row["cf_immediacy_r"], 0.5)
        self.assertIsNone(row["cf_nostop_r"])

    def test_freshness_guard_voids_stale_plan(self):
        # window opens AT the plan's target (6014) — dead on arrival
        stale = [Bar(ts=BARS[0].ts, open=6014.0, high=6016.0, low=6013.0, close=6015.0)]
        self._StubYahoo.bars = stale
        pid = ledger.record_plan(self.conn, DATE, json.dumps(asdict(_plan())), "[]")
        r = jobs.run_score(self.cfg, self.conn, DATE)
        self.assertTrue(r["ok"])
        self.assertTrue(any("VOIDED" in ln for ln in r["lines"]))
        row = self.conn.execute(
            "SELECT triggered, outcome, cf_immediacy_r FROM scores WHERE plan_id=?",
            (pid,)).fetchone()
        self.assertEqual(row["outcome"], "voided_stale")
        self.assertEqual(row["triggered"], 0)
        self.assertIsNotNone(row["cf_immediacy_r"])  # shadow still priced for the ledger

    def test_replay_skips_voided_plans(self):
        pid = ledger.record_plan(self.conn, DATE, json.dumps(asdict(_plan())), "[]")
        ledger.record_score(self.conn, pid, Score(False, "voided_stale"),
                            "2026-06-12T16:10:00")
        ledger.archive_bars(self.conn, "MES", "1m", DATE, BARS)
        r = jobs.run_replay(self.cfg, self.conn, DATE)
        self.assertTrue(r["ok"])
        self.assertEqual(r["mismatches"], 0)
        self.assertTrue(any("skipped" in ln for ln in r["lines"]))
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) AS n FROM replays WHERE plan_id=?", (pid,)).fetchone()["n"], 0)


if __name__ == "__main__":
    unittest.main()
