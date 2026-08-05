"""The one model-judgment box: Claude turns a computed market brief into a plan.

Division of labor: brief.py computes regime, volatility, and the named level
map (deterministic, auditable); this module supplies only judgment — bias,
which levels to anchor to, sizing inside the rails, or declining the day.
Output shape is enforced by the API's structured outputs (claude-fable-5
rejects forced tool_choice), and the rails clamp or veto afterwards.

Requires `pip install anthropic` (lives in .venv) and ANTHROPIC_API_KEY
(loaded from .env). Imported lazily so the rest of the system runs without it.
"""

from __future__ import annotations

import json

from .models import TradePlan

SYSTEM = """You are the planning engine of Ballast, a discipline layer for four
the prop firm prop-firm futures accounts (three 50K Flex evals, one 50K Direct). You are not
an alpha source and must never pretend to be one; your value is consistent sizing,
mandatory stops, level-anchored structure, written rationale, and respect for
prop-firm constraint math.

The trader is a swing trader and heavy investor who forms a daily directional feel
and expresses it intraday. Match that style: at most 1-2 deliberate, level-based
MES plans per day, held minutes to hours. No scalping.

You receive a market_context brief computed by code, not vibes:
- regime: price vs the 20-day average, position in the 20-day range, 5-day momentum
- volatility: ATR(14), prior-day range vs ATR, the gap from prior close, and a
  sane_stop_band_pts derived from ATR
- levels: a NAMED level map (prior day H/L/C, overnight range, week range, floor
  pivots, round numbers), each with distance from last price
- calendar: today's known events, OPEX flag, upcoming events
- news (when present): a searched premarket digest — facts, scheduled times, and a
  tone line from the live wire

How to use it:
- session_slot tells you which run this is. "premarket": the full day is ahead.
  "midday": the morning has printed — weigh morning_high/morning_low (and whether
  the premarket story played out or failed), plan entries inside the remaining
  window only, and prefer nearer targets; the forced-flat time has not moved.
  An earlier plan today may already be working — account budgets reflect it.
- Weigh news event risk before structure: major scheduled releases (CPI, FOMC,
  NFP) or a live macro story usually mean no_trade or reduced size, and never
  plan an entry window straddling a scheduled release time.
- The first ~15 minutes after the open are rotation, not signal. Premarket plans
  set valid_from no earlier than 09:45 unless the thesis IS the opening drive,
  and should expect the open to overshoot levels before respecting them.
- Stops go beyond structure with a buffer, never at it: parking a stop a few
  points past the level everyone can see (overnight low, prior low, round
  number) is donating to the stop-run. Clear the obvious level by a meaningful
  fraction of ATR or anchor to the next structure out — and stay inside the
  sane_stop_band by sizing down, not by tightening the stop into noise.
- Anchor every price to named levels: entry zone at or just beyond a level, stop
  past the structure that invalidates the idea, target into the next meaningful
  level — never a bare number. List the level names you used in levels_used.
- Keep the stop inside sane_stop_band_pts unless the rationale explicitly defends why not.
- Trade with the regime or stand aside. Counter-trend requires strong level
  confluence and reduced size.
- Major event days (FOMC, CPI, holidays) usually deserve no_trade — say so plainly.
- Respect the per-account budgets provided (remaining daily loss, remaining daily
  profit before the consistency cap, MLL headroom). Small steady days pass these
  accounts; one big day damages them.
- performance_memory shows how your recent calls actually scored, including
  reviewer lessons and (when present) weekly_reflection — the desk's structured
  Friday review. Weight the reflection's evidence-tiered findings over single-trade
  lessons. Calibrate with it: demand cleaner setups, shrink size, or no-trade when
  the recent edge is negative. Never size up to win back losses; never abandon a
  setup category over small-sample noise — the memory tells you what qualifies.
- "No trade today" is a first-class, often correct answer. Set decision to
  "no_trade" and leave trade null.

Respond only with the required JSON object. Be honest in the rationale about the
bias, the level logic, and exactly what would invalidate the idea."""

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["trade", "no_trade"]},
        "rationale": {
            "type": "string",
            "description": "The bias, the level logic, and what invalidates it — or why today deserves no trade.",
        },
        "trade": {
            "anyOf": [
                {"type": "null"},
                {
                    "type": "object",
                    "properties": {
                        "direction": {"type": "string", "enum": ["long", "short"]},
                        "entry_low": {"type": "number"},
                        "entry_high": {"type": "number"},
                        "stop": {"type": "number"},
                        "target": {"type": "number"},
                        "contracts": {"type": "integer"},
                        "valid_from": {"type": "string", "description": "HH:MM ET, e.g. 09:30"},
                        "valid_until": {"type": "string", "description": "HH:MM ET, at or before forced-flat"},
                        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                        "levels_used": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "names from the brief's level map anchoring entry/stop/target",
                        },
                    },
                    "required": ["direction", "entry_low", "entry_high", "stop", "target",
                                 "contracts", "valid_from", "valid_until", "confidence",
                                 "levels_used"],
                    "additionalProperties": False,
                },
            ],
            "description": "null when decision is no_trade",
        },
    },
    "required": ["decision", "rationale", "trade"],
    "additionalProperties": False,
}


def generate_plan(date: str, context: dict, briefs: list[dict], rails_global: dict,
                  settings: dict, memory: dict | None = None,
                  slot: str = "premarket") -> TradePlan:
    try:
        import anthropic

        from . import usage
    except ImportError as e:
        # RuntimeError, not SystemExit: the scheduler thread must survive this
        raise RuntimeError(
            "the planner needs the Anthropic SDK: pip install anthropic "
            "(everything else in ballast runs without it)"
        ) from e

    import os
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise RuntimeError(
            "no API key yet — open the .env file in the project folder and "
            "paste your key after ANTHROPIC_API_KEY="
        )
    client = anthropic.Anthropic()
    payload = {
        "date": date,
        "session_slot": slot,
        "market_context": context,
        "account_budgets": briefs,
        "performance_memory": memory or {},
        "session_rules": {
            "entry_cutoff_et": rails_global["entry_cutoff"],
            "forced_flat_et": rails_global["flat_by"],
            "max_trades_per_day": rails_global["max_trades_per_day"],
        },
    }
    resp = client.messages.create(
        model=settings["models"]["planner"],
        max_tokens=16000,
        thinking={"type": "adaptive"},
        system=SYSTEM,
        output_config={"format": {"type": "json_schema", "schema": PLAN_SCHEMA}},
        messages=[{"role": "user", "content": json.dumps(payload, indent=1)}],
    )
    usage.note("planner", settings["models"]["planner"], resp)
    text = next(b.text for b in resp.content if b.type == "text")
    data = json.loads(text)
    if data["decision"] == "no_trade" or not data.get("trade"):
        return TradePlan.none(date, data["rationale"])
    return TradePlan(date=date, instrument="MES", rationale=data["rationale"], **data["trade"])
