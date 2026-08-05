"""Options desk: menu building, rails, exit lifecycle, scheduling, bookkeeping."""

import datetime as dt
import pathlib
import sys
import tempfile
import tomllib
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast import jobs, ledger
from ballast.data.options_chain import pick_expiries, ticker_menu
from ballast.options import check_play, evaluate_exit, run_oplan
from ballast.scheduler import compute_due

CONFIG = pathlib.Path(__file__).resolve().parents[1] / "config" / "options.toml"
with open(CONFIG, "rb") as f:
    OCFG = tomllib.load(f)
with open(pathlib.Path(__file__).resolve().parents[1] / "config" / "rails.toml", "rb") as f:
    GLOBAL_RAILS = tomllib.load(f)  # for cfg.now()'s timezone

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
                "calls": [contract(80, 20.8, 21.0), contract(95, 6.8, 7.0),
                          contract(100, 3.4, 3.5), contract(105, 1.45, 1.5),
                          contract(110, 0.55, 0.6), contract(125, 0.20, 0.25),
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

    def test_short_dated_bands_excluded_from_menu(self):
        # min_dte=5 (2026-07-19 exit review): under once-daily marking a 2-3 DTE
        # position can gap through its stop by the full premium before the next
        # mark exists — the sub-5-DTE band is banned like 0-1 DTE always was
        names = {c["contract"] for c in menu()["NVDA"]["contracts"]}
        self.assertNotIn("NVDA 2026-06-15 100C", names)   # 3 DTE now excluded
        self.assertNotIn("NVDA 2026-06-13 100C", names)   # 1 DTE still banned
        self.assertIn("NVDA 2026-07-03 100C", names)      # 21 DTE remains
        # and the rails veto a sub-min contract even if one were smuggled in
        v = check_play(play(contract="NVDA 2026-06-15 100C"), menu(), 0, 0, OCFG)
        self.assertFalse(v["ok"])

    def test_menu_shape(self):
        m = menu()["NVDA"]
        self.assertEqual(m["spot"], 100.0)
        names = {c["contract"] for c in m["contracts"]}
        self.assertIn("NVDA 2026-07-03 100C", names)
        self.assertIn("NVDA 2026-07-03 80C", names)       # widened to 6 nearest ATM
        self.assertNotIn("NVDA 2026-07-03 150C", names)   # 7th-nearest still excluded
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
        v = check_play(play(qty=5), menu(), 0, 0, OCFG)  # 5 x $350 > $1200 cap
        self.assertTrue(v["ok"])
        self.assertEqual(v["qty"], 3)  # floor(1200 / 350)

    def test_single_contract_over_cap_vetoes(self):
        v = check_play(play(contract="NVDA 2026-07-03 80C"), menu(), 0, 0, OCFG)
        self.assertFalse(v["ok"])  # $2100 ask > $1200 cap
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


class RatchetShadow(unittest.TestCase):
    """H-OEXIT-RATCHET annotation (pre-registered 2026-07-19): bookkeeping only.
    Arm at >= +30% of premium; fire at the first LATER mark below its predecessor;
    'exited' thereafter. The arming mark itself can never fire."""

    def test_lifecycle(self):
        from ballast.options import ratchet_state
        e = 10.0  # arm level 13.0
        self.assertIsNone(ratchet_state(e, [], 11.0))                # never armed
        self.assertEqual(ratchet_state(e, [], 13.5), "armed")        # arms, can't fire
        self.assertEqual(ratchet_state(e, [13.5], 14.0), "armed")    # rising
        self.assertEqual(ratchet_state(e, [13.5, 14.0], 13.9), "would_exit")
        self.assertEqual(ratchet_state(e, [13.5, 14.0, 13.9], 9.0), "exited")

    def test_arming_mark_with_drop_next_day(self):
        from ballast.options import ratchet_state
        e = 10.0
        # armed by a prior +35% mark, next mark lower -> fires even if still > entry
        self.assertEqual(ratchet_state(e, [13.5], 12.0), "would_exit")
        # never armed: a drop without a prior >= +30% mark stays None
        self.assertIsNone(ratchet_state(e, [11.0], 9.0))

    def test_self_healing_from_unannotated_history(self):
        from ballast.options import ratchet_state
        # play #5's real bid path: armed at 14.2 (07-15), fired at 11.85 (07-16) —
        # both inside pre-column history; today's state must replay as 'exited'
        bids = [9.9, 8.95, 10.65, 10.7, 9.3, 10.4, 10.1, 10.85, 10.9, 14.2, 11.85]
        self.assertEqual(ratchet_state(10.0, bids, 10.0), "exited")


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


class CapacityGate(unittest.TestCase):
    """A full book must short-circuit BEFORE any data fetch or model call — reaching
    the model here would need an API key + network, so a clean 'at capacity' return
    proves no Opus call was fired (the cost fix, 2026-07-24)."""

    def _cfg(self, tmp):
        return jobs.Configs(
            root=pathlib.Path(tmp), accounts_doc={}, rails=GLOBAL_RAILS,
            settings={"paths": {"db": "t.db", "kill_switch": "KILL"},
                      "data": {"symbol": "MES"}},
            options=OCFG)

    def test_full_book_skips_without_model_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = ledger.connect(pathlib.Path(tmp) / "t.db")
            for i in range(OCFG["rails"]["max_open_positions"]):
                ledger.record_option_play(
                    conn, date="2026-06-12", ticker="NVDA",
                    contract=f"NVDA 2026-07-03 {100+i}C", expiry="2026-07-03",
                    strike=100.0 + i, opt_type="call", qty=1, entry_ask=3.5,
                    target_pct=60, stop_pct=40, exit_by="2026-06-26",
                    thesis="t", confidence="medium", context_json=None)
            r = run_oplan(self._cfg(tmp), conn)
            self.assertTrue(r["ok"])
            self.assertIn("at capacity", r["detail"])
            self.assertEqual(r["placed"], [])
            conn.close()


if __name__ == "__main__":
    unittest.main()
