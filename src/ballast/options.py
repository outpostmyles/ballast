"""The options paper desk: menu -> Claude picks plays -> rails -> EOD lifecycle.

Same philosophy as the futures side: code computes and enforces, the model only
judges. Free-data honesty: fills are simulated at the ASK, exits evaluated at
the BID, and everything is marked once per day at the close — there is no
intraday option data on the free tier, so results here deserve extra
skepticism versus the futures shadow book.
"""

from __future__ import annotations

import datetime as dt
import json
import math

from . import ledger


def check_play(play: dict, menu: dict, open_count: int, plays_today: int,
               ocfg: dict) -> dict:
    """Validate one proposed play against the menu and the desk rails.

    Returns {ok, qty, contract, notes} or {ok: False, reason}.
    """
    r = ocfg["rails"]
    if open_count >= r["max_open_positions"]:
        return {"ok": False, "reason": f"max {r['max_open_positions']} open positions"}
    if plays_today >= r["max_plays_per_day"]:
        return {"ok": False, "reason": f"max {r['max_plays_per_day']} plays/day"}

    tmenu = menu.get(play["ticker"])
    if not tmenu:
        return {"ok": False, "reason": f"{play['ticker']} not in today's menu"}
    c = next((x for x in tmenu["contracts"] if x["contract"] == play["contract"]), None)
    if c is None:
        return {"ok": False, "reason": "contract not on the menu"}

    if c["spread_pct"] is None or c["spread_pct"] > r["max_spread_pct"]:
        return {"ok": False, "reason": f"spread {c['spread_pct']}% too wide"}
    if c["open_interest"] < r["min_open_interest"]:
        return {"ok": False, "reason": f"OI {c['open_interest']} below {r['min_open_interest']}"}
    if c["volume"] < r["min_volume"]:
        return {"ok": False, "reason": f"volume {c['volume']} below {r['min_volume']}"}
    if not (r["min_dte"] <= c["dte"] <= r["max_dte"]):
        return {"ok": False, "reason": f"{c['dte']} DTE outside {r['min_dte']}-{r['max_dte']}"}

    notes = []
    target = min(float(play["target_pct"]), r["target_pct_max"])
    stop = min(max(float(play["stop_pct"]), r["stop_pct_min"]), r["stop_pct_max"])
    if target != play["target_pct"] or stop != play["stop_pct"]:
        notes.append(f"exits clamped to target {target:g}% / stop {stop:g}%")

    per_contract = c["ask"] * 100
    if per_contract > r["max_premium_per_play"]:
        return {"ok": False,
                "reason": f"one contract costs ${per_contract:.0f} > ${r['max_premium_per_play']:.0f} cap"}
    qty = min(int(play.get("qty", 1)) or 1,
              math.floor(r["max_premium_per_play"] / per_contract))
    if qty < int(play.get("qty", 1)):
        notes.append(f"qty clamped to {qty} (premium cap)")

    exit_by = str(play["exit_by"])
    latest = (dt.date.fromisoformat(c["expiry"]) - dt.timedelta(days=1)).isoformat()
    if exit_by > latest:
        exit_by = latest
        notes.append(f"exit_by pulled to {latest} (day before expiry)")

    return {"ok": True, "qty": qty, "contract": c, "target_pct": target,
            "stop_pct": stop, "exit_by": exit_by, "notes": notes}


RATCHET_ARM_PCT = 30.0  # H-OEXIT-RATCHET (pre-registered 2026-07-19) arm threshold


