"""The computed graduation scorecard. The point under test is the honest CI gate:
a positive avg-R point estimate must NOT count as 'positive' until its confidence
interval clears zero. Plus the criteria wiring and small-sample handling."""

import json
import pathlib
import sys
import tempfile
import tomllib
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast import graduation, jobs, ledger
from ballast.scorer import Score

RAILS = tomllib.load(open(pathlib.Path(__file__).resolve().parents[1] / "config" / "rails.toml", "rb"))
PLAN_JSON = json.dumps({
    "date": "2026-06-12", "instrument": "MES", "direction": "long",
    "entry_low": 6000.0, "entry_high": 6002.0, "stop": 5994.0, "target": 6014.0,
    "contracts": 2, "valid_from": "09:30", "valid_until": "15:30",
    "rationale": "t", "confidence": "medium", "no_trade": False,
})


def _accounts():
    return {"seed_date": "2026-06-11", "account": [
        dict(id="EVAL000000000001", kind="flex_eval", balance=50000.0, mll=48000.0,
             profit_total=0.0, profit_target=3000.0, best_day=0.0, trading_days=0)]}


class AvgRInterval(unittest.TestCase):
    def test_no_interval_below_two(self):
        self.assertIsNone(graduation.avg_r_interval([])["avg_r"])
        self.assertIsNone(graduation.avg_r_interval([1.5])["ci_low"])

    def test_zero_variance_ci_collapses_to_mean(self):
        self.assertEqual(graduation.avg_r_interval([1.0, 1.0, 1.0, 1.0])["ci_low"], 1.0)

    def test_positive_mean_with_wide_ci_includes_zero(self):
        ci = graduation.avg_r_interval([2.0, -1.0] * 6)
        self.assertGreater(ci["avg_r"], 0)     # mean is +0.5...
        self.assertLess(ci["ci_low"], 0)       # ...but the interval still includes 0


class Scorecard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = ledger.connect(pathlib.Path(self.tmp.name) / "t.db")
        self.cfg = jobs.Configs(
            root=pathlib.Path(self.tmp.name), accounts_doc=_accounts(), rails=RAILS,
            settings={"data": {"symbol": "MES"}, "paths": {"db": "t.db"}})

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _scores(self, rs):
        for r in rs:
            pid = ledger.record_plan(self.conn, "2026-06-12", PLAN_JSON, "[]")
            ledger.record_score(self.conn, pid,
                                Score(True, "target", 6002.0, 6014.0, r, -0.2, 1.5),
                                "2026-06-12T16:10:00")

    def _by_name(self, g):
        return {c["name"]: c for c in g["criteria"]}

    def test_clean_pass_on_count_ci_and_breaches_but_twins_block(self):
        self._scores([1.0] * 22)               # 22 fills, zero variance -> CI = +1.0
        g = graduation.scorecard(self.cfg, self.conn)
        c = self._by_name(g)
        self.assertTrue(c["20+ scored plans"]["pass"])
        self.assertTrue(c["avg R when filled positive (CI clears 0)"]["pass"])
        self.assertTrue(c["zero rail breaches in the paper book"]["pass"])   # 50000 !< 48000 MLL
        self.assertFalse(c["shadow twins net positive, consistency intact"]["pass"])  # no paper gains
        self.assertFalse(g["graduated"])       # one failing criterion blocks it

    def test_positive_but_noisy_avg_r_does_not_pass(self):
        self._scores([2.0, -1.0] * 11)         # mean +0.5, wide CI through zero
        g = graduation.scorecard(self.cfg, self.conn)
        c = self._by_name(g)
        self.assertGreater(g["avg_r"]["avg_r"], 0)
        self.assertFalse(c["avg R when filled positive (CI clears 0)"]["pass"])  # the honest gate

    def test_too_few_fills_reports_no_interval(self):
        self._scores([1.0])
        c = self._by_name(graduation.scorecard(self.cfg, self.conn))
        crit = c["avg R when filled positive (CI clears 0)"]
        self.assertFalse(crit["pass"])
        self.assertIn("too few", crit["detail"])


