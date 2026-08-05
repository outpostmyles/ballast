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


def load_hypotheses(root) -> list:
    """Pre-registered hypotheses (config/hypotheses.toml) — filed before their
    out-of-sample data exists; human-edited only. Fed to the weekly reflection."""
    import tomllib
    path = root / "config" / "hypotheses.toml"
    if not path.exists():
        return []
    try:
        with open(path, "rb") as f:
            return tomllib.load(f).get("hypothesis", [])
    except Exception:
        return []


def _evidence_tier(n: int) -> str:
    """The constitution's tiers applied to a confidence bucket: n<10 anecdote,
    10-19 hypothesis (no action), >=20 actionable."""
    if n >= 20:
        return "actionable"
    if n >= 10:
        return "hypothesis"
    return "anecdote"


def _calibration_verdict(buckets: list) -> str:
    by = {b["confidence"]: b for b in buckets}
    hi, md = by.get("high"), by.get("medium")
    if not hi or not md:
        return "not enough labelled fills yet to compare high vs medium"
    if hi["tier"] != "actionable" or md["tier"] != "actionable":
        return (f"insufficient data — high n={hi['n']} ({hi['tier']}), medium "
                f"n={md['n']} ({md['tier']}); need n>=20 each before trusting the label")
    if hi["avg_r"] is None or md["avg_r"] is None:
        return "insufficient R data to compare"
    if hi["avg_r"] > md["avg_r"]:
        return (f"high ({hi['avg_r']:+.2f}R) beats medium ({md['avg_r']:+.2f}R) — "
                "the confidence label carries information")
    return (f"high ({hi['avg_r']:+.2f}R) does NOT beat medium ({md['avg_r']:+.2f}R) — "
            "the confidence label looks like noise")


def calibration(conn) -> dict:
    """Read-only self-honesty check: does the model's stated confidence carry
    information — does 'high' actually beat 'medium' when filled? Buckets FILLED
    futures plans by confidence (n, avg R, win rate, target rate) each with an
    evidence tier, and answers the high-vs-medium question ONLY when both labels
    are actionable (n>=20). Measurement only: never fed to the planner (the daily
    digest is unchanged), and no Brier score at this sample size (false precision)."""
    rows = conn.execute(
        "SELECT p.plan_json, s.r_multiple, s.outcome FROM plans p"
        " JOIN scores s ON s.plan_id=p.id WHERE s.triggered=1").fetchall()
    grouped: dict = {}
    for r in rows:
        conf = json.loads(r["plan_json"]).get("confidence", "unknown")
        grouped.setdefault(conf, []).append((r["r_multiple"], r["outcome"]))

    buckets = []
    order = ["high", "medium", "low"]
    for conf in order + [c for c in grouped if c not in order]:
        items = grouped.get(conf)
        if not items:
            continue
        rs = [r for r, _ in items if r is not None]
        n = len(items)
        buckets.append({
            "confidence": conf, "n": n, "tier": _evidence_tier(n),
            "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
            "win_rate": round(sum(1 for r, _ in items if (r or 0) > 0) / n, 2),
            "target_rate": round(sum(1 for _, o in items if o == "target") / n, 2),
        })
    return {"total_filled": len(rows), "buckets": buckets,
            "verdict": _calibration_verdict(buckets)}


