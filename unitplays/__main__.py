"""Run the daily card:  python -m unitplays"""

import os
import sys
import traceback

from . import config, grading, market_edges, nba_model, odds_api, report, soccer_model
from .models import Play


def pick_card(plays: list[Play]) -> list[Play]:
    """One play per game (the best one), strongest edges first, capped at MAX_PLAYS."""
    best: dict[str, Play] = {}
    for p in plays:
        cur = best.get(p.event_id)
        if cur is None or p.ev * p.units > cur.ev * cur.units:
            best[p.event_id] = p
    return sorted(best.values(), key=lambda p: (p.ev, p.units), reverse=True)[: config.MAX_PLAYS]


def main() -> int:
    errors: list[str] = []
    log_path = os.path.join(config.PICKS_DIR, "log.csv")
    rows = report.read_log(log_path)
    have_key = bool(os.environ.get("ODDS_API_KEY"))

    if have_key and rows:
        n = grading.grade(rows, odds_api.fetch_scores)
        print(f"graded {n} pending plays")

    plays: list[Play] = []
    if not have_key:
        errors.append("ODDS_API_KEY not set — skipped the sharp-vs-soft scan (main source of plays).")
    else:
        for sport in config.SPORTS:
            try:
                events = odds_api.fetch_odds(sport)
                found = market_edges.find_plays(sport, events)
                print(f"{sport}: {len(events)} events, {len(found)} candidate plays")
                plays += found
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{sport}: odds fetch failed ({exc})")

    if any(p.sport == "basketball_nba" for p in plays):
        try:
            plays = nba_model.apply(plays, nba_model.fetch_ratings())
        except Exception as exc:  # noqa: BLE001
            errors.append(f"nba_api ratings unavailable ({exc}); NBA plays are market-only")

    if config.SOCCER_ENABLED and any(p.sport.startswith("soccer_") for p in plays):
        try:
            plays = soccer_model.apply(plays, soccer_model.fetch_model_probs())
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            errors.append(f"sports-betting soccer model unavailable ({exc}); soccer plays are market-only")

    card = pick_card(plays)
    today = report.now_et().date()
    # A re-run on the same day rebuilds today's card instead of stacking onto it.
    rows = [r for r in rows if not (r["date"] == today.isoformat() and r["status"] == "pending")]
    rows = report.append_plays(rows, card, today)
    report.write_log(log_path, rows)
    md = report.render(card, today, errors, report.record(rows))
    os.makedirs(config.PICKS_DIR, exist_ok=True)
    for name in (f"{today.isoformat()}.md", "latest.md"):
        with open(os.path.join(config.PICKS_DIR, name), "w") as f:
            f.write(md)
    print(md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
