"""The shadow book: every rails-passing plan is hypothetically executed.

Paper twins of the four accounts start from the same dashboard seed as the
real ones and evolve only through simulated fills — never reconciled. They
answer the question plan-by-plan scoring can't: would following this system
mechanically have passed the evals and stayed inside every the prop firm rule?

Orders are placed against the TWINS' own rule-state (their budgets diverge
from the real accounts as the books diverge), settled after the close against
1-minute bars with the scorer's conservative assumptions.
"""

from __future__ import annotations

import json

from . import ledger
from . import rails as railsmod
from . import scorer
from .data.base import Bar
from .models import POINT_VALUE, TradePlan


def place(conn, plan_id: int, plan: TradePlan, paper_states, rails_cfg,
          now=None, kill_switch: bool = False) -> list[tuple[str, int]]:
    """Run rails against each paper twin and book working orders for the allowed.

    A twin never holds opposite-direction working orders for the same day (a
    midday plan against a still-working premarket plan would be the banned
    hedge if copied live) — same-direction stacking is allowed up to the
    trades/day rail.
    """
    working_dir = {row["account_id"]: json.loads(row["plan_json"])["direction"]
                   for row in conn.execute(
                       "SELECT po.account_id, p.plan_json FROM paper_orders po"
                       " JOIN plans p ON p.id = po.plan_id"
                       " WHERE po.status='working' AND po.date=?", (plan.date,))}
    placed = []
    for st in paper_states:
        if working_dir.get(st.id) not in (None, plan.direction):
            continue  # opposite-direction order already working — hedging guard
        v = railsmod.check_plan(plan, st, rails_cfg, now=now, kill_switch=kill_switch)
        if v.allowed:
            conn.execute(
                "INSERT INTO paper_orders(plan_id,account_id,date,contracts) VALUES (?,?,?,?)",
                (plan_id, st.id, plan.date, v.contracts),
            )
            placed.append((st.id, v.contracts))
    conn.commit()
    return placed


def settle(conn, date: str, bars: list[Bar], rails_cfg: dict | None = None,
           void_stale: bool = False) -> list[dict]:
    """Fill or expire the day's working orders and write paper fills (net of friction).
    With void_stale, orders whose plan was dead on arrival (target already met at
    window open — the freshness guard) are voided, mirroring the scoring book."""
    rows = conn.execute(
        "SELECT po.id, po.plan_id, po.account_id, po.contracts, p.plan_json"
        " FROM paper_orders po JOIN plans p ON p.id = po.plan_id"
        " WHERE po.status='working' AND po.date=?",
        (date,),
    ).fetchall()
    results = []
    for row in rows:
        plan = TradePlan(**json.loads(row["plan_json"]))
        if void_stale and scorer.stale_at_window_open(plan, bars):
            conn.execute(
                "UPDATE paper_orders SET status='voided', outcome='voided_stale' WHERE id=?",
                (row["id"],),
            )
            results.append({"account": row["account_id"], "outcome": "voided_stale",
                            "pnl": 0.0})
            continue
        s = scorer.score_plan(plan, bars)
        if not s.triggered:
            conn.execute(
                "UPDATE paper_orders SET status='expired', outcome='no_fill' WHERE id=?",
                (row["id"],),
            )
            results.append({"account": row["account_id"], "outcome": "no_fill", "pnl": 0.0})
            continue
        sign = 1.0 if plan.direction == "long" else -1.0
        friction = rails_cfg["global"].get("friction_per_contract", 0.0) if rails_cfg else 0.0
        pnl = round((sign * (s.exit - s.entry) * POINT_VALUE[plan.instrument] - friction)
                    * row["contracts"], 2)
        conn.execute(
            "UPDATE paper_orders SET status='filled', outcome=?, entry=?, exit=?, pnl=? WHERE id=?",
            (s.outcome, s.entry, s.exit, pnl, row["id"]),
        )
        ledger.log_fill(conn, row["account_id"], date, plan.instrument, plan.direction,
                        row["contracts"], pnl, s.entry, s.exit,
                        note=f"paper settle plan#{row['plan_id']} ({s.outcome})", book="paper")
        results.append({"account": row["account_id"], "outcome": s.outcome, "pnl": pnl})
    conn.commit()
    return results
