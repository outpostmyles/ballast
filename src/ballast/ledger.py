"""Account ledger: SQLite persistence plus the pure prop-firm math.

The pure functions at the top encode the prop firm's published mechanics and are
unit-tested against the real dashboard numbers from 2026-06-12.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .models import AccountState

TRAIL = 2000.0  # the 50K account: MLL trails peak EOD balance by $2,000


def consistency_share(best_day: float, total: float) -> float | None:
    """Best single day as a share of total profit. None when total <= 0 (undefined)."""
    if total <= 0:
        return None
    return best_day / total


def profit_needed_for_share(best_day: float, total: float, threshold: float) -> float:
    """Additional total profit needed before best_day falls under threshold.

    Matches the dashboard's "$X left": e.g. best day 360, total 600,
    threshold 0.50 -> 120 more needed.
    """
    return max(0.0, best_day / threshold - total)


def trail_mll(initial_balance: float, peak_eod_balance: float, trail: float = TRAIL) -> float:
    return max(initial_balance, peak_eod_balance) - trail


SCHEMA = """
CREATE TABLE IF NOT EXISTS fills(
  id INTEGER PRIMARY KEY,
  account_id TEXT NOT NULL,
  date TEXT NOT NULL,
  instrument TEXT NOT NULL,
  direction TEXT NOT NULL,
  qty INTEGER NOT NULL,
  entry REAL,
  exit REAL,
  pnl REAL NOT NULL,
  note TEXT DEFAULT '',
  book TEXT NOT NULL DEFAULT 'real'
);
CREATE TABLE IF NOT EXISTS paper_orders(
  id INTEGER PRIMARY KEY,
  plan_id INTEGER NOT NULL REFERENCES plans(id),
  account_id TEXT NOT NULL,
  date TEXT NOT NULL,
  contracts INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'working',
  outcome TEXT,
  entry REAL,
  exit REAL,
  pnl REAL
);
CREATE TABLE IF NOT EXISTS plans(
  id INTEGER PRIMARY KEY,
  date TEXT NOT NULL,
  plan_json TEXT NOT NULL,
  verdicts_json TEXT NOT NULL,
  delivered_at TEXT
);
CREATE TABLE IF NOT EXISTS scores(
  plan_id INTEGER PRIMARY KEY REFERENCES plans(id),
  triggered INTEGER NOT NULL,
  outcome TEXT,
  entry REAL,
  exit REAL,
  r_multiple REAL,
  mae REAL,
  mfe REAL,
  scored_at TEXT
);
CREATE TABLE IF NOT EXISTS snapshots(
  id INTEGER PRIMARY KEY,
  account_id TEXT NOT NULL,
  date TEXT NOT NULL,
  balance REAL NOT NULL,
  mll REAL NOT NULL,
  profit_total REAL NOT NULL,
  best_day REAL NOT NULL,
  trading_days INTEGER NOT NULL,
  note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS flags(
  account_id TEXT NOT NULL,
  key TEXT NOT NULL,
  value TEXT NOT NULL,
  PRIMARY KEY (account_id, key)
);
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,
  date TEXT NOT NULL,
  at TEXT NOT NULL,
  ok INTEGER NOT NULL,
  detail TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS option_plays(
  id INTEGER PRIMARY KEY,
  date TEXT NOT NULL,
  ticker TEXT NOT NULL,
  contract TEXT NOT NULL,
  expiry TEXT NOT NULL,
  strike REAL NOT NULL,
  opt_type TEXT NOT NULL,
  qty INTEGER NOT NULL,
  entry_ask REAL NOT NULL,
  target_pct REAL NOT NULL,
  stop_pct REAL NOT NULL,
  exit_by TEXT NOT NULL,
  thesis TEXT NOT NULL,
  confidence TEXT DEFAULT 'medium',
  status TEXT NOT NULL DEFAULT 'open',
  exit_mark REAL,
  exit_date TEXT,
  pnl REAL,
  context_json TEXT
);
CREATE TABLE IF NOT EXISTS option_marks(
  id INTEGER PRIMARY KEY,
  play_id INTEGER NOT NULL REFERENCES option_plays(id),
  date TEXT NOT NULL,
  bid REAL,
  mid REAL,
  underlying REAL
);
CREATE TABLE IF NOT EXISTS reflections(
  id INTEGER PRIMARY KEY,
  week_ending TEXT NOT NULL UNIQUE,
  body TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS news_cache(
  date TEXT PRIMARY KEY,
  body TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS stock_ideas(
  id INTEGER PRIMARY KEY,
  date TEXT NOT NULL,
  ticker TEXT NOT NULL,
  entry_price REAL NOT NULL,
  bench_entry REAL NOT NULL,
  fair_value REAL,
  conviction TEXT DEFAULT 'medium',
  horizon_days INTEGER NOT NULL,
  thesis TEXT NOT NULL,
  invalidation TEXT,
  status TEXT NOT NULL DEFAULT 'open',
  resolve_by TEXT NOT NULL,
  exit_price REAL,
  exit_date TEXT,
  ret_pct REAL,
  bench_ret_pct REAL,
  alpha_pct REAL,
  lesson TEXT,
  context_json TEXT
);
CREATE TABLE IF NOT EXISTS stock_marks(
  id INTEGER PRIMARY KEY,
  idea_id INTEGER NOT NULL REFERENCES stock_ideas(id),
  date TEXT NOT NULL,
  price REAL,
  bench REAL
);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    migrations = (
        ("fills", "book", "ALTER TABLE fills ADD COLUMN book TEXT NOT NULL DEFAULT 'real'"),
        ("plans", "context_json", "ALTER TABLE plans ADD COLUMN context_json TEXT"),
        ("plans", "slot", "ALTER TABLE plans ADD COLUMN slot TEXT NOT NULL DEFAULT 'premarket'"),
        ("scores", "lesson", "ALTER TABLE scores ADD COLUMN lesson TEXT"),
    )
    for table, col, ddl in migrations:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
        if col not in cols:
            conn.execute(ddl)
    conn.commit()
    return conn


def log_fill(conn, account_id, date, instrument, direction, qty, pnl,
             entry=None, exit=None, note="", book="real") -> None:
    conn.execute(
        "INSERT INTO fills(account_id,date,instrument,direction,qty,entry,exit,pnl,note,book)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (account_id, date, instrument, direction, qty, entry, exit, pnl, note, book),
    )
    conn.commit()


def record_plan(conn, date, plan_json, verdicts_json, delivered_at=None,
                context_json=None, slot="premarket") -> int:
    cur = conn.execute(
        "INSERT INTO plans(date,plan_json,verdicts_json,delivered_at,context_json,slot)"
        " VALUES (?,?,?,?,?,?)",
        (date, plan_json, verdicts_json, delivered_at, context_json, slot),
    )
    conn.commit()
    return cur.lastrowid


def set_lesson(conn, plan_id, lesson) -> None:
    conn.execute("UPDATE scores SET lesson=? WHERE plan_id=?", (lesson, plan_id))
    conn.commit()


def recent_plans(conn, limit=8) -> list:
    return conn.execute(
        "SELECT p.id, p.date, p.slot, p.plan_json, p.verdicts_json, p.context_json,"
        " s.outcome, s.r_multiple, s.triggered, s.lesson"
        " FROM plans p LEFT JOIN scores s ON s.plan_id=p.id"
        " ORDER BY p.date DESC, p.id DESC LIMIT ?",
        (limit,),
    ).fetchall()


def record_score(conn, plan_id, score, scored_at) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO scores(plan_id,triggered,outcome,entry,exit,r_multiple,mae,mfe,scored_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (plan_id, int(score.triggered), score.outcome, score.entry, score.exit,
         score.r_multiple, score.mae, score.mfe, scored_at),
    )
    conn.commit()


def record_snapshot(conn, account_id, date, balance, mll, profit_total,
                    best_day, trading_days, note="") -> None:
    conn.execute(
        "INSERT INTO snapshots(account_id,date,balance,mll,profit_total,best_day,trading_days,note)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (account_id, date, balance, mll, profit_total, best_day, trading_days, note),
    )
    conn.commit()


def log_run(conn, kind, date, ok, detail="") -> None:
    import datetime as _dt
    conn.execute(
        "INSERT INTO runs(kind,date,at,ok,detail) VALUES (?,?,?,?,?)",
        (kind, date, _dt.datetime.now().isoformat(timespec="seconds"), int(ok), detail),
    )
    conn.commit()


def has_plan(conn, date, slot=None) -> bool:
    if slot is None:
        row = conn.execute("SELECT 1 FROM plans WHERE date=? LIMIT 1", (date,)).fetchone()
    else:
        row = conn.execute("SELECT 1 FROM plans WHERE date=? AND slot=? LIMIT 1",
                           (date, slot)).fetchone()
    return row is not None


def unscored_plan_count(conn, date) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS n FROM plans p LEFT JOIN scores s ON s.plan_id=p.id"
        " WHERE p.date=? AND s.plan_id IS NULL", (date,),
    ).fetchone()["n"]


def working_order_count(conn, date) -> int:
    return conn.execute(
        "SELECT COUNT(*) AS n FROM paper_orders WHERE date=? AND status='working'", (date,),
    ).fetchone()["n"]


def expire_stale(conn, before_date) -> None:
    """Close out anything too old to score (Yahoo only keeps ~7 days of 1m bars)."""
    conn.execute(
        "UPDATE paper_orders SET status='expired', outcome='unscorable'"
        " WHERE status='working' AND date<?", (before_date,),
    )
    for row in conn.execute(
        "SELECT p.id FROM plans p LEFT JOIN scores s ON s.plan_id=p.id"
        " WHERE p.date<? AND s.plan_id IS NULL", (before_date,),
    ).fetchall():
        conn.execute(
            "INSERT OR REPLACE INTO scores(plan_id,triggered,outcome,scored_at)"
            " VALUES (?,0,'unscorable',datetime('now'))", (row["id"],),
        )
    conn.commit()


def equity_history(conn, seed: dict, seed_date: str, book: str = "real") -> list[dict]:
    """Daily end-of-day balances from the seed forward. Real-book snapshots
    override the running total on their date; the paper book never reconciles."""
    rows = conn.execute(
        "SELECT date, SUM(pnl) AS pnl FROM fills"
        " WHERE account_id=? AND book=? AND date>? GROUP BY date ORDER BY date",
        (seed["id"], book, seed_date),
    ).fetchall()
    snaps = {}
    if book == "real":
        snaps = {r["date"]: r["balance"] for r in conn.execute(
            "SELECT date, balance FROM snapshots WHERE account_id=? ORDER BY date, id",
            (seed["id"],),
        ).fetchall()}
    fills_by_date = {r["date"]: r["pnl"] for r in rows}
    balance = seed["balance"]
    out = [{"date": seed_date, "balance": balance}]
    for d in sorted(set(fills_by_date) | set(snaps)):
        balance += fills_by_date.get(d, 0.0)
        if d in snaps:
            balance = snaps[d]
        out.append({"date": d, "balance": round(balance, 2)})
    return out


def record_option_play(conn, **f) -> int:
    cur = conn.execute(
        "INSERT INTO option_plays(date,ticker,contract,expiry,strike,opt_type,qty,"
        "entry_ask,target_pct,stop_pct,exit_by,thesis,confidence,context_json)"
        " VALUES (:date,:ticker,:contract,:expiry,:strike,:opt_type,:qty,"
        ":entry_ask,:target_pct,:stop_pct,:exit_by,:thesis,:confidence,:context_json)", f)
    conn.commit()
    return cur.lastrowid


def open_option_plays(conn) -> list:
    return conn.execute(
        "SELECT * FROM option_plays WHERE status='open' ORDER BY id").fetchall()


def close_option_play(conn, play_id, status, exit_mark, exit_date, pnl) -> None:
    conn.execute(
        "UPDATE option_plays SET status=?, exit_mark=?, exit_date=?, pnl=? WHERE id=?",
        (status, exit_mark, exit_date, pnl, play_id))
    conn.commit()


def record_option_mark(conn, play_id, date, bid, mid, underlying) -> None:
    conn.execute(
        "INSERT INTO option_marks(play_id,date,bid,mid,underlying) VALUES (?,?,?,?,?)",
        (play_id, date, bid, mid, underlying))
    conn.commit()


def latest_option_marks(conn) -> dict:
    """play_id -> most recent mark row."""
    rows = conn.execute(
        "SELECT m.* FROM option_marks m JOIN ("
        " SELECT play_id, MAX(id) AS mid FROM option_marks GROUP BY play_id) x"
        " ON x.mid = m.id").fetchall()
    return {r["play_id"]: r for r in rows}


def option_plays_on(conn, date) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM option_plays WHERE date=?",
                        (date,)).fetchone()["n"]


def recent_closed_options(conn, limit=8) -> list:
    return conn.execute(
        "SELECT * FROM option_plays WHERE status!='open'"
        " ORDER BY exit_date DESC, id DESC LIMIT ?", (limit,)).fetchall()


def option_stats(conn) -> dict:
    closed = conn.execute(
        "SELECT COUNT(*) AS n, SUM(pnl) AS pnl,"
        " SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END) AS wins"
        " FROM option_plays WHERE status!='open'").fetchone()
    open_n = conn.execute(
        "SELECT COUNT(*) AS n FROM option_plays WHERE status='open'").fetchone()["n"]
    n = closed["n"] or 0
    return {
        "closed": n, "open": open_n,
        "wins": closed["wins"] or 0,
        "win_rate": round((closed["wins"] or 0) / n, 2) if n else None,
        "total_pnl": round(closed["pnl"] or 0.0, 2),
    }


def record_reflection(conn, week_ending, body) -> None:
    import datetime as _dt
    conn.execute(
        "INSERT OR REPLACE INTO reflections(week_ending,body,created_at) VALUES (?,?,?)",
        (week_ending, body, _dt.datetime.now().isoformat(timespec="seconds")))
    conn.commit()


def has_reflection(conn, week_ending) -> bool:
    return conn.execute("SELECT 1 FROM reflections WHERE week_ending=? LIMIT 1",
                        (week_ending,)).fetchone() is not None


def get_news(conn, date):
    """The day's cached premarket news digest, or None if not yet scanned."""
    row = conn.execute("SELECT body FROM news_cache WHERE date=?", (date,)).fetchone()
    return row["body"] if row else None


def save_news(conn, date, body) -> None:
    import datetime as _dt
    conn.execute(
        "INSERT OR REPLACE INTO news_cache(date,body,created_at) VALUES (?,?,?)",
        (date, body, _dt.datetime.now().isoformat(timespec="seconds")))
    conn.commit()


def backup(conn, dest_path) -> None:
    """Online snapshot of the evidence bank — the data is the asset."""
    import sqlite3
    from pathlib import Path
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    out = sqlite3.connect(dest)
    try:
        conn.backup(out)
    finally:
        out.close()


def record_stock_idea(conn, **f) -> int:
    cur = conn.execute(
        "INSERT INTO stock_ideas(date,ticker,entry_price,bench_entry,fair_value,"
        "conviction,horizon_days,thesis,invalidation,resolve_by,context_json)"
        " VALUES (:date,:ticker,:entry_price,:bench_entry,:fair_value,:conviction,"
        ":horizon_days,:thesis,:invalidation,:resolve_by,:context_json)", f)
    conn.commit()
    return cur.lastrowid


def open_stock_ideas(conn) -> list:
    return conn.execute(
        "SELECT * FROM stock_ideas WHERE status='open' ORDER BY id").fetchall()


def record_stock_mark(conn, idea_id, date, price, bench) -> None:
    conn.execute("INSERT INTO stock_marks(idea_id,date,price,bench) VALUES (?,?,?,?)",
                 (idea_id, date, price, bench))
    conn.commit()


def resolve_stock_idea(conn, idea_id, exit_price, exit_date, ret, bench_ret, alpha,
                       lesson=None) -> None:
    conn.execute(
        "UPDATE stock_ideas SET status='resolved', exit_price=?, exit_date=?, ret_pct=?,"
        " bench_ret_pct=?, alpha_pct=?, lesson=? WHERE id=?",
        (exit_price, exit_date, ret, bench_ret, alpha, lesson, idea_id))
    conn.commit()


def latest_stock_marks(conn) -> dict:
    rows = conn.execute(
        "SELECT m.* FROM stock_marks m JOIN ("
        " SELECT idea_id, MAX(id) AS mid FROM stock_marks GROUP BY idea_id) x"
        " ON x.mid = m.id").fetchall()
    return {r["idea_id"]: r for r in rows}


def stock_ideas_on(conn, date) -> int:
    return conn.execute("SELECT COUNT(*) AS n FROM stock_ideas WHERE date=?",
                        (date,)).fetchone()["n"]


def recent_resolved_stocks(conn, limit=8) -> list:
    return conn.execute(
        "SELECT * FROM stock_ideas WHERE status='resolved'"
        " ORDER BY exit_date DESC, id DESC LIMIT ?", (limit,)).fetchall()


def stock_stats(conn) -> dict:
    r = conn.execute(
        "SELECT COUNT(*) n, AVG(alpha_pct) avg_alpha,"
        " SUM(CASE WHEN alpha_pct > 0 THEN 1 ELSE 0 END) beats"
        " FROM stock_ideas WHERE status='resolved'").fetchone()
    open_n = conn.execute(
        "SELECT COUNT(*) n FROM stock_ideas WHERE status='open'").fetchone()["n"]
    n = r["n"] or 0
    return {
        "resolved": n, "open": open_n, "beats_bench": r["beats"] or 0,
        "beat_rate": round((r["beats"] or 0) / n, 2) if n else None,
        "avg_alpha_pct": round(r["avg_alpha"], 1) if r["avg_alpha"] is not None else None,
    }


def ran_today(conn, kind, date) -> bool:
    return conn.execute(
        "SELECT 1 FROM runs WHERE kind=? AND date=? AND ok=1 LIMIT 1",
        (kind, date)).fetchone() is not None


def set_flag(conn, account_id, key, value) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO flags(account_id,key,value) VALUES (?,?,?)",
        (account_id, key, value),
    )
    conn.commit()


