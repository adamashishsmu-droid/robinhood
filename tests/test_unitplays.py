from datetime import datetime, timedelta, timezone

import pytest

from unitplays import grading, market_edges, nba_model, report, sizing
from unitplays.devig import fair_probabilities

NOW = datetime(2026, 12, 17, 15, tzinfo=timezone.utc)


def _event(sharp, soft, market="h2h", start_in_h=5):
    def book(key, outcomes):
        return {"key": key, "title": key.title(), "markets": [{"key": market, "outcomes": outcomes}]}
    return {
        "id": "ev1", "commence_time": (NOW + timedelta(hours=start_in_h)).isoformat(),
        "home_team": "Boston Celtics", "away_team": "Miami Heat",
        "bookmakers": [book("pinnacle", sharp), book("draftkings", soft)],
    }


def test_shin_matches_library_readme():
    assert fair_probabilities([2.6, 2.4, 4.3]) == pytest.approx([0.37299, 0.40478, 0.22223], abs=1e-4)
    assert sum(fair_probabilities([1.91, 1.91])) == pytest.approx(1.0)


def test_kelly_units():
    assert sizing.kelly_fraction(0.5, 1.9) == 0
    assert sizing.units(0.55, 2.0) == 2.5     # 10% kelly * 1/4 = 2.5% = 2.5u
    assert sizing.units(0.70, 2.0) == 3.0     # capped
    assert sizing.to_american(2.5) == "+150" and sizing.to_american(1.5) == "-200"


def test_finds_soft_book_edge_and_ignores_no_edge():
    sharp = [{"name": "Boston Celtics", "price": 1.80}, {"name": "Miami Heat", "price": 2.10}]
    soft = [{"name": "Boston Celtics", "price": 1.74}, {"name": "Miami Heat", "price": 2.35}]
    plays = market_edges.find_plays("basketball_nba", [_event(sharp, soft)], now=NOW)
    assert len(plays) == 1
    p = plays[0]
    assert p.selection == "Miami Heat" and p.book == "Draftkings" and p.ev > 0.02 and p.units > 0


def test_spread_lines_must_match_and_window_respected():
    sharp = [{"name": "Boston Celtics", "price": 1.95, "point": -5.5}, {"name": "Miami Heat", "price": 1.95, "point": 5.5}]
    soft_diff_line = [{"name": "Miami Heat", "price": 2.2, "point": 4.5}]
    assert market_edges.find_plays("basketball_nba", [_event(sharp, soft_diff_line, "spreads")], now=NOW) == []
    soft = [{"name": "Miami Heat", "price": 2.1, "point": 5.5}]
    assert len(market_edges.find_plays("basketball_nba", [_event(sharp, soft, "spreads")], now=NOW)) == 1
    assert market_edges.find_plays("basketball_nba", [_event(sharp, soft, "spreads", start_in_h=-1)], now=NOW) == []


def test_nba_model_filters():
    sharp = [{"name": "Boston Celtics", "price": 1.80}, {"name": "Miami Heat", "price": 2.10}]
    soft = [{"name": "Boston Celtics", "price": 1.74}, {"name": "Miami Heat", "price": 2.35}]
    plays = market_edges.find_plays("basketball_nba", [_event(sharp, soft)], now=NOW)
    assert nba_model.apply(list(plays), {"Boston Celtics": 12.0, "Miami Heat": -8.0}) == []  # model hates Heat
    agree = nba_model.apply(list(plays), {"Boston Celtics": 0.0, "Miami Heat": 1.0})
    assert agree and "agrees" in agree[0].notes[-1]
    assert nba_model.current_season(datetime(2026, 12, 17).date()) == "2026-27"


def test_grading_and_record():
    row = {"selection": "Miami Heat", "market": "spreads", "point": "5.5", "units": "2", "decimal_odds": "2.0"}
    game = {"completed": True, "home_team": "Boston Celtics", "away_team": "Miami Heat",
            "scores": [{"name": "Boston Celtics", "score": "110"}, {"name": "Miami Heat", "score": "106"}]}
    assert grading.settle(row, game) == ("win", 2.0)
    assert grading.settle({**row, "market": "h2h", "point": ""}, game) == ("loss", -2.0)
    assert grading.settle({**row, "market": "totals", "selection": "Over", "point": "216"}, game) == ("push", 0.0)
    rows = [{"status": "win", "profit_units": "2.0", "units": "2"}, {"status": "loss", "profit_units": "-1", "units": "1"}]
    r = report.record(rows)
    assert (r["w"], r["l"], r["profit"]) == (1, 1, 1.0)


def test_render_no_plays():
    md = report.render([], NOW.date(), ["x failed"])
    assert "No plays today" in md and "x failed" in md


def test_soccer_model_only_filters_scan_plays():
    pytest.importorskip("sportsbet")
    from sportsbet.dataloaders import DataLoader
    from sportsbet.sources import SampleSoccerOdds, SampleSoccerStats

    from unitplays import soccer_model
    from unitplays.models import Play

    dl = DataLoader(param_grid={"league": ["England"]}, stats=SampleSoccerStats(), odds=SampleSoccerOdds())
    X, Y, O = dl.extract_train_data(odds_type="market_average")
    probs = soccer_model.predict(X.iloc[:-20], Y.iloc[:-20], O.iloc[:-20], X.iloc[-20:])
    (home, away), fx = next(iter(probs.items()))
    assert sum(fx.values()) == pytest.approx(1.0)

    def play(sel, odds):
        return Play("soccer_epl", "e", NOW, home, away, "h2h", sel, None, "Fanduel", odds, 0.5, 0.03, 1.0, "shin-vs-sharp")

    cheap = play(home, 1.01)          # breakeven 99%: model can't agree -> dropped
    rich = play(home, 50.0)           # breakeven 2%: model agrees
    other = Play("basketball_nba", "n", NOW, "A", "B", "h2h", "A", None, "Fanduel", 2.0, 0.5, 0.03, 1.0, "x")
    kept = soccer_model.apply([cheap, rich, other], probs)
    assert cheap not in kept and rich in kept and other in kept
    assert "agrees" in rich.notes[-1]
    # Odds API spellings still match football-data names.
    assert soccer_model._find({("Nott'm Forest", "Man City"): fx}, "Nottingham Forest", "Manchester City") is fx
