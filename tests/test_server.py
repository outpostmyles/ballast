"""Terminal smoke test: real HTTP server on an ephemeral port, tmp configs."""

import json
import pathlib
import sys
import tempfile
import threading
import tomllib
import unittest
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast import jobs, server

CONFIG = pathlib.Path(__file__).resolve().parents[1] / "config" / "rails.toml"
with open(CONFIG, "rb") as f:
    RAILS = tomllib.load(f)

ACCOUNTS = {
    "seed_date": "2026-06-11",  # snapshot = end of prior session; today's fills count
    "account": [
        dict(id="EVAL000000000001", kind="flex_eval", balance=50600.0, mll=48600.0,
             profit_total=600.0, profit_target=3000.0, best_day=360.0, trading_days=12),
        dict(id="DRCT000000000001", kind="direct", balance=50000.0, mll=48000.0,
             profit_total=0.0, profit_target=3000.0, best_day=300.0, trading_days=12),
    ],
}


class TerminalSmoke(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        settings = {
            "paths": {"db": "ballast.db", "kill_switch": "KILL"},
            "schedule": {"enabled": False, "plan_at": "08:45", "score_at": "16:15"},
            "server": {"host": "127.0.0.1", "port": 0},
            "data": {"symbol": "MES"},
            "delivery": {"webhook_env": "X"},
            "models": {"planner": "m"},
        }
        self.cfg = jobs.Configs(pathlib.Path(self.tmp.name), ACCOUNTS, RAILS, settings)
        self.httpd = server.make_server(self.cfg, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def _get(self, path):
        return urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5)

    def test_page_and_state(self):
        page = self._get("/").read().decode()
        self.assertIn("BALLAST", page)
        self.assertIn("Log a fill", page)

        state = json.load(self._get("/api/state"))
        self.assertFalse(state["kill"])
        self.assertEqual(len(state["books"]["real"]), 2)
        self.assertEqual(len(state["books"]["paper"]), 2)
        self.assertEqual(state["books"]["real"][0]["need"], 120)  # the dashboard decode, live
        self.assertEqual(state["equity"]["real"][0]["total"], 100600.0)
        self.assertIsNone(state["latest_plan"])

    def test_kill_and_fill_round_trip(self):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/kill",
                                     data=b"", method="POST")
        urllib.request.urlopen(req, timeout=5)
        self.assertTrue(json.load(self._get("/api/state"))["kill"])

        body = b"account=EVAL000000000001&direction=long&qty=3&pnl=150.25&note=t"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/fill",
                                     data=body, method="POST")
        urllib.request.urlopen(req, timeout=5)
        state = json.load(self._get("/api/state"))
        self.assertEqual(state["fills"][0]["pnl"], 150.25)
        self.assertEqual(state["books"]["real"][0]["today"], 150.25)


if __name__ == "__main__":
    unittest.main()
