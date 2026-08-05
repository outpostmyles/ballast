"""Config loading and the two daily jobs (plan, score), shared by the CLI,
the scheduler, and the terminal. Quiet by design — callers decide what to print."""

from __future__ import annotations

import datetime as dt
import json
import os
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from . import learning, ledger, paper
from . import rails as railsmod
from .models import TradePlan

ROOT = Path(__file__).resolve().parents[2]


@dataclass
class Configs:
    root: Path
    accounts_doc: dict
    rails: dict
    settings: dict
    options: dict | None = None  # the options desk; enabled by config/options.toml existing
    stocks: dict | None = None   # the stock-ideas desk; enabled by config/stocks.toml existing

    def connect(self):
        return ledger.connect(self.root / self.settings["paths"]["db"])

    def kill_path(self) -> Path:
        return self.root / self.settings["paths"]["kill_switch"]

    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.rails["global"]["timezone"])

    def now(self) -> dt.datetime:
        return dt.datetime.now(self.tz())


def _toml(path: Path) -> dict:
    with open(path, "rb") as f:
        return tomllib.load(f)


def load_env(root: Path = ROOT) -> None:
    """Read KEY=VALUE lines from <root>/.env into the environment (no overrides).

    Keeps secrets in one obvious, git-ignored file instead of shell profiles
    or launchd plists.
    """
    env_file = root / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value


def load_configs(root: Path = ROOT) -> Configs:
    load_env(root)
    cfg = root / "config"
    opt = cfg / "options.toml"
    stk = cfg / "stocks.toml"
    return Configs(root, _toml(cfg / "accounts.toml"), _toml(cfg / "rails.toml"),
                   _toml(cfg / "settings.toml"),
                   options=_toml(opt) if opt.exists() else None,
                   stocks=_toml(stk) if stk.exists() else None)


def build_states(cfg: Configs, conn, today: str, book: str = "real"):
    return [ledger.build_state(seed, cfg.accounts_doc["seed_date"], conn, today, book=book)
            for seed in cfg.accounts_doc["account"]]


def market_context(cfg: Configs, conn=None) -> dict:
    """The deterministic premarket brief (see brief.py). Judgment-free.

    When a `conn` is given (the plan job), the 40-day daily snapshot is archived
    so the brief is later reproducible; display callers (the dashboard) pass none."""
    from . import brief as briefmod
    from .data.yahoo import YahooData

    symbol = cfg.settings["data"]["symbol"]
    md = YahooData()
    today = cfg.now().date()
    daily = md.daily(symbol, 40)
    if conn is not None and daily:
        try:
            ledger.archive_bars(conn, symbol, "1d", str(today), daily)
        except Exception:
            pass  # daily snapshot is reproducibility-nice, never block the plan
    completed = [b for b in daily
                 if dt.datetime.fromtimestamp(b.ts, cfg.tz()).date() < today]

    overnight = None
    morning = None
    try:
        bars = md.intraday_1m(symbol, today.strftime("%Y-%m-%d"))
        stamp = lambda b: dt.datetime.fromtimestamp(b.ts, cfg.tz()).strftime("%H:%M")
        on = [b for b in bars if stamp(b) < "09:30"]
        if on:
            overnight = {"high": round(max(b.high for b in on), 2),
                         "low": round(min(b.low for b in on), 2)}
        if cfg.now().strftime("%H:%M") >= "10:30":  # the morning has printed
            rth = [b for b in bars if stamp(b) >= "09:30"]
            if rth:
                morning = {"high": round(max(b.high for b in rth), 2),
                           "low": round(min(b.low for b in rth), 2)}
    except Exception:
        pass  # intraday ranges are nice-to-have; the brief survives without them

    cal_path = cfg.root / "config" / "calendar.toml"
    calendar_cfg = _toml(cal_path) if cal_path.exists() else {}
    return briefmod.build(completed, overnight, md.quote(symbol), today, calendar_cfg,
                          morning=morning)


