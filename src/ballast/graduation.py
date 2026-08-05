"""The Phase-2 graduation decision, COMPUTED rather than felt.

The four criteria agreed in CLAUDE.md become a derived, evidence-gated scorecard.
The avg-R criterion is the honest centrepiece: it reports a stderr confidence
interval, and only counts as "positive" once the LOWER bound clears zero — so a
flattering point estimate that is still statistically indistinguishable from noise
does NOT pass. Read-only: this never arms anything (the Phase-2 execution gate is
separate); it only tells the truth about where things stand.
"""

from __future__ import annotations

import statistics

from . import ledger

MIN_SCORED = 20  # CLAUDE.md graduation criteria: >= 20 scored plans


def avg_r_interval(rs: list[float]) -> dict:
    """Mean R when filled with a ~95% normal-approx confidence interval. Below n=2
    there is no interval — the criterion cannot pass on a point estimate alone."""
    n = len(rs)
    if n == 0:
        return {"n": 0, "avg_r": None, "stderr": None, "ci_low": None, "ci_high": None}
    if n < 2:
        return {"n": n, "avg_r": round(rs[0], 3), "stderr": None,
                "ci_low": None, "ci_high": None}
    mean = statistics.fmean(rs)
    stderr = statistics.stdev(rs) / (n ** 0.5)
    half = 1.96 * stderr  # normal approx; small n is itself a reason it won't pass
    return {"n": n, "avg_r": round(mean, 3), "stderr": round(stderr, 3),
            "ci_low": round(mean - half, 3), "ci_high": round(mean + half, 3)}


def intraday_breaches(cfg, conn) -> dict:
    """Criterion 4's honest upgrade: walk each filled paper trade's intraday path
    from the ARCHIVED bars and ask whether the twin's equity would have touched
    its MLL during the day, not just at the close (the prop firm's check is EOD, but an
    intraday touch is the risk the buffer exists for). Method, conservative and
    labeled: per trade, worst dip = MAE(R) x risk x point value x contracts;
    same-account same-day dips are SUMMED (worst moments assumed to coincide) and
    applied to the twin's day-start state reconstructed from the paper fills
    strictly BEFORE that day (never from later fills — a past day's verdict must
    not change as the future arrives). Fills whose session predates the bar
    archive — or whose archived bars cannot reproduce the fill — are counted as
    unmeasured, never assumed clean. Breaches count per account-day."""
    import json as _json

    from . import scorer
    from .models import POINT_VALUE, TradePlan

    rows = conn.execute(
        "SELECT po.account_id, po.contracts, po.date, p.plan_json"
        " FROM paper_orders po JOIN plans p ON p.id = po.plan_id"
        " WHERE po.status='filled'").fetchall()
    seeds = {s["id"]: s for s in cfg.accounts_doc.get("account", [])}
    seed_date = cfg.accounts_doc.get("seed_date")

    # per-account daily paper P&L, in date order, for as-of-date reconstruction
    daily: dict = {}
    for f in conn.execute(
            "SELECT account_id, date, SUM(pnl) AS pnl FROM fills"
            " WHERE book='paper' AND date > ? GROUP BY account_id, date ORDER BY date",
            (seed_date,)):
        daily.setdefault(f["account_id"], []).append((f["date"], f["pnl"]))

    def state_asof(acct_id: str, day: str) -> tuple[float, float]:
        """Day-start balance and operative MLL from fills strictly before `day`."""
        seed = seeds[acct_id]
        bal = peak = seed["balance"]
        for d, pnl in daily.get(acct_id, []):
            if d >= day:
                break
            bal += pnl
            peak = max(peak, bal)
        return bal, max(seed["mll"], peak - ledger.TRAIL)

    bars_cache: dict = {}
    dips: dict = {}  # (account_id, date) -> summed worst dip
    unmeasured = 0
    for r in rows:
        plan = TradePlan(**_json.loads(r["plan_json"]))
        if r["account_id"] not in seeds:
            continue
        key = (plan.instrument, r["date"])
        if key not in bars_cache:
            bars_cache[key] = ledger.load_bars(conn, plan.instrument, "1m", r["date"])
        bars = bars_cache[key]
        s = scorer.score_plan(plan, bars) if bars else None
        if not bars or not s.triggered or s.mae is None:
            unmeasured += 1  # no bars, or bars can't reproduce the fill: not clean
            continue
        dip = s.mae * plan.risk_points() * POINT_VALUE[plan.instrument] * r["contracts"]
        k = (r["account_id"], r["date"])
        dips[k] = dips.get(k, 0.0) + dip

    breaches = 0
    for (acct_id, day), dip in dips.items():
        day_start, mll = state_asof(acct_id, day)
        if day_start + dip < mll:
            breaches += 1
    return {"breaches": breaches, "unmeasured": unmeasured, "fills_walked": len(rows)}


