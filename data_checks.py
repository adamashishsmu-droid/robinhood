"""Checks Robinhood's raw replies before live_grades.py grades them.

live_grades.py is frozen for the scalp trial, so these sit in front of it. A reply that fails counts
as missing data: one retry, then a NO. Nothing here changes a rule or a score.
"""
import datetime as dt
import json
import math

import numpy as np
import pandas as pd

import live_grades as lg
import market_data
import rules

CLOCK_SLACK = dt.timedelta(seconds=30)      # how far ahead of this Mac's clock a quote may be
BAR = dt.timedelta(minutes=5)
# each time a quote carries, and how many minutes old it may be. A thin ETF can go a while between trades.
STAMPS = (("venue_bid_time", "quote", lg.MAX_QUOTE_AGE), ("venue_ask_time", "ask", lg.MAX_QUOTE_AGE),
          ("venue_last_trade_time", "last trade", lg.MAX_BAR_AGE))


def not_graded(problem):
    """The same shape live_grades.grade returns when there's nothing to grade."""
    return dict(price=None, score=0, musts_pass=False, checks=[], entry=None, stop=None, target=None,
                summary=f"Not graded: {problem}", grader="python", data_problem=problem)


def need_vix(v):
    """Without a VIX reading the half-size rule can't be applied, so there's no scalp."""
    unknown = any(n.startswith("VIX change unknown") for n in v.get("notes", []))
    return dict(v, data_problem="no VIX reading for the half-size rule") if unknown and not v.get("data_problem") else v


def _when(text, what):
    """A time that carries its own offset. One without can't be compared with the clock, so it's no time at all."""
    try:
        t = pd.Timestamp(text)
    except (TypeError, ValueError):
        t = pd.NaT
    if t is pd.NaT or t.tzinfo is None:
        raise lg.DataProblem(f"{what} has no usable time")
    return t


def _results(texts):
    for text in texts:
        try:
            yield from json.loads(text)["data"]["results"] or []
        except (ValueError, KeyError, TypeError):
            continue


def _raw_bars(texts):
    """{(symbol, interval): [bar]} as sent, including the filler bars Robinhood marks when nothing traded."""
    out = {}
    for r in _results(texts):
        if r.get("bars"):
            out.setdefault((r["symbol"], r["interval"]), []).extend(r["bars"])
    return out


def _check_prices(name, bars):
    ok = np.isfinite(bars.to_numpy()).all() and (bars[["open", "high", "low", "close"]] > 0).all(axis=None) \
        and (bars["volume"] >= 0).all() \
        and (bars["high"] >= bars[["open", "close", "low"]].max(axis=1)).all() \
        and (bars["low"] <= bars[["open", "close"]].min(axis=1)).all()
    if not ok:
        raise lg.DataProblem(f"impossible prices in the {name} bars")


def _check_times(name, raw, interval, now):
    """No bar from the future, and no two answers for the same finished bar that disagree."""
    seen = {}
    for b in raw:
        t = _when(b.get("begins_at"), f"a {name} bar")
        if t > now + CLOCK_SLACK:
            raise lg.DataProblem(f"a {name} bar is dated in the future")
        if interval == "5minute" and t + BAR > now:
            continue                                       # still forming: never graded
        same = tuple(float(b[k]) for k in ("open_price", "high_price", "low_price", "close_price", "volume"))
        if seen.setdefault(t, same) != same:
            raise lg.DataProblem(f"two different answers for one {name} bar")


def _check_gaps(name, raw, cfg, now):
    """Every finished 5-minute bar since the first one sent must be there, and they must reach back to today's open."""
    import scanner
    times = {_when(b["begins_at"], f"a {name} bar") for b in raw}
    first, missing = min(times), 0
    today = scanner.session(now.date(), cfg)
    if today and first > today[0]:
        raise lg.DataProblem(f"the {name} bars don't start at the open")
    day = first.astimezone(now.tzinfo).date()
    while day <= now.date():
        s = scanner.session(day, cfg)
        t, end = s if s else (now, now)
        while t < end and t + BAR <= now:
            missing += t >= first and t not in times
            t += BAR
        day += dt.timedelta(days=1)
    if missing:
        raise lg.DataProblem(f"{missing} missing {name} bar{'s' if missing > 1 else ''}")


