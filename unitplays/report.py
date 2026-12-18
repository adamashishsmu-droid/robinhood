"""Write the daily card (markdown) and keep a running CSV log of every play."""

import csv
import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .models import Play
from .sizing import to_american

ET = ZoneInfo("America/New_York")
LOG_FIELDS = [
    "date", "sport", "event_id", "commence", "home", "away", "market", "selection", "point", "bet",
    "book", "decimal_odds", "fair_prob", "ev", "units", "source", "notes", "status", "profit_units",
]


def _short_sport(s: str) -> str:
    return s.split("_", 1)[-1].upper()


def render(plays: list[Play], day: date, errors: list[str], record: dict | None = None) -> str:
    lines = [f"# Unit plays — {day:%A %B %-d, %Y}", ""]
    if record and record["bets"]:
        lines += [
            f"**Season record:** {record['w']}-{record['l']}-{record['p']} · "
            f"{record['profit']:+.2f}u on {record['risked']:.2f}u risked "
            f"(ROI {record['roi']:+.1%})",
            "",
        ]
    if not plays:
        lines += ["**No plays today.** Nothing cleared the edge threshold — passing is a position.", ""]
    else:
        total = sum(p.units for p in plays)
        lines += [
            f"**{len(plays)} plays · {total:.2f}u total risk**",
            "",
            "| # | Units | Bet | Odds | Book | Game | Start (ET) | Fair % | EV | Why |",
            "|---|---|---|---|---|---|---|---|---|---|",
        ]
        for i, p in enumerate(plays, 1):
            game = f"{p.away} @ {p.home}"
            start = p.commence.astimezone(ET).strftime("%a %-I:%M %p")
            lines.append(
                f"| {i} | **{p.units:g}u** | {p.bet_label} ({_short_sport(p.sport)}) | "
                f"{to_american(p.decimal_odds)} ({p.decimal_odds:.2f}) | {p.book} | {game} | {start} | "
                f"{p.fair_prob:.1%} | {p.ev:+.1%} | {'; '.join(p.notes)} |"
            )
        lines.append("")
    lines += [
        "<sub>1u = 1% of bankroll, sized at ¼ Kelly, capped at 3u. Fair % = Shin de-vigged sharp price."
        " Model notes come from nba_api / sports-betting and can only confirm, halve or veto a play. Lines move — only bet if the price is still at"
        " least as good as listed. Not financial advice; bet only what you can afford to lose.</sub>",
    ]
    if errors:
        lines += ["", "<details><summary>Run warnings</summary>", ""]
        lines += [f"- {e}" for e in errors] + ["", "</details>"]
    return "\n".join(lines) + "\n"


def read_log(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path, newline="") as f:
        return list(csv.DictReader(f))


def write_log(path: str, rows: list[dict]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LOG_FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def append_plays(rows: list[dict], plays: list[Play], day: date) -> list[dict]:
    seen = {(r["event_id"], r["market"], r["selection"], r["point"]) for r in rows}
    for p in plays:
        row = p.to_row()
        row.update(date=day.isoformat(), status="pending", profit_units="")
        row["point"] = "" if p.point is None else str(p.point)
        key = (row["event_id"], row["market"], row["selection"], row["point"])
        if key not in seen:
            rows.append(row)
            seen.add(key)
    return rows


def record(rows: list[dict]) -> dict:
    done = [r for r in rows if r["status"] in ("win", "loss", "push")]
    w = sum(r["status"] == "win" for r in done)
    l = sum(r["status"] == "loss" for r in done)
    p = sum(r["status"] == "push" for r in done)
    profit = sum(float(r["profit_units"] or 0) for r in done)
    risked = sum(float(r["units"]) for r in done)
    return {"bets": len(done), "w": w, "l": l, "p": p, "profit": profit, "risked": risked,
            "roi": profit / risked if risked else 0.0}


def now_et() -> datetime:
    return datetime.now(ET)