class IntradayBreaches(unittest.TestCase):
    """Criterion 4's honest upgrade: a trade that dips through the MLL intraday
    but recovers by the close must count as a breach even though EOD looks clean;
    fills predating the bar archive count as unmeasured, never as clean."""

    import datetime as dt
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = ledger.connect(pathlib.Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _cfg(self, mll):
        return jobs.Configs(
            root=pathlib.Path(self.tmp.name), rails=RAILS,
            accounts_doc={"seed_date": "2026-06-11", "account": [
                dict(id="EVAL000000000001", kind="flex_eval", balance=50000.0,
                     mll=mll, profit_total=0.0, profit_target=3000.0,
                     best_day=0.0, trading_days=0)]},
            settings={"data": {"symbol": "MES"}, "paths": {"db": "t.db"}})

    def _bar(self, hh, mm, o, h, l, c):
        from ballast.data.base import Bar
        ts = int(self.dt.datetime(2026, 6, 12, hh, mm, tzinfo=self.ET).timestamp())
        return Bar(ts=ts, open=o, high=h, low=l, close=c)

    def _filled_order(self):
        pid = ledger.record_plan(self.conn, "2026-06-12", PLAN_JSON, "[]")
        self.conn.execute(
            "INSERT INTO paper_orders(plan_id,account_id,date,contracts,status)"
            " VALUES (?,?,?,?,'filled')", (pid, "EVAL000000000001", "2026-06-12", 3))
        self.conn.commit()

    def _dip_bars(self):
        # fills at 6002, dips to 5995 (stop 5994 NOT touched; MAE -7pts = -$105
        # on 3 contracts), recovers to close green
        return [self._bar(9, 31, 6004, 6005, 6001, 6002),
                self._bar(11, 0, 6002, 6003, 5995, 5996),
                self._bar(15, 30, 5996, 6006, 5996, 6005)]

    def test_intraday_dip_through_mll_is_a_breach_though_eod_is_clean(self):
        self._filled_order()
        ledger.archive_bars(self.conn, "MES", "1m", "2026-06-12", self._dip_bars())
        cfg = self._cfg(mll=49950.0)   # $50 of true headroom; the $105 dip breaches
        r = graduation.intraday_breaches(cfg, self.conn)
        self.assertEqual(r["breaches"], 1)
        card = {c["name"]: c for c in graduation.scorecard(cfg, self.conn)["criteria"]}
        crit = card["zero rail breaches in the paper book"]
        self.assertFalse(crit["pass"])
        self.assertIn("1 intraday", crit["detail"])   # EOD alone would have said 0

    def test_no_breach_with_real_headroom_and_unmeasured_when_unarchived(self):
        self._filled_order()
        ledger.archive_bars(self.conn, "MES", "1m", "2026-06-12", self._dip_bars())
        cfg = self._cfg(mll=48000.0)   # $2,000 headroom — the $105 dip is nothing
        r = graduation.intraday_breaches(cfg, self.conn)
        self.assertEqual(r["breaches"], 0)
        # a fill on a day with no archived bars is unmeasured, never assumed clean
        self.conn.execute("DELETE FROM bars")
        self.conn.commit()
        r = graduation.intraday_breaches(cfg, self.conn)
        self.assertEqual(r["breaches"], 0)
        self.assertEqual(r["unmeasured"], 1)

    def test_later_profit_cannot_erase_a_historical_breach(self):
        # the adversarial-review bug: day-start state must come from fills BEFORE
        # the day — a big win days later must not retroactively clean a breach
        self._filled_order()
        ledger.archive_bars(self.conn, "MES", "1m", "2026-06-12", self._dip_bars())
        ledger.log_fill(self.conn, "EVAL000000000001", "2026-06-15", "MES", "long",
                        1, 800.0, book="paper")   # later paper win
        cfg = self._cfg(mll=49950.0)
        r = graduation.intraday_breaches(cfg, self.conn)
        self.assertEqual(r["breaches"], 1)         # 06-12's verdict is frozen

    def test_same_day_stacked_dips_compound(self):
        # two same-day fills, each dipping -$105: alone fine at $150 headroom,
        # summed they breach — worst moments assumed to coincide (conservative)
        self._filled_order()
        self._filled_order()
        ledger.archive_bars(self.conn, "MES", "1m", "2026-06-12", self._dip_bars())
        cfg = self._cfg(mll=49850.0)               # $150 headroom vs $210 summed dip
        r = graduation.intraday_breaches(cfg, self.conn)
        self.assertEqual(r["breaches"], 1)         # one breach for the account-day


if __name__ == "__main__":
    unittest.main()
