"""Free delayed options chains via Yahoo, distilled into the contract menu the
planner is allowed to pick from.

The menu is deliberately small: per ticker, the 6 nearest-the-money calls and
puts on up to two expiries inside the DTE window, with the liquidity fields the
rails check. The planner never sees (and so can never invent) anything else.
(6, not 4: the extra slightly-OTM strikes give cheaper contracts that fit the
premium budget on high-priced names and a way to express a directional view.)
"""

from __future__ import annotations

import datetime as dt
import http.cookiejar
import json
import urllib.error
import urllib.parse
import urllib.request

_URL = "https://query1.finance.yahoo.com/v7/finance/options/{sym}"
_CRUMB_URL = "https://query1.finance.yahoo.com/v1/test/getcrumb"
_COOKIE_SEED = "https://fc.yahoo.com"  # 404s by design; we only want its Set-Cookie


class YahooOptions:
    """Unlike the chart endpoint, /v7/finance/options requires a session cookie
    plus a crumb token tied to it. Fetched lazily, refreshed once on 401."""

    def __init__(self):
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self._crumb: str | None = None

    def _get(self, url: str):
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        return self._opener.open(req, timeout=20)

    def _ensure_crumb(self):
        if self._crumb:
            return
        try:
            self._get(_COOKIE_SEED).read()
        except urllib.error.HTTPError:
            pass  # the 404 still sets the cookie we need
        with self._get(_CRUMB_URL) as r:
            self._crumb = r.read().decode().strip()

    def chain(self, ticker: str, expiry_epoch: int | None = None) -> dict:
        for attempt in (1, 2):
            self._ensure_crumb()
            url = _URL.format(sym=ticker) + f"?crumb={urllib.parse.quote(self._crumb)}"
            if expiry_epoch:
                url += f"&date={expiry_epoch}"
            try:
                with self._get(url) as resp:
                    return json.load(resp)["optionChain"]["result"][0]
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 1:
                    self._crumb = None  # stale session — refresh once
                    continue
                raise
        raise RuntimeError("unreachable")


def expiry_date(epoch: int) -> dt.date:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).date()


def pick_expiries(expiration_epochs: list[int], today: dt.date,
                  min_dte: int, max_dte: int) -> list[int]:
    """Nearest and furthest expiry inside the window — two theta profiles."""
    in_window = sorted(
        e for e in expiration_epochs
        if min_dte <= (expiry_date(e) - today).days <= max_dte
    )
    if not in_window:
        return []
    return [in_window[0]] if len(in_window) == 1 else [in_window[0], in_window[-1]]


def ticker_menu(yo: YahooOptions, ticker: str, today: dt.date, ocfg: dict) -> dict | None:
    """Spot + the liquid near-the-money contracts for one ticker."""
    rails = ocfg["rails"]
    base = yo.chain(ticker)
    spot = base.get("quote", {}).get("regularMarketPrice")
    if not spot:
        return None
    contracts = []
    for epoch in pick_expiries(base.get("expirationDates", []), today,
                               rails["min_dte"], rails["max_dte"]):
        opts = base["options"][0] if (
            base.get("options") and base["options"][0].get("expirationDate") == epoch
        ) else yo.chain(ticker, epoch)["options"][0]
        exp = expiry_date(epoch)
        dte = (exp - today).days
        for side, key in (("call", "calls"), ("put", "puts")):
            rows = [c for c in opts.get(key, []) if c.get("strike")]
            rows.sort(key=lambda c: abs(c["strike"] - spot))
            for c in rows[:6]:  # 6 nearest-the-money per side per expiry
                bid = c.get("bid") or 0.0
                ask = c.get("ask") or 0.0
                if ask <= 0:
                    continue
                mid = round((bid + ask) / 2, 3)
                contracts.append({
                    "contract": f"{ticker} {exp} {c['strike']:g}{'C' if side == 'call' else 'P'}",
                    "type": side, "strike": c["strike"], "expiry": str(exp), "dte": dte,
                    "bid": bid, "ask": ask, "mid": mid,
                    "spread_pct": round(100 * (ask - bid) / mid, 1) if mid else None,
                    "volume": c.get("volume") or 0,
                    "open_interest": c.get("openInterest") or 0,
                    "iv_pct": round(100 * (c.get("impliedVolatility") or 0), 1),
                })
    return {"spot": spot, "contracts": contracts} if contracts else None
