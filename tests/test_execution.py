"""The Phase-2 dry-run rail: no network capability exists, payloads are correct
and rails-clamped, and arming is double-gated (evidence AND human) — provably
refusing today."""

import json
import pathlib
import sys
import tempfile
import tomllib
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast import execution, graduation, jobs, ledger
from ballast.models import TradePlan, Verdict
from ballast.scorer import Score

RAILS = tomllib.load(open(pathlib.Path(__file__).resolve().parents[1] / "config" / "rails.toml", "rb"))
SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "ballast" / "execution.py"
PLAN_JSON = json.dumps({
    "date": "2026-06-12", "instrument": "MES", "direction": "long",
    "entry_low": 6000.0, "entry_high": 6002.0, "stop": 5994.0, "target": 6014.0,
    "contracts": 2, "valid_from": "09:30", "valid_until": "15:30",
    "rationale": "t", "confidence": "medium", "no_trade": False,
})


def plan(**over) -> TradePlan:
    base = dict(date="2026-06-12", instrument="MES", direction="long",
                entry_low=6000.0, entry_high=6002.0, stop=5994.0, target=6014.0,
                contracts=3, valid_from="09:30", valid_until="15:30", rationale="t")
    base.update(over)
    return TradePlan(**base)


class NoNetworkGuarantee(unittest.TestCase):
    # stdlib/third-party network + process-escape primitives
    BANNED = ("urllib", "socket", "http", "requests", "httpx", "aiohttp",
              "websocket", "ssl", "ftplib", "smtplib", "xmlrpc",
              "subprocess", "os", "ctypes", "asyncio")
    # repo-internal modules that carry network capability — the realistic
    # smuggling route (delivery.discord.post is a generic HTTP POST)
    BANNED_INTERNAL = ("delivery", "data", "news", "planner", "oplanner",
                       "splanner", "learning")
    ALLOWED_INTERNAL = {"graduation", "ledger", "models"}  # verified network-free

    def test_execution_module_imports_no_network_capability(self):
        """The structural promise: no send path can exist in this module. Checked
        on the AST — absolute AND relative imports — so if this ever fails,
        someone added network(-capable) code to the execution rail before
        graduation: exactly the change that must be human-reviewed."""
        import ast
        tree = ast.parse(SRC.read_text())
        absolute, internal = set(), set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                absolute.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:  # relative: from . import X / from .pkg import X
                    if node.module:
                        internal.add(node.module.split(".")[0])
                    else:
                        internal.update(a.name.split(".")[0] for a in node.names)
                elif node.module:
                    absolute.add(node.module.split(".")[0])
        hits = absolute & set(self.BANNED)
        self.assertFalse(hits, f"banned imports in execution.py: {hits}")
        smuggled = internal & set(self.BANNED_INTERNAL)
        self.assertFalse(smuggled,
                         f"network-capable internal modules imported: {smuggled}")
        self.assertTrue(internal <= self.ALLOWED_INTERNAL,
                        f"unvetted internal imports: {internal - self.ALLOWED_INTERNAL}")
        # and no dynamic-import escape hatch either
        source = SRC.read_text()
        self.assertNotIn("__import__", source)
        self.assertNotIn("importlib", source)
        self.assertNotIn("eval(", source)
        self.assertNotIn("exec(", source)

    def test_human_gate_is_type_strict(self):
        """A quoted 'false'/'no'/1 in TOML must never read as consent."""
        import tempfile
        for junk in ("false", "no", "true", 1, "yes"):
            with tempfile.TemporaryDirectory() as tmp:
                conn = ledger.connect(pathlib.Path(tmp) / "t.db")
                cfg = jobs.Configs(
                    root=pathlib.Path(tmp), rails=RAILS,
                    accounts_doc={"seed_date": "2026-06-11", "account": []},
                    settings={"data": {"symbol": "MES"}, "paths": {"db": "t.db"},
                              "execution": {"enabled": junk}})
                self.assertFalse(execution.armed(cfg, conn)["human_gate"],
                                 f"human gate opened by non-boolean {junk!r}")
                conn.close()


