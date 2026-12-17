"""Settle pending plays in the log using The Odds API scores endpoint."""


def settle(row: dict, game: dict) -> tuple[str, float] | None:
    if not game.get("completed") or not game.get("scores"):
        return None
    s = {x["name"]: float(x["score"]) for x in game["scores"]}
    home, away = game["home_team"], game["away_team"]
    if home not in s or away not in s:
        return None
    sel, market = row["selection"], row["market"]
    point = float(row["point"]) if row.get("point") not in (None, "") else 0.0
    if market == "totals":
        diff = (s[home] + s[away] - point) * (1 if sel == "Over" else -1)
    elif sel == "Draw":
        diff = 1.0 if s[home] == s[away] else -1.0
    else:
        other = away if sel == home else home
        diff = s[sel] + (point if market == "spreads" else 0.0) - s[other]
    units, odds = float(row["units"]), float(row["decimal_odds"])
    if diff > 0:
        return "win", round(units * (odds - 1), 3)
    if diff < 0:
        return "loss", -units
    return "push", 0.0


def grade(rows: list[dict], fetch_scores) -> int:
    """fetch_scores(sport) -> list of score dicts. Returns number of plays settled."""
    pending = [r for r in rows if r["status"] == "pending" and r["market"] != "soccer_1x2"]
    settled = 0
    for sport in sorted({r["sport"] for r in pending}):
        try:
            games = {g["id"]: g for g in fetch_scores(sport)}
        except Exception as exc:  # noqa: BLE001
            print(f"  could not fetch scores for {sport}: {exc}")
            continue
        for r in pending:
            if r["sport"] == sport and r["event_id"] in games:
                res = settle(r, games[r["event_id"]])
                if res:
                    r["status"], r["profit_units"] = res[0], f"{res[1]:.3f}"
                    settled += 1
    return settled
