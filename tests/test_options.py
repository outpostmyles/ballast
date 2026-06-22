"""Options desk: menu building, rails, exit lifecycle, scheduling, bookkeeping."""

import datetime as dt
import pathlib
import sys
import tempfile
import tomllib
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast import ledger
from ballast.data.options_chain import pick_expiries, ticker_menu
from ballast.options import check_play, evaluate_exit
from ballast.scheduler import compute_due

CONFIG = pathlib.Path(__file__).resolve().parents[1] / "config" / "options.toml"
with open(CONFIG, "rb") as f:
    OCFG = tomllib.load(f)

TODAY = dt.date(2026, 6, 12)
UTC = dt.timezone.utc


def epoch(d: dt.date) -> int:
    return int(dt.datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp())


def contract(strike, bid, ask, vol=500, oi=2000, iv=0.45):
    return {"strike": strike, "bid": bid, "ask": ask, "volume": vol,
            "openInterest": oi, "impliedVolatility": iv}


class FakeYO:
    """Canned Yahoo options responses: expiries at 1, 3, and 21 DTE."""
    EXP = dt.date(2026, 7, 3)

    def chain(self, ticker, expiry_epoch=None):
        return {
            "quote": {"regularMarketPrice": 100.0},
            "expirationDates": [epoch(dt.date(2026, 6, 13)),  # 1 DTE — still banned
                                epoch(dt.date(2026, 6, 15)),  # 3 DTE — weekly, now allowed
                                epoch(self.EXP)],
            "options": [{
                "expirationDate": epoch(self.EXP),
                "calls": [contract(95, 6.8, 7.0), contract(100, 3.4, 3.5),
                          contract(105, 1.45, 1.5), contract(110, 0.55, 0.6),
                          contract(150, 0.01, 0.05)],
                "puts": [contract(95, 1.4, 1.45), contract(100, 3.3, 3.4),
                         contract(105, 6.7, 6.9), contract(90, 0.6, 0.62)],
            }],
        }


def menu():
    return {"NVDA": ticker_menu(FakeYO(), "NVDA", TODAY, OCFG)}


def play(**over):
    base = dict(ticker="NVDA", contract="NVDA 2026-07-03 100C", qty=1,
                target_pct=60.0, stop_pct=40.0, exit_by="2026-06-26",
                confidence="medium", thesis="t")
    base.update(over)
    return base


class MenuBuilding(unittest.TestCase):
    def test_pick_expiries_window(self):
        eps = [epoch(dt.date(2026, 6, 13)), epoch(dt.date(2026, 6, 26)),
               epoch(dt.date(2026, 7, 10)), epoch(dt.date(2026, 9, 18))]
        chosen = pick_expiries(eps, TODAY, 7, 45)
        self.assertEqual([dt.datetime.fromtimestamp(e, UTC).date() for e in chosen],
                         [dt.date(2026, 6, 26), dt.date(2026, 7, 10)])

    def test_short_dated_weekly_in_menu_zero_dte_excluded(self):
        names = {c["contract"] for c in menu()["NVDA"]["contracts"]}
        self.assertIn("NVDA 2026-06-15 100C", names)      # 3 DTE weekly allowed
        self.assertNotIn("NVDA 2026-06-13 100C", names)   # 1 DTE still banned
        v = check_play(play(contract="NVDA 2026-06-15 100C", exit_by="2026-06-14"),
                       menu(), 0, 0, OCFG)
        self.assertTrue(v["ok"])
        self.assertEqual(v["exit_by"], "2026-06-14")

    def test_menu_shape(self):
        m = menu()["NVDA"]
        self.assertEqual(m["spot"], 100.0)
        names = {c["contract"] for c in m["contracts"]}
        self.assertIn("NVDA 2026-07-03 100C", names)
        self.assertNotIn("NVDA 2026-07-03 150C", names)  # only 4 nearest ATM
        atm = next(c for c in m["contracts"] if c["contract"] == "NVDA 2026-07-03 100C")
        self.assertEqual(atm["dte"], 21)
        self.assertAlmostEqual(atm["mid"], 3.45)
        self.assertAlmostEqual(atm["spread_pct"], 2.9)


class Rails(unittest.TestCase):
    def test_clean_play_passes(self):
        v = check_play(play(), menu(), open_count=0, plays_today=0, ocfg=OCFG)
        self.assertTrue(v["ok"])
        self.assertEqual(v["qty"], 1)

    def test_qty_clamped_by_premium_cap(self):
        v = check_play(play(qty=5), menu(), 0, 0, OCFG)  # 5 x $350 > $500 cap
        self.assertTrue(v["ok"])
        self.assertEqual(v["qty"], 1)

    def test_single_contract_over_cap_vetoes(self):
        v = check_play(play(contract="NVDA 2026-07-03 95C"), menu(), 0, 0, OCFG)
        self.assertFalse(v["ok"])  # $700 ask > $500 cap
        self.assertIn("cap", v["reason"])

    def test_invented_contract_vetoes(self):
        v = check_play(play(contract="NVDA 2026-07-03 102C"), menu(), 0, 0, OCFG)
        self.assertFalse(v["ok"])

    def test_position_and_day_limits(self):
        self.assertFalse(check_play(play(), menu(), 3, 0, OCFG)["ok"])
        self.assertFalse(check_play(play(), menu(), 0, 2, OCFG)["ok"])

    def test_exit_params_clamped(self):
        v = check_play(play(target_pct=900, stop_pct=5, exit_by="2026-09-01"),
                       menu(), 0, 0, OCFG)
        self.assertTrue(v["ok"])
        self.assertEqual(v["target_pct"], OCFG["rails"]["target_pct_max"])
        self.assertEqual(v["stop_pct"], OCFG["rails"]["stop_pct_min"])
        self.assertEqual(v["exit_by"], "2026-07-02")  # day before expiry

    def test_illiquid_vetoes(self):
        m = menu()
        row = next(c for c in m["NVDA"]["contracts"]
                   if c["contract"] == "NVDA 2026-07-03 100C")
        row["open_interest"] = 10
        self.assertFalse(check_play(play(), m, 0, 0, OCFG)["ok"])


