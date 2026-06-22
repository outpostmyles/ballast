"""Self-running daily loop: plan premarket, score after the close, catch up
when the machine was asleep.

compute_due() is pure and unit-tested; run_forever() is the thin thread loop
the terminal server starts. Failures retry with a 10-minute backoff and land
in the runs table, which the terminal displays.
"""

from __future__ import annotations

import datetime as dt
import threading
import time

from . import jobs, ledger

# Failure markers that won't self-heal by retrying — retrying just spams a dead
# endpoint. When one of these is seen, the breaker pauses API-dependent runs for
# a cooldown (it still retries hourly, so it auto-recovers when the cause clears).
_TERMINAL_MARKERS = (
    "credit balance is too low", "billing", "authentication", "x-api-key",
    "no api key", "permission_error", "permissiondenied",
    "not_found_error", "notfounderror", "is not available",  # bad/ungranted model id
)
_API_KINDS = ("plan", "plan_midday", "oplan", "splan")  # runs that hard-fail without the API
_PAUSE_KEY = "__api_pause_until__"


def is_terminal_api_error(exc) -> bool:
    blob = f"{type(exc).__name__}: {exc}".lower()
    return any(m in blob for m in _TERMINAL_MARKERS)


def compute_due(now_et: dt.datetime, conn, settings: dict, rails: dict,
                kill: bool = False, options_cfg: dict | None = None,
                stocks_cfg: dict | None = None) -> list[tuple[str, str]]:
    """What should run right now? Returns [(kind, date), ...]."""
    sched = settings["schedule"]
    due: list[tuple[str, str]] = []
    hhmm = now_et.strftime("%H:%M")
    today = now_et.strftime("%Y-%m-%d")

    if now_et.weekday() < 5:
        cutoff = rails["global"]["entry_cutoff"]
        midday = sched.get("midday_plan_at")
        # premarket plan; catches up (until the midday slot takes over) if we slept through
        pre_end = midday or cutoff
        if (not kill and sched["plan_at"] <= hhmm < pre_end
                and not ledger.has_plan(conn, today, "premarket")):
            due.append(("plan", today))
        # optional midday plan: a fresh read once the morning session has printed
        if (not kill and midday and midday <= hhmm <= cutoff
                and not ledger.has_plan(conn, today, "midday")):
            due.append(("plan_midday", today))
        if hhmm >= sched["score_at"] and (
                ledger.unscored_plan_count(conn, today) or ledger.working_order_count(conn, today)):
            due.append(("score", today))
        # Friday close: the structured weekly reflection
        if (now_et.weekday() == 4 and hhmm >= "17:00"
                and not ledger.has_reflection(conn, today)):
            due.append(("reflect", today))
        if options_cfg:
            osch = options_cfg["schedule"]
            if (not kill and osch["plan_at"] <= hhmm <= osch["plan_until"]
                    and not ledger.ran_today(conn, "oplan", today)
                    and not ledger.option_plays_on(conn, today)):
                due.append(("oplan", today))
            if (hhmm >= osch["mark_at"] and ledger.open_option_plays(conn)
                    and not ledger.ran_today(conn, "omark", today)):
                due.append(("omark", today))
        if stocks_cfg:
            ssch = stocks_cfg["schedule"]
            if (not kill and ssch["scan_at"] <= hhmm <= ssch["scan_until"]
                    and not ledger.ran_today(conn, "splan", today)
                    and not ledger.stock_ideas_on(conn, today)):
                due.append(("splan", today))
            if (hhmm >= ssch["mark_at"] and ledger.open_stock_ideas(conn)
                    and not ledger.ran_today(conn, "smark", today)):
                due.append(("smark", today))

    # catch-up scoring for missed days (Yahoo's 1m history only reaches back ~7)
    for i in range(1, 7):
        d = (now_et.date() - dt.timedelta(days=i)).strftime("%Y-%m-%d")
        if ledger.unscored_plan_count(conn, d) or ledger.working_order_count(conn, d):
            due.append(("score", d))
    return due


def run_once(cfg: jobs.Configs, conn, now_et: dt.datetime | None = None,
             attempts: dict | None = None, backoff_s: int = 600,
             api_cooldown_s: int = 3600) -> list[tuple[str, str, bool]]:
    """One scheduler tick. Returns [(kind, date, ok)] for everything attempted.

    Circuit breaker: a terminal API failure (out of credits, bad key) pauses
    API-dependent runs for api_cooldown_s instead of retrying every backoff_s —
    no point hammering a dead endpoint. Score/mark runs are unaffected (they
    work without the API and only skip their optional lesson). The pause expires
    on its own, so the desk auto-resumes within the cooldown once the cause clears.
    """
    now_et = now_et or cfg.now()
    too_old = (now_et.date() - dt.timedelta(days=6)).strftime("%Y-%m-%d")
    ledger.expire_stale(conn, too_old)
    if attempts is None:
        attempts = {}

    api_paused = time.time() < attempts.get(_PAUSE_KEY, 0.0)
    results = []
    for kind, date in compute_due(now_et, conn, cfg.settings, cfg.rails,
                                  kill=cfg.kill_path().exists(),
                                  options_cfg=cfg.options, stocks_cfg=cfg.stocks):
        if kind in _API_KINDS and api_paused:
            continue  # breaker open — don't fire a call we know will fail
        last = attempts.get((kind, date), 0.0)
        if time.time() - last < backoff_s:
            continue
        attempts[(kind, date)] = time.time()
        try:
            if kind == "plan":
                r = jobs.run_plan(cfg, conn)
            elif kind == "plan_midday":
                r = jobs.run_plan(cfg, conn, slot="midday")
            elif kind == "oplan":
                from . import options
                r = options.run_oplan(cfg, conn)
            elif kind == "omark":
                from . import options
                r = options.run_omark(cfg, conn)
            elif kind == "splan":
                from . import stocks
                r = stocks.run_splan(cfg, conn)
            elif kind == "smark":
                from . import stocks
                r = stocks.run_smark(cfg, conn)
            elif kind == "reflect":
                from . import learning
                r = learning.run_reflect(cfg, conn, date)
            else:
                r = jobs.run_score(cfg, conn, date)
            ok, detail = r["ok"], r["detail"]
        except Exception as e:  # network, API, anything — log it, then decide on retry
            ok, detail = False, f"{type(e).__name__}: {e}"
            if is_terminal_api_error(e):
                attempts[_PAUSE_KEY] = time.time() + api_cooldown_s
                api_paused = True  # suppress remaining API kinds this tick too
                detail += f" — API runs paused {api_cooldown_s // 60}min (auto-resume)"
        ledger.log_run(conn, kind, date, ok, detail)
        results.append((kind, date, ok))
    return results


def run_forever(cfg: jobs.Configs, stop: threading.Event, tick_s: int = 30) -> None:
    attempts: dict = {}
    while not stop.is_set():
        try:
            conn = cfg.connect()
            try:
                run_once(cfg, conn, attempts=attempts)
            finally:
                conn.close()
        except Exception:
            pass  # the loop must outlive any single bad tick
        stop.wait(tick_s)


def start(cfg: jobs.Configs) -> threading.Event:
    stop = threading.Event()
    threading.Thread(target=run_forever, args=(cfg, stop), daemon=True,
                     name="ballast-scheduler").start()
    return stop
