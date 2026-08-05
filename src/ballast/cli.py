"""Command-line entry points. Run via ./ballast <command> from the repo root.

Commands:
  serve       run the terminal (web app) + the self-running daily scheduler
  status      account table for both books: budgets, consistency math, headroom
  plan        premarket pipeline: data -> planner -> rails -> paper -> Discord
  log-fill    record a manual fill so the ledger tracks reality
  score       grade a day's plans and settle the shadow book
  replay      re-score a past day from archived bars (never overwrites the original)
  reconcile   pin an account to the the prop firm dashboard's numbers
  flag        set per-account flags (payout_pending/active on|off)
  kill        engage the kill switch (resume lifts it)
  install-launchd  write a LaunchAgent so `serve` survives reboots
"""

from __future__ import annotations

import math
import sys

from . import jobs, ledger
from . import rails as railsmod


def cmd_status(args) -> int:
    cfg = jobs.load_configs()
    today = cfg.now().strftime("%Y-%m-%d")
    conn = cfg.connect()
    if cfg.kill_path().exists():
        print("!! KILL SWITCH ENGAGED — `./ballast resume` to lift\n")
    for book, label in (("real", "real book (you)"), ("paper", "paper book (the system, hypothetically)")):
        print(f"{label}:")
        for st in jobs.build_states(cfg, conn, today, book=book):
            thr = cfg.rails[st.kind]["consistency_threshold"]
            share = ledger.consistency_share(st.best_day, st.profit_total)
            share_txt = f"{share:.1%}" if share is not None else "n/a"
            need = ledger.profit_needed_for_share(st.best_day, st.profit_total, thr)
            brief = railsmod.daily_brief(st, cfg.rails)
            tags = "  [PAYOUT PENDING — FROZEN]" if st.payout_pending else ""
            tags += "" if st.active else "  [INACTIVE]"
            print(
                f"  {st.id}  {st.kind:<9}  bal {st.balance:>9,.0f}  "
                f"profit {st.profit_total:>5,.0f}/{st.profit_target:,.0f}  "
                f"today {st.realized_today:>+5,.0f}  trades {st.trades_today}  "
                f"best-day {share_txt} (need ${math.ceil(need):,} for {thr:.0%})  "
                f"headroom ${brief['mll_headroom']:,.0f}{tags}"
            )
        print()
    return 0


def cmd_plan(args) -> int:
    cfg = jobs.load_configs()
    conn = cfg.connect()
    print("fetching market context, asking the planner...")
    try:
        r = jobs.run_plan(cfg, conn, dry_run=args.dry_run,
                          slot="midday" if args.midday else "premarket")
    except Exception as e:
        print(e)
        return 1
    if not r["ok"]:
        print(r["detail"])
        return 1
    if r.get("paper_placed"):
        print(f"paper book: working orders on {r['paper_placed']} twins")
    if r.get("delivered"):
        print("delivered to Discord.")
    elif not args.dry_run:
        print("(webhook not set — printing instead)")
    print("\n" + r["message"])
    print(f"\nlogged as plan #{r['plan_id']}. After the close: ./ballast score")
    return 0


def cmd_log_fill(args) -> int:
    cfg = jobs.load_configs()
    date = args.date or cfg.now().strftime("%Y-%m-%d")
    conn = cfg.connect()
    ledger.log_fill(conn, args.account, date, args.instrument, args.direction,
                    args.qty, args.pnl, args.entry, args.exit, args.note)
    print(f"logged {args.direction} {args.qty} {args.instrument} on {args.account}: "
          f"{args.pnl:+,.2f} ({date})")
    return 0


def cmd_score(args) -> int:
    cfg = jobs.load_configs()
    conn = cfg.connect()
    date = args.date or cfg.now().strftime("%Y-%m-%d")
    r = jobs.run_score(cfg, conn, date)
    for line in r["lines"]:
        print(line)
    print(r["detail"])
    return 0 if r["ok"] else 1


def cmd_replay(args) -> int:
    cfg = jobs.load_configs()
    conn = cfg.connect()
    date = args.date or cfg.now().strftime("%Y-%m-%d")
    r = jobs.run_replay(cfg, conn, date)
    for line in r.get("lines", []):
        print(line)
    print(r["detail"])
    return 0 if r["ok"] else 1


