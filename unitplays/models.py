"""Shared data types."""

from dataclasses import asdict, dataclass, field
from datetime import datetime


@dataclass
class Play:
    sport: str
    event_id: str
    commence: datetime
    home: str
    away: str
    market: str          # h2h | spreads | totals | soccer_1x2
    selection: str       # team name, Draw, Over, Under
    point: float | None
    book: str
    decimal_odds: float
    fair_prob: float
    ev: float
    units: float
    source: str          # which engine produced it
    notes: list[str] = field(default_factory=list)

    @property
    def bet_label(self) -> str:
        if self.market == "spreads" and self.point is not None:
            return f"{self.selection} {self.point:+g}"
        if self.market == "totals" and self.point is not None:
            return f"{self.selection} {self.point:g}"
        if self.selection == "Draw":
            return "Draw"
        return f"{self.selection} ML"

    def to_row(self) -> dict:
        row = asdict(self)
        row["commence"] = self.commence.isoformat()
        row["notes"] = "; ".join(self.notes)
        row["bet"] = self.bet_label
        return row
