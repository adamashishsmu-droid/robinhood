"""Expected value, Kelly stake and unit sizing, plus odds conversions."""

from . import config


def expected_value(prob: float, decimal_odds: float) -> float:
    """Expected profit per 1 staked."""
    return prob * decimal_odds - 1.0


def kelly_fraction(prob: float, decimal_odds: float) -> float:
    """Full-Kelly fraction of bankroll (0 if no edge)."""
    b = decimal_odds - 1.0
    if b <= 0:
        return 0.0
    return max(0.0, (prob * decimal_odds - 1.0) / b)


def units(prob: float, decimal_odds: float) -> float:
    """Fractional-Kelly stake in units, rounded to 0.25u and capped. 0 means no play."""
    stake_pct = config.KELLY_MULT * kelly_fraction(prob, decimal_odds)
    u = stake_pct / config.UNIT_PCT
    u = min(config.MAX_UNITS, round(u * 4) / 4)
    return u if u >= config.MIN_UNITS else 0.0


def to_american(decimal_odds: float) -> str:
    if decimal_odds >= 2.0:
        return f"+{round((decimal_odds - 1) * 100)}"
    return f"{round(-100 / (decimal_odds - 1))}"
