"""Stock-ideas desk: quality gate, valuation flags, rails, alpha tracking, scheduling."""

import datetime as dt
import pathlib
import sys
import tempfile
import tomllib
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast import jobs, ledger
from ballast.scheduler import compute_due
from ballast.stocks import check_idea, passes_quality, run_splan, value_flags

CONFIG = pathlib.Path(__file__).resolve().parents[1] / "config" / "stocks.toml"
with open(CONFIG, "rb") as f:
    SCFG = tomllib.load(f)
RAILS = SCFG["rails"]
with open(pathlib.Path(__file__).resolve().parents[1] / "config" / "rails.toml", "rb") as f:
    GLOBAL_RAILS = tomllib.load(f)  # for cfg.now()'s timezone


def stock(**over):
    base = dict(ticker="NVDA", price=210.0, market_cap=3_000_000_000_000,
                pct_off_high=-11.0, forward_pe=16.5, peg=0.64, price_to_sales=20.0,
                profit_margin_pct=63.0, revenue_growth_pct=85.0, roe_pct=114.0)
    base.update(over)
    return base


class QualityGate(unittest.TestCase):
    def test_profitable_passes(self):
        self.assertTrue(passes_quality(stock(), RAILS))

    def test_unprofitable_but_high_growth_passes(self):
        self.assertTrue(passes_quality(
            stock(profit_margin_pct=-5.0, revenue_growth_pct=40.0), RAILS))

    def test_unprofitable_and_slow_fails(self):
        self.assertFalse(passes_quality(
            stock(profit_margin_pct=-5.0, revenue_growth_pct=3.0), RAILS))

    def test_tiny_cap_fails(self):
        self.assertFalse(passes_quality(stock(market_cap=1_000_000_000), RAILS))


class ValueFlags(unittest.TestCase):
    def test_cheap_vs_growth_flagged(self):
        self.assertIn("cheap-vs-growth (PEG<=1)", value_flags(stock(peg=0.64), RAILS))

    def test_near_high_flagged(self):
        self.assertIn("near 52wk high", value_flags(stock(pct_off_high=-1.0), RAILS))

    def test_deep_pullback_and_rich_pe(self):
        f = value_flags(stock(pct_off_high=-40.0, forward_pe=60.0, peg=3.0), RAILS)
        self.assertIn("deep pullback", f)
        self.assertIn("rich fwd P/E", f)
        self.assertIn("paying-up (high PEG)", f)


class Rails(unittest.TestCase):
    SCREEN = [stock(ticker="NVDA"), stock(ticker="PYPL")]

    def idea(self, **over):
        base = dict(ticker="NVDA", fair_value=260, entry_low=200, entry_high=215,
                    conviction="high", horizon_days=90, thesis="t", invalidation="x")
        base.update(over)
        return base

    def test_clean_idea_passes(self):
        self.assertTrue(check_idea(self.idea(), self.SCREEN, 0, 0, SCFG)["ok"])

    def test_offscreen_ticker_vetoed(self):
        self.assertFalse(check_idea(self.idea(ticker="GME"), self.SCREEN, 0, 0, SCFG)["ok"])

    def test_open_and_daily_caps(self):
        self.assertFalse(check_idea(self.idea(), self.SCREEN, RAILS["max_open_ideas"], 0, SCFG)["ok"])
        self.assertFalse(check_idea(self.idea(), self.SCREEN, 0, RAILS["max_ideas_per_day"], SCFG)["ok"])