def cmd_reconcile(args) -> int:
    cfg = jobs.load_configs()
    date = args.date or cfg.now().strftime("%Y-%m-%d")
    conn = cfg.connect()
    ledger.record_snapshot(conn, args.account, date, args.balance, args.mll,
                           args.profit, args.best_day, args.days, args.note)
    print(f"{args.account} pinned to dashboard numbers as of {date}")
    return 0


def cmd_flag(args) -> int:
    cfg = jobs.load_configs()
    conn = cfg.connect()
    ledger.set_flag(conn, args.account, args.key, args.value)
    print(f"{args.account}: {args.key} = {args.value}")
    return 0


def cmd_oplan(args) -> int:
    from . import options
    cfg = jobs.load_configs()
    if not cfg.options:
        print("options desk disabled (no config/options.toml)")
        return 1
    conn = cfg.connect()
    print("building the contract menu, asking the desk...")
    try:
        r = options.run_oplan(cfg, conn)
    except Exception as e:
        print(e)
        return 1
    print(r["detail"])
    if r.get("rationale"):
        print("\n" + r["rationale"])
    return 0 if r["ok"] else 1


def cmd_omark(args) -> int:
    from . import options
    cfg = jobs.load_configs()
    if not cfg.options:
        print("options desk disabled (no config/options.toml)")
        return 1
    conn = cfg.connect()
    r = options.run_omark(cfg, conn)
    for line in r.get("lines", []):
        print(line)
    print(r["detail"])
    return 0 if r["ok"] else 1


def cmd_splan(args) -> int:
    from . import stocks
    cfg = jobs.load_configs()
    if not cfg.stocks:
        print("stock-ideas desk disabled (no config/stocks.toml)")
        return 1
    conn = cfg.connect()
    print("building the stock screen, asking the desk...")
    try:
        r = stocks.run_splan(cfg, conn)
    except Exception as e:
        print(e)
        return 1
    print(r["detail"])
    if r.get("rationale"):
        print("\n" + r["rationale"])
    return 0 if r["ok"] else 1


def cmd_smark(args) -> int:
    from . import stocks
    cfg = jobs.load_configs()
    if not cfg.stocks:
        print("stock-ideas desk disabled (no config/stocks.toml)")
        return 1
    conn = cfg.connect()
    r = stocks.run_smark(cfg, conn)
    for line in r.get("lines", []):
        print(line)
    print(r["detail"])
    return 0 if r["ok"] else 1


def cmd_reflect(args) -> int:
    from . import learning
    cfg = jobs.load_configs()
    conn = cfg.connect()
    r = learning.run_reflect(cfg, conn, cfg.now().strftime("%Y-%m-%d"))
    print(r["detail"])
    return 0 if r["ok"] else 1


def cmd_kill(args) -> int:
    cfg = jobs.load_configs()
    p = cfg.kill_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()
    print("kill switch ENGAGED — `./ballast resume` to lift")
    return 0


def cmd_resume(args) -> int:
    jobs.load_configs().kill_path().unlink(missing_ok=True)
    print("kill switch lifted")
    return 0


