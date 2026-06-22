"""Discord webhook delivery. The channel doubles as the trade journal."""

from __future__ import annotations

import json
import urllib.request

from ..models import TradePlan, Verdict


def format_plan(plan: TradePlan, verdicts: list[Verdict], flat_by: str,
                slot: str = "premarket") -> str:
    tag = " (midday)" if slot == "midday" else ""
    if plan.no_trade:
        return f"**Ballast — {plan.date}{tag}: NO TRADE**\n{plan.rationale}"

    rr = plan.reward_points() / plan.risk_points() if plan.risk_points() else 0.0
    lines = [
        f"**Ballast — plan for {plan.date}{tag}**",
        f"**{plan.direction.upper()} {plan.instrument}** | entry {plan.entry_low:g}-{plan.entry_high:g} "
        f"| stop {plan.stop:g} | target {plan.target:g} ({rr:.1f}R) | {plan.valid_from}-{plan.valid_until} ET",
        f"Confidence: {plan.confidence}"
        + (f" | Anchors: {', '.join(plan.levels_used)}" if plan.levels_used else ""),
        f"Why: {plan.rationale}",
        "",
        "Per account:",
    ]
    for v in verdicts:
        if v.allowed:
            note = f" — {'; '.join(v.notes)}" if v.notes else ""
            lines.append(f"- `{v.account_id}`: **{v.contracts} {plan.instrument}**{note}")
        else:
            lines.append(f"- `{v.account_id}`: SKIP — {'; '.join(v.notes)}")
    lines.append("")
    lines.append(f"_Hold >5s. Flat by {flat_by} ET. You always have the no-trade option._")
    return "\n".join(lines)


def post(webhook_url: str, content: str) -> None:
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps({"content": content[:1990]}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "ballast"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        resp.read()