def run_plan(cfg: Configs, conn, dry_run: bool = False, now: dt.datetime | None = None,
             slot: str = "premarket") -> dict:
    """Full plan pipeline for one slot. Returns {ok, detail, plan_id?, message?, ...}."""
    now = now or cfg.now()
    today = now.strftime("%Y-%m-%d")
    if cfg.kill_path().exists():
        return {"ok": False, "detail": "kill switch engaged"}

    states = build_states(cfg, conn, today)
    briefs = [railsmod.daily_brief(st, cfg.rails) for st in states]
    context = market_context(cfg, conn)
    from . import news
    headline = news.for_day(conn, today, cfg.settings)  # one scan/day, cached & reused
    if headline:
        context["news"] = headline  # archived with the plan via context_json
    memory = learning.digest(conn)

    from . import planner
    plan = planner.generate_plan(today, context, briefs, cfg.rails["global"],
                                 cfg.settings, memory=memory, slot=slot)

    verdicts = [] if plan.no_trade else [
        railsmod.check_plan(plan, st, cfg.rails, now=now) for st in states
    ]
    # Plan-construction geometry, captured at creation time for the weekly
    # reflection's fill-rate / stop-width analysis (data only, not a rail).
    if not plan.no_trade and context.get("last_price") is not None:
        context["plan_geometry"] = plan.geometry(
            context["last_price"], context.get("volatility", {}).get("atr14_pts"))
    plan_id = ledger.record_plan(conn, today, json.dumps(asdict(plan)),
                                 json.dumps([asdict(v) for v in verdicts]),
                                 context_json=json.dumps(context), slot=slot)

    paper_placed = 0
    if not plan.no_trade:
        paper_states = build_states(cfg, conn, today, book="paper")
        paper_placed = len(paper.place(conn, plan_id, plan, paper_states, cfg.rails, now=now))
        try:  # Phase-2 dry-run bookkeeping (no network, arms nothing) — the
            # would-send payload per allowed account, for diffing vs the paper book
            from . import execution
            execution.record_dry_runs(conn, plan_id, plan, verdicts)
        except Exception:
            pass  # dry-run logging must never affect planning

    from .delivery import discord
    message = discord.format_plan(plan, verdicts, cfg.rails["global"]["flat_by"], slot=slot)

    delivered = False
    if not dry_run:
        webhook = os.environ.get(cfg.settings["delivery"]["webhook_env"], "")
        if webhook:
            discord.post(webhook, message)
            conn.execute("UPDATE plans SET delivered_at=? WHERE id=?",
                         (dt.datetime.now().isoformat(timespec="seconds"), plan_id))
            conn.commit()
            delivered = True

    detail = "no-trade" if plan.no_trade else (
        f"{plan.direction} {plan.instrument} x{plan.contracts}, paper orders on {paper_placed}")
    return {"ok": True, "detail": detail, "plan_id": plan_id, "message": message,
            "delivered": delivered, "paper_placed": paper_placed, "no_trade": plan.no_trade}