def get_flag(conn, account_id, key, default=None):
    row = conn.execute(
        "SELECT value FROM flags WHERE account_id=? AND key=?", (account_id, key)
    ).fetchone()
    return row["value"] if row else default


def build_state(seed: dict, seed_date: str, conn, today: str, book: str = "real") -> AccountState:
    """Account state = latest reconciliation point + fills logged after it.

    For the real book the anchor is the newest dashboard snapshot (or the
    config seed). The paper book always anchors at the config seed and never
    reconciles — it is the counterfactual world where the system's plans were
    followed mechanically from day one.
    """
    anchor = None
    if book == "real":
        anchor = conn.execute(
            "SELECT * FROM snapshots WHERE account_id=? ORDER BY date DESC, id DESC LIMIT 1",
            (seed["id"],),
        ).fetchone()
    if anchor is not None:
        base = dict(anchor)
        anchor_date = anchor["date"]
    else:
        base = seed
        anchor_date = seed_date

    rows = conn.execute(
        "SELECT date, SUM(pnl) AS pnl, COUNT(*) AS n FROM fills"
        " WHERE account_id=? AND date>? AND book=? GROUP BY date ORDER BY date",
        (seed["id"], anchor_date, book),
    ).fetchall()

    delta = sum(r["pnl"] for r in rows)
    best_day = max([base["best_day"]] + [r["pnl"] for r in rows])
    balance = base["balance"] + delta

    # Recompute the trailing MLL from end-of-day balances since the anchor.
    mll = base["mll"]
    running = base["balance"]
    for r in rows:
        running += r["pnl"]
        mll = max(mll, running - TRAIL)

    today_row = next((r for r in rows if r["date"] == today), None)

    return AccountState(
        id=seed["id"],
        kind=seed["kind"],
        balance=balance,
        mll=mll,
        profit_total=base["profit_total"] + delta,
        profit_target=seed["profit_target"],
        best_day=best_day,
        trading_days=base["trading_days"] + len(rows),
        realized_today=today_row["pnl"] if today_row else 0.0,
        trades_today=today_row["n"] if today_row else 0,
        # operational flags describe the real accounts; paper twins trade unencumbered
        payout_pending=book == "real" and get_flag(conn, seed["id"], "payout_pending") == "on",
        active=book != "real" or get_flag(conn, seed["id"], "active", "on") == "on",
    )
