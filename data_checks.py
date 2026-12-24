"""Checks Robinhood's raw replies before live_grades.py grades them.

live_grades.py is frozen for the scalp trial, so these sit in front of it. A reply that fails counts
as missing data: one retry, then a NO. Nothing here changes a rule or a score.
"""
import datetime as dt
import json
import math

import live_grades as lg

CLOCK_SLACK = dt.timedelta(seconds=30)      # how far ahead of this Mac's clock a quote may be
BAR = dt.timedelta(minutes=5)


def not_graded(problem):
    """The same shape live_grades.grade returns when there's nothing to grade."""
    return dict(price=None, score=0, musts_pass=False, checks=[], entry=None, stop=None, target=None,
                summary=f"Not graded: {problem}", grader="python", data_problem=problem)


def need_vix(v):
    """Without a VIX reading the half-size rule can't be applied, so there's no scalp."""
    unknown = any(n.startswith("VIX change unknown") for n in v.get("notes", []))
    return dict(v, data_problem="no VIX reading for the half-size rule") if unknown and not v.get("data_problem") else v


def _raw_bars(texts):
    """{(symbol, interval): [bar]} as sent, including the filler bars Robinhood marks when nothing traded."""
    out = {}
    for text in texts:
        try:
            rows = json.loads(text)["data"]["results"]
        except (ValueError, KeyError, TypeError):
            continue
        for r in rows or []:
            if r.get("bars"):
                out.setdefault((r["symbol"], r["interval"]), []).extend(r["bars"])
    return out


def _check_prices(name, bars):
    ok = (bars[["open", "high", "low", "close"]] > 0).all(axis=None) and (bars["volume"] >= 0).all() \
        and (bars["high"] >= bars[["open", "close", "low"]].max(axis=1)).all() \
        and (bars["low"] <= bars[["open", "close"]].min(axis=1)).all()
    if not ok:
        raise lg.DataProblem(f"impossible prices in the {name} bars")


def _check_gaps(name, raw, cfg, now):
    """Every 5-minute bar since the first one sent must be there, except the one that just closed."""
    import scanner
    times = {dt.datetime.fromisoformat(b["begins_at"].replace("Z", "+00:00")) for b in raw}
    first, missing = min(times), 0
    day = first.astimezone(now.tzinfo).date()
    while day <= now.date():
        s = scanner.session(day, cfg)
        t, end = s if s else (now, now)
        while t < end and t + 2 * BAR <= now:
            missing += t >= first and t not in times
            t += BAR
        day += dt.timedelta(days=1)
    if missing:
        raise lg.DataProblem(f"{missing} missing {name} bar{'s' if missing > 1 else ''}")


def check(texts, cfg, ticker, lane, now):
    """Raise DataProblem for replies that shouldn't be graded."""
    bars, quotes = lg.parse(texts)
    for t, q in quotes.items():
        if q["time"] and dt.datetime.fromisoformat(q["time"][:19] + "+00:00") > now + CLOCK_SLACK:
            raise lg.DataProblem(f"the {t} quote is dated in the future")
        if any(x is not None and not (math.isfinite(x) and x > 0) for x in (q["last"], q["bid"], q["ask"])):
            raise lg.DataProblem(f"impossible {t} quote")
    for (t, interval), b in bars.items():
        _check_prices(t, b)
    if lane != "scalp":
        return
    q = quotes.get(ticker)
    if q and q["ask"] and q["last"] and abs(q["ask"] / q["last"] - 1) * 100 > cfg["scalp"].get("stale_ask_pct", 0.5):
        raise lg.DataProblem(f"the {ticker} ask {q['ask']:.2f} doesn't fit the last trade {q['last']:.2f}")
    raw = _raw_bars(texts)
    for t in [ticker] + list(cfg["market"]["index_etfs"]):
        b = bars.get((t, "5minute"))
        if b is None:
            raise lg.DataProblem(f"no 5-minute bars for {t}")
        if not b.loc[b.index.date == now.date(), "volume"].sum() > 0:
            raise lg.DataProblem(f"no {t} volume today, so there's no VWAP")
        _check_gaps(t, raw[(t, "5minute")], cfg, now)


def checked_fetch(ticker, lane, fetch=None, clock=None):
    """A fetcher for live_grades.grade that refuses bad replies."""
    def go(calls, cfg):
        import scanner
        texts = (fetch or lg.fetch)(calls, cfg)
        check(texts, cfg, ticker, lane, clock() if clock else dt.datetime.now(scanner.CT))
        return texts
    return go