def run_score(cfg: Configs, conn, date: str) -> dict:
    """Grade a day's plans and settle the shadow book. Returns {ok, detail, lines}."""
    from . import scorer
    from .scorer import Score

    rows = conn.execute("SELECT * FROM plans WHERE date=?", (date,)).fetchall()
    if not rows:
        return {"ok": True, "detail": "no plans for date", "lines": []}

    lines: list[str] = []
    stamped = dt.datetime.now().isoformat(timespec="seconds")
    live = []
    for row in rows:
        plan = TradePlan(**json.loads(row["plan_json"]))
        if plan.no_trade:
            ledger.record_score(conn, row["id"], Score(False, "no_trade"), stamped)
            lines.append(f"plan #{row['id']}: no-trade day")
        else:
            live.append((row, plan))

    # Fetch + archive the session's raw bars BEFORE any early return — Yahoo drops
    # the 1m window after ~7 days, so this is the only chance to keep the market
    # truth, and no-trade days need it too (the "what did the day offer" counter-
    # factual and any future replay die without it). Guarded so a bad archive can
    # never block the score + paper settle (mirrors the backup guard below).
    from .data.yahoo import YahooData
    symbol = cfg.settings["data"]["symbol"]
    try:
        bars = YahooData().intraday_1m(symbol, date)
    except Exception as e:
        # Fail the run (scheduler retries with backoff) rather than skip the
        # capture: bars not archived today may be gone from Yahoo next week.
        return {"ok": False, "lines": lines,
                "detail": f"bar fetch failed ({type(e).__name__}) — will retry"}
    if bars:
        try:
            ledger.archive_bars(conn, symbol, "1m", date, bars)
        except Exception as e:
            lines.append(f"WARN: bar archive failed ({type(e).__name__})")

    # Opportunity profile of every DECLINED slot — the desk's most common decision
    # (no-trade) finally gets measured against what the session offered. Data only,
    # weekly-reflection surface; a failure here never blocks scoring.
    if bars:
        for row in rows:
            plan = TradePlan(**json.loads(row["plan_json"]))
            if not plan.no_trade:
                continue
            try:
                ctx = json.loads(row["context_json"] or "{}")
                atr = (ctx.get("volatility") or {}).get("atr14_pts")
                prof = scorer.no_trade_profile(row["slot"], bars, atr)
                if prof:
                    ledger.record_notrade_profile(conn, row["id"], date, row["slot"], prof)
            except Exception:
                pass

    if not live and not ledger.working_order_count(conn, date):
        return {"ok": True, "detail": "no-trade day", "lines": lines}
    if not bars:
        return {"ok": False, "detail": "no 1m bars (Yahoo keeps ~7 days — score sooner)",
                "lines": lines}

    # Freshness guard (adopted 2026-07-07, human-gated): void plans whose target
    # was already met at their window-open print — a stale quote, not a setup.
    void_stale = bool(cfg.settings.get("plan", {}).get(
        "void_if_target_met_at_window_open", False))

    scored = []
    for row, plan in live:
        if void_stale and scorer.stale_at_window_open(plan, bars):
            s = Score(False, "voided_stale")
        else:
            s = scorer.score_plan(plan, bars)
        cf = scorer.counterfactuals(plan, bars)  # frozen shadow policies (reflection-only)
        s.cf_immediacy_r = cf["cf_immediacy_r"]
        s.cf_nostop_r = cf["cf_nostop_r"]
        s.cf_fixed_075_r = cf.get("cf_fixed_075_r")
        s.cf_fixed_100_r = cf.get("cf_fixed_100_r")
        ledger.record_score(conn, row["id"], s, stamped)
        scored.append((row, plan, s))
        if s.outcome == "voided_stale":
            lines.append(f"plan #{row['id']}: VOIDED — target already met at window open"
                         " (stale premarket quote)")
        elif s.triggered:
            lines.append(f"plan #{row['id']}: {s.outcome}  entry {s.entry:g} -> exit {s.exit:g}  "
                         f"{s.r_multiple:+.2f}R  (MAE {s.mae:.2f}R, MFE {s.mfe:.2f}R)")
        else:
            near = (f" (closest approach {s.closest_approach:g} pts from the band)"
                    if s.closest_approach is not None else "")
            lines.append(f"plan #{row['id']}: never filled{near}")

    settled = paper.settle(conn, date, bars, rails_cfg=cfg.rails, void_stale=void_stale)
    for r in settled:
        lines.append(f"paper {r['account']}: {r['outcome']}  {r['pnl']:+,.2f}")

    # post-mortem lessons feed the next morning's performance memory. Voided
    # plans are skipped: the void is a freshness-policy outcome, not a judgment
    # to review — asking the reviewer to grade it would pollute the digest.
    for row, plan, s in scored:
        if s.outcome == "voided_stale":
            continue
        lesson = learning.write_lesson(plan, s, row["context_json"], cfg.settings)
        if lesson:
            ledger.set_lesson(conn, row["id"], lesson)
            lines.append(f"lesson #{row['id']}: {lesson}")

    try:  # nightly snapshot of the evidence bank, keep two weeks
        bdir = cfg.root / "data" / "backups"
        ledger.backup(conn, bdir / f"ballast-{date}.db")
        for old in sorted(bdir.glob("ballast-*.db"))[:-14]:
            old.unlink()
    except Exception:
        pass  # a failed backup must never fail the scoring run

    return {"ok": True, "detail": f"scored {len(live)} plan(s), settled {len(settled)} paper order(s)",
            "lines": lines}


