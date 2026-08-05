"""Token accounting — what every model call actually cost.

Built 2026-07-28 after a cost audit found that ~61% of the monthly API bill was
a RESIDUAL (console total minus everything measurable) rather than a measured
number: nothing in the codebase read `resp.usage`. A system whose stated moat is
being mechanically incapable of lying to itself could not measure its own cost.

Design constraints, in priority order:
1. **Never break a trading job.** `note()` is called immediately after a
   successful API call. If accounting throws, a plan is lost. Every public
   function swallows every exception — accounting is strictly best-effort.
2. **No signature churn.** Call sites don't have a `conn`, and threading one
   through seven of them would touch the planner, the reviewer and the news
   scan for a bookkeeping feature. Instead `note()` buffers in-process and
   `flush()` drains the buffer at `ledger.log_run` — the one choke point every
   scheduled run already passes through.
3. **Prices live in one place** and are stamped onto each row at write time, so
   a later price change never silently rewrites history.

The buffer is bounded: a path that notes without ever flushing (a manual CLI
invocation that doesn't log a run) drops the oldest entries rather than growing
without limit. Losing an accounting row is always preferable to any other
failure mode here.
"""

from __future__ import annotations

# USD per million tokens: (input, output). Cache write is 1.25x input, cache
# read is 0.1x input. Verified against Anthropic's published pricing 2026-07-28.
PRICES: dict[str, tuple[float, float]] = {
    "claude-fable-5": (10.00, 50.00),
    "claude-mythos-5": (10.00, 50.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-opus-4-8": (5.00, 25.00),
    "claude-opus-4-7": (5.00, 25.00),
    "claude-opus-4-6": (5.00, 25.00),
    "claude-sonnet-5": (3.00, 15.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-haiku-4-5": (1.00, 5.00),
}
# Unknown model: price at the TOP tier in PRICES so an unrecognised id is never
# under-reported. Was (5.00, 25.00) until a review noted that is the Opus tier —
# half of Fable/Mythos — i.e. the comment promised something the code did not do.
_FALLBACK = (10.00, 50.00)

WEB_SEARCH_USD = 10.00 / 1000  # per server-side search request

_MAX_PENDING = 200
_pending: list[dict] = []


def price_of(model: str) -> tuple[float, float]:
    """Per-MTok (input, output) for a model id, tolerant of date suffixes."""
    if model in PRICES:
        return PRICES[model]
    for known, p in PRICES.items():  # e.g. claude-haiku-4-5-20251001
        if model.startswith(known):
            return p
    return _FALLBACK


def cost_usd(model: str, input_tokens: int = 0, output_tokens: int = 0,
             cache_write_tokens: int = 0, cache_read_tokens: int = 0,
             web_searches: int = 0) -> float:
    """Dollars for one call. Cache write 1.25x input, cache read 0.1x input."""
    inp, out = price_of(model)
    return (
        input_tokens * inp / 1_000_000
        + output_tokens * out / 1_000_000
        + cache_write_tokens * inp * 1.25 / 1_000_000
        + cache_read_tokens * inp * 0.10 / 1_000_000
        + web_searches * WEB_SEARCH_USD
    )


def note(call: str, model: str, resp) -> None:
    """Buffer one call's token usage. NEVER raises — accounting must not be able
    to break a trading job. `call` names the code path (e.g. "news",
    "planner.premarket"), not the scheduler job that contains it."""
    try:
        u = getattr(resp, "usage", None)
        if u is None:
            return
        def _n(attr: str) -> int:
            try:
                return int(getattr(u, attr, 0) or 0)
            except Exception:
                return 0
        searches = 0
        try:  # server-side web_search requests, when the model reports them
            stu = getattr(u, "server_tool_use", None)
            if stu is not None:
                searches = int(getattr(stu, "web_search_requests", 0) or 0)
        except Exception:
            searches = 0
        row = {
            "call": str(call),
            "model": str(model),
            "input_tokens": _n("input_tokens"),
            "output_tokens": _n("output_tokens"),
            "cache_write_tokens": _n("cache_creation_input_tokens"),
            "cache_read_tokens": _n("cache_read_input_tokens"),
            "web_searches": searches,
        }
        row["cost_usd"] = cost_usd(model, row["input_tokens"], row["output_tokens"],
                                   row["cache_write_tokens"], row["cache_read_tokens"],
                                   row["web_searches"])
        _pending.append(row)
        if len(_pending) > _MAX_PENDING:
            del _pending[:-_MAX_PENDING]
    except Exception:
        pass


def flush(conn, job: str = "", date: str = "") -> int:
    """Drain buffered rows into the usage table. NEVER raises. Returns rows written.

    Called from ledger.log_run so every scheduled run banks its own cost with no
    wiring at the call sites. The buffer is cleared even on a write failure —
    a stuck buffer would mis-attribute this run's cost to the next one.
    """
    global _pending
    if not _pending:
        return 0
    rows, _pending = _pending, []
    try:
        import datetime as _dt
        at = _dt.datetime.now().isoformat(timespec="seconds")
        conn.executemany(
            "INSERT INTO usage(at,date,job,call,model,input_tokens,output_tokens,"
            " cache_write_tokens,cache_read_tokens,web_searches,cost_usd)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [(at, date, job, r["call"], r["model"], r["input_tokens"],
              r["output_tokens"], r["cache_write_tokens"], r["cache_read_tokens"],
              r["web_searches"], r["cost_usd"]) for r in rows])
        conn.commit()
        return len(rows)
    except Exception:
        # Return 0 implies nothing was written, so make that true: without a
        # rollback a partially-inserted batch stays live in an open transaction
        # on the shared connection and gets committed by the next unrelated write.
        try:
            conn.rollback()
        except Exception:
            pass
        return 0


def pending_count() -> int:
    """Buffered-but-unwritten rows. For tests and diagnostics."""
    return len(_pending)


def reset() -> None:
    """Drop the buffer without writing. For tests only."""
    _pending.clear()


def summary(conn, since: str = "") -> dict:
    """Measured spend, grouped by call path. Read-only; returns {} on any error."""
    try:
        where, args = ("WHERE date >= ?", (since,)) if since else ("", ())
        rows = conn.execute(
            f"SELECT call, model, COUNT(*) n, SUM(input_tokens) inp,"
            f" SUM(output_tokens) outp, SUM(web_searches) searches,"
            f" SUM(cost_usd) cost FROM usage {where} GROUP BY call, model"
            f" ORDER BY cost DESC", args).fetchall()
        by_call = [{"call": r[0], "model": r[1], "calls": r[2], "input_tokens": r[3],
                    "output_tokens": r[4], "web_searches": r[5],
                    "cost_usd": round(r[6] or 0.0, 4)} for r in rows]
        return {"by_call": by_call,
                "total_usd": round(sum(c["cost_usd"] for c in by_call), 4)}
    except Exception:
        return {}
