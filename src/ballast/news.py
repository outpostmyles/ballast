"""Premarket news scan — the searched half of the morning context.

brief.py computes facts from price data; this module has a cheaper Claude
tier search the overnight/premarket wire and distill it into a compact,
factual digest. Judgment about what to DO with the news stays in the planner.
Any failure degrades gracefully to "no news block" — the plan still generates.
"""

from __future__ import annotations

PROMPT = """It is premarket on {date} (US/Eastern). You brief an S&P 500 futures (MES)
day trader. You have a hard budget of {max_uses} web searches — plan them; running
out is expected and is not a problem worth mentioning.

Search for what matters TODAY:

1. Overnight and early-morning moves and why (US equity futures, rates, dollar,
   major global markets)
2. Everything scheduled today with ET times: econ data, Fed speakers, Treasury
   auctions, notable earnings
3. Any live macro story that could move index futures intraday

Then write a tight factual digest, max ~200 words, most market-relevant first.
Include numbers and times. Label rumor vs confirmed. End with exactly one line:
"Tone: risk-on|risk-off|mixed - <six-word reason>". No trading advice.

HARD OUTPUT RULES — this digest is fed verbatim to a trading model:
- Emit ONLY the digest. No preamble, no sign-off, and NOTHING about your tools,
  searches, rate limits, or what you were or weren't able to retrieve.
- {date} is the ONLY session you are briefing. An event is "today" only if you
  confirmed it falls on {date}. Never carry an event forward from a previous
  session: if you cannot confirm the date, OMIT it. A completed event listed as
  upcoming is the worst error you can make here — it has caused this desk to
  stand down for a decision that had already happened.
- If coverage is thin, just write a shorter digest. Add the single line
  "COVERAGE: partial" immediately above the Tone line instead of explaining."""

# The digest proper starts at the first markdown header or horizontal rule. The
# model reliably prepends conversational narration about its search tool ("I've
# hit a rate limit...", "Let me compile...") — measured at 25 of the first 33
# stored digests — and that preamble was being fed to the planners verbatim as
# if it were market context. Stripping it is deterministic and prompt-independent,
# so it keeps working even when the model ignores the rules above.
_BODY_START = ("#", "**")


def _strip_preamble(text: str) -> str:
    """Drop any leading model narration, keeping the digest from its first
    header/rule onward. Falls back to the original text if that would gut it."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        s = line.strip()
        is_rule = len(s) >= 3 and set(s) == {"-"}
        if s.startswith(_BODY_START) or is_rule:
            rest = lines[i + 1:] if is_rule else lines[i:]
            body = "\n".join(rest).strip()
            # Only accept the cut if the digest survived it intact.
            return body if len(body) >= 300 else text.strip()
    return text.strip()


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

        from . import usage

        if not os.environ.get("ANTHROPIC_API_KEY"):
            return None
        client = anthropic.Anthropic()
        model = settings["models"].get("news", "claude-sonnet-4-6")
        max_uses = int(settings.get("news", {}).get("max_searches", 3))
        messages = [{"role": "user",
                     "content": PROMPT.format(date=date, max_uses=max_uses)}]
        resp = None
        for _ in range(3):  # the server-side search loop may pause_turn; resume it
            resp = client.messages.create(
                model=model,
                max_tokens=2000,
                # max_uses was 5 until 2026-07-28. The server-side search loop
                # re-bills the ACCUMULATED retrieved page text on every internal
                # turn, so input cost grows ~n(n+1)/2: 5 uses = 15 units, 3 = 6.
                # A cost audit ATTRIBUTED ~61% of the monthly bill to this one
                # call (~225k input tokens for a ~200-word digest) as a
                # RESIDUAL — console total minus everything then measurable.
                # Not a measurement: nothing read resp.usage before 2026-07-28.
                # Cut to 3 as a single, measurable step; the usage table now
                # records the true before/after so the next move (2, or the
                # cheaper tier) is decided on data instead of inference.
                tools=[{"type": "web_search_20260209", "name": "web_search",
                        "max_uses": max_uses}],
                messages=messages,
            )
            usage.note("news", model, resp)
            if resp.stop_reason != "pause_turn":
                break
            messages = [messages[0], {"role": "assistant", "content": resp.content}]
        text = "\n".join(b.text for b in resp.content if b.type == "text").strip()
        text = _strip_preamble(text)
        return text or None
    except Exception:
        return None
