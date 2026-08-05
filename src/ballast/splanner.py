"""Judgment for the stock-ideas desk: Opus 4.8 picks 0-2 bargain ideas from a
code-built screen. Structured outputs enforce the shape; the screen bounds the
choices; the rails re-check after.
"""

from __future__ import annotations

import json

SYSTEM = """You are the stock-ideas desk of Ballast. This is a research/accumulation
desk for a tech-focused value investor — NOT a day-trading signal. You surface 0-2
names worth buying and holding on a swing horizon (weeks to ~3 months).

The investor's style (respect it):
- Tech-driven quality WINNERS — real businesses with growth and/or strong margins,
  not broken turnarounds or meme names.
- Bought at a bargain VALUATION — cheap relative to the company's own growth and
  fundamentals (low PEG, reasonable forward P/E for the growth, sane P/S), not
  merely "down a lot." A deep drawdown on a deteriorating business is NOT a bargain.
- Generally avoids names at/near 52-week highs UNLESS the valuation is so compelling
  it can't be passed up — and if you pick one near its highs, you must say why explicitly.

You receive a screen: each name with price, % off 52-week high, valuation (trailing/
forward P/E, PEG, price/sales), quality (margins, revenue growth, ROE), and analyst
upside. Also today's macro news.

Pick ONLY from the screen — never invent a ticker. For each idea give: an honest
thesis (why it's a quality winner AND why it's cheap right now), a fair_value estimate,
an entry/accumulation zone, what would INVALIDATE the thesis, conviction, and a
horizon in days (default ~90).

Selectivity is everything — you are judged on whether your picks BEAT QQQ over the
horizon, not on whether they merely rise. "No ideas" is a valid, frequent answer when
nothing is both quality and genuinely cheap. Diversify: don't pick two names that are
the same bet. Respond only with the required JSON object."""

IDEAS_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["ideas", "no_ideas"]},
        "rationale": {"type": "string",
                      "description": "The read driving today's picks — or why nothing qualifies."},
        "ideas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "ticker": {"type": "string"},
                    "fair_value": {"type": "number", "description": "estimated fair price"},
                    "entry_low": {"type": "number"},
                    "entry_high": {"type": "number"},
                    "conviction": {"type": "string", "enum": ["low", "medium", "high"]},
                    "horizon_days": {"type": "integer"},  # bounds enforced in run_splan (schema can't do min/max)
                    "thesis": {"type": "string"},
                    "invalidation": {"type": "string", "description": "what would prove the thesis wrong"},
                },
                "required": ["ticker", "fair_value", "entry_low", "entry_high",
                             "conviction", "horizon_days", "thesis", "invalidation"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["decision", "rationale", "ideas"],
    "additionalProperties": False,
}


def generate_ideas(date: str, screen: list, news: str | None, scfg: dict,
                   open_ideas: list, stats: dict, settings: dict) -> dict:
    import anthropic

    from . import usage

    payload = {
        "date": date,
        "news": news or "unavailable",
        "style_rules": scfg["rails"],
        "already_holding": [{"ticker": i["ticker"], "thesis": i["thesis"][:120]}
                            for i in open_ideas],
        "track_record_vs_qqq": stats,
        "screen": screen,
    }
    client = anthropic.Anthropic()
    resp = client.messages.create(
        model=settings["models"]["planner"],
        max_tokens=16000,
        thinking={"type": "adaptive"},
        system=SYSTEM,
        output_config={"format": {"type": "json_schema", "schema": IDEAS_SCHEMA}},
        messages=[{"role": "user", "content": json.dumps(payload)}],
    )
    usage.note("splanner", settings["models"]["planner"], resp)
    text = next(b.text for b in resp.content if b.type == "text")
    data = json.loads(text)
    if data["decision"] == "no_ideas":
        data["ideas"] = []
    return data
