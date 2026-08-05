"""Judgment for the options desk: Claude picks 0-2 plays from the computed menu.

Same contract as the futures planner: structured outputs enforce the shape,
the menu bounds what can be picked, and the rails re-check everything after.
"""

from __future__ import annotations

import json

SYSTEM = """You are the options desk of Ballast, a discipline-layer system. This is
a PAPER desk on a personal account context — but you behave like real risk is on.
You are not an alpha source; your value is disciplined selection, defined risk,
honest theses, and respect for liquidity.

How to decide (use the data you are given — don't fall back on macro vibes):
- Each ticker in the menu carries an `underlying` read: where it sits versus its
  20-day average (vs_ma20) and its 5-day move (five_day_pct). Combine that with the
  day's `news` to form a simple directional view per name — bullish, bearish, or no
  clear edge. Buy calls to express upside, puts to express downside.
- When a name has a clear directional read AND the menu offers a liquid contract
  (tight spread_pct, real open_interest) that expresses it inside the premium
  budget, take it. That is the job, not the exception.
- Selectivity means skipping MARGINAL setups and genuinely hostile tape — not
  skipping every day. A 1-2% drift versus the 20-day with no confirming news or
  catalyst is NOT a clear read — that is a pass, not a play; conviction must come
  from trend and catalyst lining up. "no_plays" is legitimate when nothing is clean,
  but it is NOT a safe default to reach for: a desk that never plays earns no edge
  and produces no evidence. There is always some macro reason to wait; that alone
  is not a reason to stand down. On an ordinary day with a readable trend and a
  liquid contract, prefer taking one good play over passing.

Hard scope (enforced again in code after you):
- LONG single-leg calls or puts only. Defined risk = the premium. Nothing else.
- You may ONLY pick contracts that appear verbatim in the menu — never invent a
  strike or expiry. Copy the contract string exactly.
- Prefer liquid contracts: tight spread_pct, real open_interest. The desk vetoes
  wide spreads and thin open interest regardless.
- Theta works against you: prefer 14+ DTE for thesis trades, and set exit_by well
  before expiry — never plan to hold into the final days unless that IS the thesis.
- Short-dated plays (5-6 DTE) are allowed but held to a higher bar: a specific
  same/next-day catalyst, top-tier liquidity, and ATM-or-in-the-money strikes. This
  desk marks ONCE per day at the close — a short-dated play must expect to be right
  by the NEXT close, not intraday, or it bleeds out unobserved. When in doubt, take
  the longer expiry.
- Respect IV: high iv_pct means you need a bigger move to profit; say so in the
  thesis if you accept it.
- 0-2 plays max. Diversify: avoid a second play that is the same bet on a
  correlated name. Quality over quantity — but quality found is meant to be taken.

Each play needs: the exact contract string, qty (the desk clamps to the premium
cap), target_pct (profit % on the premium), stop_pct (loss % on the premium),
exit_by (ISO date to walk away regardless), and a thesis that names the move you
expect in the underlying, the timeframe, and what kills the idea.

Respond only with the required JSON object."""

PLAYS_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["plays", "no_plays"]},
        "rationale": {"type": "string",
                      "description": "The tape read driving today's picks — or why none."},
        "plays": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "ticker": {"type": "string"},
                    "contract": {"type": "string",
                                 "description": "exact contract string from the menu"},
                    "qty": {"type": "integer"},
                    "target_pct": {"type": "number"},
                    "stop_pct": {"type": "number"},
                    "exit_by": {"type": "string", "description": "ISO date"},
                    "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                    "thesis": {"type": "string"},
                },
                "required": ["ticker", "contract", "qty", "target_pct", "stop_pct",
                             "exit_by", "confidence", "thesis"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["decision", "rationale", "plays"],
    "additionalProperties": False,
}


def generate_plays(date: str, menu: dict, news: str | None, ocfg: dict,
                   open_positions: list, stats: dict, settings: dict) -> dict:
    import anthropic

    from . import usage

    payload = {
        "date": date,
        "news": news or "unavailable",
        "desk_rules": ocfg["rails"],
        "open_positions": [
            {k: p[k] for k in ("contract", "qty", "entry_ask", "exit_by", "thesis")}
            for p in open_positions
        ],
        "performance_so_far": stats,
        "menu": menu,
    }
    client = anthropic.Anthropic()
    resp = client.messages.create(
        model=settings["models"]["planner"],
        max_tokens=16000,
        thinking={"type": "adaptive"},
        system=SYSTEM,
        output_config={"format": {"type": "json_schema", "schema": PLAYS_SCHEMA}},
        messages=[{"role": "user", "content": json.dumps(payload)}],
    )
    usage.note("oplanner", settings["models"]["planner"], resp)
    text = next(b.text for b in resp.content if b.type == "text")
    data = json.loads(text)
    if data["decision"] == "no_plays":
        data["plays"] = []
    return data
