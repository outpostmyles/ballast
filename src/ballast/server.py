"""The terminal: a single-screen local web app served by the same process that
runs the scheduler. Plan of the day, real vs shadow books, the level map,
scorecard, equity race, ten-second fill logging, kill switch.

Security model: personal tool. Binds 127.0.0.1 by default; expose to your
phone via Tailscale (`tailscale serve 8787`) rather than the open internet —
the kill/fill endpoints are deliberately unauthenticated for one-tap use.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import execution, graduation, jobs, learning, ledger
from . import rails as railsmod


def _account_view(st, rails_cfg) -> dict:
    thr = rails_cfg[st.kind]["consistency_threshold"]
    share = ledger.consistency_share(st.best_day, st.profit_total)
    need = ledger.profit_needed_for_share(st.best_day, st.profit_total, thr)
    brief = railsmod.daily_brief(st, rails_cfg)
    return {
        "id": st.id, "kind": st.kind, "balance": round(st.balance, 2),
        "profit": round(st.profit_total, 2), "target": st.profit_target,
        "today": round(st.realized_today, 2), "trades": st.trades_today,
        "share": round(share, 4) if share is not None else None,
        "need": math.ceil(need), "threshold": thr,
        "headroom": round(brief["mll_headroom"], 2),
        "payout_pending": st.payout_pending, "active": st.active,
    }


def _equity_totals(cfg, conn, book: str) -> list[dict]:
    histories = [ledger.equity_history(conn, seed, cfg.accounts_doc["seed_date"], book)
                 for seed in cfg.accounts_doc["account"]]
    dates = sorted({p["date"] for h in histories for p in h})
    totals = []
    for d in dates:
        total = 0.0
        for h in histories:
            level = h[0]["balance"]
            for p in h:
                if p["date"] <= d:
                    level = p["balance"]
            total += level
        totals.append({"date": d, "total": round(total, 2)})
    return totals


def _next_run(now: dt.datetime, hhmm: str) -> str:
    h, m = map(int, hhmm.split(":"))
    cand = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if cand <= now:
        cand += dt.timedelta(days=1)
    while cand.weekday() >= 5:  # weekdays only
        cand += dt.timedelta(days=1)
    return cand.isoformat()


def _recent_view(conn, limit=8) -> list[dict]:
    out = []
    for row in ledger.recent_plans(conn, limit):
        plan = json.loads(row["plan_json"])
        out.append({
            "id": row["id"], "date": row["date"], "slot": row["slot"],
            "no_trade": plan.get("no_trade", False),
            "direction": plan.get("direction"),
            "entry_low": plan.get("entry_low"), "entry_high": plan.get("entry_high"),
            "stop": plan.get("stop"), "target": plan.get("target"),
            "confidence": plan.get("confidence"),
            "levels_used": plan.get("levels_used", []),
            "outcome": row["outcome"], "r": row["r_multiple"],
            "lesson": row["lesson"],
        })
    return out


def _options_view(cfg, conn, today: str) -> dict:
    marks = ledger.latest_option_marks(conn)
    open_rows = []
    for p in ledger.open_option_plays(conn):
        m = marks.get(p["id"])
        bid = m["bid"] if m else None
        upnl = round((bid - p["entry_ask"]) * 100 * p["qty"], 2) if bid is not None else None
        open_rows.append({
            "contract": p["contract"], "qty": p["qty"], "entry": p["entry_ask"],
            "bid": bid, "mark_date": m["date"] if m else None, "upnl": upnl,
            "upnl_pct": (round(100 * (bid - p["entry_ask"]) / p["entry_ask"], 1)
                         if bid is not None and p["entry_ask"] else None),
            "target_pct": p["target_pct"], "stop_pct": p["stop_pct"],
            "exit_by": p["exit_by"], "thesis": p["thesis"], "date": p["date"],
        })
    closed = [{"contract": r["contract"], "status": r["status"], "pnl": r["pnl"],
               "exit_date": r["exit_date"], "thesis": r["thesis"]}
              for r in ledger.recent_closed_options(conn)]
    today_run = conn.execute(
        "SELECT detail, ok FROM runs WHERE kind='oplan' AND date=?"
        " ORDER BY id DESC LIMIT 1", (today,)).fetchone()
    return {"stats": ledger.option_stats(conn), "open": open_rows, "closed": closed,
            "plays_today": ledger.option_plays_on(conn, today),
            "today_run": dict(today_run) if today_run else None,
            "universe": cfg.options["universe"]["tickers"],
            "schedule": cfg.options["schedule"]}


def _stocks_view(cfg, conn, today: str) -> dict:
    marks = ledger.latest_stock_marks(conn)
    open_rows = []
    for i in ledger.open_stock_ideas(conn):
        m = marks.get(i["id"])
        price = m["price"] if m else None
        ret = bret = alpha = None
        if price:
            raw_ret = 100 * (price - i["entry_price"]) / i["entry_price"]
            ret = round(raw_ret, 1)
            if m and i["bench_entry"]:
                raw_bret = 100 * (m["bench"] - i["bench_entry"]) / i["bench_entry"]
                bret = round(raw_bret, 1)
                alpha = round(raw_ret - raw_bret, 1)  # from raw, matching run_smark
        open_rows.append({
            "ticker": i["ticker"], "entry": i["entry_price"], "price": price,
            "fair_value": i["fair_value"], "conviction": i["conviction"],
            "ret": ret, "bench_ret": bret, "alpha": alpha,
            "resolve_by": i["resolve_by"], "thesis": i["thesis"], "date": i["date"],
        })
    resolved = [{"ticker": r["ticker"], "ret": r["ret_pct"], "bench_ret": r["bench_ret_pct"],
                 "alpha": r["alpha_pct"], "exit_date": r["exit_date"], "lesson": r["lesson"]}
                for r in ledger.recent_resolved_stocks(conn)]
    run = conn.execute("SELECT detail, ok FROM runs WHERE kind='splan' AND date=?"
                       " ORDER BY id DESC LIMIT 1", (today,)).fetchone()
    return {"stats": ledger.stock_stats(conn), "open": open_rows, "resolved": resolved,
            "ideas_today": ledger.stock_ideas_on(conn, today),
            "today_run": dict(run) if run else None,
            "universe": cfg.stocks["universe"]["tickers"],
            "benchmark": cfg.stocks["rails"]["benchmark"],
            "schedule": cfg.stocks["schedule"]}


def api_state(cfg: jobs.Configs, conn) -> dict:
    now = cfg.now()
    today = now.strftime("%Y-%m-%d")
    books = {book: [_account_view(st, cfg.rails)
                    for st in jobs.build_states(cfg, conn, today, book=book)]
             for book in ("real", "paper")}

    latest = None
    row = conn.execute(
        "SELECT p.*, s.outcome, s.r_multiple, s.entry AS s_entry, s.exit AS s_exit, s.lesson"
        " FROM plans p LEFT JOIN scores s ON s.plan_id=p.id"
        " ORDER BY p.date DESC, p.id DESC LIMIT 1").fetchone()
    if row:
        latest = {
            "id": row["id"], "date": row["date"], "slot": row["slot"],
            "plan": json.loads(row["plan_json"]),
            "verdicts": json.loads(row["verdicts_json"]),
            "delivered_at": row["delivered_at"],
            "score": ({"outcome": row["outcome"], "r": row["r_multiple"],
                       "entry": row["s_entry"], "exit": row["s_exit"],
                       "lesson": row["lesson"]}
                      if row["outcome"] else None),
        }

    sched = cfg.settings.get("schedule", {})
    runs = [dict(r) for r in conn.execute(
        "SELECT kind,date,at,ok,detail FROM runs ORDER BY id DESC LIMIT 10").fetchall()]
    fills = [dict(r) for r in conn.execute(
        "SELECT account_id,date,direction,qty,pnl,note,book FROM fills"
        " ORDER BY id DESC LIMIT 10").fetchall()]
    shadow_days = conn.execute(
        "SELECT COUNT(DISTINCT date) AS n FROM fills WHERE book='paper'").fetchone()["n"]

    return {
        "today": today, "now": now.isoformat(), "kill": cfg.kill_path().exists(),
        "flat_by": cfg.rails["global"]["flat_by"],
        "entry_cutoff": cfg.rails["global"]["entry_cutoff"],
        "schedule": sched,
        "next_runs": ({"plan": _next_run(now, sched["plan_at"]),
                       "score": _next_run(now, sched["score_at"]),
                       **({"midday": _next_run(now, sched["midday_plan_at"])}
                          if sched.get("midday_plan_at") else {})}
                      if sched.get("plan_at") else {}),
        "books": books,
        "equity": {b: _equity_totals(cfg, conn, b) for b in ("real", "paper")},
        "latest_plan": latest,
        "recent": _recent_view(conn),
        "options": _options_view(cfg, conn, today) if cfg.options else None,
        "stocks": _stocks_view(cfg, conn, today) if cfg.stocks else None,
        "digest": learning.digest(conn),
        "calibration": learning.calibration(conn),
        "graduation": graduation.scorecard(cfg, conn),
        "execution": {
            "armed": execution.armed(cfg, conn)["armed"],
            "dryruns": ledger.exec_dryrun_count(conn),
        },
        "runs": runs, "fills": fills,
        "shadow_days": shadow_days,
        "accounts": [s["id"] for s in cfg.accounts_doc["account"]],
    }


_brief_cache: dict = {"ts": 0.0, "data": None}


def _live_brief(cfg: jobs.Configs) -> dict:
    if time.time() - _brief_cache["ts"] < 120 and _brief_cache["data"]:
        return _brief_cache["data"]
    data = jobs.market_context(cfg)
    _brief_cache.update(ts=time.time(), data=data)
    return data


def make_handler(cfg: jobs.Configs):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # keep the terminal output quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _redirect_home(self):
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()

        def do_GET(self):
            if self.path == "/healthz":
                self._send(200, b"ok", "text/plain")
            elif self.path == "/api/state":
                conn = cfg.connect()
                try:
                    self._json(200, api_state(cfg, conn))
                finally:
                    conn.close()
            elif self.path == "/api/brief":
                try:
                    self._json(200, _live_brief(cfg))
                except Exception as e:
                    self._json(503, {"error": str(e)})
            elif self.path == "/api/quote":
                try:
                    from .data.yahoo import YahooData
                    self._json(200, {"price": YahooData().quote(cfg.settings["data"]["symbol"])})
                except Exception as e:
                    self._json(503, {"error": str(e)})
            elif self.path == "/":
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            form = {k: v[0] for k, v in
                    urllib.parse.parse_qs(self.rfile.read(length).decode()).items()}
            if self.path == "/api/kill":
                cfg.kill_path().parent.mkdir(parents=True, exist_ok=True)
                cfg.kill_path().touch()
                self._redirect_home()
            elif self.path == "/api/resume":
                cfg.kill_path().unlink(missing_ok=True)
                self._redirect_home()
            elif self.path == "/api/fill":
                conn = cfg.connect()
                try:
                    ledger.log_fill(
                        conn, form["account"], form.get("date") or cfg.now().strftime("%Y-%m-%d"),
                        "MES", form["direction"], int(form["qty"]), float(form["pnl"]),
                        note=form.get("note", ""))
                finally:
                    conn.close()
                self._redirect_home()
            else:
                self._send(404, b"not found", "text/plain")

    return Handler


def make_server(cfg: jobs.Configs, host: str, port: int) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(cfg))


PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Ballast</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Rajdhani:wght@500;600;700&family=Share+Tech+Mono&display=swap" rel="stylesheet">
<style>
:root{
  --bg:#03060c;--panel:rgba(10,22,38,.62);--panel2:rgba(6,14,26,.72);
  --line:rgba(56,189,248,.20);--line2:rgba(56,189,248,.45);--linedim:rgba(56,189,248,.08);
  --txt:#d2e8f7;--mut:#6f8fa8;--dim:#41607a;
  --cyan:#38bdf8;--teal:#5eead4;--grn:#34d399;--grnbg:rgba(52,211,153,.10);
  --red:#fb7185;--redbg:rgba(251,113,133,.10);--amb:#fbbf24;--ambbg:rgba(251,191,36,.10);
  --acc:#38bdf8;--accbg:rgba(56,189,248,.10);
  --glow:0 0 16px rgba(56,189,248,.10), inset 0 0 28px rgba(56,189,248,.035);
}
*{box-sizing:border-box;margin:0}
html{scrollbar-color:#16314a var(--bg)}
body{color:var(--txt);font:15px/1.5 "Rajdhani",system-ui,sans-serif;
  padding:20px;max-width:1180px;margin:auto;-webkit-font-smoothing:antialiased;
  background:
    radial-gradient(1100px 520px at 75% -8%, rgba(56,189,248,.10), transparent 60%),
    radial-gradient(800px 400px at 10% 110%, rgba(94,234,212,.05), transparent 60%),
    linear-gradient(rgba(56,189,248,.030) 1px, transparent 1px) 0 0/100% 46px,
    linear-gradient(90deg, rgba(56,189,248,.022) 1px, transparent 1px) 0 0/46px 100%,
    linear-gradient(#03060c,#050b15);
  background-attachment:fixed}
.num{font-family:"Share Tech Mono",ui-monospace,monospace;font-variant-numeric:tabular-nums}
h1{font-size:20px;letter-spacing:.38em;font-weight:700;color:#eaf6ff;
  text-shadow:0 0 14px rgba(56,189,248,.65)}
h1 .sub{display:block;font-size:9.5px;letter-spacing:.34em;color:var(--mut);font-weight:600;text-shadow:none;margin-top:1px}
h2{font-size:11.5px;color:var(--cyan);text-transform:uppercase;letter-spacing:.26em;
  margin-bottom:12px;font-weight:600;opacity:.85}
h2::before{content:"// ";color:var(--dim)}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
.card{background:linear-gradient(165deg,var(--panel),var(--panel2));
  border:1px solid var(--line);border-radius:4px;padding:18px;margin-top:16px;
  box-shadow:var(--glow);backdrop-filter:blur(7px);position:relative}
.card::before{content:"";position:absolute;top:-1px;left:-1px;width:16px;height:16px;
  border-top:2px solid var(--line2);border-left:2px solid var(--line2)}
.card::after{content:"";position:absolute;bottom:-1px;right:-1px;width:16px;height:16px;
  border-bottom:2px solid var(--line2);border-right:2px solid var(--line2)}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.grid2>.card{margin-top:16px}
@media(max-width:880px){.grid2{grid-template-columns:1fr}body{padding:10px}}
.pill{padding:4px 14px;border-radius:2px;font-size:11.5px;font-weight:700;
  text-transform:uppercase;letter-spacing:.18em;border:1px solid}
.pill.ok{background:var(--grnbg);color:var(--grn);border-color:rgba(52,211,153,.4);
  box-shadow:0 0 12px rgba(52,211,153,.18)}
.pill.ok::before{content:"\25CF  ";animation:pulse 2.2s infinite}
.pill.bad{background:var(--redbg);color:var(--red);border-color:rgba(251,113,133,.5);
  box-shadow:0 0 14px rgba(251,113,133,.25)}
.pill.idle{background:var(--accbg);color:var(--acc);border-color:var(--line2)}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
.chip{display:inline-block;padding:3px 11px;border-radius:2px;font-size:12.5px;
  background:rgba(56,189,248,.05);border:1px solid var(--line);color:var(--mut);margin:2px 4px 2px 0}
.chip b{color:var(--txt);font-weight:600}
.chip.warn{background:var(--ambbg);color:var(--amb);border-color:rgba(251,191,36,.4)}
.badge{padding:3px 10px;border-radius:2px;font-size:10.5px;font-weight:700;
  letter-spacing:.14em;text-transform:uppercase;border:1px solid}
.b-grn{background:var(--grnbg);color:var(--grn);border-color:rgba(52,211,153,.35)}
.b-red{background:var(--redbg);color:var(--red);border-color:rgba(251,113,133,.35)}
.b-amb{background:var(--ambbg);color:var(--amb);border-color:rgba(251,191,36,.35)}
.b-acc{background:var(--accbg);color:var(--acc);border-color:var(--line2)}
.b-mut{background:rgba(110,140,165,.08);color:var(--mut);border-color:rgba(110,140,165,.25)}
.grn{color:var(--grn)} .red{color:var(--red)} .amb{color:var(--amb)} .mut{color:var(--mut)} .acc{color:var(--acc)}
table{width:100%;border-collapse:collapse;font-size:14px}
td,th{padding:7px 8px;text-align:right;border-bottom:1px solid var(--linedim)}
td:first-child,th:first-child{text-align:left}
th{color:var(--dim);font-weight:600;font-size:10.5px;text-transform:uppercase;letter-spacing:.18em}
tr:last-child td{border-bottom:none}
tbody tr:hover td{background:rgba(56,189,248,.04)}
.bar{height:4px;background:rgba(56,189,248,.10);border-radius:0;overflow:hidden;margin-top:5px;min-width:70px}
.bar>i{display:block;height:100%;background:linear-gradient(90deg,#0e7490,#5eead4);
  box-shadow:0 0 8px rgba(94,234,212,.6)}
button{background:transparent;border:1px solid var(--line2);color:var(--cyan);border-radius:2px;
  padding:9px 18px;cursor:pointer;font-size:12px;font-weight:700;font-family:inherit;
  text-transform:uppercase;letter-spacing:.16em;transition:all .15s}
button:hover{background:var(--accbg);box-shadow:0 0 14px rgba(56,189,248,.25)}
button.primary{background:var(--accbg);border-color:var(--cyan);
  box-shadow:0 0 12px rgba(56,189,248,.2)}
button.danger{color:var(--red);border-color:rgba(251,113,133,.5)}
button.danger:hover{background:var(--redbg);box-shadow:0 0 14px rgba(251,113,133,.3)}
button.ghost{padding:4px 10px;font-size:11px;color:var(--mut);border-color:var(--line)}
input,select{background:rgba(3,8,16,.8);border:1px solid var(--line);color:var(--txt);
  border-radius:2px;padding:10px 12px;width:100%;font-size:14.5px;font-family:inherit}
input:focus,select:focus{outline:none;border-color:var(--cyan);box-shadow:0 0 10px rgba(56,189,248,.25)}
.seg{display:flex;border:1px solid var(--line);border-radius:2px;overflow:hidden}
.seg button{flex:1;border:none;border-radius:0;background:rgba(3,8,16,.8);padding:10px 0}
.seg button.on-long{background:var(--grnbg);color:var(--grn);box-shadow:inset 0 0 14px rgba(52,211,153,.18)}
.seg button.on-short{background:var(--redbg);color:var(--red);box-shadow:inset 0 0 14px rgba(251,113,133,.18)}
.qty-chips{display:flex;gap:6px;margin-top:6px}
.qty-chips button{padding:2px 10px;font-size:11px;color:var(--mut);border-color:var(--line)}
form.fill{display:grid;grid-template-columns:2.2fr 1.4fr 1fr 1.2fr 2fr auto;gap:10px;align-items:start}
@media(max-width:880px){form.fill{grid-template-columns:1fr 1fr}}
.fld label{display:block;font-size:10px;color:var(--dim);text-transform:uppercase;letter-spacing:.2em;margin:0 0 5px 2px}
.plan-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(100px,1fr));gap:10px;margin:14px 0}
.stat{background:var(--panel2);border:1px solid var(--line);border-radius:2px;padding:10px 12px;
  box-shadow:inset 0 0 18px rgba(56,189,248,.04)}
.stat .k{font-size:9.5px;color:var(--dim);text-transform:uppercase;letter-spacing:.2em}
.stat .v{font-size:18px;font-weight:700;margin-top:3px;text-shadow:0 0 10px rgba(56,189,248,.25)}
.dirbadge{font-size:19px;font-weight:800;letter-spacing:.18em;padding:8px 20px;border-radius:2px;border:1px solid}
.rationale{color:#a8c4d8;font-size:13.5px;line-height:1.7;margin-top:10px;font-weight:500}
.rationale.clamped{max-height:5em;overflow:hidden;-webkit-mask-image:linear-gradient(#000 60%,transparent);mask-image:linear-gradient(#000 60%,transparent)}
.validity{height:3px;background:rgba(56,189,248,.12);margin-top:12px;overflow:hidden}
.validity>i{display:block;height:100%;background:var(--cyan);box-shadow:0 0 8px rgba(56,189,248,.8)}
svg{width:100%;height:200px}
ul{list-style:none} li{padding:5px 0;border-bottom:1px solid var(--linedim);font-size:13px}
li:last-child{border-bottom:none}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:10px;margin-bottom:12px}
.lesson{color:var(--mut);font-style:italic;font-size:12.5px}
.footer{margin:20px 6px;color:var(--dim);font-size:12.5px;line-height:1.7;letter-spacing:.04em}
.empty{color:var(--dim);padding:26px 0;text-align:center;font-size:13px;letter-spacing:.08em;text-transform:uppercase}
a{color:var(--acc)}
.lvl-near td{background:rgba(56,189,248,.06)}
</style></head><body>
<div class="row" style="justify-content:space-between;margin-bottom:2px">
  <div class="row">
    <h1>BALLAST<span class="sub">AUTONOMOUS&nbsp;DESK&nbsp;//&nbsp;PAPER&nbsp;EVIDENCE&nbsp;MODE</span></h1>
    <span class="chip num" id="quote">MES —</span>
    <span class="pill idle" id="session">—</span>
  </div>
  <div class="row" id="killzone"></div>
</div>

<div class="card" id="plan"></div>

<div class="card">
  <h2>Log a fill — ten seconds</h2>
  <form class="fill" method="post" action="/api/fill" id="fillform">
    <div class="fld"><label>Account</label><select name="account" id="acct"></select></div>
    <div class="fld"><label>Direction</label>
      <div class="seg" id="dirseg">
        <button type="button" id="btn-long" onclick="setDir('long')">LONG</button>
        <button type="button" id="btn-short" onclick="setDir('short')">SHORT</button>
      </div>
      <input type="hidden" name="direction" id="dir" value="long">
    </div>
    <div class="fld"><label>Qty</label><input name="qty" id="qty" type="number" min="1" required>
      <div class="qty-chips"><button type="button" onclick="q(1)">1</button><button type="button" onclick="q(2)">2</button><button type="button" onclick="q(3)">3</button><button type="button" onclick="q(5)">5</button></div></div>
    <div class="fld"><label>Net $ P&L</label><input name="pnl" id="pnl" type="number" step="0.01" inputmode="decimal" placeholder="+ / -" required></div>
    <div class="fld"><label>Note</label><input name="note" placeholder="optional"></div>
    <div class="fld"><label>&nbsp;</label><button type="submit" class="primary">Log it</button></div>
  </form>
</div>

<div class="grid2">
  <div class="card"><h2>Real book — you</h2><div id="real"></div></div>
  <div class="card"><h2>Paper book — the system</h2><div id="paper"></div></div>
</div>

<div class="card">
  <div class="row" style="justify-content:space-between"><h2>Equity — you vs the system (4 accounts combined)</h2></div>
  <div id="chartwrap"></div>
  <div class="row mut" style="font-size:12px;margin-top:6px">
    <span><i style="color:var(--acc)">●</i> real (you)</span>
    <span><i style="color:var(--grn)">●</i> shadow (system)</span>
  </div>
</div>

<div class="grid2">
  <div class="card">
    <div class="row" style="justify-content:space-between">
      <h2>Levels &amp; regime</h2>
      <button class="ghost" onclick="loadBrief(true)">refresh</button>
    </div>
    <div id="brief" class="empty">loading the level map…</div>
  </div>
  <div class="card"><h2>Scorecard — is it any good yet?</h2><div id="digest"></div></div>
</div>

<div class="card"><h2>Confidence calibration — does &quot;high&quot; mean anything?</h2><div id="calib"></div></div>

<div class="card"><h2>Graduation — can Phase 2 even open?</h2><div id="grad"></div></div>

<div class="card"><h2>Plan history</h2><div id="history"></div></div>

<div class="card" id="sdesk" style="display:none"></div>

<div class="card" id="odesk" style="display:none"></div>

<div class="grid2">
  <div class="card"><h2>Recent runs</h2><ul id="runs"></ul></div>
  <div class="card"><h2>Recent fills</h2><ul id="fills"></ul></div>
</div>

<p class="footer" id="footer"></p>

<script>
const $=id=>document.getElementById(id);
const fmt=n=>n==null?"—":n.toLocaleString(undefined,{maximumFractionDigits:0});
const fmt2=n=>n==null?"—":n.toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
const sgn=n=>(n>=0?"+":"")+n.toLocaleString(undefined,{maximumFractionDigits:0});
const pretty=s=>s.replace(/_/g," ");
let prefilled=false;

function setDir(d){ $("dir").value=d;
  $("btn-long").className=d==="long"?"on-long":""; $("btn-short").className=d==="short"?"on-short":""; }
function q(n){ $("qty").value=n; }

function etNow(){ return new Date(new Date().toLocaleString("en-US",{timeZone:"America/New_York"})); }
function sessionChip(){
  const d=etNow(), day=d.getDay(), mins=d.getHours()*60+d.getMinutes();
  const open=day>0&&day<6&&mins>=570&&mins<960;
  const el=$("session"); el.textContent=open?"RTH open":"market closed";
  el.className="pill "+(open?"ok":"idle");
}

function outcomeBadge(o){
  if(!o) return '<span class="badge b-mut">pending</span>';
  const map={target:"b-grn",stop:"b-red",flat_close:"b-acc",no_fill:"b-mut",no_trade:"b-amb",unscorable:"b-mut"};
  return `<span class="badge ${map[o]||"b-mut"}">${pretty(o)}</span>`;
}

function bookTable(rows){
  let h="<table><tr><th>account</th><th>bal</th><th>progress</th><th>today</th><th>best-day</th><th>headroom</th></tr><tbody>";
  for(const a of rows){
    const pct=Math.max(0,Math.min(100,100*a.profit/a.target));
    const share=a.share==null?"n/a":(100*a.share).toFixed(1)+"%";
    const tags=(a.payout_pending?' <span class="badge b-amb">frozen</span>':"")+(a.active?"":' <span class="badge b-mut">off</span>');
    h+=`<tr><td>…${a.id.slice(-3)} <span class="mut">${a.kind==="direct"?"direct":"eval"}</span>${tags}</td>
    <td class="num">${fmt(a.balance)}</td>
    <td><span class="num">${fmt(a.profit)}<span class="mut">/${fmt(a.target)}</span></span><div class="bar"><i style="width:${pct}%"></i></div></td>
    <td class="num ${a.today>0?"grn":a.today<0?"red":"mut"}">${sgn(a.today)}</td>
    <td><span class="num">${share}</span> <span class="mut num">need $${fmt(a.need)}</span></td>
    <td class="num">$${fmt(a.headroom)}</td></tr>`;
  }
  return h+"</tbody></table>";
}

function chart(eq){
  const r=eq.real,p=eq.paper;
  const dates=[...new Set([...r.map(x=>x.date),...p.map(x=>x.date)])].sort();
  if(dates.length<2){
    $("chartwrap").innerHTML='<div class="empty">One data point so far — the race starts drawing after tonight’s first settle.</div>';
    return;
  }
  const all=[...r.map(x=>x.total),...p.map(x=>x.total)];
  const lo=Math.min(...all),hi=Math.max(...all),pad=(hi-lo)*0.15||50;
  const Y=v=>180-160*((v-(lo-pad))/((hi+pad)-(lo-pad)));
  const X=d=>40+740*dates.indexOf(d)/(dates.length-1);
  const pts=(arr)=>arr.map(x=>X(x.date)+","+Y(x.total)).join(" ");
  const area=(arr,id)=>arr.length<2?"":`<polygon points="${pts(arr)} ${X(arr[arr.length-1].date)},180 ${X(arr[0].date)},180" fill="url(#${id})" stroke="none"/>`;
  const line=(arr,c)=>`<polyline fill="none" stroke="${c}" stroke-width="2" stroke-linejoin="round" filter="url(#glow)" points="${pts(arr)}"/>`;
  const dot=(arr,c)=>{const e=arr[arr.length-1];return `<circle cx="${X(e.date)}" cy="${Y(e.total)}" r="3" fill="${c}" filter="url(#glow)"/><text x="${X(e.date)-6}" y="${Y(e.total)-9}" fill="${c}" font-size="11" text-anchor="end" font-family="Share Tech Mono,monospace">${fmt(e.total)}</text>`};
  const defs=`<defs>
    <filter id="glow" x="-30%" y="-30%" width="160%" height="160%"><feGaussianBlur stdDeviation="2.4" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter>
    <linearGradient id="gReal" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#38bdf8" stop-opacity=".18"/><stop offset="100%" stop-color="#38bdf8" stop-opacity="0"/></linearGradient>
    <linearGradient id="gPaper" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#34d399" stop-opacity=".18"/><stop offset="100%" stop-color="#34d399" stop-opacity="0"/></linearGradient>
  </defs>`;
  let grid="";
  for(let i=0;i<=2;i++){const v=lo-pad+((hi+pad)-(lo-pad))*i/2, y=Y(v);
    grid+=`<line x1="40" y1="${y}" x2="780" y2="${y}" stroke="rgba(56,189,248,.10)" stroke-width="1"/><text x="36" y="${y+4}" fill="#41607a" font-size="10" text-anchor="end" font-family="Share Tech Mono,monospace">${fmt(v)}</text>`;}
  grid+=`<text x="40" y="198" fill="#41607a" font-size="10" font-family="Share Tech Mono,monospace">${dates[0]}</text>
         <text x="780" y="198" fill="#41607a" font-size="10" text-anchor="end" font-family="Share Tech Mono,monospace">${dates[dates.length-1]}</text>`;
  $("chartwrap").innerHTML=`<svg viewBox="0 0 800 200" preserveAspectRatio="none">${defs}${grid}${area(r,"gReal")}${area(p,"gPaper")}${line(r,"#38bdf8")}${line(p,"#34d399")}${dot(r,"#38bdf8")}${dot(p,"#34d399")}</svg>`;
}

function planCard(lp,s){
  if(!lp){$("plan").innerHTML=`<h2>Today's plan</h2><div class="empty">No plans yet — next run ${cd(s.next_runs.plan)}.</div>`;return;}
  const p=lp.plan;
  let h=`<div class="row" style="justify-content:space-between"><h2>Plan — ${lp.date}${lp.slot==="midday"?" · MIDDAY":""}${lp.delivered_at?" · delivered to Discord":""}</h2>${lp.score?outcomeBadge(lp.score.outcome):""}</div>`;
  if(p.no_trade){
    h+=`<div class="row"><span class="dirbadge b-amb">NO TRADE</span></div><p class="rationale">${p.rationale}</p>`;
  } else {
    const e=p.direction==="long"?p.entry_high:p.entry_low;
    const rr=(Math.abs(p.target-e)/Math.abs(e-p.stop)).toFixed(1);
    h+=`<div class="row" style="gap:14px">
      <span class="dirbadge ${p.direction==="long"?"b-grn":"b-red"}">${p.direction.toUpperCase()} MES</span>
      <span class="chip">confidence <b>${p.confidence}</b></span>
      ${lp.score&&lp.score.r!=null?`<span class="chip num ${lp.score.r>=0?"grn":"red"}"><b>${(lp.score.r>=0?"+":"")+lp.score.r.toFixed(2)}R</b></span>`:""}
    </div>
    <div class="plan-grid">
      <div class="stat"><div class="k">Entry zone</div><div class="v num">${p.entry_low}–${p.entry_high}</div></div>
      <div class="stat"><div class="k">Stop</div><div class="v num red">${p.stop}</div></div>
      <div class="stat"><div class="k">Target</div><div class="v num grn">${p.target}</div></div>
      <div class="stat"><div class="k">Reward:Risk</div><div class="v num">${rr}R</div></div>
      <div class="stat"><div class="k">Window ET</div><div class="v num">${p.valid_from}–${p.valid_until}</div></div>
    </div>
    <div class="row">${lp.verdicts.map(v=>`<span class="chip">…${v.account_id.slice(-3)} <b>${v.status==="vetoed"?"skip":v.contracts+" MES"}</b></span>`).join("")}
    ${(p.levels_used||[]).map(l=>`<span class="chip acc">⚓ ${pretty(l)}</span>`).join("")}</div>`;
    if(lp.date===s.today){
      const n=etNow(),mins=n.getHours()*60+n.getMinutes();
      const [fh,fm]=p.valid_from.split(":").map(Number),[uh,um]=p.valid_until.split(":").map(Number);
      const a=fh*60+fm,b=uh*60+um,pc=Math.max(0,Math.min(100,100*(mins-a)/(b-a)));
      h+=`<div class="validity"><i style="width:${pc}%"></i></div>`;
    }
    h+=`<p class="rationale clamped" id="rat">${p.rationale}</p><button class="ghost" id="ratbtn" onclick="toggleRat()">show full reasoning</button>`;
    const gpass=(s.graduation?s.graduation.criteria.filter(c=>c.pass).length:0);
    h+=`<div style="margin-top:12px" class="row">
      <button disabled style="opacity:.45;cursor:not-allowed" title="Unlocks only when all 4 graduation criteria pass AND the human execution flag is flipped. Approve-to-execute — never autonomous.">🔒 APPROVE — PHASE 2 LOCKED (${gpass}/4)</button>
      <span class="mut" style="font-size:11.5px">dry-run payloads banked: <b class="num">${s.execution?s.execution.dryruns:0}</b> · no send code exists in this build</span>
    </div>`;
  }
  if(lp.score&&lp.score.lesson)h+=`<p class="lesson" style="margin-top:8px">Reviewer: ${lp.score.lesson}</p>`;
  h+=`<p class="mut" style="margin-top:10px;font-size:12px">flat by ${s.flat_by} ET · hold &gt;5s · you always have the no-trade option</p>`;
  $("plan").innerHTML=h;
}
function toggleRat(){const r=$("rat"),b=$("ratbtn");
  if(r.classList.toggle("clamped")){b.textContent="show full reasoning"}else{b.textContent="collapse"}}

function digestCard(d){
  if(d.note&&!d.scored_plans){$("digest").innerHTML=`<div class="empty">${d.note}</div>`;return;}
  let h=`<div class="tiles">
    <div class="stat"><div class="k">Scored plans</div><div class="v num">${d.scored_plans}</div></div>
    <div class="stat"><div class="k">Filled</div><div class="v num">${d.filled}/${d.scored_plans}</div></div>
    <div class="stat"><div class="k">Avg R (filled)</div><div class="v num ${d.avg_r_when_filled>0?"grn":d.avg_r_when_filled<0?"red":""}">${d.avg_r_when_filled==null?"—":(d.avg_r_when_filled>=0?"+":"")+d.avg_r_when_filled}</div></div>
    <div class="stat"><div class="k">Target rate</div><div class="v num">${d.target_hit_rate==null?"—":Math.round(d.target_hit_rate*100)+"%"}</div></div>
  </div>`;
  const bucket=(title,obj)=>{
    const ks=Object.keys(obj||{}); if(!ks.length)return"";
    return `<table><tr><th>${title}</th><th>n</th><th>avg R</th></tr><tbody>`+ks.map(k=>
      `<tr><td>${k}</td><td class="num">${obj[k].n}</td><td class="num ${obj[k].avg_r>0?"grn":obj[k].avg_r<0?"red":""}">${(obj[k].avg_r>=0?"+":"")+obj[k].avg_r}</td></tr>`).join("")+"</tbody></table>";
  };
  h+=bucket("by confidence",d.by_confidence)+bucket("by direction",d.by_direction);
  if(d.recent_lessons)h+=`<div style="margin-top:10px">${d.recent_lessons.map(l=>`<p class="lesson">· ${l}</p>`).join("")}</div>`;
  if(d.weekly_reflection)h+=`<details style="margin-top:10px"><summary class="mut" style="cursor:pointer;font-size:12px">latest weekly reflection</summary><p class="lesson" style="white-space:pre-wrap;margin-top:6px">${d.weekly_reflection}</p></details>`;
  if(d.note)h+=`<p class="mut" style="margin-top:10px;font-size:12px">${d.note}</p>`;
  $("digest").innerHTML=h;
}

function calibCard(c){
  if(!c||!c.buckets.length){$("calib").innerHTML='<div class="empty">no filled trades yet — calibration begins once fills accrue</div>';return;}
  const tc=t=>t==="actionable"?"b-grn":t==="hypothesis"?"b-amb":"b-mut";
  let h=`<table><tr><th>confidence</th><th>n</th><th>avg R</th><th>win</th><th>target</th><th>evidence</th></tr><tbody>`;
  h+=c.buckets.map(b=>`<tr><td>${b.confidence}</td><td class="num">${b.n}</td>`+
    `<td class="num ${b.avg_r>0?"grn":b.avg_r<0?"red":""}">${b.avg_r==null?"—":(b.avg_r>=0?"+":"")+b.avg_r}</td>`+
    `<td class="num">${Math.round(b.win_rate*100)}%</td><td class="num">${Math.round(b.target_rate*100)}%</td>`+
    `<td><span class="badge ${tc(b.tier)}">${b.tier}</span></td></tr>`).join("");
  h+=`</tbody></table><p class="lesson" style="margin-top:10px">${c.verdict}</p>`;
  $("calib").innerHTML=h;
}

function gradCard(g){
  if(!g){$("grad").innerHTML='';return;}
  const yn=p=>p?'<span class="badge b-grn">PASS</span>':'<span class="badge b-red">not yet</span>';
  let h=`<div class="row" style="justify-content:space-between">
    <span class="mut" style="font-size:12px">all four must hold before Phase 2 can even be discussed</span>
    ${g.graduated?'<span class="pill ok">GRADUATED</span>':'<span class="pill idle">locked</span>'}</div>`;
  h+=`<table style="margin-top:10px"><tbody>`+g.criteria.map(c=>
    `<tr><td>${c.name}</td><td class="num mut">${c.detail}</td><td style="text-align:right">${yn(c.pass)}</td></tr>`).join("")+`</tbody></table>`;
  h+=`<p class="mut" style="margin-top:8px;font-size:11px">${g.note}</p>`;
  $("grad").innerHTML=h;
}

function historyCard(rows){
  if(!rows.length){$("history").innerHTML='<div class="empty">none yet</div>';return;}
  let h="<table><tr><th>date</th><th>plan</th><th>outcome</th><th>R</th><th>lesson</th></tr><tbody>";
  for(const r of rows){
    const plan=r.no_trade?'<span class="badge b-amb">NO TRADE</span>'
      :`<span class="${r.direction==="long"?"grn":"red"}" style="font-weight:700">${r.direction==="long"?"▲":"▼"}</span> <span class="num">${r.entry_low}–${r.entry_high} → ${r.target} ⊘${r.stop}</span>`;
    h+=`<tr><td class="num">${r.date}${r.slot==="midday"?' <span class="mut">12:30</span>':""}</td><td>${plan}</td><td>${r.no_trade?"":outcomeBadge(r.outcome)}</td>
      <td class="num ${r.r>0?"grn":r.r<0?"red":"mut"}">${r.r==null?"—":(r.r>=0?"+":"")+r.r.toFixed(2)}</td>
      <td class="lesson" style="max-width:260px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis" title="${r.lesson||""}">${r.lesson||""}</td></tr>`;
  }
  $("history").innerHTML=h+"</tbody></table>";
}

function stocksCard(o){
  const el=$("sdesk");
  if(!o){el.style.display="none";return;}
  el.style.display="";
  const st=o.stats;
  let h=`<div class="row" style="justify-content:space-between">
    <h2>Stock ideas — bargain tech · vs ${o.benchmark}</h2>
    <span class="chip">ideas today <b>${o.ideas_today}</b></span></div>
  <div class="tiles">
    <div class="stat"><div class="k">Open</div><div class="v num">${st.open}</div></div>
    <div class="stat"><div class="k">Resolved</div><div class="v num">${st.resolved}</div></div>
    <div class="stat"><div class="k">Beat ${o.benchmark}</div><div class="v num">${st.beat_rate==null?"—":Math.round(st.beat_rate*100)+"%"}</div></div>
    <div class="stat"><div class="k">Avg alpha</div><div class="v num ${st.avg_alpha_pct>0?"grn":st.avg_alpha_pct<0?"red":""}">${st.avg_alpha_pct==null?"—":(st.avg_alpha_pct>=0?"+":"")+st.avg_alpha_pct+"%"}</div></div>
  </div>`;
  if(o.today_run)h+=`<p class="${o.today_run.ok?"mut":"red"}" style="margin:0 0 12px;font-size:12.5px">today's desk decision: ${o.today_run.detail}</p>`;
  if(o.open.length){
    h+=`<table><tr><th>idea</th><th>entry</th><th>now</th><th>return</th><th>vs ${o.benchmark}</th><th>conv</th><th>resolve by</th></tr><tbody>`+
    o.open.map(p=>`<tr title="${p.thesis}"><td><b>${p.ticker}</b></td><td class="num">${p.entry}</td><td class="num">${p.price==null?"—":p.price}</td>
      <td class="num ${p.ret>0?"grn":p.ret<0?"red":"mut"}">${p.ret==null?"—":(p.ret>=0?"+":"")+p.ret+"%"}</td>
      <td class="num ${p.alpha>0?"grn":p.alpha<0?"red":"mut"}">${p.alpha==null?"—":(p.alpha>=0?"+":"")+p.alpha+"%"}</td>
      <td>${p.conviction}</td><td class="num">${p.resolve_by}</td></tr>`).join("")+"</tbody></table>";
  } else h+=`<div class="empty">no open ideas — the desk screens weekdays at ${o.schedule.scan_at} ET</div>`;
  if(o.resolved.length){
    h+=`<p class="mut" style="margin-top:12px;font-size:11px;text-transform:uppercase;letter-spacing:.18em">resolved</p>
    <table><tbody>`+o.resolved.map(p=>`<tr title="${p.lesson||""}"><td class="num">${p.exit_date}</td><td><b>${p.ticker}</b></td>
      <td class="num ${p.ret>0?"grn":"red"}">${(p.ret>=0?"+":"")+p.ret}%</td>
      <td class="num ${p.alpha>0?"grn":"red"}">${(p.alpha>=0?"+":"")+p.alpha}% vs ${o.benchmark}</td></tr>`).join("")+"</tbody></table>";
  }
  h+=`<p class="mut" style="font-size:11px;margin-top:8px">research ideas, not signals · scored on alpha vs ${o.benchmark} over ~3mo · the slow desk — give it months · free fundamentals, treat with skepticism</p>`;
  el.innerHTML=h;
}

function optionsCard(o){
  const el=$("odesk");
  if(!o){el.style.display="none";return;}
  el.style.display="";
  const st=o.stats;
  let h=`<div class="row" style="justify-content:space-between">
    <h2>Options desk — paper · ${o.universe.length} names</h2>
    <span class="chip">plays today <b>${o.plays_today}</b></span></div>
  <div class="tiles">
    <div class="stat"><div class="k">Open</div><div class="v num">${st.open}</div></div>
    <div class="stat"><div class="k">Closed</div><div class="v num">${st.closed}</div></div>
    <div class="stat"><div class="k">Win rate</div><div class="v num">${st.win_rate==null?"—":Math.round(st.win_rate*100)+"%"}</div></div>
    <div class="stat"><div class="k">Total P&L</div><div class="v num ${st.total_pnl>0?"grn":st.total_pnl<0?"red":""}">$${sgn(st.total_pnl)}</div></div>
  </div>`;
  if(o.today_run)h+=`<p class="${o.today_run.ok?"mut":"red"}" style="margin:0 0 12px;font-size:12.5px">today's desk decision: ${o.today_run.detail}</p>`;
  if(o.open.length){
    h+=`<table><tr><th>position</th><th>qty</th><th>entry</th><th>bid</th><th>P&L</th><th>exits</th><th>walk away</th></tr><tbody>`+
    o.open.map(p=>`<tr title="${p.thesis}"><td><b>${p.contract}</b></td><td class="num">${p.qty}</td>
      <td class="num">${p.entry}</td><td class="num">${p.bid==null?"—":p.bid}</td>
      <td class="num ${p.upnl>0?"grn":p.upnl<0?"red":"mut"}">${p.upnl==null?"—":sgn(p.upnl)+" ("+(p.upnl_pct>=0?"+":"")+p.upnl_pct+"%)"}</td>
      <td class="num">+${p.target_pct}% / −${p.stop_pct}%</td><td class="num">${p.exit_by}</td></tr>`).join("")+"</tbody></table>";
  } else h+=`<div class="empty">no open positions — the desk plans weekdays at ${o.schedule.plan_at} ET</div>`;
  if(o.closed.length){
    h+=`<p class="mut" style="margin-top:12px;font-size:11px;text-transform:uppercase;letter-spacing:.08em">closed</p>
    <table><tbody>`+o.closed.map(p=>`<tr title="${p.thesis}"><td class="num">${p.exit_date}</td><td><b>${p.contract}</b></td>
      <td>${outcomeBadge(p.status==="closed_time"?"flat_close":p.status==="stopped"?"stop":p.status)}</td>
      <td class="num ${p.pnl>0?"grn":p.pnl<0?"red":"mut"}">$${sgn(p.pnl)}</td></tr>`).join("")+"</tbody></table>";
  }
  h+=`<p class="mut" style="font-size:11px;margin-top:8px">long calls/puts only · fills at ask, exits at bid, marked EOD · free-data sim — judge with extra skepticism</p>`;
  el.innerHTML=h;
}

async function loadBrief(force){
  if(force)$("brief").innerHTML='<div class="empty">recomputing…</div>';
  try{
    const b=await (await fetch("/api/brief")).json();
    if(b.error)throw new Error(b.error);
    const reg=b.regime,v=b.volatility,c=b.calendar;
    let warn="";
    if(c.today)warn+=`<span class="chip warn">⚠ today: ${c.today}</span>`;
    if(c.is_opex)warn+=`<span class="chip warn">⚠ OPEX</span>`;
    (c.upcoming||[]).forEach(u=>warn+=`<span class="chip">${u.date.slice(5)}: ${u.event}</span>`);
    let h=`<div class="row" style="margin-bottom:10px">
      <span class="chip">price <b class="num">${b.last_price}</b></span>
      <span class="chip">${reg.price_vs_ma20==="above"?"<b class='grn'>above</b>":"<b class='red'>below</b>"} 20d avg</span>
      <span class="chip">20d range <b class="num">${reg.range20_position_pct}%</b></span>
      <span class="chip">5d <b class="num ${reg.five_day_change_pts>=0?"grn":"red"}">${sgn(reg.five_day_change_pts)}pt</b></span>
      <span class="chip">ATR <b class="num">${v.atr14_pts}</b></span>
      <span class="chip">gap <b class="num ${v.gap_from_prior_close_pts>=0?"grn":"red"}">${sgn(v.gap_from_prior_close_pts)}pt</b></span>
      <span class="chip">sane stop <b class="num">${v.sane_stop_band_pts?v.sane_stop_band_pts.join("–")+"pt":"—"}</b></span>
    </div><div class="row" style="margin-bottom:10px">${warn}</div>`;
    const lv=[...b.levels].sort((a,c)=>c.price-a.price);
    let nearestUp=null,nearestDn=null;
    for(const l of lv){ if(l.dist_pts>=0&&(nearestUp==null||l.dist_pts<nearestUp.dist_pts))nearestUp=l;
                        if(l.dist_pts<0&&(nearestDn==null||l.dist_pts>nearestDn.dist_pts))nearestDn=l; }
    h+="<table><tr><th>level</th><th>price</th><th>dist</th></tr><tbody>"+lv.map(l=>
      `<tr class="${l===nearestUp||l===nearestDn?"lvl-near":""}"><td>${pretty(l.name)}${l===nearestUp?' <span class="mut">← next above</span>':""}${l===nearestDn?' <span class="mut">← next below</span>':""}</td>
       <td class="num">${l.price}</td><td class="num ${l.dist_pts>=0?"red":"grn"}">${sgn(l.dist_pts)}</td></tr>`).join("")+"</tbody></table>";
    h+=`<p class="mut" style="font-size:11px;margin-top:8px">computed, not guessed · delayed data · red = overhead resistance, green = support below</p>`;
    $("brief").innerHTML=h;
  }catch(e){$("brief").innerHTML=`<div class="empty">level map unavailable (${e.message}) — <a href="javascript:loadBrief(true)">retry</a></div>`;}
}

async function loadQuote(){
  try{const q=await (await fetch("/api/quote")).json();
    if(q.price)$("quote").innerHTML=`MES <b class="num">${q.price.toLocaleString()}</b> <span class="mut">delayed</span>`;
  }catch(e){}
}

function cd(iso){
  if(!iso)return"—";
  const ms=new Date(iso)-new Date(); if(ms<0)return"now";
  const m=Math.round(ms/60000), d=Math.floor(m/1440), h=Math.floor((m%1440)/60), mm=m%60;
  return "in "+(d?d+"d ":"")+(h?h+"h ":"")+mm+"m";
}

let state=null;
async function load(){
  state=await (await fetch("/api/state")).json();
  const s=state;
  $("killzone").innerHTML=s.kill
    ?`<span class="pill bad">KILL SWITCH ENGAGED</span><form method="post" action="/api/resume"><button class="primary">Resume</button></form>`
    :`<span class="pill ok">live</span><form method="post" action="/api/kill"><button class="danger">Kill switch</button></form>`;
  planCard(s.latest_plan,s);
  $("real").innerHTML=bookTable(s.books.real);
  $("paper").innerHTML=bookTable(s.books.paper);
  chart(s.equity);
  digestCard(s.digest);
  calibCard(s.calibration);
  gradCard(s.graduation);
  historyCard(s.recent);
  stocksCard(s.stocks);
  optionsCard(s.options);
  if(!$("acct").options.length)$("acct").innerHTML=s.accounts.map(a=>`<option>${a}</option>`).join("");
  if(!prefilled&&s.latest_plan&&!s.latest_plan.plan.no_trade&&s.latest_plan.date===s.today){
    prefilled=true; setDir(s.latest_plan.plan.direction);
    const v=s.latest_plan.verdicts.find(v=>v.status!=="vetoed");
    if(v){$("qty").value=v.contracts;$("acct").value=v.account_id;}
  } else if(!prefilled){prefilled=true;setDir("long");}
  $("runs").innerHTML=s.runs.map(r=>`<li class="num">${r.ok?'<span class="grn">✓</span>':'<span class="red">✗</span>'} ${r.kind} ${r.date} <span class="mut">${r.detail}</span></li>`).join("")||'<li class="mut">none yet</li>';
  $("fills").innerHTML=s.fills.map(f=>`<li class="num">${f.book==="paper"?'<span class="mut">◌</span>':"●"} ${f.date} …${f.account_id.slice(-3)} ${f.direction} ×${f.qty} <span class="${f.pnl>=0?"grn":"red"}">${sgn(f.pnl)}</span> <span class="mut">${f.note||""}</span></li>`).join("")||'<li class="mut">none yet</li>';
  $("footer").innerHTML=`Phase 2 (auto-execution) locked — shadow-book evidence: <b>${s.shadow_days}</b> trading day${s.shadow_days===1?"":"s"}.
    &nbsp;Next plan ${cd(s.next_runs.plan)}${s.next_runs.midday?` · midday ${cd(s.next_runs.midday)}`:""} · score ${cd(s.next_runs.score)} · schedule ${s.schedule.plan_at||"—"}${s.schedule.midday_plan_at?"+"+s.schedule.midday_plan_at:""}/${s.schedule.score_at||"—"} ET (weekdays).`;
  sessionChip();
}
load(); loadQuote(); loadBrief(false);
setInterval(()=>{load();loadQuote();},60000);
setInterval(sessionChip,30000);
</script></body></html>
"""
