# Ballast

A self-hosted, LLM-assisted trading copilot that generates, risk-checks, paper-executes, and self-scores daily trade plans across three asset classes (futures, options, equities). It is a decision-support and risk-discipline system, not an alpha generator: a large language model proposes each plan, and a deterministic, unit-tested rules engine has the final say.

> Personal project. Single-user by design, paper/shadow only (no live order execution). Not financial advice.

## The core idea: the model is never trusted with limits

Most "AI trading" wires a language model straight to an order. Ballast does the opposite. The architecture draws a hard line between **judgment** and **authority**:

- **The model proposes.** One isolated module per desk asks Claude for a structured plan (instrument, direction, entry zone, stop, target, size, rationale, or an explicit "no trade").
- **Deterministic rails dispose.** Every proposal passes through pure, unit-tested functions that clamp the size or veto the plan outright: per-trade and per-day caps, daily loss and profit stops shaped to prop-firm consistency rules, trailing max-loss-limit headroom, forced-flat time, a hedging guard, and a kill switch.
- **The model cannot widen a limit.** Limits live in config and code, never in the prompt. A risky or oversized plan is reshaped or rejected before it is ever shown or recorded. The interesting box (the LLM) is deliberately the smallest part of the system.

This makes a non-deterministic model safe to deploy autonomously: the worst a bad generation can do is get clamped to a smaller size or thrown away.

## What it does

**Futures copilot (primary desk)**
- Premarket and midday MES trade plans with a level-anchored entry zone, stop, target, per-account sizing, validity window, and written rationale (with "no trade" as a first-class answer).
- A deterministic premarket brief computed in code: trend regime, ATR/gap volatility, and a named level map (prior-day high/low/close, overnight and weekly ranges, floor pivots, round numbers). The model must anchor its plan to these named levels.
- After the close, plans are scored against 1-minute bars with deliberately pessimistic fill assumptions (worst edge of the entry zone, stop wins ties), tracking MAE/MFE.

**Options paper desk**
- Builds a daily contract menu (near-the-money calls/puts with liquidity fields), the model picks 0-2 long single-leg plays from that menu only, rails enforce premium cap / open-interest / spread / DTE limits, and positions are marked end-of-day (fills at the ask, exits at the bid).

**Stock-ideas desk**
- Screens a tech universe on valuation (P/E, PEG, P/S) and quality (margins, growth, ROE), the model proposes 0-2 swing ideas, and each idea is tracked daily and scored on **alpha versus QQQ** (beating the index is the bar, not merely going up).

**Shadow book and learning loop**
- Every rails-passing plan is also placed on paper "twins" of the real accounts that evolve under genuine prop-firm drawdown and consistency math, net of modeled commissions and slippage.
- A performance digest, per-plan LLM post-mortems, and an automated weekly reflection feed back into the next prompt. Statistics are n-gated so the system cannot overfit to a handful of outcomes; rule changes are human-gated, never automatic.

**Operations**
- A single-page web terminal (plan card, real-versus-shadow books, equity curve, level map, scorecards, run/fill logs, kill switch, fast fill logger).
- A self-running scheduler with weekday cadence, sleep/outage catch-up, and a failure-classifying circuit breaker.

## Tech stack

- **Language** · Python 3.11+, **standard-library-only core** (`http.server`, `sqlite3`, `tomllib`, `urllib`, `zoneinfo`, `threading`, `unittest`). The only third-party dependency is the Anthropic SDK, imported lazily and only inside the planner modules, so everything else runs dependency-free.
- **Frontend** · No framework. A single-page app (HTML/CSS/vanilla JS) served by the backend, polling a small JSON state API.
- **Backend** · `http.server.ThreadingHTTPServer` plus an in-process scheduler thread.
- **Database** · SQLite (one file, 18 tables) with an idempotent schema and lightweight migrations.
- **LLM** · Claude via the Anthropic API, multi-model tiering (a top tier for trade judgment, a mid tier for the web-search news digest and weekly reflection, a cheap tier for post-mortems), using structured outputs (JSON-schema-constrained), adaptive thinking, and the server-side web-search tool.
- **Market data** · Free delayed data behind a swappable adapter interface.
- **Hosting** · Runs as a `systemd` service on a small Linux VPS; one-command rsync deploy.

## Architecture

Config-driven and layered, with judgment and safety kept strictly apart:

