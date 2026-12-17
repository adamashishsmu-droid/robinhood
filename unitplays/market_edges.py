"""Core engine: de-vig the sharp book with Shin, then find soft-book prices that beat it."""

from datetime import datetime, timedelta, timezone

from . import config
from .devig import fair_probabilities
from .models import Play
from .sizing import expected_value, units


def parse_time(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _market(book: dict, key: str) -> dict | None:
    return next((m for m in book.get("markets", []) if m["key"] == key), None)


def find_plays(sport: str, events: list[dict], now: datetime | None = None) -> list[Play]:
    now = now or datetime.now(timezone.utc)
    horizon = now + timedelta(hours=config.WINDOW_HOURS)
    plays: list[Play] = []
    for ev in events:
        start = parse_time(ev["commence_time"])
        if not (now < start <= horizon):
            continue
        books = {b["key"]: b for b in ev.get("bookmakers", [])}
        sharp = books.get(config.SHARP_BOOK)
        if not sharp:
            continue
        for mkey in config.MARKETS:
            sm = _market(sharp, mkey)
            if not sm or len(sm["outcomes"]) < 2:
                continue
            try:
                probs = fair_probabilities([o["price"] for o in sm["outcomes"]])
            except ValueError:
                continue
            fair = {(o["name"], o.get("point")): p for o, p in zip(sm["outcomes"], probs)}
            best: dict[tuple, Play] = {}
            for bkey, book in books.items():
                if bkey == config.SHARP_BOOK or bkey not in config.SOFT_BOOKS:
                    continue
                m = _market(book, mkey)
                if not m:
                    continue
                for o in m["outcomes"]:
                    k = (o["name"], o.get("point"))
                    if k not in fair:  # different line than the sharp book: not comparable
                        continue
                    price = float(o["price"])
                    p = fair[k]
                    ev_ = expected_value(p, price)
                    if ev_ < config.MIN_EV or price > config.MAX_DECIMAL_ODDS:
                        continue
                    u = units(p, price)
                    if u <= 0:
                        continue
                    play = Play(
                        sport=sport, event_id=ev["id"], commence=start,
                        home=ev["home_team"], away=ev["away_team"], market=mkey,
                        selection=o["name"], point=o.get("point"), book=book.get("title", bkey),
                        decimal_odds=price, fair_prob=p, ev=ev_, units=u, source="shin-vs-sharp",
                        notes=[f"{config.SHARP_BOOK} fair {p:.1%}"],
                    )
                    if k not in best or play.ev > best[k].ev:
                        best[k] = play
            plays.extend(best.values())
    return plays
