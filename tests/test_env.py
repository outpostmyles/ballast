"""The .env loader: one obvious file for secrets, never overriding real env."""

import os
import pathlib
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast.jobs import load_env


class LoadEnv(unittest.TestCase):
    def test_reads_pastes_skips_comments_never_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / ".env").write_text(
                "# comment\n"
                "ballast_TEST_KEY=abc123\n"
                "ballast_TEST_QUOTED='secret'\n"
                "ballast_TEST_EXISTING=from-file\n"
                "ballast_TEST_EMPTY=\n"
                "not a kv line\n"
            )
            os.environ["ballast_TEST_EXISTING"] = "from-shell"
            try:
                load_env(root)
                self.assertEqual(os.environ["ballast_TEST_KEY"], "abc123")
                self.assertEqual(os.environ["ballast_TEST_QUOTED"], "secret")
                self.assertEqual(os.environ["ballast_TEST_EXISTING"], "from-shell")
                self.assertNotIn("ballast_TEST_EMPTY", os.environ)
            finally:
                for k in ("ballast_TEST_KEY", "ballast_TEST_QUOTED", "ballast_TEST_EXISTING"):
                    os.environ.pop(k, None)

    def test_missing_file_is_fine(self):
        with tempfile.TemporaryDirectory() as tmp:
            load_env(pathlib.Path(tmp))  # must not raise


if __name__ == "__main__":
    unittest.main()
