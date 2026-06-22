"""Market data adapter interface. Implementations are swappable via settings.toml."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass
class Bar:
    ts: int  # epoch seconds
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


class MarketData(Protocol):
    def daily(self, symbol: str, days: int) -> list[Bar]: ...
    def intraday_1m(self, symbol: str, date: str) -> list[Bar]: ...
    def quote(self, symbol: str) -> float: ...
