"""Fair probabilities from bookmaker odds using Shin's method (https://github.com/mberk/shin)."""

from collections.abc import Sequence

import shin


def fair_probabilities(decimal_odds: Sequence[float]) -> list[float]:
    """Remove the bookmaker margin from a complete market (2 or 3 outcomes).

    Falls back to simple normalisation if the book has no margin (Shin needs an overround).
    """
    odds = [float(o) for o in decimal_odds]
    if len(odds) < 2 or any(o <= 1.0 for o in odds):
        raise ValueError(f"need >=2 decimal odds above 1.0, got {odds}")
    booksum = sum(1 / o for o in odds)
    if booksum <= 1.0:
        return [(1 / o) / booksum for o in odds]
    return list(shin.calculate_implied_probabilities(odds))
