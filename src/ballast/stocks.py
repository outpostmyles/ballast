"""The stock-ideas desk: screen -> Opus 4.8 picks bargains -> track vs QQQ.

Same philosophy as the other desks: code computes and gates, the model judges.
Honest framing: this is the slowest desk — a value/quality thesis takes weeks to
months to prove out, and every idea is scored against QQQ (beating the index is
the real test), not against zero. Fundamentals are free Yahoo data and can be
stale; treat early results with the usual skepticism.
"""

from __future__ import annotations

import datetime as dt
import json

from . import ledger


def passes_quality(f: dict, rails: dict) -> bool:
    """A name must be a real, liquid business that is profitable OR growing fast."""
    if (f.get("market_cap") or 0) < rails["min_market_cap"]:
        return False
    margin = f.get("profit_margin_pct")
    growth = f.get("revenue_growth_pct")
    profitable = margin is not None and margin >= rails["min_profit_margin_pct"]
    growing = growth is not None and growth >= rails["min_revenue_growth_pct"]
    return profitable or growing


def value_flags(f: dict, rails: dict) -> list[str]:
    """Human-readable read of the valuation/price context (shown to model + user)."""
    flags = []
    peg = f.get("peg")
    fpe = f.get("forward_pe")
    off = f.get("pct_off_high")
    if peg is not None and 0 < peg <= 1.0:
        flags.append("cheap-vs-growth (PEG<=1)")
    elif peg is not None and peg >= rails["rich_peg"]:
        flags.append("paying-up (high PEG)")
    if fpe is not None and fpe >= rails["rich_forward_pe"]:
        flags.append("rich fwd P/E")
    if off is not None and off <= -25:
        flags.append("deep pullback")
    elif off is not None and off >= -3:
        flags.append("near 52wk high")
    return flags


def build_screen(cfg, today: dt.date) -> list[dict]:
    """Fetch fundamentals for the universe, keep names clearing the quality gate."""
    from .data.fundamentals import YahooFundamentals, fundamentals

    rails = cfg.stocks["rails"]
    yf = YahooFundamentals()
    screen = []
    for t in cfg.stocks["universe"]["tickers"]:
        try:
            f = fundamentals(yf, t)
            if not f or not passes_quality(f, rails):
                continue
            f["flags"] = value_flags(f, rails)
            screen.append(f)
        except Exception:
            continue  # one bad ticker never kills the scan
    # cheapest-vs-growth first so the model sees the best bargains at the top
    screen.sort(key=lambda x: (x.get("peg") or 99, x.get("forward_pe") or 999))
    return screen


def check_idea(idea: dict, screen: list, open_count: int, ideas_today: int,
               scfg: dict) -> dict:
    """Validate one proposed idea against the screen and desk rails."""
    r = scfg["rails"]
    if open_count >= r["max_open_ideas"]:
        return {"ok": False, "reason": f"max {r['max_open_ideas']} open ideas"}
    if ideas_today >= r["max_ideas_per_day"]:
        return {"ok": False, "reason": f"max {r['max_ideas_per_day']} ideas/day"}
    f = next((x for x in screen if x["ticker"] == idea["ticker"]), None)
    if f is None:
        return {"ok": False, "reason": f"{idea['ticker']} not on today's screen"}
    lo, hi = idea.get("entry_low"), idea.get("entry_high")
    if lo is not None and hi is not None and lo > hi:
        return {"ok": False, "reason": "entry zone inverted"}
    return {"ok": True, "fundamentals": f}


