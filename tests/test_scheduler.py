"""Scheduler due-logic: fires on weekdays, catches up after sleep, respects kill."""

import datetime as dt
import json
import pathlib
import sys
import tempfile
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast import jobs, ledger
from ballast import scheduler
from ballast.scheduler import compute_due, is_terminal_api_error, run_once
from ballast.scorer import Score

ET = ZoneInfo("America/New_York")
SETTINGS = {"schedule": {"plan_at": "08:45", "score_at": "16:15"}}
SETTINGS_MID = {"schedule": {"plan_at": "08:45", "midday_plan_at": "12:30",
                             "score_at": "16:15"}}
RAILS = {"global": {"entry_cutoff": "14:30"}}

# 2026-06-12 is a Friday; 2026-06-13/14 the weekend
def at(day, hh, mm):
    return dt.datetime(2026, 6, day, hh, mm, tzinfo=ET)


def fake_plan(no_trade=False):
    return json.dumps({"no_trade": no_trade, "direction": "long"})


class ComputeDue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = ledger.connect(pathlib.Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_premarket_weekday_plans_once(self):
        self.assertEqual(compute_due(at(12, 9, 0), self.conn, SETTINGS, RAILS),
                         [("plan", "2026-06-12")])
        ledger.record_plan(self.conn, "2026-06-12", fake_plan(), "[]")
        self.assertEqual(compute_due(at(12, 9, 0), self.conn, SETTINGS, RAILS), [])

    def test_quiet_before_plan_time_and_after_cutoff(self):
        self.assertEqual(compute_due(at(12, 8, 0), self.conn, SETTINGS, RAILS), [])
        self.assertEqual(compute_due(at(12, 15, 0), self.conn, SETTINGS, RAILS), [])

    def test_weekend_never_plans(self):
        self.assertEqual(compute_due(at(13, 9, 0), self.conn, SETTINGS, RAILS), [])

    def test_kill_blocks_plan_not_score(self):
        pid = ledger.record_plan(self.conn, "2026-06-12", fake_plan(), "[]")
        self.assertEqual(compute_due(at(12, 16, 30), self.conn, SETTINGS, RAILS, kill=True),
                         [("score", "2026-06-12")])
        ledger.record_score(self.conn, pid, Score(True, "target", 1, 2, 1.0, 0, 1), "x")
        self.assertEqual(compute_due(at(12, 16, 30), self.conn, SETTINGS, RAILS, kill=True), [])

    def test_score_waits_for_score_time(self):
        ledger.record_plan(self.conn, "2026-06-12", fake_plan(), "[]")
        due = compute_due(at(12, 12, 0), self.conn, SETTINGS, RAILS)
        self.assertNotIn(("score", "2026-06-12"), due)

    def test_catch_up_scores_missed_days(self):
        ledger.record_plan(self.conn, "2026-06-10", fake_plan(), "[]")
        due = compute_due(at(12, 9, 0), self.conn, SETTINGS, RAILS)
        self.assertIn(("score", "2026-06-10"), due)
        self.assertIn(("plan", "2026-06-12"), due)

    def test_midday_slot_has_its_own_window(self):
        # premarket window closes when the midday slot opens
        self.assertEqual(compute_due(at(12, 12, 35), self.conn, SETTINGS_MID, RAILS),
                         [("plan_midday", "2026-06-12")])
        # morning: only premarket due
        self.assertEqual(compute_due(at(12, 9, 0), self.conn, SETTINGS_MID, RAILS),
                         [("plan", "2026-06-12")])

    def test_midday_fires_after_premarket_plan_exists(self):
        ledger.record_plan(self.conn, "2026-06-12", fake_plan(), "[]")
        self.assertEqual(compute_due(at(12, 12, 30), self.conn, SETTINGS_MID, RAILS),
                         [("plan_midday", "2026-06-12")])
        ledger.record_plan(self.conn, "2026-06-12", fake_plan(), "[]", slot="midday")
        self.assertEqual(compute_due(at(12, 12, 40), self.conn, SETTINGS_MID, RAILS), [])

    def test_midday_respects_cutoff_and_kill(self):
        self.assertEqual(compute_due(at(12, 15, 0), self.conn, SETTINGS_MID, RAILS), [])
        self.assertEqual(compute_due(at(12, 12, 35), self.conn, SETTINGS_MID, RAILS,
                                     kill=True), [])

    def test_no_midday_config_keeps_old_premarket_window(self):
        # without midday_plan_at, premarket catch-up still runs to the cutoff
        self.assertEqual(compute_due(at(12, 13, 0), self.conn, SETTINGS, RAILS),
                         [("plan", "2026-06-12")])

    def test_friday_reflection_window(self):
        # 2026-06-12 is a Friday
        due = compute_due(at(12, 17, 30), self.conn, SETTINGS, RAILS)
        self.assertIn(("reflect", "2026-06-12"), due)
        ledger.record_reflection(self.conn, "2026-06-12", "NO CHANGE")
        self.assertNotIn(("reflect", "2026-06-12"),
                         compute_due(at(12, 17, 30), self.conn, SETTINGS, RAILS))
        # Thursday the 11th: no reflection due
        self.assertEqual(compute_due(at(11, 17, 30), self.conn, SETTINGS, RAILS), [])

    def test_working_paper_orders_force_score(self):
        pid = ledger.record_plan(self.conn, "2026-06-12", fake_plan(), "[]")
        ledger.record_score(self.conn, pid, Score(True, "target", 1, 2, 1.0, 0, 1), "x")
        self.conn.execute(
            "INSERT INTO paper_orders(plan_id,account_id,date,contracts) VALUES (?,?,?,?)",
            (pid, "A", "2026-06-12", 3))
        self.conn.commit()
        self.assertIn(("score", "2026-06-12"),
                      compute_due(at(12, 16, 30), self.conn, SETTINGS, RAILS))


class TerminalErrorClassification(unittest.TestCase):
    def test_credit_and_auth_are_terminal(self):
        self.assertTrue(is_terminal_api_error(
            Exception("Error code: 400 ... Your credit balance is too low to access the API")))
        self.assertTrue(is_terminal_api_error(type("AuthenticationError", (Exception,), {})("bad key")))
        self.assertTrue(is_terminal_api_error(RuntimeError("no API key yet — open the .env file")))
        self.assertTrue(is_terminal_api_error(type("NotFoundError", (Exception,), {})(
            "404 not_found_error: Claude Fable 5 is not available. Please use Opus 4.8")))

    def test_transient_errors_are_not_terminal(self):
        self.assertFalse(is_terminal_api_error(type("RateLimitError", (Exception,), {})("429")))
        self.assertFalse(is_terminal_api_error(type("APIConnectionError", (Exception,), {})("network")))
        self.assertFalse(is_terminal_api_error(type("InternalServerError", (Exception,), {})("500")))


class CircuitBreaker(unittest.TestCase):
    """A terminal API failure pauses API runs; score/mark keep working."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self.tmp.name)
        self.conn = ledger.connect(root / "t.db")
        # a plan is due at 09:00 Friday; nothing scored yet
        self.cfg = jobs.Configs(root, {"seed_date": "2026-06-11", "account": []},
                                {"global": {"entry_cutoff": "14:30", "timezone": "America/New_York"}},
                                {"schedule": {"plan_at": "08:45", "score_at": "16:15"},
                                 "paths": {"db": "t.db", "kill_switch": "KILL"}})
        self._orig = jobs.run_plan

    def tearDown(self):
        jobs.run_plan = self._orig
        self.conn.close()
        self.tmp.cleanup()

    def _now(self, hh, mm):
        return at(12, hh, mm)  # 2026-06-12 Friday

    def test_terminal_failure_trips_breaker_and_suppresses_retries(self):
        calls = {"n": 0}

        def boom(*a, **k):
            calls["n"] += 1
            raise Exception("Error 400: Your credit balance is too low")
        jobs.run_plan = boom
        attempts = {}

        # first tick: attempts the plan, fails terminally, trips the breaker
        run_once(self.cfg, self.conn, now_et=self._now(9, 0), attempts=attempts)
        self.assertEqual(calls["n"], 1)
        self.assertIn(scheduler._PAUSE_KEY, attempts)

        # later tick, past the 10-min backoff but inside the 60-min API pause:
        # the plan is due again but the breaker suppresses the call entirely
        run_once(self.cfg, self.conn, now_et=self._now(9, 30), attempts=attempts)
        self.assertEqual(calls["n"], 1)  # NOT fired again

        # the failure (with the pause note) is recorded once
        row = self.conn.execute(
            "SELECT detail FROM runs WHERE kind='plan' ORDER BY id DESC LIMIT 1").fetchone()
        self.assertIn("paused", row["detail"])

    def test_transient_failure_does_not_trip_breaker(self):
        def flaky(*a, **k):
            raise Exception("RateLimitError: 429 slow down")
        jobs.run_plan = flaky
        attempts = {}
        run_once(self.cfg, self.conn, now_et=self._now(9, 0), attempts=attempts)
        self.assertNotIn(scheduler._PAUSE_KEY, attempts)  # normal backoff, no breaker


class ExpireStale(unittest.TestCase):
    def test_old_unscorable_days_stop_nagging(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = ledger.connect(pathlib.Path(tmp) / "t.db")
            pid = ledger.record_plan(conn, "2026-06-01", fake_plan(), "[]")
            conn.execute(
                "INSERT INTO paper_orders(plan_id,account_id,date,contracts) VALUES (?,?,?,?)",
                (pid, "A", "2026-06-01", 3))
            conn.commit()
            ledger.expire_stale(conn, "2026-06-06")
            self.assertEqual(ledger.unscored_plan_count(conn, "2026-06-01"), 0)
            self.assertEqual(ledger.working_order_count(conn, "2026-06-01"), 0)
            self.assertEqual(compute_due(at(12, 9, 0), conn, SETTINGS, RAILS),
                             [("plan", "2026-06-12")])
            conn.close()


if __name__ == "__main__":
    unittest.main()
