"""Performance memory: scored history distilled into a digest the planner reads
every morning.

This is calibration, not training — no weights change anywhere. The digest
tells the planner how its recent calls actually performed (fill rate, average
R, by confidence, by direction) so judgment inside the rails can adapt:
demand cleaner setups, shrink size, or no-trade when the recent edge is
negative. Small samples are labeled as noise so the model doesn't overfit to
its first lucky week. The rails themselves never loosen from anything here.
"""

from __future__ import annotations

import datetime as dt
import json
import statistics

# A bucket (by-confidence, by-direction, ...) appears in the digest only once it
# has this many filled trades. Below it, a pattern is an anecdote, not evidence —
# this is the structural guard against "one loss bans the setup" overfitting.
MIN_BUCKET_N = 5


def digest(conn, last_n: int = 30) -> dict:
    rows = conn.execute(
        "SELECT p.plan_json, s.outcome, s.r_multiple, s.triggered"
        " FROM plans p JOIN scores s ON s.plan_id = p.id"
        " ORDER BY p.date DESC, p.id DESC LIMIT ?",
        (last_n,),
    ).fetchall()
    if not rows:
        return {"note": "no scored history yet — these first weeks are calibration; stay conservative"}

    filled = [r for r in rows if r["triggered"]]
    rs = [r["r_multiple"] for r in filled if r["r_multiple"] is not None]
    out: dict = {
        "scored_plans": len(rows),
        "filled": len(filled),
        "never_filled": len(rows) - len(filled),
        "avg_r_when_filled": round(sum(rs) / len(rs), 2) if rs else None,
        "target_hit_rate": round(
            sum(1 for r in filled if r["outcome"] == "target") / len(filled), 2
        ) if filled else None,
    }

    if len(rs) >= 2:
        out["avg_r_stderr"] = round(statistics.stdev(rs) / len(rs) ** 0.5, 2)

    by_conf: dict = {}
    by_dir: dict = {}
    for r in filled:
        plan = json.loads(r["plan_json"])
        for key, bucket in ((plan.get("confidence", "?"), by_conf),
                            (plan.get("direction", "?"), by_dir)):
            b = bucket.setdefault(key, {"n": 0, "sum_r": 0.0})
            b["n"] += 1
            b["sum_r"] += r["r_multiple"] or 0.0
    for name, bucket in (("by_confidence", by_conf), ("by_direction", by_dir)):
        gated = {k: {"n": v["n"], "avg_r": round(v["sum_r"] / v["n"], 2)}
                 for k, v in bucket.items() if v["n"] >= MIN_BUCKET_N}
        if gated:
            out[name] = gated
    lessons = [r["lesson"] for r in conn.execute(
        "SELECT lesson FROM scores WHERE lesson IS NOT NULL"
        " ORDER BY plan_id DESC LIMIT 5").fetchall()]
    if lessons:
        out["recent_lessons"] = lessons
    refl = conn.execute(
        "SELECT body FROM reflections ORDER BY week_ending DESC LIMIT 1").fetchone()
    if refl:
        out["weekly_reflection"] = refl["body"][:1500]
    if len(rows) < 30:
        out["note"] = (f"sample is small (n={len(rows)}) — ~30 scored plans is the bare "
                       "minimum for inference, 100+ for reliable metrics; treat patterns "
                       "as noise until then")
    return out


REFLECT_SYSTEM = """You are the weekly review desk of Ballast. You receive one week
of plans, scores, lessons, and options results plus cumulative stats. Write the weekly
reflection that next week's planners will read.

Epistemic constitution — non-negotiable:
- A single trade proves nothing. Look for repeated outcomes under near-identical
  conditions, never isolated wins or losses.
- Evidence tiers by bucket sample size: n<10 = anecdote (watch list only),
  10-19 = weak evidence (hypothesis, no action), >=20 = actionable finding.
  ~30 total scored trades is the bare minimum for any inference at all.
- Separate process from outcome: a stopped-out plan with sound level logic and
  controlled -1R is GOOD process; a winner that violated its own thesis is BAD
  process. Judge the process; count the outcomes.
- Trades cluster in time and share regimes — a same-week streak is closer to one
  observation than five. Say so when it applies.
- NEVER recommend banning a setup category from a small sample. The default
  recommendation is "collect more data, vary nothing."
- Strategy or prompt changes require the human's sign-off; you may only propose.

Output exactly these sections, plain text:
WEEK IN NUMBERS — counts, net R, net $, fill rate, options results.
WHAT THE DATA SUPPORTS — only claims passing the evidence tiers; if nothing
qualifies, say "Nothing yet meets the evidence bar."
HYPOTHESES TO WATCH — explicitly labeled non-actionable observations.
PROCESS NOTES — discipline, sizing, exit placement quality, independent of P&L.
VERDICT — either "NO CHANGE: keep collecting data." or "PROPOSED CHANGE (needs
human review): ..." with the evidence cited."""


