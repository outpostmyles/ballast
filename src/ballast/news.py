"""Premarket news scan — the searched half of the morning context.

brief.py computes facts from price data; this module has a cheaper Claude
tier search the overnight/premarket wire and distill it into a compact,
factual digest. Judgment about what to DO with the news stays in the planner.
Any failure degrades gracefully to "no news block" — the plan still generates.
"""

from __future__ import annotations

PROMPT = """It is premarket on {date} (US/Eastern). You brief an S&P 500 futures (MES)
day trader. Search the web for what matters TODAY:

1. Overnight and early-morning moves and why (US equity futures, rates, dollar,
   major global markets)
2. Everything scheduled today with ET times: econ data, Fed speakers, Treasury
   auctions, notable earnings
3. Any live macro story that could move index futures intraday

Then write a tight factual digest, max ~200 words, most market-relevant first.
Include numbers and times. Label rumor vs confirmed. End with exactly one line:
"Tone: risk-on|risk-off|mixed - <six-word reason>". No trading advice."""


def for_day(conn, date: str, settings: dict) -> str | None:
    """Return the day's news digest, scanning the wire only once per day.

    The macro premarket context (overnight moves, today's scheduled events,
    tone) is the same whether the premarket, options, or midday slot asks for
    it — so the first slot to run pays for the scan and caches it; the rest
    reuse it. Intraday freshness comes from the (free) price brief, not here.
    A failed scan is never cached, so it retries on the next slot.
    """
    from . import ledger

    cached = ledger.get_news(conn, date)
    if cached is not None:
        return cached
    body = scan(date, settings)
    if body:
        ledger.save_news(conn, date, body)
    return body


def scan(date: str, settings: dict) -> str | None:
    try:
        import os

        import anthropic

        if not os.environ.get("ANTHROPIC_API_KEY"):
            return None
        client = anthropic.Anthropic()
        messages = [{"role": "user", "content": PROMPT.format(date=date)}]
        resp = None
        for _ in range(3):  # the server-side search loop may pause_turn; resume it
            resp = client.messages.create(
                model=settings["models"].get("news", "claude-sonnet-4-6"),
                max_tokens=2000,
                tools=[{"type": "web_search_20260209", "name": "web_search", "max_uses": 5}],
                messages=messages,
            )
            if resp.stop_reason != "pause_turn":
                break
            messages = [messages[0], {"role": "assistant", "content": resp.content}]
        text = "\n".join(b.text for b in resp.content if b.type == "text").strip()
        return text or None
    except Exception:
        return None
