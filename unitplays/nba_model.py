"""NBA power ratings from https://github.com/swar/nba_api, used to confirm or fade NBA plays.

Rating = shrunk blend of season and last-10 net rating (points per 100 possessions).
Home margin estimate = home_rating - away_rating + home edge, with a normal margin distribution.
"""

from datetime import date
from statistics import NormalDist

from . import config
from .models import Play

_N = NormalDist()


def current_season(today: date | None = None) -> str:
    today = today or date.today()
    start = today.year if today.month >= 9 else today.year - 1
    return f"{start}-{str(start + 1)[-2:]}"


def _net_ratings(last_n: int) -> dict[int, tuple[float, int]]:
    from nba_api.stats.endpoints import leaguedashteamstats

    df = leaguedashteamstats.LeagueDashTeamStats(
        season=current_season(),
        measure_type_detailed_defense="Advanced",
        last_n_games=last_n,
        timeout=45,
    ).get_data_frames()[0]
    return {int(r.TEAM_ID): (float(r.NET_RATING), int(r.GP)) for r in df.itertuples()}


def fetch_ratings() -> dict[str, float]:
    """Team full name (as The Odds API spells it) -> rating."""
    from nba_api.stats.static import teams

    season, recent = _net_ratings(0), _net_ratings(10)
    names = {t["id"]: t["full_name"] for t in teams.get_teams()}
    out = {}
    for tid, (net, gp) in season.items():
        rec = recent.get(tid, (net, gp))[0]
        blended = 0.6 * net + 0.4 * rec
        out[names.get(tid, str(tid))] = blended * gp / (gp + 10)  # shrink early-season noise
    return out


def win_prob(home_rating: float, away_rating: float) -> float:
    margin = home_rating - away_rating + config.NBA_HOME_EDGE
    return _N.cdf(margin / config.NBA_MARGIN_SD)


def cover_prob(team_is_home: bool, point: float, home_rating: float, away_rating: float) -> float:
    margin = home_rating - away_rating + config.NBA_HOME_EDGE
    team_margin = margin if team_is_home else -margin
    return _N.cdf((team_margin + point) / config.NBA_MARGIN_SD)


def apply(plays: list[Play], ratings: dict[str, float]) -> list[Play]:
    """Tag NBA side plays; drop ones the model strongly disagrees with, halve ones it mildly disagrees with."""
    kept = []
    for p in plays:
        if p.sport != "basketball_nba" or p.market not in ("h2h", "spreads"):
            kept.append(p)
            continue
        h, a = ratings.get(p.home), ratings.get(p.away)
        if h is None or a is None:
            p.notes.append("nba model: no rating")
            kept.append(p)
            continue
        is_home = p.selection == p.home
        mp = win_prob(h, a) if p.market == "h2h" else cover_prob(is_home, p.point or 0.0, h, a)
        if p.market == "h2h" and not is_home:
            mp = 1 - mp
        breakeven = 1 / p.decimal_odds
        if mp >= breakeven:
            p.notes.append(f"nba model agrees ({mp:.1%})")
            p.source += "+nba_api"
        elif mp >= breakeven - 0.05:
            p.units = max(config.MIN_UNITS, round(p.units / 2 * 4) / 4)
            p.notes.append(f"nba model lukewarm ({mp:.1%}), units halved")
        else:
            continue  # model says clearly no
        kept.append(p)
    return kept