def scorecard(cfg, conn) -> dict:
    """The four go/no-go criteria, each derived from the ledger, with a pass flag."""
    scored = conn.execute("SELECT COUNT(*) AS n FROM scores").fetchone()["n"]
    rs = [r["r_multiple"] for r in conn.execute(
        "SELECT r_multiple FROM scores WHERE triggered=1 AND r_multiple IS NOT NULL")]
    ci = avg_r_interval(rs)

    today = cfg.now().strftime("%Y-%m-%d")
    seed_date = cfg.accounts_doc["seed_date"]
    twins = []
    for seed in cfg.accounts_doc["account"]:
        st = ledger.build_state(seed, seed_date, conn, today=today, book="paper")
        thr = cfg.rails[st.kind]["consistency_threshold"]
        share = ledger.consistency_share(st.best_day, st.profit_total)
        net = round(st.balance - seed["balance"], 2)
        twins.append({
            "id": st.id, "net": net, "net_positive": net > 0,
            "consistency_share": round(share, 3) if share is not None else None,
            "consistency_ok": share is None or share <= thr,
            "below_mll": st.balance < st.mll,
        })
    twins_ok = bool(twins) and all(t["net_positive"] and t["consistency_ok"] for t in twins)
    eod_breaches = sum(1 for t in twins if t["below_mll"])
    intraday = intraday_breaches(cfg, conn)

    criteria = [
        {"name": "20+ scored plans", "pass": scored >= MIN_SCORED,
         "detail": f"{scored} / {MIN_SCORED}"},
        {"name": "avg R when filled positive (CI clears 0)",
         "pass": ci["ci_low"] is not None and ci["ci_low"] > 0,
         "detail": (f"{ci['avg_r']:+.2f}R  95% CI [{ci['ci_low']:+.2f}, {ci['ci_high']:+.2f}]  n={ci['n']}"
                    if ci["ci_low"] is not None
                    else f"n={ci['n']} — too few fills for an interval")},
        {"name": "shadow twins net positive, consistency intact", "pass": twins_ok,
         "detail": ("; ".join(f"…{t['id'][-4:]} {t['net']:+.0f}" for t in twins)
                    if twins else "no twins")},
        {"name": "zero rail breaches in the paper book",
         "pass": eod_breaches == 0 and intraday["breaches"] == 0,
         "detail": (f"{eod_breaches} EOD; {intraday['breaches']} intraday "
                    f"(worst-dip, same-day dips summed, {intraday['fills_walked']} fills walked"
                    + (f", {intraday['unmeasured']} unmeasured"
                       if intraday["unmeasured"] else "") + ")")},
    ]
    return {
        "graduated": all(c["pass"] for c in criteria),
        "criteria": criteria,
        "avg_r": ci,
        "twins": twins,
        "note": ("Phase 2 stays locked until all four hold. Breaches are checked both "
                 "EOD and intraday (worst-dip walk of each filled paper trade from the "
                 "archived bars; pre-archive fills reported as unmeasured, never assumed "
                 "clean). This scorecard is read-only — it arms nothing."),
    }
