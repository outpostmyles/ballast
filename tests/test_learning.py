"""The performance digest: honest aggregation, n-gated buckets, reflections."""

import json
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast import learning, ledger
from ballast.scorer import Score


def plan_json(direction="long", confidence="medium"):
    return json.dumps({
        "date": "2026-06-12", "instrument": "MES", "direction": direction,
        "entry_low": 6000.0, "entry_high": 6002.0, "stop": 5994.0, "target": 6014.0,
        "contracts": 3, "valid_from": "09:30", "valid_until": "15:30",
        "rationale": "t", "confidence": confidence, "no_trade": False,
    })


class Digest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = ledger.connect(pathlib.Path(self.tmp.name) / "test.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _scored_plan(self, direction, confidence, outcome, r):
        pid = ledger.record_plan(self.conn, "2026-06-12",
                                 plan_json(direction, confidence), "[]")
        ledger.record_score(self.conn, pid,
                            Score(True, outcome, 6002.0, 6014.0, r, -0.2, 1.5),
                            "2026-06-12T16:10:00")

    def test_empty_history_says_so(self):
        d = learning.digest(self.conn)
        self.assertIn("note", d)
        self.assertIn("no scored history", d["note"])

    def test_small_buckets_are_suppressed(self):
        # the anti-overfitting gate: n < MIN_BUCKET_N never surfaces as a pattern
        for _ in range(3):
            self._scored_plan("long", "high", "stop", -1.0)
        d = learning.digest(self.conn)
        self.assertEqual(d["scored_plans"], 3)
        self.assertNotIn("by_confidence", d)
        self.assertNotIn("by_direction", d)
        self.assertIn("noise", d["note"])

    def test_buckets_appear_at_min_n_with_stderr(self):
        for r in (1.5, -1.0, 1.5, 1.5, -1.0):
            self._scored_plan("long", "high", "target" if r > 0 else "stop", r)
        d = learning.digest(self.conn)
        self.assertEqual(d["by_confidence"]["high"]["n"], 5)
        self.assertAlmostEqual(d["by_confidence"]["high"]["avg_r"], 0.5)
        self.assertEqual(d["by_direction"]["long"]["n"], 5)
        self.assertIn("avg_r_stderr", d)

    def test_reflection_flows_into_digest(self):
        self._scored_plan("long", "high", "target", 1.5)
        ledger.record_reflection(self.conn, "2026-06-12",
                                 "VERDICT - NO CHANGE: keep collecting data.")
        d = learning.digest(self.conn)
        self.assertIn("keep collecting data", d["weekly_reflection"])

    def test_backup_snapshots_the_bank(self):
        self._scored_plan("long", "high", "target", 1.5)
        dest = pathlib.Path(self.tmp.name) / "backups" / "snap.db"
        ledger.backup(self.conn, dest)
        copy = ledger.connect(dest)
        self.assertEqual(copy.execute("SELECT COUNT(*) AS n FROM plans").fetchone()["n"], 1)
        copy.close()


if __name__ == "__main__":
    unittest.main()
