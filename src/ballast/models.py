"""Core data types. Stdlib only — no I/O, no network."""

from __future__ import annotations

from dataclasses import dataclass, field

POINT_VALUE = {"MES": 5.0}  # dollars per index point per contract
TICK_SIZE = {"MES": 0.25}


@dataclass
class AccountState:
    id: str
    kind: str  # "flex_eval" | "direct"
    balance: float  # current balance including today's realized P&L
    mll: float  # max-loss-limit level (dashboard-authoritative, trails peak EOD - $2,000)
    profit_total: float  # eval: progress toward target; direct: current payout-cycle profit
    profit_target: float
    best_day: float  # largest single-day profit (eval lifetime / direct current cycle)
    trading_days: int
    realized_today: float = 0.0
    trades_today: int = 0
    open_direction: str | None = None  # "long" | "short" while a position is working
    payout_pending: bool = False  # direct only: frozen between payout request and processing
    active: bool = True


@dataclass
class TradePlan:
    date: str  # YYYY-MM-DD
    instrument: str
    direction: str  # "long" | "short"
    entry_low: float
    entry_high: float
    stop: float
    target: float
    contracts: int  # proposed size; rails clamp per account
    valid_from: str  # "HH:MM" ET
    valid_until: str  # "HH:MM" ET — at or before the forced-flat time
    rationale: str
    confidence: str = "medium"  # low | medium | high
    no_trade: bool = False
    levels_used: list[str] = field(default_factory=list)  # named brief levels anchoring entry/stop/target

    @classmethod
    def none(cls, date: str, rationale: str) -> "TradePlan":
        return cls(
            date=date, instrument="MES", direction="long",
            entry_low=0.0, entry_high=0.0, stop=0.0, target=0.0, contracts=0,
            valid_from="09:30", valid_until="09:30",
            rationale=rationale, confidence="high", no_trade=True,
        )

    def risk_points(self) -> float:
        """Stop distance from the worst fill inside the entry zone."""
        entry = self.entry_high if self.direction == "long" else self.entry_low
        return abs(entry - self.stop)

    def reward_points(self) -> float:
        entry = self.entry_high if self.direction == "long" else self.entry_low
        return abs(self.target - entry)

    def geometry(self, spot: float, atr: float | None = None) -> dict:
        """Plan-construction metrics captured at creation time so fill rate and
        stop/target geometry can be analyzed once history accumulates. Pure data:
        never a rail, and never fed to the planner's daily judgment — only the
        human-reviewed weekly reflection sees it."""
        in_band = self.entry_low <= spot <= self.entry_high
        gap = 0.0 if in_band else min(abs(spot - self.entry_low),
                                      abs(spot - self.entry_high))
        stop_pts, target_pts = self.risk_points(), self.reward_points()
        g = {
            "spot_at_plan": round(spot, 2),
            "spot_in_band": in_band,
            "gap_to_band_pts": round(gap, 2),
            "stop_pts": round(stop_pts, 2),
            "target_pts": round(target_pts, 2),
            "rr_ratio": round(target_pts / stop_pts, 2) if stop_pts else None,
        }
        if atr:
            g["gap_to_band_atr"] = round(gap / atr, 2)
            g["stop_vs_atr"] = round(stop_pts / atr, 2)
            g["target_vs_atr"] = round(target_pts / atr, 2)
        return g


@dataclass
class Verdict:
    account_id: str
    status: str  # "ok" | "clamped" | "vetoed"
    contracts: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def allowed(self) -> bool:
        return self.status in ("ok", "clamped")
