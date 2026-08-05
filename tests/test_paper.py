"""Shadow-book lifecycle: place against the twins' own rails, settle, diverge."""

import datetime as dt
import json
import pathlib
import sys
import tempfile
import tomllib
import unittest
from dataclasses import asdict
from zoneinfo import ZoneInfo

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from ballast import ledger, paper
from ballast.data.base import Bar
from ballast.models import TradePlan

CONFIG = pathlib.Path(__file__).resolve().parents[1] / "config" / "rails.toml"
with open(CONFIG, "rb") as f:
    RAILS = tomllib.load(f)

ET = ZoneInfo("America/New_York")
MORNING = dt.datetime(2026, 6, 12, 10, 0, tzinfo=ET)

SEEDS = [
    dict(id="EVAL000000000001", kind="flex_eval", balance=50600.0, mll=48600.0,
         profit_total=600.0, profit_target=3000.0, best_day=360.0, trading_days=12),
    dict(id="DRCT000000000001", kind="direct", balance=50000.0, mll=48000.0,
         profit_total=0.0, profit_target=3000.0, best_day=300.0, trading_days=12),
]


def bar(hh, mm, o, h, l, c):
    ts = int(dt.datetime(2026, 6, 12, hh, mm, tzinfo=ET).timestamp())
    return Bar(ts=ts, open=o, high=h, low=l, close=c)


def plan(**over) -> TradePlan:
    base = dict(
        date="2026-06-12", instrument="MES", direction="long",
        entry_low=6000.0, entry_high=6002.0, stop=5994.0, target=6014.0,
        contracts=3, valid_from="09:30", valid_until="15:30", rationale="test",
    )
    base.update(over)
    return TradePlan(**base)


class PaperBook(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = ledger.connect(pathlib.Path(self.tmp.name) / "test.db")
        self.states = [ledger.build_state(s, "2026-06-11", self.conn,
                                          today="2026-06-12", book="paper")
                       for s in SEEDS]

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _record(self, p: TradePlan) -> int:
        return ledger.record_plan(self.conn, p.date, json.dumps(asdict(p)), "[]")

    def test_place_books_orders_per_twin(self):
        p = plan()
        placed = paper.place(self.conn, self._record(p), p, self.states, RAILS, now=MORNING)
        self.assertEqual([c for _, c in placed], [3, 3])

    def test_target_day_moves_only_the_paper_book(self):
        p = plan()
        paper.place(self.conn, self._record(p), p, self.states, RAILS, now=MORNING)
        bars = [bar(9, 31, 6004, 6005, 6001, 6002), bar(10, 0, 6002, 6015, 6002, 6014)]
        results = paper.settle(self.conn, "2026-06-12", bars)

        # 12 points x $5 x 3 contracts = +$180 per twin
        self.assertEqual([r["outcome"] for r in results], ["target", "target"])
        self.assertEqual([r["pnl"] for r in results], [180.0, 180.0])

        twin = ledger.build_state(SEEDS[0], "2026-06-11", self.conn,
                                  today="2026-06-12", book="paper")
        self.assertAlmostEqual(twin.balance, 50780.0)
        self.assertAlmostEqual(twin.realized_today, 180.0)

        real = ledger.build_state(SEEDS[0], "2026-06-11", self.conn, today="2026-06-12")
        self.assertAlmostEqual(real.balance, 50600.0)  # untouched

    def test_unfilled_orders_expire_clean(self):
        p = plan()
        paper.place(self.conn, self._record(p), p, self.states, RAILS, now=MORNING)
        bars = [bar(10, 0, 6010, 6012, 6008, 6011)]  # never reaches the zone
        results = paper.settle(self.conn, "2026-06-12", bars)
        self.assertEqual([r["outcome"] for r in results], ["no_fill", "no_fill"])
        statuses = [r["status"] for r in self.conn.execute("SELECT status FROM paper_orders")]
        self.assertEqual(statuses, ["expired", "expired"])

    def test_settle_is_idempotent(self):
        p = plan()
        paper.place(self.conn, self._record(p), p, self.states, RAILS, now=MORNING)
        bars = [bar(9, 31, 6004, 6005, 6001, 6002), bar(10, 0, 6002, 6015, 6002, 6014)]
        paper.settle(self.conn, "2026-06-12", bars)
        again = paper.settle(self.conn, "2026-06-12", bars)  # nothing left working
        self.assertEqual(again, [])

    def test_opposite_direction_working_order_blocks_placement(self):
        # a midday short against a still-working morning long would be the banned hedge
        p_long = plan()
        paper.place(self.conn, self._record(p_long), p_long, self.states, RAILS, now=MORNING)
        p_short = plan(direction="short", entry_low=6000.0, entry_high=6002.0,
                       stop=6008.0, target=5990.0)
        placed = paper.place(self.conn, self._record(p_short), p_short, self.states,
                             RAILS, now=MORNING)
        self.assertEqual(placed, [])

        # same-direction stacking is still allowed
        p_long2 = plan(entry_low=5995.0, entry_high=5997.0, stop=5990.0, target=6009.0)
        placed = paper.place(self.conn, self._record(p_long2), p_long2, self.states,
                             RAILS, now=MORNING)
        self.assertEqual(len(placed), 2)

    def test_freshness_guard_voids_working_orders(self):
        p = plan()
        paper.place(self.conn, self._record(p), p, self.states, RAILS, now=MORNING)
        stale = [bar(9, 31, 6015, 6016, 6013, 6014)]  # opens past the 6014 target
        results = paper.settle(self.conn, "2026-06-12", stale, rails_cfg=RAILS,
                               void_stale=True)
        self.assertEqual([r["outcome"] for r in results],
                         ["voided_stale", "voided_stale"])
        statuses = [r["status"] for r in
                    self.conn.execute("SELECT status FROM paper_orders")]
        self.assertEqual(statuses, ["voided", "voided"])
        n = self.conn.execute("SELECT COUNT(*) AS n FROM fills").fetchone()["n"]
        self.assertEqual(n, 0)  # a voided order writes no paper fill

    def test_paper_twin_ignores_real_world_snapshots_and_flags(self):
        ledger.record_snapshot(self.conn, SEEDS[0]["id"], "2026-06-12",
                               60000.0, 58000.0, 9999.0, 1.0, 99)
        ledger.set_flag(self.conn, SEEDS[1]["id"], "payout_pending", "on")
        twin0 = ledger.build_state(SEEDS[0], "2026-06-11", self.conn,
                                   today="2026-06-12", book="paper")
        twin1 = ledger.build_state(SEEDS[1], "2026-06-11", self.conn,
                                   today="2026-06-12", book="paper")
        self.assertAlmostEqual(twin0.balance, 50600.0)  # still the seed
        self.assertFalse(twin1.payout_pending)          # twins trade unencumbered


if __name__ == "__main__":
    unittest.main()