class OrderPayload(unittest.TestCase):
    def test_long_payload_mirrors_scorer_conservatism(self):
        v = Verdict(account_id="EVAL000000000001", status="clamped", contracts=2)
        pl = execution.build_order_payload(plan(), v)
        self.assertEqual(pl["action"], "buy")
        self.assertEqual(pl["quantity"], 2)          # rails-clamped, not the raw 3
        self.assertEqual(pl["limitPrice"], 6002.0)   # worst edge for a long
        self.assertEqual(pl["stopLoss"]["stopPrice"], 5994.0)
        self.assertEqual(pl["takeProfit"]["limitPrice"], 6014.0)
        self.assertTrue(pl["isAutomated"])           # exchange compliance
        self.assertEqual(pl["version"], execution.PAYLOAD_VERSION)

    def test_short_uses_low_edge_and_sell(self):
        v = Verdict(account_id="A", status="ok", contracts=1)
        pl = execution.build_order_payload(
            plan(direction="short", stop=6008.0, target=5990.0), v)
        self.assertEqual(pl["action"], "sell")
        self.assertEqual(pl["limitPrice"], 6000.0)   # worst edge for a short


class DryRunLedger(unittest.TestCase):
    def test_only_allowed_verdicts_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = ledger.connect(pathlib.Path(tmp) / "t.db")
            pid = ledger.record_plan(conn, "2026-06-12", PLAN_JSON, "[]")
            verdicts = [Verdict(account_id="A", status="ok", contracts=3),
                        Verdict(account_id="B", status="vetoed", contracts=0),
                        Verdict(account_id="C", status="clamped", contracts=1)]
            n = execution.record_dry_runs(conn, pid, plan(), verdicts)
            self.assertEqual(n, 2)                   # the veto banked nothing
            rows = conn.execute("SELECT account_id, payload_json FROM exec_dryruns"
                                " ORDER BY id").fetchall()
            self.assertEqual([r["account_id"] for r in rows], ["A", "C"])
            self.assertEqual(json.loads(rows[1]["payload_json"])["quantity"], 1)
            self.assertEqual(ledger.exec_dryrun_count(conn), 2)
            conn.close()


class ArmingGates(unittest.TestCase):
    """arm() must refuse today, and must require BOTH gates even in a synthetic
    graduated world."""

    def _cfg(self, tmp, enabled=False):
        return jobs.Configs(
            root=pathlib.Path(tmp), rails=RAILS,
            accounts_doc={"seed_date": "2026-06-11", "account": [
                dict(id="EVAL000000000001", kind="flex_eval", balance=50000.0,
                     mll=48000.0, profit_total=0.0, profit_target=3000.0,
                     best_day=0.0, trading_days=0)]},
            settings={"data": {"symbol": "MES"}, "paths": {"db": "t.db"},
                      "execution": {"enabled": enabled}})

    def _graduate(self, conn):
        # 22 scored fills at a uniform +1.0R -> count passes, CI collapses to +1.0
        for _ in range(22):
            pid = ledger.record_plan(conn, "2026-06-12", PLAN_JSON, "[]")
            ledger.record_score(conn, pid, Score(True, "target", 6002.0, 6014.0,
                                                 1.0, -0.1, 1.2), "2026-06-12T16:10:00")
        # twins: two +100 days -> net positive, best-day share exactly at the 50% cap
        ledger.log_fill(conn, "EVAL000000000001", "2026-06-12", "MES", "long", 1,
                        100.0, book="paper")
        ledger.log_fill(conn, "EVAL000000000001", "2026-06-15", "MES", "long", 1,
                        100.0, book="paper")

    def test_arm_refuses_today(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = ledger.connect(pathlib.Path(tmp) / "t.db")
            cfg = self._cfg(tmp)
            state = execution.armed(cfg, conn)
            self.assertFalse(state["armed"])
            self.assertFalse(state["evidence_gate"])
            with self.assertRaises(RuntimeError) as ctx:
                execution.arm(cfg, conn)
            self.assertIn("Phase 2 locked", str(ctx.exception))
            conn.close()

    def test_evidence_alone_is_not_enough(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = ledger.connect(pathlib.Path(tmp) / "t.db")
            cfg = self._cfg(tmp, enabled=False)
            self._graduate(conn)
            self.assertTrue(graduation.scorecard(cfg, conn)["graduated"])  # sanity
            state = execution.armed(cfg, conn)
            self.assertTrue(state["evidence_gate"])
            self.assertFalse(state["armed"])         # human gate still closed
            with self.assertRaises(RuntimeError) as ctx:
                execution.arm(cfg, conn)
            self.assertIn("human gate", str(ctx.exception))
            conn.close()

    def test_both_gates_arm(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = ledger.connect(pathlib.Path(tmp) / "t.db")
            cfg = self._cfg(tmp, enabled=True)
            self._graduate(conn)
            self.assertTrue(execution.armed(cfg, conn)["armed"])
            execution.arm(cfg, conn)                 # no raise — the flag-flip world
            conn.close()


if __name__ == "__main__":
    unittest.main()
