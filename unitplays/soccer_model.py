"""Soccer confirmation model from https://github.com/georgedouzas/sports-betting.

Trains a logistic-regression ClassifierBettor on recent football-data.co.uk seasons and predicts the
1X2 probabilities of upcoming fixtures. Like the NBA model it never creates plays on its own: it
confirms, halves or drops soccer plays that the Shin-vs-Pinnacle engine already found.
"""

import warnings

from . import config
from .models import Play

OUTCOMES = ["home_win", "draw", "away_win"]
MATCH_THRESHOLD = 0.75


def _bettor():
    from sklearn.compose import make_column_transformer
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import LogisticRegression
    from sklearn.multioutput import MultiOutputClassifier
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import OneHotEncoder
    from sportsbet.evaluation import ClassifierBettor

    clf = make_pipeline(
        make_column_transformer(
            (OneHotEncoder(handle_unknown="ignore"), ["league", "home_team", "away_team"]),
            remainder="passthrough",
        ),
        SimpleImputer(),
        MultiOutputClassifier(LogisticRegression(max_iter=2000, C=0.5)),
    )
    return ClassifierBettor(clf, betting_markets=OUTCOMES)


def _param_grid(stats, leagues: list[str], seasons: int = 3) -> dict:
    avail = [p for p in stats.list_available_params() if p["league"] in leagues and p["division"] == 1]
    years = sorted({p["year"] for p in avail})[-seasons:]
    return {"league": leagues, "division": [1], "year": years}


def predict(X, Y, O, X_fix) -> dict[tuple[str, str], dict[str, float]]:
    """(home, away) -> {home_win, draw, away_win} model probabilities (normalised to sum to 1)."""
    bettor = _bettor()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        bettor.fit(X, Y, O)
        proba = bettor.predict_proba(X_fix)
    markets = list(bettor.betting_markets_)
    out = {}
    for i, (_, row) in enumerate(X_fix.iterrows()):
        raw = {m: float(proba[i, markets.index(m)]) for m in OUTCOMES}
        total = sum(raw.values()) or 1.0
        out[(row["home_team"], row["away_team"])] = {m: v / total for m, v in raw.items()}
    return out


def fetch_model_probs(stats=None, odds=None, leagues: list[str] | None = None):
    from sportsbet.dataloaders import DataLoader
    from sportsbet.sources import FootballDataOdds, FootballDataStats

    stats = stats or FootballDataStats()
    odds = odds or FootballDataOdds()
    dl = DataLoader(param_grid=_param_grid(stats, leagues or config.SOCCER_LEAGUES), stats=stats, odds=odds)
    X, Y, O = dl.extract_train_data(odds_type="market_average")
    X_fix, _, _ = dl.extract_fixtures_data()
    if X_fix is None or len(X_fix) == 0:
        return {}
    return predict(X, Y, O, X_fix)


def _find(probs: dict, home: str, away: str) -> dict | None:
    from sportsbet.sources import measure_names_similarity

    best, best_score = None, 0.0
    for (h, a), p in probs.items():
        score = min(measure_names_similarity(h, home), measure_names_similarity(a, away))
        if score > best_score:
            best, best_score = p, score
    return best if best_score >= MATCH_THRESHOLD else None


def apply(plays: list[Play], probs: dict) -> list[Play]:
    """Tag soccer 1X2 plays; drop ones the model clearly disagrees with, halve lukewarm ones."""
    kept = []
    for p in plays:
        if not p.sport.startswith("soccer_") or p.market != "h2h":
            kept.append(p)
            continue
        fx = _find(probs, p.home, p.away)
        if fx is None:
            p.notes.append("soccer model: fixture not found")
            kept.append(p)
            continue
        outcome = "draw" if p.selection == "Draw" else ("home_win" if p.selection == p.home else "away_win")
        mp = fx[outcome]
        breakeven = 1 / p.decimal_odds
        if mp >= breakeven:
            p.notes.append(f"soccer model agrees ({mp:.1%})")
            p.source += "+sports-betting"
        elif mp >= breakeven - 0.05:
            p.units = max(config.MIN_UNITS, round(p.units / 2 * 4) / 4)
            p.notes.append(f"soccer model lukewarm ({mp:.1%}), units halved")
        else:
            continue
        kept.append(p)
    return kept