def ratchet_state(entry_ask: float, prior_bids: list, bid: float) -> str | None:
    """Shadow annotation for the pre-registered H-OEXIT-RATCHET hypothesis —
    BOOKKEEPING ONLY, never an exit. 'armed' once any mark prints >= +30% of
    premium; 'would_exit' at the first LATER mark printing below its predecessor;
    'exited' thereafter; None before arming. The arming mark itself cannot fire.
    Derived purely by replaying the BID history (never stored states), so
    annotations are self-healing even for plays whose early marks predate the
    ratchet column."""
    arm_level = entry_ask * (1 + RATCHET_ARM_PCT / 100)
    armed = fired = False
    prev = None
    for b in prior_bids:
        if b is None:
            continue
        if not fired and armed and prev is not None and b < prev:
            fired = True
        elif b >= arm_level:
            armed = True
        prev = b
    if fired:
        return "exited"
    if armed and prev is not None and bid < prev:
        return "would_exit"
    if armed or bid >= arm_level:
        return "armed"
    return None


def evaluate_exit(play, bid: float, today: str) -> tuple[str, float] | None:
    """EOD exit check, conservative order: stop, then target, then time."""
    entry = play["entry_ask"]
    if bid <= entry * (1 - play["stop_pct"] / 100):
        return ("stopped", bid)
    if bid >= entry * (1 + play["target_pct"] / 100):
        return ("target", bid)
    if today >= play["expiry"]:
        return ("expired", bid)
    if today >= play["exit_by"]:
        return ("closed_time", bid)
    return None


def build_market_menu(cfg, today: dt.date) -> dict:
    """Per-ticker underlying read + liquid contract menu. One bad ticker never
    kills the desk."""
    from .data.options_chain import YahooOptions, ticker_menu
    from .data.yahoo import YahooData

    md, yo = YahooData(), YahooOptions()
    menu = {}
    for t in cfg.options["universe"]["tickers"]:
        try:
            tm = ticker_menu(yo, t, today, cfg.options)
            if not tm:
                continue
            closes = [b.close for b in md.daily(t, 35)]
            if len(closes) >= 21:
                ma20 = sum(closes[-21:-1]) / 20
                tm["underlying"] = {
                    "vs_ma20": "above" if tm["spot"] >= ma20 else "below",
                    "five_day_pct": round(100 * (closes[-1] - closes[-6]) / closes[-6], 2),
                }
            menu[t] = tm
        except Exception:
            continue
    return menu


def run_oplan(cfg, conn, now: dt.datetime | None = None) -> dict:
    """Build the menu, ask the planner for 0-2 plays, rail-check, record."""
    now = now or cfg.now()
    today = now.strftime("%Y-%m-%d")
    if cfg.kill_path().exists():
        return {"ok": False, "detail": "kill switch engaged"}

    # Capacity gate BEFORE any data fetch or model call: if no new play can be
    # placed, do not pay Yahoo or Opus just to be told the book is full. (Two cheap
    # DB reads; the outcome is identical to the model declining on the same grounds.)
    rails = cfg.options["rails"]
    open_rows = ledger.open_option_plays(conn)
    plays_today = ledger.option_plays_on(conn, today)
    if len(open_rows) >= rails["max_open_positions"]:
        return {"ok": True, "placed": [], "skipped": [],
                "detail": f"at capacity — {len(open_rows)}/{rails['max_open_positions']} "
                          "open positions (skipped: no data or model call)"}
    if plays_today >= rails["max_plays_per_day"]:
        return {"ok": True, "placed": [], "skipped": [],
                "detail": f"day cap — {plays_today}/{rails['max_plays_per_day']} "
                          "plays already today (skipped: no data or model call)"}

    menu = build_market_menu(cfg, now.date())
    if not menu:
        return {"ok": False, "detail": "no chains available (Yahoo throttling?)"}

    from . import news, oplanner
    headline = news.for_day(conn, today, cfg.settings)  # shares the day's cached scan
    decision = oplanner.generate_plays(
        today, menu, headline, cfg.options,
        open_positions=[dict(row) for row in open_rows],
        stats=ledger.option_stats(conn), settings=cfg.settings)

    placed, skipped = [], []
    for play in decision["plays"][:cfg.options["rails"]["max_plays_per_day"]]:
        v = check_play(play, menu, len(open_rows) + len(placed),
                       plays_today + len(placed), cfg.options)
        if not v["ok"]:
            skipped.append(f"{play.get('contract', '?')}: {v['reason']}")
            continue
        c = v["contract"]
        ledger.record_option_play(
            conn, date=today, ticker=play["ticker"], contract=c["contract"],
            expiry=c["expiry"], strike=c["strike"], opt_type=c["type"], qty=v["qty"],
            entry_ask=c["ask"], target_pct=v["target_pct"], stop_pct=v["stop_pct"],
            exit_by=v["exit_by"], thesis=play["thesis"],
            confidence=play.get("confidence", "medium"),
            context_json=json.dumps({"menu_row": c, "news": headline,
                                     "underlying": menu[play["ticker"]].get("underlying"),
                                     "rationale": decision["rationale"]}))
        placed.append(f"{c['contract']} x{v['qty']} @ {c['ask']}")

    rationale = decision["rationale"]
    if placed:
        detail = f"{len(placed)} play(s): " + "; ".join(placed)
    elif skipped:
        detail = f"all vetoed: {'; '.join(skipped)}"
    else:
        detail = f"no plays — {rationale[:160]}"  # the pass reasoning must survive
    return {"ok": True, "detail": detail, "placed": placed, "skipped": skipped,
            "rationale": rationale}