class ExitLogic(unittest.TestCase):
    P = dict(entry_ask=3.5, target_pct=60.0, stop_pct=40.0,
             exit_by="2026-06-26", expiry="2026-07-03")

    def test_stop_beats_target_conservatively(self):
        self.assertEqual(evaluate_exit(self.P, 2.0, "2026-06-15"), ("stopped", 2.0))

    def test_target(self):
        self.assertEqual(evaluate_exit(self.P, 5.7, "2026-06-15"), ("target", 5.7))

    def test_time_exit_and_hold(self):
        self.assertIsNone(evaluate_exit(self.P, 3.6, "2026-06-15"))
        self.assertEqual(evaluate_exit(self.P, 3.6, "2026-06-26"), ("closed_time", 3.6))
        self.assertEqual(evaluate_exit(self.P, 3.6, "2026-07-03"), ("expired", 3.6))


class DeskScheduling(unittest.TestCase):
    SETTINGS = {"schedule": {"plan_at": "08:45", "score_at": "16:15"}}
    RAILS = {"global": {"entry_cutoff": "14:30"}}
    ET = ZoneInfo("America/New_York")

    def at(self, hh, mm):
        return dt.datetime(2026, 6, 12, hh, mm, tzinfo=self.ET)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = ledger.connect(pathlib.Path(self.tmp.name) / "t.db")
        ledger.record_plan(self.conn, "2026-06-12", '{"no_trade": true}', "[]")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_oplan_window(self):
        due = compute_due(self.at(10, 5), self.conn, self.SETTINGS, self.RAILS,
                          options_cfg=OCFG)
        self.assertIn(("oplan", "2026-06-12"), due)
        self.assertEqual(compute_due(self.at(9, 30), self.conn, self.SETTINGS,
                                     self.RAILS, options_cfg=OCFG), [])
        ledger.log_run(self.conn, "oplan", "2026-06-12", True, "done")
        self.assertEqual(compute_due(self.at(10, 5), self.conn, self.SETTINGS,
                                     self.RAILS, options_cfg=OCFG), [])

    def test_omark_needs_open_positions(self):
        self.assertNotIn(("omark", "2026-06-12"),
                         compute_due(self.at(16, 30), self.conn, self.SETTINGS,
                                     self.RAILS, options_cfg=OCFG))
        ledger.record_option_play(
            self.conn, date="2026-06-12", ticker="NVDA",
            contract="NVDA 2026-07-03 100C", expiry="2026-07-03", strike=100.0,
            opt_type="call", qty=1, entry_ask=3.5, target_pct=60, stop_pct=40,
            exit_by="2026-06-26", thesis="t", confidence="medium", context_json=None)
        self.assertIn(("omark", "2026-06-12"),
                      compute_due(self.at(16, 30), self.conn, self.SETTINGS,
                                  self.RAILS, options_cfg=OCFG))

    def test_no_options_cfg_changes_nothing(self):
        self.assertEqual(compute_due(self.at(10, 5), self.conn, self.SETTINGS,
                                     self.RAILS), [])


class Bookkeeping(unittest.TestCase):
    def test_play_lifecycle_and_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = ledger.connect(pathlib.Path(tmp) / "t.db")
            pid = ledger.record_option_play(
                conn, date="2026-06-12", ticker="NVDA",
                contract="NVDA 2026-07-03 100C", expiry="2026-07-03", strike=100.0,
                opt_type="call", qty=2, entry_ask=3.5, target_pct=60, stop_pct=40,
                exit_by="2026-06-26", thesis="t", confidence="high", context_json="{}")
            ledger.record_option_mark(conn, pid, "2026-06-13", 4.2, 4.3, 102.5)
            self.assertEqual(ledger.latest_option_marks(conn)[pid]["bid"], 4.2)
            ledger.close_option_play(conn, pid, "target", 5.6, "2026-06-16",
                                     round((5.6 - 3.5) * 100 * 2, 2))
            stats = ledger.option_stats(conn)
            self.assertEqual(stats["closed"], 1)
            self.assertEqual(stats["wins"], 1)
            self.assertEqual(stats["total_pnl"], 420.0)
            self.assertEqual(stats["open"], 0)
            conn.close()


if __name__ == "__main__":
    unittest.main()