def run_reflect(cfg, conn, date: str) -> dict:
    """Friday-close structured review — the bank the system reflects on. Stored,
    surfaced on the dashboard, and fed to both planners via the digest."""
    try:
        import os

        import anthropic

        from . import ledger

        if not os.environ.get("ANTHROPIC_API_KEY"):
            return {"ok": False, "detail": "no API key"}
        week_ago = (dt.date.fromisoformat(date) - dt.timedelta(days=7)).isoformat()
        plans = [{
            "date": r["date"], "slot": r["slot"],
            "plan": {k: v for k, v in json.loads(r["plan_json"]).items()
                     if k in ("direction", "confidence", "levels_used", "no_trade",
                              "entry_low", "entry_high", "stop", "target")},
            "outcome": r["outcome"], "r": r["r_multiple"], "lesson": r["lesson"],
        } for r in conn.execute(
            "SELECT p.date, p.slot, p.plan_json, s.outcome, s.r_multiple, s.lesson"
            " FROM plans p LEFT JOIN scores s ON s.plan_id=p.id"
            " WHERE p.date > ? ORDER BY p.id", (week_ago,)).fetchall()]
        opts = [{
            "contract": r["contract"], "status": r["status"], "pnl": r["pnl"],
            "confidence": r["confidence"], "thesis": (r["thesis"] or "")[:120],
        } for r in conn.execute(
            "SELECT * FROM option_plays WHERE date > ? OR exit_date > ?",
            (week_ago, week_ago)).fetchall()]
        payload = {
            "week_ending": date,
            "futures_plans": plans,
            "options_plays": opts,
            "cumulative_futures": {k: v for k, v in digest(conn).items()
                                   if k != "weekly_reflection"},
            "cumulative_options": ledger.option_stats(conn),
        }
        client = anthropic.Anthropic()
        resp = client.messages.create(
            model=cfg.settings["models"].get("reflector", "claude-sonnet-4-6"),
            max_tokens=2000,
            system=REFLECT_SYSTEM,
            messages=[{"role": "user", "content": json.dumps(payload)}],
        )
        body = "\n".join(b.text for b in resp.content if b.type == "text").strip()
        if not body:
            return {"ok": False, "detail": "empty reflection"}
        ledger.record_reflection(conn, date, body)
        return {"ok": True, "detail": f"weekly reflection stored ({len(body)} chars)"}
    except Exception as e:
        return {"ok": False, "detail": f"{type(e).__name__}: {e}"}


def write_stock_lesson(idea, exit_price, alpha_pct, settings) -> str | None:
    """One-sentence post-mortem when a stock idea resolves at its horizon."""
    try:
        import os

        import anthropic

        if not os.environ.get("ANTHROPIC_API_KEY"):
            return None
        payload = {
            "ticker": idea["ticker"], "entry": idea["entry_price"], "exit": exit_price,
            "thesis": idea["thesis"], "invalidation": idea["invalidation"],
            "alpha_vs_qqq_pct": alpha_pct, "context": idea["context_json"],
        }
        client = anthropic.Anthropic()
        resp = client.messages.create(
            model=settings["models"].get("reviewer", "claude-haiku-4-5"),
            max_tokens=220,
            system=("You review one resolved stock idea from a value desk, judged on "
                    "alpha vs QQQ. Write ONE sentence on the transferable lesson: was the "
                    "valuation/quality read right, was the thesis sound, did it beat the "
                    "index and why or why not. No praise, no boilerplate."),
            messages=[{"role": "user", "content": json.dumps(payload)}],
        )
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        return text or None
    except Exception:
        return None


def write_lesson(plan, score, context_json, settings) -> str | None:
    """One-sentence post-mortem from the reviewer tier. Never raises — a failed
    review must never block scoring."""
    try:
        import os

        import anthropic

        if not os.environ.get("ANTHROPIC_API_KEY"):
            return None
        from dataclasses import asdict

        payload = {
            "plan": asdict(plan),
            "result": {"triggered": score.triggered, "outcome": score.outcome,
                       "r_multiple": score.r_multiple, "mae_r": score.mae,
                       "mfe_r": score.mfe},
            "market_brief": json.loads(context_json) if context_json else None,
        }
        client = anthropic.Anthropic()
        resp = client.messages.create(
            model=settings["models"].get("reviewer", "claude-haiku-4-5"),
            max_tokens=200,
            system=(
                "You review one scored futures trade plan from a discipline-layer "
                "system. Write ONE sentence (two max) capturing the transferable "
                "lesson: what about the level choice, regime read, stop placement, "
                "or sizing worked or failed. If the plan never filled, judge the "
                "entry placement. No praise, no fluff, no hedging boilerplate."
            ),
            messages=[{"role": "user", "content": json.dumps(payload)}],
        )
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        return text or None
    except Exception:
        return None
