"""Free fundamentals via Yahoo's quoteSummary, distilled into the screen the
stock-ideas desk picks from.

Like the options chain, quoteSummary needs cookie+crumb auth. Per-ticker fetch
(once a day), each name reduced to the valuation + quality + price-context
fields the screen scores on. One bad ticker never kills the scan.
"""

from __future__ import annotations

import http.cookiejar
import json
import urllib.error
import urllib.parse
import urllib.request

_SUMMARY = ("https://query2.finance.yahoo.com/v10/finance/quoteSummary/{sym}"
            "?modules=summaryDetail,defaultKeyStatistics,financialData,price&crumb={crumb}")
_CRUMB_URL = "https://query1.finance.yahoo.com/v1/test/getcrumb"
_COOKIE_SEED = "https://fc.yahoo.com"


def _raw(d, *path):
    """Yahoo wraps numbers as {'raw': x, 'fmt': '...'}; pull the raw, tolerate gaps."""
    for k in path:
        if not isinstance(d, dict) or k not in d:
            return None
        d = d[k]
    if isinstance(d, dict):
        return d.get("raw")
    return d if isinstance(d, (int, float)) else None


class YahooFundamentals:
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
        except urllib.error.URLError:
            pass  # the 404 (or a blip) still sets the cookie we need
        with self._get(_CRUMB_URL) as r:
            crumb = r.read().decode().strip()
        if not crumb or len(crumb) > 64 or "<" in crumb or any(c.isspace() for c in crumb):
            raise RuntimeError("implausible Yahoo crumb")  # junk/HTML body — caller retries
        self._crumb = crumb

    def summary(self, ticker: str) -> dict:
        for attempt in (1, 2):
            self._ensure_crumb()
            url = _SUMMARY.format(sym=ticker, crumb=urllib.parse.quote(self._crumb))
            try:
                with self._get(url) as resp:
                    return json.load(resp)["quoteSummary"]["result"][0]
            except (urllib.error.HTTPError, json.JSONDecodeError, KeyError,
                    IndexError, TypeError) as e:
                # 401/403 or a junk-200 → stale session; drop the crumb and retry once
                if attempt == 1:
                    self._crumb = None
                    continue
                raise
        raise RuntimeError("unreachable")


def fundamentals(yf: YahooFundamentals, ticker: str) -> dict | None:
    """One name reduced to the screen's fields, or None if it can't be priced."""
    d = yf.summary(ticker)
    sd = d.get("summaryDetail", {})
    ks = d.get("defaultKeyStatistics", {})
    fin = d.get("financialData", {})
    px = d.get("price", {})

    price = _raw(fin, "currentPrice") or _raw(px, "regularMarketPrice")
    hi = _raw(sd, "fiftyTwoWeekHigh")
    lo = _raw(sd, "fiftyTwoWeekLow")
    if not price or not hi:
        return None

    fwd_pe = _raw(sd, "forwardPE") or _raw(ks, "forwardPE")
    return {
        "ticker": ticker,
        "name": _raw(px, "shortName") or ticker,
        "price": round(price, 2),
        "market_cap": _raw(px, "marketCap") or _raw(sd, "marketCap"),
        "wk52_high": hi,
        "wk52_low": lo,
        "pct_off_high": round(100 * (price - hi) / hi, 1) if hi else None,
        "pct_above_low": round(100 * (price - lo) / lo, 1) if lo else None,
        "trailing_pe": _raw(sd, "trailingPE"),
        "forward_pe": fwd_pe,
        "peg": _raw(ks, "pegRatio"),
        "price_to_sales": _raw(sd, "priceToSalesTrailing12Months"),
        "profit_margin_pct": round(100 * _raw(fin, "profitMargins"), 1) if _raw(fin, "profitMargins") is not None else None,
        "gross_margin_pct": round(100 * _raw(fin, "grossMargins"), 1) if _raw(fin, "grossMargins") is not None else None,
        "revenue_growth_pct": round(100 * _raw(fin, "revenueGrowth"), 1) if _raw(fin, "revenueGrowth") is not None else None,
        "roe_pct": round(100 * _raw(fin, "returnOnEquity"), 1) if _raw(fin, "returnOnEquity") is not None else None,
        "analyst_target": _raw(fin, "targetMeanPrice"),
        "analyst_upside_pct": (round(100 * (_raw(fin, "targetMeanPrice") - price) / price, 1)
                               if _raw(fin, "targetMeanPrice") else None),
        "recommendation": fin.get("recommendationKey"),  # plain string, e.g. "buy"
    }
