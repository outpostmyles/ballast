"""Free/delayed futures data via Yahoo Finance's chart API.

Good enough for premarket bias plans and after-close scoring (quotes are
~15 min delayed; 1-minute history only covers the last ~7 days, so `score`
must run the same day or shortly after). Swap for Databento when Phase 1
earns the upgrade.
"""

from __future__ import annotations

import datetime as dt
import json
import urllib.request
from zoneinfo import ZoneInfo

from .base import Bar

SYMBOLS = {"MES": "MES=F"}  # futures aliases; equity tickers pass through unchanged
_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval={interval}&range={range}"
_ET = ZoneInfo("America/New_York")


class YahooData:
    def _fetch(self, symbol: str, interval: str, range_: str) -> list[Bar]:
        url = _URL.format(sym=SYMBOLS.get(symbol, symbol), interval=interval, range=range_)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            payload = json.load(resp)
        result = payload["chart"]["result"][0]
        ts = result["timestamp"]
        q = result["indicators"]["quote"][0]
        bars = []
        for i, t in enumerate(ts):
            if q["close"][i] is None:  # Yahoo pads gaps with nulls
                continue
            bars.append(Bar(
                ts=t, open=q["open"][i], high=q["high"][i],
                low=q["low"][i], close=q["close"][i],
                volume=q["volume"][i] or 0.0,
            ))
        return bars

    def daily(self, symbol: str, days: int) -> list[Bar]:
        return self._fetch(symbol, "1d", f"{days}d")

    def intraday_1m(self, symbol: str, date: str) -> list[Bar]:
        bars = self._fetch(symbol, "1m", "7d")
        return [b for b in bars
                if dt.datetime.fromtimestamp(b.ts, _ET).strftime("%Y-%m-%d") == date]

    def quote(self, symbol: str) -> float:
        bars = self._fetch(symbol, "1m", "1d")
        if not bars:
            raise RuntimeError(f"no quote data for {symbol}")
        return bars[-1].close