def _code_version(cfg: Configs) -> str:
    """Content fingerprint of the deterministic scoring inputs, so every replay is
    attributable to a code version even on the git-less (rsync'd) server."""
    import hashlib
    h = hashlib.sha256()
    src = Path(__file__).resolve().parent
    for name in ("scorer.py", "paper.py"):
        h.update((src / name).read_bytes())
    rails = cfg.root / "config" / "rails.toml"
    if rails.exists():
        h.update(rails.read_bytes())
    return h.hexdigest()[:12]


def _fmt_r(x) -> str:
    return f"{x:+.2f}R" if x is not None else "—"


def run_replay(cfg: Configs, conn, date: str) -> dict:
    """Deterministically re-score a date from ARCHIVED bars into the replays table,
    comparing to the original score. The original scores row is NEVER mutated — a
    replay is a new, attributable record, so a scorer change or a data discrepancy
    is made visible rather than silently rewriting the evidence bank.

    Honest caveat: archived bars are the same delayed free-tier data captured at
    score time, so this proves a score is REPRODUCIBLE, not more accurate."""
    from . import scorer

    rows = conn.execute("SELECT * FROM plans WHERE date=?", (date,)).fetchall()
    live = [(r, TradePlan(**json.loads(r["plan_json"]))) for r in rows]
    live = [(r, p) for r, p in live if not p.no_trade]
    if not live:
        return {"ok": True, "detail": f"no live plans to replay for {date}", "lines": []}

    symbol = cfg.settings["data"]["symbol"]
    bars = ledger.load_bars(conn, symbol, "1m", date)
    source = "archive"
    if not bars:
        from .data.yahoo import YahooData
        bars = YahooData().intraday_1m(symbol, date)
        source = "live (no archive)"
    if not bars:
        return {"ok": False, "lines": [],
                "detail": f"no bars for {date} — not archived and not on Yahoo"}

    version = _code_version(cfg)
    lines, mismatches, skipped_voids = [], 0, 0
    for r, plan in live:
        pre = conn.execute(
            "SELECT outcome FROM scores WHERE plan_id=?", (r["id"],)).fetchone()
        if pre and pre["outcome"] == "voided_stale":
            # the void was a policy decision at score time, not scorer output —
            # a bar replay can't reproduce it, so it is skipped, never "mismatched"
            skipped_voids += 1
            lines.append(f"plan #{r['id']}: voided_stale (freshness guard) — skipped")
            continue
        s = scorer.score_plan(plan, bars)
        ledger.record_replay(conn, r["id"], s, version, source)
        orig = conn.execute(
            "SELECT triggered, outcome, r_multiple FROM scores WHERE plan_id=?",
            (r["id"],)).fetchone()
        if orig is None:
            lines.append(f"plan #{r['id']}: {s.outcome} {_fmt_r(s.r_multiple)} (no original score)")
            continue
        same = (bool(orig["triggered"]) == s.triggered and orig["outcome"] == s.outcome
                and abs((orig["r_multiple"] or 0.0) - (s.r_multiple or 0.0)) < 1e-6)
        if same:
            lines.append(f"plan #{r['id']}: {s.outcome} {_fmt_r(s.r_multiple)}  matches original")
        else:
            mismatches += 1
            lines.append(f"plan #{r['id']}: replay {s.outcome} {_fmt_r(s.r_multiple)} vs "
                         f"original {orig['outcome']} {_fmt_r(orig['r_multiple'])}  MISMATCH")

    replayed = len(live) - skipped_voids
    void_note = f", {skipped_voids} voided plan(s) skipped" if skipped_voids else ""
    ledger.log_run(conn, "replay", date, True,
                   f"{replayed} plan(s) from {source} [{version}], {mismatches} mismatch(es){void_note}")
    return {"ok": True, "bars_source": source, "code_version": version,
            "mismatches": mismatches, "lines": lines,
            "detail": f"replayed {replayed} plan(s) from {source} [{version}] — "
                      f"{mismatches} mismatch(es) vs the original score{void_note}"}
