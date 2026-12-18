"""Minimal client for The Odds API v4 (https://the-odds-api.com). Needs ODDS_API_KEY."""

import json
import os
import urllib.parse
import urllib.request

from . import config

BASE = "https://api.the-odds-api.com/v4"


def _get(path: str, **params) -> object:
    key = os.environ.get("ODDS_API_KEY")
    if not key:
        raise RuntimeError("ODDS_API_KEY is not set")
    params["apiKey"] = key
    url = f"{BASE}{path}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 (fixed https host)
        remaining = resp.headers.get("x-requests-remaining")
        if remaining is not None:
            print(f"  odds-api credits remaining: {remaining}")
        return json.load(resp)


def fetch_odds(sport: str) -> list[dict]:
    books = [config.SHARP_BOOK, *[b for b in config.SOFT_BOOKS if b != config.SHARP_BOOK]][:10]
    return _get(
        f"/sports/{sport}/odds",
        bookmakers=",".join(books),
        markets=",".join(config.SOCCER_MARKETS if sport.startswith("soccer_") else config.MARKETS),
        oddsFormat="decimal",
        dateFormat="iso",
    )


def fetch_scores(sport: str, days_from: int = 3) -> list[dict]:
    return _get(f"/sports/{sport}/scores", daysFrom=days_from, dateFormat="iso")
