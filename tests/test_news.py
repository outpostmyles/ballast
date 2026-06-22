"""News digest caching: scan the wire once per day, reuse across all slots."""

import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast import ledger, news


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


if __name__ == "__main__":
    unittest.main()
