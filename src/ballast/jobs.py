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


def market_context(cfg: Configs) -> dict:
    """The deterministic premarket brief (see brief.py). Judgment-free."""
    from . import brief as briefmod
    from .data.yahoo import YahooData

    symbol = cfg.settings["data"]["symbol"]
    md = YahooData()
    today = cfg.now().date()
    daily = md.daily(symbol, 40)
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
    context = market_context(cfg)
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
    plan_id = ledger.record_plan(conn, today, json.dumps(asdict(plan)),
                                 json.dumps([asdict(v) for v in verdicts]),
                                 context_json=json.dumps(context), slot=slot)

    paper_placed = 0
    if not plan.no_trade:
        paper_states = build_states(cfg, conn, today, book="paper")
        paper_placed = len(paper.place(conn, plan_id, plan, paper_states, cfg.rails, now=now))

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

    if not live and not ledger.working_order_count(conn, date):
        return {"ok": True, "detail": "no-trade day", "lines": lines}

    from .data.yahoo import YahooData
    bars = YahooData().intraday_1m(cfg.settings["data"]["symbol"], date)
    if not bars:
        return {"ok": False, "detail": "no 1m bars (Yahoo keeps ~7 days — score sooner)",
                "lines": lines}

    scored = []
    for row, plan in live:
        s = scorer.score_plan(plan, bars)
        ledger.record_score(conn, row["id"], s, stamped)
        scored.append((row, plan, s))
        if s.triggered:
            lines.append(f"plan #{row['id']}: {s.outcome}  entry {s.entry:g} -> exit {s.exit:g}  "
                         f"{s.r_multiple:+.2f}R  (MAE {s.mae:.2f}R, MFE {s.mfe:.2f}R)")
        else:
            lines.append(f"plan #{row['id']}: never filled")

    settled = paper.settle(conn, date, bars, rails_cfg=cfg.rails)
    for r in settled:
        lines.append(f"paper {r['account']}: {r['outcome']}  {r['pnl']:+,.2f}")

    # post-mortem lessons feed the next morning's performance memory
    for row, plan, s in scored:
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
