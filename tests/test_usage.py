"""Token accounting — pricing arithmetic, and the guarantee that accounting can
never break a trading job.

The second property is the important one: `note()` runs immediately after a
successful API call and `flush()` runs inside ledger.log_run. If either could
raise, a bookkeeping feature would be able to destroy a plan or a score. These
tests feed both of them garbage on purpose.
"""

import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast import ledger, usage


class Fake:
    """Stands in for an SDK response/usage object."""
    def __init__(self, **kw):
        self.__dict__.update(kw)


def resp(**kw):
    return Fake(usage=Fake(**kw))


class Pricing(unittest.TestCase):
    def test_known_models_and_date_suffixes(self):
        self.assertEqual(usage.price_of("claude-opus-4-8"), (5.00, 25.00))
        self.assertEqual(usage.price_of("claude-sonnet-4-6"), (3.00, 15.00))
        # a dated snapshot id must resolve to its base model, not the fallback
        self.assertEqual(usage.price_of("claude-haiku-4-5-20251001"), (1.00, 5.00))

    def test_unknown_model_assumes_top_tier(self):
        # Never under-report an unrecognised model: the fallback must equal the
        # most expensive tier actually in PRICES, not merely the Opus tier. A
        # review caught these disagreeing (fallback was $5/$25 vs Fable's
        # $10/$50), so assert the invariant rather than a hardcoded pair.
        self.assertEqual(usage.price_of("claude-something-new"), (10.00, 50.00))
        self.assertEqual(usage._FALLBACK, max(usage.PRICES.values()))

    def test_flush_rolls_back_so_return_zero_means_nothing_written(self):
        """`return 0` claims nothing was written; without a rollback a partial
        batch survives in an open transaction and lands on the next commit."""
        calls = []

        class Conn:
            def executemany(self, *a):
                raise RuntimeError("boom")
            def commit(self):
                calls.append("commit")
            def rollback(self):
                calls.append("rollback")

        usage.note("x", "claude-opus-4-8", resp(input_tokens=1, output_tokens=1))
        self.assertEqual(usage.flush(Conn(), job="j", date="d"), 0)
        self.assertIn("rollback", calls)

    def test_cost_arithmetic(self):
        # 1M in + 1M out on Opus = $5 + $25
        self.assertAlmostEqual(usage.cost_usd("claude-opus-4-8", 1_000_000, 1_000_000), 30.0)
        # cache write is 1.25x input, cache read is 0.1x input
        self.assertAlmostEqual(
            usage.cost_usd("claude-opus-4-8", cache_write_tokens=1_000_000), 6.25)
        self.assertAlmostEqual(
            usage.cost_usd("claude-opus-4-8", cache_read_tokens=1_000_000), 0.50)
        # web search is $10 per 1000 requests
        self.assertAlmostEqual(usage.cost_usd("claude-sonnet-4-6", web_searches=5), 0.05)

    def test_the_news_scan_shape_is_priced_sanely(self):
        # ~225k input tokens + a short digest on Sonnet, as measured by the audit
        c = usage.cost_usd("claude-sonnet-4-6", 225_000, 1_200, web_searches=5)
        self.assertGreater(c, 0.55)
        self.assertLess(c, 0.85)


class NeverRaises(unittest.TestCase):
    def setUp(self):
        usage.reset()

    def tearDown(self):
        usage.reset()

    def test_note_survives_garbage(self):
        for bad in (None, object(), Fake(), Fake(usage=None), Fake(usage=object()),
                    resp(input_tokens="not-a-number")):
            usage.note("x", "claude-opus-4-8", bad)  # must not raise

    def test_note_records_a_good_response(self):
        usage.note("news", "claude-sonnet-4-6", resp(input_tokens=1000, output_tokens=100))
        self.assertEqual(usage.pending_count(), 1)

    def test_buffer_is_bounded(self):
        for _ in range(usage._MAX_PENDING + 50):
            usage.note("x", "claude-opus-4-8", resp(input_tokens=1, output_tokens=1))
        self.assertLessEqual(usage.pending_count(), usage._MAX_PENDING)

    def test_flush_survives_a_broken_conn(self):
        usage.note("x", "claude-opus-4-8", resp(input_tokens=1, output_tokens=1))
        self.assertEqual(usage.flush(object(), job="j", date="d"), 0)  # must not raise
        # buffer is cleared even on failure, so this run's cost can't be
        # mis-attributed to the next run
        self.assertEqual(usage.pending_count(), 0)


class Persistence(unittest.TestCase):
    def setUp(self):
        usage.reset()
        self.conn = ledger.connect(":memory:")

    def tearDown(self):
        usage.reset()

    def test_flush_writes_and_clears(self):
        usage.note("news", "claude-sonnet-4-6",
                   resp(input_tokens=200_000, output_tokens=1_000,
                        server_tool_use=Fake(web_search_requests=3)))
        self.assertEqual(usage.flush(self.conn, job="plan", date="2026-07-28"), 1)
        self.assertEqual(usage.pending_count(), 0)
        row = self.conn.execute("SELECT * FROM usage").fetchone()
        self.assertEqual(row["call"], "news")
        self.assertEqual(row["job"], "plan")
        self.assertEqual(row["input_tokens"], 200_000)
        self.assertEqual(row["web_searches"], 3)
        self.assertGreater(row["cost_usd"], 0)

    def test_log_run_flushes_automatically(self):
        """The whole no-signature-churn design rests on this: call sites only
        buffer, and every scheduled run banks its own cost via log_run."""
        usage.note("planner", "claude-opus-4-8", resp(input_tokens=20_000, output_tokens=3_000))
        ledger.log_run(self.conn, "plan", "2026-07-28", True, "long MES x2")
        rows = self.conn.execute("SELECT job, call FROM usage").fetchall()
        self.assertEqual([(r["job"], r["call"]) for r in rows], [("plan", "planner")])

    def test_summary_groups_by_call(self):
        usage.note("news", "claude-sonnet-4-6", resp(input_tokens=200_000, output_tokens=1_000))
        usage.note("planner", "claude-opus-4-8", resp(input_tokens=20_000, output_tokens=3_000))
        usage.flush(self.conn, job="plan", date="2026-07-28")
        s = usage.summary(self.conn)
        self.assertEqual(len(s["by_call"]), 2)
        self.assertAlmostEqual(s["total_usd"], sum(c["cost_usd"] for c in s["by_call"]), places=4)
        # sorted most-expensive first — the news scan is expected to lead
        self.assertEqual(s["by_call"][0]["call"], "news")

    def test_summary_survives_a_broken_conn(self):
        self.assertEqual(usage.summary(object()), {})


if __name__ == "__main__":
    unittest.main()
