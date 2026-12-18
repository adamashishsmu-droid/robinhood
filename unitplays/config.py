"""All tunable settings in one place. Override any of them with environment variables."""

import os


def _list(name: str, default: str) -> list[str]:
    return [x.strip() for x in os.environ.get(name, default).split(",") if x.strip()]


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


# The Odds API sport keys to scan. Each sport costs ~3 credits per run (3 markets x 1 bookmaker group).
SPORTS = _list(
    "UP_SPORTS",
    "basketball_nba,americanfootball_nfl,icehockey_nhl,basketball_ncaab,soccer_epl",
)
MARKETS = _list("UP_MARKETS", "h2h,spreads,totals")
# Soccer sports only pull the 1X2 market (1 credit each) — that's what the soccer model can confirm.
SOCCER_MARKETS = _list("UP_SOCCER_MARKETS", "h2h")

# The sharp book whose de-vigged line is treated as the "true" price.
SHARP_BOOK = os.environ.get("UP_SHARP_BOOK", "pinnacle")
# Books you can actually bet at. Max 9 here + the sharp book = 10 = one Odds API "region" of credit cost.
SOFT_BOOKS = _list(
    "UP_SOFT_BOOKS",
    "draftkings,fanduel,betmgm,williamhill_us,espnbet,fanatics,betrivers,hardrockbet,ballybet",
)

# Only games starting within this many hours are put on today's card.
WINDOW_HOURS = _float("UP_WINDOW_HOURS", 30)

# Play filters.
MIN_EV = _float("UP_MIN_EV", 0.02)          # minimum expected value per $1 (2%)
MAX_DECIMAL_ODDS = _float("UP_MAX_ODDS", 4.0)  # skip longshots above +300
MAX_PLAYS = int(os.environ.get("UP_MAX_PLAYS", 12))

# Unit sizing. 1 unit = UNIT_PCT of bankroll. Stake = KELLY_MULT x full Kelly, capped.
UNIT_PCT = _float("UP_UNIT_PCT", 0.01)
KELLY_MULT = _float("UP_KELLY_MULT", 0.25)
MAX_UNITS = _float("UP_MAX_UNITS", 3.0)
MIN_UNITS = _float("UP_MIN_UNITS", 0.25)

# NBA model (nba_api): home-court edge in points and margin standard deviation.
NBA_HOME_EDGE = _float("UP_NBA_HOME_EDGE", 2.0)
NBA_MARGIN_SD = _float("UP_NBA_MARGIN_SD", 13.0)

# Soccer model (sports-betting): confirms soccer plays from the scan. Set UP_SOCCER=0 to skip.
# Leagues use football-data.co.uk names; keep them in step with the soccer_* keys in SPORTS.
SOCCER_ENABLED = os.environ.get("UP_SOCCER", "1") != "0"
SOCCER_LEAGUES = _list("UP_SOCCER_LEAGUES", "England")

PICKS_DIR = os.environ.get("UP_PICKS_DIR", "picks")
