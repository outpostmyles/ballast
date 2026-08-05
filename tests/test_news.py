"""News digest caching: scan the wire once per day, reuse across all slots.

Plus the digest's CONTENT contract. The digest is fed verbatim to the planners,
so what it contains is a correctness question, not a cosmetic one. Measured
2026-07-30: 29 of the first 33 stored digests opened with the model narrating
its own search tool ("I've hit a rate limit... let me compile from what I
have"), and that reached the planners as if it were market context. On 07-30 it
also reconstructed from partial data and listed the PREVIOUS session's FOMC
decision as an upcoming 2:00 PM event — and the options desk declined citing it.
"""

import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast import ledger, news
from ballast.news import PROMPT, _strip_preamble


class NewsCache(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = ledger.connect(pathlib.Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_cache_roundtrip(self):
        self.assertIsNone(ledger.get_news(self.conn, "2026-06-16"))
        ledger.save_news(self.conn, "2026-06-16", "FOMC day 1. Tone: mixed.")
        self.assertEqual(ledger.get_news(self.conn, "2026-06-16"), "FOMC day 1. Tone: mixed.")

    def test_for_day_reuses_cache_without_rescanning(self):
        ledger.save_news(self.conn, "2026-06-16", "cached digest")
        orig = news.scan
        news.scan = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("scan must not run when the day is already cached"))
        try:
            self.assertEqual(news.for_day(self.conn, "2026-06-16", {}), "cached digest")
        finally:
            news.scan = orig

    def test_for_day_scans_once_then_serves_cache(self):
        calls = {"n": 0}
        orig = news.scan

        def fake(date, settings):
            calls["n"] += 1
            return "fresh digest"
        news.scan = fake
        try:
            a = news.for_day(self.conn, "2026-06-16", {})   # scans
            b = news.for_day(self.conn, "2026-06-16", {})   # cached
            c = news.for_day(self.conn, "2026-06-16", {})   # cached
        finally:
            news.scan = orig
        self.assertEqual((a, b, c), ("fresh digest",) * 3)
        self.assertEqual(calls["n"], 1)  # the wire was hit exactly once

    def test_failed_scan_is_not_cached(self):
        orig = news.scan
        news.scan = lambda *a, **k: None
        try:
            self.assertIsNone(news.for_day(self.conn, "2026-06-16", {}))
            self.assertIsNone(ledger.get_news(self.conn, "2026-06-16"))  # nothing stored
        finally:
            news.scan = orig


BODY = ("**OVERNIGHT / EARLY MOVERS**\n\nMES +0.4%, NQ +0.7%. SPY $731.78. "
        "Treasuries stalled after three days of gains. Chip selloff continues "
        "with the Nasdaq-100 in correction territory after Wednesday's decline. "
        "Oil climbing, cited as partial support for futures this morning.\n\n"
        "**SCHEDULE (ET)**\n- 08:30 Q2 GDP advance\n- Post-close: Apple earnings\n\n"
        "Tone: mixed - chips weak but futures firm")


class StripPreamble(unittest.TestCase):
    """The deterministic half of the fix — it works even when the model ignores
    the prompt rules, which is exactly why it exists alongside them."""

    def test_strips_rate_limit_narration_before_a_rule(self):
        raw = ("It seems I'm hitting a rate limit on web searches. Let me work with "
               "the data already retrieved.\n\n---\n\n## MES BRIEF\n\n" + BODY)
        out = _strip_preamble(raw)
        self.assertTrue(out.startswith("## MES BRIEF"))
        self.assertNotIn("rate limit", out)

    def test_strips_narration_before_a_header(self):
        raw = "I have gathered sufficient information.\n\n## MES BRIEF\n\n" + BODY
        out = _strip_preamble(raw)
        self.assertTrue(out.startswith("## MES BRIEF"))
        self.assertNotIn("gathered", out)

    def test_strips_narration_before_a_bold_line(self):
        raw = "I've hit a search limit. Compiling now.\n\n" + BODY
        out = _strip_preamble(raw)
        self.assertTrue(out.startswith("**OVERNIGHT"))
        self.assertNotIn("search limit", out)

    def test_clean_digest_is_left_alone(self):
        raw = "## MES BRIEF\n\n" + BODY
        self.assertEqual(_strip_preamble(raw), raw.strip())

    def test_never_guts_a_digest(self):
        """Must fail SAFE: if cutting would leave a stub, keep the original. A
        short digest is recoverable; an empty one silently removes the planner's
        only non-price input."""
        raw = "Preamble here.\n\n## TINY\n\nToo short to be a digest."
        self.assertEqual(_strip_preamble(raw), raw.strip())

    def test_handles_no_markers_and_empty(self):
        self.assertEqual(_strip_preamble("just prose, no markers"), "just prose, no markers")
        self.assertEqual(_strip_preamble(""), "")

    def test_body_content_survives_intact(self):
        raw = "Narration.\n\n---\n\n## MES BRIEF\n\n" + BODY
        out = _strip_preamble(raw)
        self.assertIn("Tone: mixed", out)      # the required last line
        self.assertIn("Q2 GDP advance", out)   # the schedule
        self.assertIn("SPY $731.78", out)      # the numbers


class PromptRules(unittest.TestCase):
    def test_prompt_states_the_search_budget(self):
        p = PROMPT.format(date="2026-07-30", max_uses=3)
        self.assertIn("budget of 3 web searches", p)
        self.assertNotIn("{max_uses}", p)
        self.assertNotIn("{date}", p)

    def test_prompt_forbids_both_observed_failures(self):
        p = PROMPT.format(date="2026-07-30", max_uses=3).lower()
        self.assertIn("emit only the digest", p)        # no tool narration
        self.assertIn("never carry an event forward", p)  # no stale FOMC
        self.assertIn("omit it", p)


if __name__ == "__main__":
    unittest.main()