def check_today(t, bars, raw, cfg, now):
    """Today's finished bars for one stock: all there, and with volume (without it there's no VWAP)."""
    b = bars.get((t, "5minute"))
    if b is None:
        raise lg.DataProblem(f"no 5-minute bars for {t}")
    done = rules.completed(b, now)
    if not done.loc[done.index.date == now.date(), "volume"].sum() > 0:
        raise lg.DataProblem(f"no {t} volume today, so there's no VWAP")
    _check_gaps(t, raw[(t, "5minute")], cfg, now)


def _check_quotes(texts, now):
    seen = {}
    for r in _results(texts):
        q, t = r.get("quote"), r.get("symbol")
        if not q:
            continue
        for key, what, limit in STAMPS:
            if key in q or key == "venue_bid_time":
                at = _when(q.get(key), f"the {t} {what}")
                if at > now + CLOCK_SLACK:
                    raise lg.DataProblem(f"the {t} {what} is dated in the future")
                if now - at > dt.timedelta(minutes=limit):
                    raise lg.DataProblem(f"the {t} {what} is {(now - at).total_seconds() / 60:.0f} minutes old")
        same = tuple(float(q.get(k) or 0) for k in ("last_trade_price", "bid_price", "ask_price"))
        if not all(math.isfinite(x) and x >= 0 for x in same):
            raise lg.DataProblem(f"impossible {t} quote")
        if seen.setdefault(t, same) != same:
            raise lg.DataProblem(f"two different quotes for {t}")


def check(texts, cfg, ticker, lane, now):
    """Raise DataProblem for replies that shouldn't be graded."""
    _check_quotes(texts, now)
    raw = _raw_bars(texts)
    for (t, interval), rows in raw.items():
        _check_times(t, rows, interval, now)
    bars, quotes = lg.parse(texts)
    for (t, interval), b in bars.items():
        _check_prices(t, b)
    if lane != "scalp":
        return
    q = quotes.get(ticker)
    if q and q["ask"] and q["last"] and abs(q["ask"] / q["last"] - 1) * 100 > cfg["scalp"].get("stale_ask_pct", 0.5):
        raise lg.DataProblem(f"the {ticker} ask {q['ask']:.2f} doesn't fit the last trade {q['last']:.2f}")
    for t in [ticker] + list(cfg["market"]["index_etfs"]):
        check_today(t, bars, raw, cfg, now)


def source(texts, ticker, now):
    """Where a grade's numbers came from: when they were fetched and the newest finished bar."""
    b = lg.parse(texts)[0].get((ticker, "5minute"))
    done = rules.completed(b, now) if b is not None else []
    return dict(fetched_at=now.isoformat(), last_bar=done.index[-1].isoformat() if len(done) else None)


def check_asked(calls, texts):
    """Refuse an answer about a stock or bar size that wasn't asked for."""
    asked = {(s, args.get("interval")) for _, args in calls for s in args["symbols"]}
    for r in _results(texts):
        if (r.get("symbol"), r.get("interval") if r.get("bars") else None) not in asked and (r.get("bars") or r.get("quote")):
            raise lg.DataProblem(f"an answer for {r.get('symbol')} that wasn't asked for")


def checked_fetch(ticker, lane, fetch=None, clock=None):
    """A fetcher for live_grades.grade that refuses bad replies. What it accepted last is in its `source`."""
    def go(calls, cfg):
        import scanner
        texts = fetch(calls, cfg) if fetch else market_data.timed(lg.fetch, ticker, lane)(calls, cfg)
        check_asked(calls, texts)
        now = clock() if clock else dt.datetime.now(scanner.CT)
        check(texts, cfg, ticker, lane, now)
        go.source = source(texts, ticker, now)
        return texts
    go.source = None
    return go