def run_splan(cfg, conn, now: dt.datetime | None = None) -> dict:
    """Build the screen, ask the desk for 0-2 ideas, rail-check, record."""
    now = now or cfg.now()
    today = now.strftime("%Y-%m-%d")
    if cfg.kill_path().exists():
        return {"ok": False, "detail": "kill switch engaged"}

    # Capacity gate FIRST: if the open-ideas book is full or the daily cap is hit,
    # no idea can be placed — don't pay to screen fundamentals or ask Opus. (The
    # book has sat at its 8-name cap for weeks; this was a wasted Opus call/day.)
    rails = cfg.stocks["rails"]
    open_rows = ledger.open_stock_ideas(conn)
    ideas_today = ledger.stock_ideas_on(conn, today)
    if len(open_rows) >= rails["max_open_ideas"]:
        return {"ok": True, "placed": [], "skipped": [],
                "detail": f"at capacity — {len(open_rows)}/{rails['max_open_ideas']} "
                          "open ideas (skipped: no data or model call)"}
    if ideas_today >= rails["max_ideas_per_day"]:
        return {"ok": True, "placed": [], "skipped": [],
                "detail": f"day cap — {ideas_today}/{rails['max_ideas_per_day']} "
                          "ideas already today (skipped: no data or model call)"}

    screen = build_screen(cfg, now.date())
    if not screen:
        return {"ok": False, "detail": "no fundamentals available (Yahoo throttling?)"}

    from . import news, splanner
    from .data.yahoo import YahooData

    try:  # benchmark BEFORE the model call — a flaky quote skips cheaply, no wasted Opus
        bench = YahooData().quote(rails["benchmark"])
    except Exception:
        return {"ok": False, "detail": f"benchmark ({rails['benchmark']}) quote unavailable"}

    headline = news.for_day(conn, today, cfg.settings)
    decision = splanner.generate_ideas(
        today, screen, headline, cfg.stocks, [dict(row) for row in open_rows],
        ledger.stock_stats(conn), cfg.settings)

    placed, skipped = [], []
    held = {r["ticker"] for r in open_rows}  # DB-open + within-batch picks
    for idea in decision["ideas"][:rails["max_ideas_per_day"]]:
        if idea["ticker"] in held:
            skipped.append(f"{idea['ticker']}: already held/picked")
            continue
        v = check_idea(idea, screen, len(open_rows) + len(placed),
                       ideas_today + len(placed), cfg.stocks)
        if not v["ok"]:
            skipped.append(f"{idea['ticker']}: {v['reason']}")
            continue
        f = v["fundamentals"]
        days = max(14, min(180, int(idea["horizon_days"])))  # clamp model's horizon
        resolve_by = (now.date() + dt.timedelta(days=days)).isoformat()
        ledger.record_stock_idea(
            conn, date=today, ticker=idea["ticker"], entry_price=f["price"],
            bench_entry=bench, fair_value=idea["fair_value"],
            conviction=idea.get("conviction", "medium"),
            horizon_days=days, thesis=idea["thesis"],
            invalidation=idea["invalidation"], resolve_by=resolve_by,
            context_json=json.dumps({"fundamentals": f, "news": headline,
                                     "entry_zone": [idea["entry_low"], idea["entry_high"]],
                                     "rationale": decision["rationale"]}))
        held.add(idea["ticker"])  # block a within-batch duplicate pick
        placed.append(f"{idea['ticker']} @ {f['price']} (fv {idea['fair_value']})")

    if placed:
        detail = f"{len(placed)} idea(s): " + "; ".join(placed)
    elif skipped:
        detail = f"all vetoed: {'; '.join(skipped)}"
    else:
        detail = f"no ideas — {decision['rationale'][:160]}"
    return {"ok": True, "detail": detail, "placed": placed, "skipped": skipped,
            "rationale": decision["rationale"]}


def run_smark(cfg, conn, now: dt.datetime | None = None) -> dict:
    """EOD: mark every open idea + benchmark, resolve any past its horizon."""
    from .data.yahoo import YahooData

    now = now or cfg.now()
    today = now.strftime("%Y-%m-%d")
    rails = cfg.stocks["rails"]
    md = YahooData()
    try:
        bench = md.quote(rails["benchmark"])
    except Exception:
        return {"ok": False, "detail": "benchmark quote unavailable"}

    lines = []
    for idea in ledger.open_stock_ideas(conn):
        try:
            price = md.quote(idea["ticker"])
        except Exception:
            lines.append(f"{idea['ticker']}: quote failed")
            continue
        ledger.record_stock_mark(conn, idea["id"], today, price, bench)
        ret = 100 * (price - idea["entry_price"]) / idea["entry_price"]
        bret = 100 * (bench - idea["bench_entry"]) / idea["bench_entry"]
        alpha = round(ret - bret, 1)
        if today >= idea["resolve_by"]:
            from . import learning
            lesson = learning.write_stock_lesson(idea, price, alpha, cfg.settings)
            ledger.resolve_stock_idea(conn, idea["id"], price, today,
                                      round(ret, 1), round(bret, 1), alpha, lesson)
            lines.append(f"{idea['ticker']}: RESOLVED {ret:+.1f}% vs QQQ {bret:+.1f}% = {alpha:+.1f}% alpha")
        else:
            lines.append(f"{idea['ticker']}: {ret:+.1f}% (QQQ {bret:+.1f}%, alpha {alpha:+.1f}%) open")
    return {"ok": True, "detail": f"marked {len(lines)} idea(s)", "lines": lines}