- **Data adapters** (`data/`) · swappable market-data providers behind a `MarketData` protocol.
- **Deterministic compute** (`brief.py`, `rails.py`, `scorer.py`, `paper.py`) · pure, unit-tested functions: build the brief, enforce limits, replay and score, settle the shadow book. No model, no network.
- **Model judgment** (`planner.py`, `oplanner.py`, `splanner.py`) · the only modules that call the LLM; each returns a schema-validated object.
- **Orchestration** (`jobs.py`, `scheduler.py`) · compose data into brief into news into model into rails into record into deliver; a pure `compute_due` function decides what runs when.
- **Persistence** (`ledger.py`) · SQLite plus the prop-firm math (consistency percentage, trailing drawdown).
- **Interface** (`server.py`, `cli.py`) · the web terminal (JSON API plus embedded single-page app) and a 16-command CLI.

Daily flow · scheduler tick · `compute_due` · run a desk job · (deterministic brief plus a cached web-search news digest) · Claude structured-output call · rails clamp or veto · write to SQLite · shadow-book placement · after the close, score/mark plus an LLM lesson. The browser is a pure renderer of server state over a thin REST surface (`/api/state`, `/api/brief`, `/api/quote`, and POST `/api/fill | /api/kill | /api/resume`).

## Notable engineering

- **LLM-as-bounded-judgment** · structured outputs plus a pure rules engine turn a non-deterministic model into a safe, machine-checkable component; multi-model cost tiering keeps it cheap.
- **Prop-firm constraint engine** · correct trailing end-of-day max-loss-limit, per-cycle consistency rules, and payout mechanics, locked in by tests (a config edit that breaks a rule fails the suite).
- **Shadow-book simulator and conservative scorer** · parallel paper accounts evolving under real drawdown/consistency math, net of friction, with pessimistic fills so results cannot flatter themselves.
- **Anti-overfitting learning loop** · explicit evidence tiers, process-versus-outcome separation, and human-gated changes so the system cannot collapse into never-trading off small samples.
- **Fault-tolerant autonomous service** · self-scheduling with catch-up and a circuit breaker that distinguishes terminal failures (out of credits, bad key) from transient ones, born from real production incidents.

## Tests

```bash
python3 -m unittest discover -s tests -t .
```

191 standard-library tests across 18 files. They encode the domain rules directly, so breaking a prop-firm constraint in config fails the suite. A dedicated guard scans every LLM output schema for keywords the API rejects.

## Setup and run

```bash
# 1. install (only the planner needs a dependency; the core is stdlib-only)
python3 -m venv .venv && .venv/bin/pip install anthropic

# 2. provide an account seed and secrets (both git-ignored)
cp config/accounts.example.toml config/accounts.toml   # then edit with your own ids/numbers
printf 'ANTHROPIC_API_KEY=...\n' > .env                 # required for the planners

# 3. run
./ballast serve     # web terminal + scheduler on http://127.0.0.1:8787
./ballast status    # account table, budgets, consistency math
./ballast plan      # run the futures pipeline by hand (--dry-run to print only)
```

**Environment variable names** (names only; never commit values):
- `ANTHROPIC_API_KEY` · required, used by the planner modules.
- `BALLAST_DISCORD_WEBHOOK` · optional, delivers formatted plans to a Discord channel.
- `BALLAST_DEPLOY_HOST`, `BALLAST_DEPLOY_USER` · optional, used by `deploy/migrate.sh` (see `deploy/deploy.env.example`).

Secrets load from a git-ignored root `.env`; your real account seed lives in a git-ignored `config/accounts.toml` (copied from `config/accounts.example.toml`).

## Status and scope

- Phase 1.5: all three desks run autonomously; the model proposes, rails dispose, the shadow book records.
- **No live execution.** Paper and shadow only by design. An approve-to-execute path is documented but intentionally not built.
- **Single-user and unauthenticated by design.** The server binds to localhost and is reached over an SSH tunnel; there is no multi-tenancy or login because it is a personal tool.
- Known gaps: delayed (not real-time) market data, no market-holiday calendar in the scheduler yet, and the options desk lacks earnings/IV-event awareness.

## Disclaimer

This is a personal engineering project for research and risk-discipline, not investment advice and not a recommendation to trade. Paper results are simulated and do not represent real returns.