class AlphaTracking(unittest.TestCase):
    def test_idea_lifecycle_and_alpha_stats(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = ledger.connect(pathlib.Path(tmp) / "t.db")
            iid = ledger.record_stock_idea(
                conn, date="2026-06-18", ticker="PYPL", entry_price=42.5, bench_entry=500.0,
                fair_value=70, conviction="high", horizon_days=90, thesis="cheap",
                invalidation="x", resolve_by="2026-09-16", context_json="{}")
            ledger.record_stock_mark(conn, iid, "2026-06-19", 45.0, 505.0)
            self.assertEqual(ledger.latest_stock_marks(conn)[iid]["price"], 45.0)
            # resolve: PYPL +17.6%, QQQ +10% -> +7.6% alpha (a benchmark beat)
            ledger.resolve_stock_idea(conn, iid, 50.0, "2026-09-16",
                                      round(100 * (50 - 42.5) / 42.5, 1), 10.0,
                                      round(100 * (50 - 42.5) / 42.5 - 10.0, 1), "good read")
            s = ledger.stock_stats(conn)
            self.assertEqual(s["resolved"], 1)
            self.assertEqual(s["beats_bench"], 1)
            self.assertEqual(s["beat_rate"], 1.0)
            self.assertGreater(s["avg_alpha_pct"], 0)
            conn.close()


class StockScheduling(unittest.TestCase):
    ET = ZoneInfo("America/New_York")
    SETTINGS = {"schedule": {"plan_at": "08:45", "score_at": "16:15"}}
    GRAILS = {"global": {"entry_cutoff": "14:30"}}

    def at(self, hh, mm):
        return dt.datetime(2026, 6, 18, hh, mm, tzinfo=self.ET)  # Thursday

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = ledger.connect(pathlib.Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_splan_window(self):
        due = compute_due(self.at(10, 35), self.conn, self.SETTINGS, self.GRAILS,
                          stocks_cfg=SCFG)
        self.assertIn(("splan", "2026-06-18"), due)
        self.assertNotIn(("splan", "2026-06-18"),
                         compute_due(self.at(9, 0), self.conn, self.SETTINGS,
                                     self.GRAILS, stocks_cfg=SCFG))
        ledger.log_run(self.conn, "splan", "2026-06-18", True, "done")
        self.assertNotIn(("splan", "2026-06-18"),
                         compute_due(self.at(10, 35), self.conn, self.SETTINGS,
                                     self.GRAILS, stocks_cfg=SCFG))

    def test_smark_needs_open_ideas(self):
        self.assertNotIn(("smark", "2026-06-18"),
                         compute_due(self.at(16, 30), self.conn, self.SETTINGS,
                                     self.GRAILS, stocks_cfg=SCFG))
        ledger.record_stock_idea(
            self.conn, date="2026-06-18", ticker="NVDA", entry_price=210, bench_entry=500,
            fair_value=260, conviction="high", horizon_days=90, thesis="t",
            invalidation="x", resolve_by="2026-09-16", context_json="{}")
        self.assertIn(("smark", "2026-06-18"),
                      compute_due(self.at(16, 30), self.conn, self.SETTINGS,
                                  self.GRAILS, stocks_cfg=SCFG))

    def test_no_stocks_cfg_changes_nothing(self):
        due = compute_due(self.at(10, 35), self.conn, self.SETTINGS, self.GRAILS)
        self.assertFalse(any(k in ("splan", "smark") for k, _ in due))


class CapacityGate(unittest.TestCase):
    """A full idea book must short-circuit before screening fundamentals or asking
    Opus — the book has sat at its 8-name cap for weeks, firing a wasted Opus call
    per day until this gate (cost fix, 2026-07-24)."""

    def _cfg(self, tmp):
        return jobs.Configs(
            root=pathlib.Path(tmp), accounts_doc={}, rails=GLOBAL_RAILS,
            settings={"paths": {"db": "t.db", "kill_switch": "KILL"},
                      "data": {"symbol": "MES"}},
            stocks=SCFG)

    def test_full_book_skips_without_model_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = ledger.connect(pathlib.Path(tmp) / "t.db")
            for i in range(RAILS["max_open_ideas"]):
                ledger.record_stock_idea(
                    conn, date="2026-06-22", ticker=f"T{i}", entry_price=100.0,
                    bench_entry=500.0, fair_value=150.0, conviction="medium",
                    horizon_days=60, thesis="t", invalidation="x",
                    resolve_by="2026-09-20", context_json=None)
            r = run_splan(self._cfg(tmp), conn)
            self.assertTrue(r["ok"])
            self.assertIn("at capacity", r["detail"])
            self.assertEqual(r["placed"], [])
            conn.close()


if __name__ == "__main__":
    unittest.main()
