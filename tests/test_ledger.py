"""Ledger math tested against the real the prop firm dashboard numbers (2026-06-12)."""

import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast import ledger


class ConsistencyMath(unittest.TestCase):
    """share = best day / total; '$ left' = profit still needed before the best
    day clears the threshold (50% on evals, 20% on the direct account)."""

    def test_eval_card_a(self):
        self.assertAlmostEqual(ledger.consistency_share(360.0, 600.0), 0.60, places=3)
        self.assertAlmostEqual(
            ledger.profit_needed_for_share(360.0, 600.0, 0.50), 120.0, places=2)

    def test_eval_card_b(self):
        self.assertAlmostEqual(ledger.consistency_share(475.0, 500.0), 0.95, places=3)
        self.assertAlmostEqual(
            ledger.profit_needed_for_share(475.0, 500.0, 0.50), 450.0, places=2)

    def test_eval_card_c(self):
        self.assertAlmostEqual(ledger.consistency_share(320.0, 400.0), 0.80, places=3)
        self.assertAlmostEqual(
            ledger.profit_needed_for_share(320.0, 400.0, 0.50), 240.0, places=2)

    def test_direct_20pct_rule(self):
        # a $300 best day at $0 cycle profit -> needs $1,500 total under the 20% rule
        self.assertIsNone(ledger.consistency_share(300.0, 0.0))
        self.assertAlmostEqual(
            ledger.profit_needed_for_share(300.0, 0.0, 0.20), 1500.0, places=2)

    def test_satisfied_needs_nothing(self):
        self.assertEqual(ledger.profit_needed_for_share(300.0, 1000.0, 0.50), 0.0)


class TrailingMll(unittest.TestCase):
    def test_direct_mll_implies_past_peak(self):
        # $48,500 MLL = $50,500 peak EOD - $2,000
        self.assertEqual(ledger.trail_mll(50000.0, 50500.0), 48500.0)

    def test_never_below_initial_trail(self):
        self.assertEqual(ledger.trail_mll(50000.0, 49500.0), 48000.0)


class BuildState(unittest.TestCase):
    SEED = dict(
        id="EVAL000000000001", kind="flex_eval", balance=50600.0, mll=48600.0,
        profit_total=600.0, profit_target=3000.0, best_day=360.0, trading_days=12,
    )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = ledger.connect(pathlib.Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_fills_roll_state_forward(self):
        ledger.log_fill(self.conn, self.SEED["id"], "2026-06-13", "MES", "long", 3, 400.0)
        ledger.log_fill(self.conn, self.SEED["id"], "2026-06-15", "MES", "short", 2, -100.0)
        st = ledger.build_state(self.SEED, "2026-06-12", self.conn, today="2026-06-15")

        self.assertAlmostEqual(st.balance, 50900.0)
        self.assertAlmostEqual(st.profit_total, 900.0)
        self.assertAlmostEqual(st.best_day, 400.0)
        self.assertEqual(st.trading_days, 14)
        self.assertAlmostEqual(st.realized_today, -100.0)
        self.assertEqual(st.trades_today, 1)
        # peak EOD 51,000 after the +400 day -> MLL trails up to 49,000 and sticks
        self.assertAlmostEqual(st.mll, 49000.0)

    def test_snapshot_supersedes_seed(self):
        ledger.record_snapshot(self.conn, self.SEED["id"], "2026-06-16",
                               51000.0, 49000.0, 1000.0, 450.0, 17)
        st = ledger.build_state(self.SEED, "2026-06-12", self.conn, today="2026-06-16")
        self.assertEqual(st.balance, 51000.0)
        self.assertEqual(st.mll, 49000.0)
        self.assertEqual(st.trading_days, 17)

    def test_payout_pending_flag(self):
        ledger.set_flag(self.conn, self.SEED["id"], "payout_pending", "on")
        st = ledger.build_state(self.SEED, "2026-06-12", self.conn, today="2026-06-12")
        self.assertTrue(st.payout_pending)


class BarArchive(unittest.TestCase):
    """Raw OHLCV capture: faithful round-trip, default volume/source, idempotent
    re-archive (the integrity guarantee — re-scoring a day never duplicates bars)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = ledger.connect(pathlib.Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_roundtrip_defaults_and_idempotency(self):
        from ballast.data.base import Bar
        bars = [Bar(ts=1000, open=1.0, high=2.0, low=0.5, close=1.5, volume=10.0),
                Bar(ts=1060, open=1.5, high=2.5, low=1.4, close=2.0)]  # no volume
        self.assertEqual(ledger.archive_bars(self.conn, "MES", "1m", "2026-06-26", bars), 2)
        # re-archiving the same session is a no-op, not a duplicate
        ledger.archive_bars(self.conn, "MES", "1m", "2026-06-26", bars)

        rows = self.conn.execute(
            "SELECT ts, close, volume, source, timeframe FROM bars ORDER BY ts").fetchall()
        self.assertEqual(len(rows), 2)              # deduped by primary key
        self.assertEqual(rows[0]["close"], 1.5)
        self.assertEqual(rows[0]["volume"], 10.0)
        self.assertEqual(rows[1]["volume"], 0.0)    # Bar default
        self.assertEqual(rows[0]["source"], "yahoo")
        self.assertEqual(rows[0]["timeframe"], "1m")

    def test_same_ts_different_session_or_timeframe_coexist(self):
        from ballast.data.base import Bar
        b = [Bar(ts=1000, open=1.0, high=2.0, low=0.5, close=1.5)]
        ledger.archive_bars(self.conn, "MES", "1m", "2026-06-26", b)
        ledger.archive_bars(self.conn, "MES", "1d", "2026-06-26", b)   # different timeframe
        ledger.archive_bars(self.conn, "MES", "1m", "2026-06-27", b)   # different session
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS n FROM bars").fetchone()["n"], 3)


if __name__ == "__main__":
    unittest.main()
