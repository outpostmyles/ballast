"""Ledger math: consistency decode, trailing max-loss-limit, state rollforward."""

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
    def test_mll_trails_peak_eod_by_2000(self):
        # MLL = peak end-of-day balance - $2,000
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


if __name__ == "__main__":
    unittest.main()
