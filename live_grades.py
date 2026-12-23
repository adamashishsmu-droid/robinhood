"""Grades a scalp or pullback on Robinhood data, with every check, score and stop done in Python.

A small Claude agent only makes the read-only data calls. The numbers are read from Robinhood's
raw replies, so no model ever copies, rounds or judges one. Scalps are graded by rules.grade (the
same function the backtest uses) and pullbacks by swing.pullback_checks.

Missing or old data is never graded: the result carries "data_problem" and the verdict is NO.
"""
import datetime as dt
import json
import logging
import math

import pandas as pd

import rules
import swing

log = logging.getLogger("scanner")
CT = "America/Chicago"
WINDOW = 150                 # 5-minute bars each check sees, the same as scalp_backtest.py
MAX_BAR_AGE = 15             # minutes since the newest bar began (a finished one is at least 5)
MAX_QUOTE_AGE = 2            # minutes
HISTORICALS, QUOTES = "get_equity_historicals", "get_equity_quotes"


class DataProblem(Exception):
    pass


# ---------- fetching ----------
def _sessions_back(cfg, day, bars_needed):
    """Open time of the earliest session needed to have bars_needed finished bars before `day`."""
    import scanner
    n, d = 0, day
    while True:
        d -= dt.timedelta(days=1)
        s = scanner.session(d, cfg)
        if s:
            n += int((s[1] - s[0]).total_seconds() // 300)
            if n >= bars_needed:
                return s[0]


def plan(cfg, ticker, lane, now, sector=None):
    """The data calls for one grade: [(tool, arguments)]. One stock per bar request keeps replies small."""
    utc = lambda t: t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    idx = list(cfg["market"]["index_etfs"])
    names = list(dict.fromkeys([ticker] + idx + ([sector] if sector else [])))
    bars = lambda t, interval, start: (HISTORICALS, dict(symbols=[t], interval=interval, start_time=start))
    calls = [(QUOTES, dict(symbols=names))]
    if lane == "scalp":
        calls.append(bars(ticker, "5minute", utc(_sessions_back(cfg, now.date(), WINDOW))))
        calls += [bars(t, "5minute", utc(_sessions_back(cfg, now.date(), 1))) for t in idx if t != ticker]
    else:
        today = utc(dt.datetime.combine(now.date(), dt.time(8, 30), tzinfo=now.tzinfo))
        calls += [bars(t, "day", (now.date() - dt.timedelta(days=370 if t == ticker else 70)).isoformat()) for t in names]
        calls.append(bars(ticker, "5minute", today))
    return calls


def fetch(calls, cfg):
    """Make the calls through a locked-down agent. Returns the raw reply texts."""
    import agents
    listed = "\n".join(f"{i}) {tool} {json.dumps(args)}" for i, (tool, args) in enumerate(calls, 1))
    prompt = ("Make exactly these tool calls, all at once, with exactly these arguments. Don't analyze anything. "
              f'Then reply {{"done": true}}.\n{listed}')
    _, results = agents.call_claude(prompt, [agents.RH + HISTORICALS, agents.RH + QUOTES],
                                    cfg.get("agents", {}).get("news_model", "haiku"),
                                    cfg.get("agents", {}).get("fetch_timeout_seconds", 90))
    return [r["text"] for r in results if r["ok"]]


def parse(texts):
    """({(symbol, interval): bars}, {symbol: quote}) from raw Robinhood replies."""
    bars, quotes = {}, {}
    for text in texts:
        try:
            rows = json.loads(text)["data"]["results"]
        except (ValueError, KeyError, TypeError):
            continue
        for r in rows or []:
            if r.get("bars"):
                real = [b for b in r["bars"] if not b.get("interpolated")]
                if not real:
                    continue
                t = pd.to_datetime([b["begins_at"] for b in real], utc=True)
                idx = (pd.DatetimeIndex(t.date).tz_localize(CT) if r["interval"] == "day" else t.tz_convert(CT))
                d = pd.DataFrame({c: [float(b[c + "_price"]) for b in real] for c in ("open", "high", "low", "close")},
                                 index=idx)
                d["volume"] = [float(b["volume"]) for b in real]
                d = d.sort_index()
                bars[(r["symbol"], r["interval"])] = d[~d.index.duplicated(keep="last")]
            elif r.get("quote"):
                q = r["quote"]
                num = lambda k: float(q.get(k) or 0) or None
                quotes[r["symbol"]] = dict(last=num("last_trade_price"), bid=num("bid_price"), ask=num("ask_price"),
                                           time=q.get("venue_bid_time"), active=q.get("state") == "active")
    return bars, quotes


# ---------- checks on the data itself ----------
def _quote(quotes, t, now, need_book=False):
    q = quotes.get(t)
    if not q or not q["last"]:
        raise DataProblem(f"no quote for {t}")
    if not q["active"]:
        raise DataProblem(f"{t} isn't trading right now")
    if need_book and not (q["bid"] and q["ask"] and q["ask"] >= q["bid"]):
        raise DataProblem(f"no usable bid/ask for {t}")
    age = (now - pd.Timestamp(q["time"])).total_seconds() / 60 if q["time"] else math.inf
    if age > MAX_QUOTE_AGE:
        raise DataProblem(f"the {t} quote is {age:.0f} minutes old" if age < math.inf else f"the {t} quote has no time")
    return q


def _live_window(bars, t, last, now):
    """The finished bars, plus one empty bar holding the current price (it adds no volume)."""
    b = bars.get((t, "5minute"))
    if b is None:
        raise DataProblem(f"no 5-minute bars for {t}")
    done = rules.completed(b, now).iloc[-WINDOW:]
    age = (now - done.index[-1]).total_seconds() / 60 if len(done) else math.inf
    if age > MAX_BAR_AGE:
        raise DataProblem(f"the newest {t} bar started {age:.0f} minutes ago" if age < math.inf else f"no finished bars for {t}")
    tip = pd.DataFrame(dict(open=last, high=last, low=last, close=last, volume=0.0),
                       index=[pd.Timestamp(now).floor("5min")])
    return pd.concat([done, tip])


# ---------- grading ----------
def _result(price, musts, grades, score, entry, stop, target, summary, **extra):
    checks = [dict(name=n, kind=k, value=d, **{"pass": bool(ok)}) for k, rows in (("MUST", musts), ("GRADE", grades))
              for n, ok, d in rows]
    return dict(price=price, score=score, musts_pass=all(c["pass"] for c in checks if c["kind"] == "MUST"),
                checks=checks, entry=entry, stop=stop, target=target, summary=summary, grader="python", **extra)


def entry_window(now, cfg):
    """(ok, detail): inside the scalp entry window and not just before a listed release."""
    import scanner
    w = scanner.windows(now, cfg)
    if not w:
        return False, "market closed today"
    release = scanner.in_event_quiet(now, cfg)
    if release:
        return False, f"release at {release[11:]} CT"
    span = f"{scanner.clock(w['first_entry'])}-{scanner.clock(w['last_entry'])}"
    return w["first_entry"] <= now <= w["last_entry"] + dt.timedelta(minutes=5), f"entries {span} CT"


def grade_scalp(bars, quotes, cfg, ticker, now, vix_change=None):
    side = "inverse" if ticker in cfg["tickers"]["inverse"] else "bull"
    q = _quote(quotes, ticker, now, need_book=True)
    b = _live_window(bars, ticker, q["last"], now)
    index_bars = {t: _live_window(bars, t, _quote(quotes, t, now)["last"], now) for t in cfg["market"]["index_etfs"]}
    mkt, _ = rules.market_state(index_bars, now, cfg)
    spike = vix_change is not None and vix_change > cfg["market"]["vix_spike_pct"]
    scale = 0.5 if spike else 1.0
    r = rules.grade(ticker, side, b, now, cfg, q["bid"], q["ask"], mkt, scale)
    if any(n == "data" for n, _, _ in r.musts):
        raise DataProblem(f"not enough bars for {ticker}")
    notes = [w for w in r.warnings if "reference only" not in w and "Yahoo" not in w]
    if vix_change is None:
        notes.append("VIX change unknown: check the half-size rule yourself.")
    elif spike:
        notes.append(f"VIX is up {vix_change:.0f}% today: half size.")
    k = r.ticket or {}
    vwap = r.stats["vwap"]
    if k and (k["entry"] / vwap - 1) * 100 > cfg["scalp"]["max_pct_above_vwap"]:
        notes.append(f"The entry is more than {cfg['scalp']['max_pct_above_vwap']:g}% above VWAP: don't chase.")
    musts = r.musts + [("Entry window", *entry_window(now, cfg))]
    fails = [n for n, ok, _ in musts if not ok]
    return _result(r.price, musts, r.grades, r.score, k.get("entry"), k.get("stop"), k.get("target"),
                   f"{r.score}/10, market {mkt}" + (f", failed MUST: {', '.join(fails)}" if fails else ", every MUST passed"),
                   market=mkt, risk_scale=scale, notes=notes, quote=dict(bid=q["bid"], ask=q["ask"], time=q["time"]))


def _daily(bars, quotes, t, now):
    """Finished daily bars, with today's bar built from today's prices when Robinhood hasn't closed it."""
    d = bars.get((t, "day"))
    if d is None:
        raise DataProblem(f"no daily bars for {t}")
    if d.index[-1].date() >= now.date():
        return d
    if (now.date() - d.index[-1].date()).days > 5:
        raise DataProblem(f"the newest {t} daily bar is from {d.index[-1].date()}")
    last = _quote(quotes, t, now)["last"]
    m = bars.get((t, "5minute"))
    m = m[m.index.date == now.date()] if m is not None else None
    some = m is not None and len(m)
    row = dict(open=m["open"].iloc[0] if some else last, high=max(m["high"].max(), last) if some else last,
               low=min(m["low"].min(), last) if some else last, close=last, volume=m["volume"].sum() if some else 0.0)
    return pd.concat([d, pd.DataFrame(row, index=[pd.Timestamp(now.date()).tz_localize(CT)])])


def grade_pullback(bars, quotes, cfg, ticker, now, sector=None, vix=None, earnings_date=None):
    q = _quote(quotes, ticker, now)
    d = _daily(bars, quotes, ticker, now)
    above = lambda t: swing.above_sma20(_daily(bars, quotes, t, now))
    if vix is None:
        raise DataProblem("no VIX level")
    market_ok = all(above(t) for t in cfg["market"]["index_etfs"]) and vix < cfg["pullback"]["vix_max"]
    r = swing.pullback_checks(ticker, d, cfg, earnings_date=earnings_date, market_ok=market_ok,
                              sector_ok=above(sector) if sector else None, today=now.date())
    if any(n == "data" for n, _, _ in r.musts):
        raise DataProblem(f"not enough history for {ticker}")
    fails = [n for n, ok, _ in r.musts if not ok]
    notes = list(r.warnings) + ([] if sector else ["Sector unknown: that grade wasn't scored."])
    return _result(r.price, r.musts, r.grades, r.score, r.stats["entry"], r.stats["stop"], round(r.stats["swing_high"], 2),
                   f"{r.score}/10" + (f", failed MUST: {', '.join(fails)}" if fails else ", every MUST passed"),
                   notes=notes, quote=dict(bid=q["bid"], ask=q["ask"], time=q["time"]))


def grade(cfg, ticker, lane, now, fetcher=fetch, clock=None):
    """Fetch and grade, with one retry. The clock is read after the data arrives, so ages are real."""
    import data
    clock = clock or (lambda: dt.datetime.now(now.tzinfo))
    vix, vix_change = data.vix_change()
    sector = data.sector_etf(ticker) if lane == "pullback" else None
    earnings = data.next_earnings(ticker) if lane == "pullback" else None
    problem = ""
    for attempt in (1, 2):
        try:
            bars, quotes = parse(fetcher(plan(cfg, ticker, lane, now, sector), cfg))
            if lane == "scalp":
                return grade_scalp(bars, quotes, cfg, ticker, clock(), vix_change)
            return grade_pullback(bars, quotes, cfg, ticker, clock(), sector, vix, earnings)
        except DataProblem as e:
            problem = str(e)
        except Exception as e:                     # the agent call failed or timed out
            log.exception("data fetch failed for %s", ticker)
            problem = f"data fetch failed ({type(e).__name__})"
        log.info("grade %s %s, try %s: %s", ticker, lane, attempt, problem)
    return dict(price=None, score=0, musts_pass=False, checks=[], entry=None, stop=None, target=None,
                summary=f"Not graded: {problem}", grader="python", data_problem=problem)