REFLECT_SYSTEM = """You are the weekly review desk of Ballast. You receive one week
of plans, scores, lessons, and options results plus cumulative stats. Write the weekly
reflection that next week's planners will read.

Each live (non-no-trade) plan carries a `geometry` block recorded at plan-creation
time (older plans predating this may show geometry: null — ignore those):
spot price then, whether spot was already inside the entry band, the gap from
spot to the nearest band edge (points and ATRs), stop and target distance (points and
ATRs), and the reward:risk ratio. Use it to investigate two open questions as the
sample grows — why plans fail to fill (entry bands placed too far from price at plan
time) and whether stops are too wide relative to targets (high stop_vs_atr paired with
a low rr_ratio, exits dominated by noise). Never-filled plans additionally carry
`closest_approach_pts` — how near price actually came to the band in-window — so
paired with geometry's gap_to_band you can tell "missed by a tick" from "band was
never in play". It is evidence for your analysis, not a directive, and the same
evidence tiers and human-sign-off rules below still apply.

Frozen shadow policies ride on each live plan (reflection-only, adopt nothing off
them without a pre-registered gate): `cf_immediacy_r` (market entry at the window-
open print with the plan's own stop/target distances); `cf_nostop_r` (the actual
fill held stopless to the window close — DIAGNOSTIC ONLY, can NEVER be adopted: the
rail-safety identity forbids stopless trades); and `cf_fixed_075_r` / `cf_fixed_100_r`
(the actual fill exited at a fixed 0.75R / 1.0R target instead of the next-level
target — this is H-EXIT's frozen deciding metric; compare it to actual filled R once
H-EXIT reaches its n>=20 gate, and honor the pre-registered guardrails). The `voided_stale` outcome marks a
plan cancelled by the freshness guard because its target was already met at window
open — count these separately from genuine no-fills. `pre_registrations` lists
hypotheses filed before their out-of-sample data existed: evaluate each ONLY on
data after its filing date; its frozen training set can motivate, never confirm.

No-trade slots carry a `declined_day` block — the realized range and open-to-close
drift (points and ATRs) of the session that was passed on. It measures whether the
desk's declines coincide with dead tape (discipline) or with large tradeable moves
(over-caution) — but it has NO direction, so never score a decline as a "missed
win"; drift direction alone does not say the desk would have picked it. Same
evidence tiers apply: individual declined days are anecdotes.

`confidence_calibration` reports, per stated confidence label, the filled-trade
count, avg R, win rate, and target rate, each tagged with its evidence tier. Only
treat a high-vs-medium comparison as real once BOTH labels reach n>=20 (actionable);
below that, say the label is not yet validated. Do not propose acting on confidence.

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

        from . import usage

        from . import ledger, usage

        if not os.environ.get("ANTHROPIC_API_KEY"):
            return {"ok": False, "detail": "no API key"}
        week_ago = (dt.date.fromisoformat(date) - dt.timedelta(days=7)).isoformat()
        def _geometry(ctx_json):
            try:
                return (json.loads(ctx_json) or {}).get("plan_geometry") if ctx_json else None
            except Exception:
                return None
        plans = [{
            "date": r["date"], "slot": r["slot"],
            "plan": {k: v for k, v in json.loads(r["plan_json"]).items()
                     if k in ("direction", "confidence", "levels_used", "no_trade",
                              "entry_low", "entry_high", "stop", "target")},
            "geometry": _geometry(r["context_json"]),
            "outcome": r["outcome"], "r": r["r_multiple"], "lesson": r["lesson"],
            "closest_approach_pts": r["closest_approach"],
            "cf_immediacy_r": r["cf_immediacy_r"], "cf_nostop_r": r["cf_nostop_r"],
            "cf_fixed_075_r": r["cf_fixed_075_r"], "cf_fixed_100_r": r["cf_fixed_100_r"],
            "declined_day": ({"range_pts": r["range_pts"], "range_atr": r["range_atr"],
                              "drift_pts": r["drift_pts"], "drift_atr": r["drift_atr"]}
                             if r["range_pts"] is not None else None),
        } for r in conn.execute(
            "SELECT p.date, p.slot, p.plan_json, p.context_json, s.outcome, s.r_multiple,"
            " s.lesson, s.closest_approach, s.cf_immediacy_r, s.cf_nostop_r,"
            " s.cf_fixed_075_r, s.cf_fixed_100_r,"
            " nd.range_pts, nd.range_atr, nd.drift_pts, nd.drift_atr"
            " FROM plans p LEFT JOIN scores s ON s.plan_id=p.id"
            " LEFT JOIN notrade_days nd ON nd.plan_id=p.id"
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
            "confidence_calibration": calibration(conn),
            "pre_registrations": load_hypotheses(cfg.root),
        }
        client = anthropic.Anthropic()
        model = cfg.settings["models"].get("reflector", "claude-sonnet-4-6")
        resp = client.messages.create(
            model=model,
            # Was 2000 until 2026-07-28, when a cost audit noticed stored
            # reflections ran 3,557-7,285 chars against that cap — i.e. the only
            # sanctioned synthesis in the learning constitution was very likely
            # being truncated mid-thought, and its VERDICT section (the part
            # that may propose changes) is last. Cheapest line item in the
            # system at ~$0.05/run; there is no reason to ration it.
            max_tokens=8000,
            system=REFLECT_SYSTEM,
            messages=[{"role": "user", "content": json.dumps(payload)}],
        )
        usage.note("reflect", model, resp)
        body = "\n".join(b.text for b in resp.content if b.type == "text").strip()
        if resp.stop_reason == "max_tokens":  # visible, not silent, if it recurs
            body += "\n\n[TRUNCATED: hit max_tokens — raise it in learning.run_reflect]"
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

        from . import usage

        if not os.environ.get("ANTHROPIC_API_KEY"):
            return None
        payload = {
            "ticker": idea["ticker"], "entry": idea["entry_price"], "exit": exit_price,
            "thesis": idea["thesis"], "invalidation": idea["invalidation"],
            "alpha_vs_qqq_pct": alpha_pct, "context": idea["context_json"],
        }
        client = anthropic.Anthropic()
        model = settings["models"].get("reviewer", "claude-haiku-4-5")
        resp = client.messages.create(
            model=model,
            max_tokens=220,
            system=("You review one resolved stock idea from a value desk, judged on "
                    "alpha vs QQQ. Write ONE sentence on the transferable lesson: was the "
                    "valuation/quality read right, was the thesis sound, did it beat the "
                    "index and why or why not. No praise, no boilerplate."),
            messages=[{"role": "user", "content": json.dumps(payload)}],
        )
        usage.note("reviewer.stock_lesson", model, resp)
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

        from . import usage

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
        model = settings["models"].get("reviewer", "claude-haiku-4-5")
        resp = client.messages.create(
            model=model,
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
        usage.note("reviewer.lesson", model, resp)
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        return text or None
    except Exception:
        return None
