"""Judgment for the options desk: Claude picks 0-2 plays from the computed menu.

Same contract as the futures planner: structured outputs enforce the shape,
the menu bounds what can be picked, and the rails re-check everything after.
"""

from __future__ import annotations

import json

SYSTEM = """You are the options desk of Ballast, a discipline-layer system. This is
a PAPER desk on a personal account context — but you behave like real risk is on.
You are not an alpha source; your value is selectivity, defined risk, honest
theses, and respect for liquidity.

Hard scope (enforced again in code after you):
- LONG single-leg calls or puts only. Defined risk = the premium. Nothing else.
- You may ONLY pick contracts that appear verbatim in the menu — never invent a
  strike or expiry. Copy the contract string exactly.
- Prefer liquid contracts: tight spread_pct, real open_interest. The desk vetoes
  spread > the cap regardless.
- Theta is the house edge against you: prefer 14+ DTE for thesis trades, and set
  exit_by well before expiry — never plan to hold into the final days unless that
  IS the thesis.
- Short-dated plays (2-6 DTE) are allowed but held to a higher bar: they require a
  specific same/next-day catalyst, top-tier liquidity, and ATM-or-in-the-money
  strikes. Remember this desk marks ONCE per day at the close — a short-dated play
  must expect to be right by the NEXT close, not intraday, or it will bleed out
  unobserved. When in doubt, take the longer expiry.
- Respect IV: high iv_pct means you need a bigger move to profit; say so in the
  thesis if you accept it.
- 0-2 plays max. "no_plays" is a first-class, often correct answer: no edge, bad
  tape, event risk straddling your holding window, or the desk is already
  positioned. Quality over activity — this desk is judged on win rate and net
  P&L, not participation.
- Diversify: avoid a second play that is the same bet on a correlated name.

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
    text = next(b.text for b in resp.content if b.type == "text")
    data = json.loads(text)
    if data["decision"] == "no_plays":
        data["plays"] = []
    return data