def run_omark(cfg, conn, now: dt.datetime | None = None) -> dict:
    """EOD: mark every open play from the live chain and apply exit rules."""
    from .data.options_chain import YahooOptions

    now = now or cfg.now()
    today = now.strftime("%Y-%m-%d")
    yo = YahooOptions()
    lines = []
    chains: dict = {}
    for p in ledger.open_option_plays(conn):
        try:
            exp = dt.date.fromisoformat(p["expiry"])
            key = (p["ticker"], p["expiry"])
            if key not in chains:
                epoch = int(dt.datetime(exp.year, exp.month, exp.day,
                                        tzinfo=dt.timezone.utc).timestamp())
                chains[key] = yo.chain(p["ticker"], epoch)
            data = chains[key]
            side = "calls" if p["opt_type"] == "call" else "puts"
            row = next((c for c in data["options"][0].get(side, [])
                        if abs(c.get("strike", -1) - p["strike"]) < 1e-6), None)
            spot = data.get("quote", {}).get("regularMarketPrice")
            comm = cfg.options["rails"].get("commission_per_contract", 0.0)
            if row is None:
                if today > p["expiry"]:  # gone from the chain — expired worthless
                    pnl = round((-p["entry_ask"] * 100 - comm) * p["qty"], 2)
                    ledger.close_option_play(conn, p["id"], "expired", 0.0, today, pnl)
                    lines.append(f"{p['contract']}: expired  {pnl:+,.2f}")
                continue
            bid = row.get("bid") or 0.0
            mid = round(((row.get("bid") or 0) + (row.get("ask") or 0)) / 2, 3)
            prior = conn.execute(
                "SELECT bid FROM option_marks WHERE play_id=? ORDER BY id",
                (p["id"],)).fetchall()
            ratchet = ratchet_state(p["entry_ask"], [x["bid"] for x in prior], bid)
            ledger.record_option_mark(conn, p["id"], today, bid, mid, spot,
                                      ratchet=ratchet)
            verdict = evaluate_exit(p, bid, today)
            if verdict:
                status, px = verdict
                pnl = round(((px - p["entry_ask"]) * 100 - comm) * p["qty"], 2)
                ledger.close_option_play(conn, p["id"], status, px, today, pnl)
                lines.append(f"{p['contract']}: {status} @ {px}  {pnl:+,.2f}")
            else:
                upnl = round((bid - p["entry_ask"]) * 100 * p["qty"], 2)
                lines.append(f"{p['contract']}: open, bid {bid}  ({upnl:+,.2f} unrealized)")
        except Exception as e:
            lines.append(f"{p['contract']}: mark failed ({type(e).__name__})")
    return {"ok": True, "detail": f"marked {len(lines)} position(s)", "lines": lines}
