"""Phase-2 execution rail — DRY-RUN ONLY, built ahead of graduation.

Purpose: when (if) the graduation scorecard ever reads 4/4, going live should be
a reviewed flag flip on months of accumulated dry-run evidence — not fresh
execution code written the week real money is at stake. Until then this module
builds and records the order payload a TradersPost-style webhook WOULD receive
for every rails-approved plan, so the dry-run book can be diffed against the
paper book plan by plan.

Hard guarantees (enforced by tests):
- NO network capability. This module never imports urllib/http/socket/requests
  and contains no send path — it cannot transmit an order anywhere. Adding the
  send code is itself a graduation-gated, human-reviewed change.
- Double-gated arming. arm() raises unless BOTH hold: the computed graduation
  scorecard passes (evidence gate, graduation.scorecard) AND settings
  [execution].enabled is true (human gate, a deliberate config flip). Both are
  false today. Even then, the design is approve-to-execute — a human tap per
  trade — never autonomous: the prop firm's terms put software-error liability on the
  trader, and the human gate is the product, not a placeholder.

The payload shape is a best-effort match to TradersPost's webhook format and is
VERSIONED (payload "version" field): verify against the live TradersPost docs at
graduation before any send path is written; bump PAYLOAD_VERSION on change so
the accumulated dry-run history stays comparable.
"""

from __future__ import annotations

import json

from . import graduation, ledger
from .models import TradePlan, Verdict

PAYLOAD_VERSION = 1


def build_order_payload(plan: TradePlan, verdict: Verdict) -> dict:
    """The order a webhook bridge WOULD receive for one rails-approved account.
    Pure function: plan + verdict in, dict out. Prices mirror the scorer's
    conservative assumptions (limit at the worst edge of the entry zone)."""
    long = plan.direction == "long"
    return {
        "version": PAYLOAD_VERSION,
        "ticker": plan.instrument,
        "action": "buy" if long else "sell",
        "quantity": verdict.contracts,          # rails-clamped, never the raw ask
        "orderType": "limit",
        "limitPrice": plan.entry_high if long else plan.entry_low,  # worst edge
        "takeProfit": {"limitPrice": plan.target},
        "stopLoss": {"type": "stop", "stopPrice": plan.stop},
        "timeInForce": "day",                   # forced-flat rail backstops this
        "isAutomated": True,                    # exchange compliance flag
        "meta": {
            "account_id": verdict.account_id,
            "plan_date": plan.date,
            "valid_from_et": plan.valid_from,
            "valid_until_et": plan.valid_until,
            "shape_unverified": "confirm against TradersPost docs at graduation",
        },
    }


def record_dry_runs(conn, plan_id: int, plan: TradePlan, verdicts: list) -> int:
    """Log the would-send payload for every ALLOWED account verdict. Pure
    bookkeeping for the dry-run evidence bank; a failure here must never
    affect planning (callers guard accordingly)."""
    n = 0
    for v in verdicts:
        if not v.allowed:
            continue
        ledger.record_exec_dryrun(conn, plan_id, v.account_id,
                                  json.dumps(build_order_payload(plan, v)))
        n += 1
    return n


def armed(cfg, conn) -> dict:
    """The arming gates, computed fresh from the ledger + config every call.
    Read-only and honest: nothing caches, nothing overrides."""
    card = graduation.scorecard(cfg, conn)
    # Type-strict on purpose: only a bare TOML `enabled = true` counts as consent.
    # A quoted "true"/"false"/"no" or a 1 must NEVER read as the human gate open.
    human = cfg.settings.get("execution", {}).get("enabled") is True
    return {
        "armed": card["graduated"] and human,
        "evidence_gate": card["graduated"],
        "human_gate": human,
        "criteria": card["criteria"],
    }


def arm(cfg, conn) -> None:
    """The single chokepoint any future send path MUST call first. Raises until
    both gates pass — and today, by construction, they do not."""
    state = armed(cfg, conn)
    if not state["armed"]:
        failing = [c["name"] for c in state["criteria"] if not c["pass"]]
        if not state["human_gate"]:
            failing.append("[execution].enabled is false (human gate)")
        raise RuntimeError("Phase 2 locked — refusing to arm: " + "; ".join(failing))