def cmd_serve(args) -> int:
    from . import scheduler, server

    cfg = jobs.load_configs()
    host = args.host or cfg.settings["server"]["host"]
    port = args.port or cfg.settings["server"]["port"]

    try:
        # Hold the Mac awake while on AC power so the 08:45 run actually fires.
        # -s asserts only on AC (battery behaves normally); -w ties it to our
        # lifetime. Does NOT survive a closed lid — clamshell always sleeps.
        import os
        import subprocess
        subprocess.Popen(["caffeinate", "-s", "-w", str(os.getpid())])
        print("power: holding the Mac awake while plugged in (lid must stay open)", flush=True)
    except Exception:
        pass

    stop = None
    if cfg.settings.get("schedule", {}).get("enabled", False) and not args.no_scheduler:
        stop = scheduler.start(cfg)
        sched = cfg.settings["schedule"]
        print(f"scheduler on: plan {sched['plan_at']} ET, score {sched['score_at']} ET "
              "(weekdays, with catch-up)", flush=True)
    else:
        print("scheduler off — terminal only", flush=True)

    httpd = server.make_server(cfg, host, port)
    print(f"terminal: http://{host}:{port}  (phone: `tailscale serve {port}`)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if stop:
            stop.set()
        httpd.server_close()
    return 0


PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.ballast.serve</string>
  <key>ProgramArguments</key><array>
    <string>{python}</string><string>{ballast}</string><string>serve</string>
  </array>
  <key>WorkingDirectory</key><string>{root}</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>{root}/data/serve.log</string>
  <key>StandardErrorPath</key><string>{root}/data/serve.log</string>
</dict></plist>
"""


def cmd_install_launchd(args) -> int:
    from pathlib import Path

    cfg = jobs.load_configs()
    (cfg.root / "data").mkdir(exist_ok=True)
    dest = Path.home() / "Library/LaunchAgents/com.ballast.serve.plist"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(PLIST.format(
        python=sys.executable, ballast=str(cfg.root / "ballast"), root=str(cfg.root)))
    print(f"wrote {dest}")
    print("(secrets stay in the project's .env file — the plist holds none)")
    print("\nstart it:   launchctl load " + str(dest))
    print("stop it:    launchctl unload " + str(dest))
    print("note: the Mac must be awake for premarket runs — consider `caffeinate` or a pmset wake schedule")
    return 0


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="ballast", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status").set_defaults(fn=cmd_status)

    sp = sub.add_parser("plan")
    sp.add_argument("--dry-run", action="store_true", help="print instead of delivering")
    sp.add_argument("--midday", action="store_true", help="run the midday slot")
    sp.set_defaults(fn=cmd_plan)

    sp = sub.add_parser("log-fill")
    sp.add_argument("--account", required=True)
    sp.add_argument("--direction", required=True, choices=["long", "short"])
    sp.add_argument("--qty", required=True, type=int)
    sp.add_argument("--pnl", required=True, type=float, help="net $ for the round trip")
    sp.add_argument("--instrument", default="MES")
    sp.add_argument("--entry", type=float)
    sp.add_argument("--exit", type=float)
    sp.add_argument("--note", default="")
    sp.add_argument("--date")
    sp.set_defaults(fn=cmd_log_fill)

    sp = sub.add_parser("score")
    sp.add_argument("--date")
    sp.set_defaults(fn=cmd_score)

    sp = sub.add_parser("replay")
    sp.add_argument("date", nargs="?", help="YYYY-MM-DD to re-score from archived bars (default: today)")
    sp.set_defaults(fn=cmd_replay)

    sp = sub.add_parser("reconcile")
    sp.add_argument("--account", required=True)
    sp.add_argument("--balance", required=True, type=float)
    sp.add_argument("--mll", required=True, type=float)
    sp.add_argument("--profit", required=True, type=float)
    sp.add_argument("--best-day", dest="best_day", required=True, type=float)
    sp.add_argument("--days", required=True, type=int)
    sp.add_argument("--note", default="dashboard reconcile")
    sp.add_argument("--date")
    sp.set_defaults(fn=cmd_reconcile)

    sp = sub.add_parser("flag")
    sp.add_argument("account")
    sp.add_argument("key", choices=["payout_pending", "active"])
    sp.add_argument("value", choices=["on", "off"])
    sp.set_defaults(fn=cmd_flag)

    sub.add_parser("oplan").set_defaults(fn=cmd_oplan)
    sub.add_parser("omark").set_defaults(fn=cmd_omark)
    sub.add_parser("splan").set_defaults(fn=cmd_splan)
    sub.add_parser("smark").set_defaults(fn=cmd_smark)
    sub.add_parser("reflect").set_defaults(fn=cmd_reflect)

    sub.add_parser("kill").set_defaults(fn=cmd_kill)
    sub.add_parser("resume").set_defaults(fn=cmd_resume)

    sp = sub.add_parser("serve")
    sp.add_argument("--host", help="default from settings.toml; 0.0.0.0 for LAN/tailnet")
    sp.add_argument("--port", type=int)
    sp.add_argument("--no-scheduler", action="store_true")
    sp.set_defaults(fn=cmd_serve)

    sub.add_parser("install-launchd").set_defaults(fn=cmd_install_launchd)

    args = p.parse_args(argv)
    try:
        return args.fn(args)
    finally:
        # Manual runs (./ballast plan|oplan|splan|reflect) make real, billed model
        # calls but never reach ledger.log_run, so their cost would buffer and
        # vanish at process exit — a silent hole in the very table that exists to
        # stop us inferring the bill. One choke point here mirrors log_run's.
        # Best-effort and in a `finally` so a failing command still banks what it
        # spent before failing; it can never change the command's exit code.
        try:
            import datetime as _dt

            from . import usage
            if usage.pending_count():
                conn = jobs.load_configs().connect()
                try:
                    usage.flush(conn, job=f"cli.{args.cmd}",
                                date=_dt.date.today().isoformat())
                finally:
                    conn.close()
        except Exception:
            pass
