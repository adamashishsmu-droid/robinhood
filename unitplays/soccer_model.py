"""Soccer value bets from https://github.com/georgedouzas/sports-betting.

Trains a logistic-regression ClassifierBettor on recent football-data.co.uk seasons, predicts the
1X2 outcome of upcoming fixtures, blends that with the Shin-de-vigged market price, and keeps
outcomes whose best available price still has positive expected value.
"""

import warnings
from datetime import datetime, time, timezone

import pandas as pd

from . import config
from .devig import fair_probabilities
from .models import Play
from .sizing import expected_value, units

OUTCOMES = ["home_win", "draw", "away_win"]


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


def _odds_col(O: pd.DataFrame, outcome: str) -> str | None:
    cols = [c for c in O.columns if f"__{outcome}__" in c]
    return cols[0] if cols else None


def _param_grid(stats, leagues: list[str], seasons: int = 3) -> dict:
    avail = [p for p in stats.list_available_params() if p["league"] in leagues and p["division"] == 1]
    years = sorted({p["year"] for p in avail})[-seasons:]
    return {"league": leagues, "division": [1], "year": years}


def train_and_score(X, Y, O, X_fix, O_fix) -> list[Play]:
    bettor = _bettor()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        bettor.fit(X, Y, O)
        proba = bettor.predict_proba(X_fix)
    markets = list(bettor.betting_markets_)
    plays: list[Play] = []
    for i, (idx, row) in enumerate(X_fix.iterrows()):
        cols = [_odds_col(O_fix, m) for m in OUTCOMES]
        if None in cols:
            continue
        prices = [O_fix.iloc[i][c] for c in cols]
        if any(pd.isna(p) or p <= 1 for p in prices):
            continue
        market_fair = fair_probabilities(prices)
        for j, outcome in enumerate(OUTCOMES):
            model_p = float(proba[i, markets.index(outcome)])
            p = config.SOCCER_MODEL_WEIGHT * model_p + (1 - config.SOCCER_MODEL_WEIGHT) * market_fair[j]
            price = float(prices[j])
            ev_ = expected_value(p, price)
            if ev_ < config.SOCCER_MIN_EV or price > config.MAX_DECIMAL_ODDS:
                continue
            u = units(p, price)
            if u <= 0:
                continue
            when = pd.Timestamp(idx)
            start = when.to_pydatetime() if when.tzinfo else datetime.combine(when.date(), time(12), timezone.utc)
            sel = {"home_win": row["home_team"], "away_win": row["away_team"], "draw": "Draw"}[outcome]
            plays.append(Play(
                sport=f"soccer_{row['league']}".lower(), event_id=f"{row['league']}-{row['home_team']}-{row['away_team']}-{when.date()}",
                commence=start, home=row["home_team"], away=row["away_team"], market="soccer_1x2",
                selection=sel, point=None, book="best price (football-data)", decimal_odds=price,
                fair_prob=p, ev=ev_, units=u, source="sports-betting",
                notes=[f"model {model_p:.1%}, market fair {market_fair[j]:.1%}"],
            ))
    return plays


def find_plays(stats=None, odds=None, leagues: list[str] | None = None) -> list[Play]:
    from sportsbet.dataloaders import DataLoader
    from sportsbet.sources import FootballDataOdds, FootballDataStats

    stats = stats or FootballDataStats()
    odds = odds or FootballDataOdds()
    grid = _param_grid(stats, leagues or config.SOCCER_LEAGUES)
    dl = DataLoader(param_grid=grid, stats=stats, odds=odds)
    X, Y, O = dl.extract_train_data(odds_type="market_maximum")
    X_fix, _, O_fix = dl.extract_fixtures_data()
    if X_fix is None or len(X_fix) == 0:
        return []
    return train_and_score(X, Y, O, X_fix, O_fix)
