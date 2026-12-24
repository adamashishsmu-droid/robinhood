"""Grades a catalyst swing (lane 2) on Robinhood data, with every number worked out in Python.

An agent only makes the read-only calls, as in live_grades.py. Whether a catalyst is real, the earnings date and
the tone of the news come from the news agent; agents.add_up adds those. RULES.md has the rules in words.
Share sales are looked up at the SEC. Missing or old data, or no filing list, is a "data_problem", and that is a NO.
"""
import datetime as dt
import json
import logging

import numpy as np

import data_checks
import live_grades as lg
import rules
import swing

log = logging.getLogger("scanner")
FILINGS = "get_sec_filing_index"
CHECKS = {"SMA": "MUST", "ADX": "MUST", "Offering": "MUST", "Market": "GRADE", "RSI": "GRADE",
          "Support": "GRADE", "OBV": "GRADE", "Strength": "GRADE"}
# A prospectus on one of these forms usually means shares are being sold. Banks file 424B2 for notes nearly every
# day, and a shelf (S-3) only allows a later sale, so the others are a note to read, not a NO. The form alone can't
# tell shares from bonds, so a company's bond sale is a NO too.
SALE = ("424B1", "424B4", "424B5", "424B7")
MAYBE = ("S-1", "S-3", "S-3ASR", "F-1", "F-3", "F-3ASR", "424B3", "424B2", "FWP")      # most telling first


def plan(cfg, ticker, now):
    """The data calls for one grade: [(tool, arguments)]."""
    utc = lambda t: t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    day, idx = now.date(), list(cfg["market"]["index_etfs"])
    bars = lambda t, interval, start: (lg.HISTORICALS, dict(symbols=[t], interval=interval, start_time=start))
    back = utc(lg._sessions_back(cfg, day, 1))
    return ([(lg.QUOTES, dict(symbols=list(dict.fromkeys([ticker, "QQQ"] + idx))))]
            + [bars(ticker, "day", (day - dt.timedelta(days=370)).isoformat()),
               bars("QQQ", "day", (day - dt.timedelta(days=70)).isoformat()),
               bars(ticker, "5minute", utc(dt.datetime.combine(day, dt.time(8, 30), tzinfo=now.tzinfo)))]
            + [bars(t, "5minute", back) for t in idx]
            + [(FILINGS, dict(symbol=ticker))])


def fetch(calls, cfg):
    """Make the calls through a locked-down agent. Returns the raw reply texts."""
    import agents
    listed = "\n".join(f"{i}) {tool} {json.dumps(args)}" for i, (tool, args) in enumerate(calls, 1))
    prompt = ("Make exactly these tool calls, all at once, with exactly these arguments. Don't analyze anything. "
              f'Then reply {{"done": true}}.\n{listed}')
    a = cfg.get("agents", {})
    _, got = agents.call_claude(prompt, [agents.RH + t for t in (lg.HISTORICALS, lg.QUOTES, FILINGS)],
                                a.get("news_model", "haiku"), a.get("fetch_timeout_seconds", 90))
    return [r["text"] for r in got if r["ok"]]


def company_number(texts, ticker):
    """The company's SEC number (CIK), from Robinhood's list of its filings."""
    for text in texts:
        try:
            d = json.loads(text)["data"]
            if d["symbol"] == ticker:
                return int(d["filings"][0]["cik"])
        except (ValueError, KeyError, TypeError, IndexError):
            continue
    raise lg.DataProblem(f"no SEC company number for {ticker}")


def filings(ticker, company, since):
    """[(form, date filed)] from the SEC itself. Robinhood's list left out IBM's Dec 21, 2026 shelf filing."""
    import data
    try:
        rows = data.sec_filings(ticker, company, since)
    except Exception as e:
        raise lg.DataProblem(f"the SEC filing list for {ticker} can't be read ({type(e).__name__})")
    return [(form.upper().split("/")[0].strip(), day) for form, day in rows]


def sale_window(cfg, today):
    """The first day of the share-sale check: offering_days trading days back, so a long weekend doesn't use it up."""
    import scanner
    day, left = today, cfg["catalyst"]["offering_days"]
    while left:
        day -= dt.timedelta(days=1)
        left -= bool(scanner.session(day, cfg))
    return day


def check_days(name, d, cfg, today):
    """The last 21 daily bars must be the last 21 trading days, today included."""
    import scanner
    want, day = [], today
    while len(want) < 21:
        if scanner.session(day, cfg):
            want.append(day)
        day -= dt.timedelta(days=1)
    gone = sorted(set(want) - {t.date() for t in d.index[-21:]})
    if gone:
        raise lg.DataProblem(f"no {name} daily bar for {gone[-1]}")


def with_price(d, last):
    """Daily bars whose last row (today) ends at the live price."""
    d, today = d.copy(), d.index[-1]
    d.loc[today, "close"] = last
    d.loc[today, "high"], d.loc[today, "low"] = max(d["high"].iloc[-1], last), min(d["low"].iloc[-1], last)
    return d


def support_below(d, s):
    """The nearest support at or under the price: the 20 or 50 SMA, or a low of the last 20 finished days that is
    under the day before and not above the day after."""
    low = d["low"].iloc[-22:-1].to_numpy()
    levels = [low[i] for i in range(1, len(low) - 1) if low[i] < low[i - 1] and low[i] <= low[i + 1]]
    under = [float(x) for x in levels + [s["sma20"], s["sma50"]] if x <= s["price"]]
    return max(under) if under else None


def up_run(close):
    """How many finished days in a row closed higher, counting back from yesterday."""
    n = 0
    for up in (close.iloc[:-1].diff() > 0).to_numpy()[::-1]:
        if not up:
            break
        n += 1
    return n


def by_form(filed, forms, since):
    """One line per form, with the newest date. A bank can file hundreds of note prospectuses in three days."""
    days = {}
    for form, day in filed:
        if form in forms and day >= since:
            days.setdefault(form, []).append(day)
    return [f"{form} filed {max(d)}" + (f" and {len(d) - 1} more" if len(d) > 1 else "") for form, d in sorted(days.items(), key=lambda x: forms.index(x[0]))]


def grade_bars(d, q, market, filed, cfg, today):
    """(price, musts, grades, entry, stop, target, notes). d and q are the stock's and QQQ's daily bars, today last."""
    c = cfg["catalyst"]
    if len(d) < 70 or len(q) < 21:
        raise lg.DataProblem("not enough daily history")
    check_days("stock", d, cfg, today)
    check_days("QQQ", q, cfg, today)
    s, close = swing.daily_stats(d), d["close"]
    price = s["price"]
    entry = round(price + c["entry_cushion"], 2)
    stop = float(np.floor(round((entry - c["stop_atr"] * s["atr"]) * 100, 6)) / 100)
    target = round(entry + c["target_r"] * (entry - stop), 2)
    since = sale_window(cfg, today)
    sales, maybe = (by_form(filed, forms, since) for forms in (SALE, MAYBE))
    musts = [("SMA", price > s["sma20"] > s["sma50"], f"{price:.2f}, 20 SMA {s['sma20']:.2f}, 50 SMA {s['sma50']:.2f}"),
             ("ADX", s["adx"] >= c["min_adx"], f"daily ADX {s['adx']:.1f}"),
             ("Offering", not sales, ("; ".join(sales) + " (shares, or maybe bonds: read it)") if sales else f"no share-sale prospectus since {since}")]
    near, run = support_below(d, s), up_run(close)
    gap = (entry - near) / s["atr"] if near else None
    move = np.sign(close.diff()).fillna(0) * d["volume"]
    obv = float(move.iloc[-11:-1].sum())                    # what the last 10 finished days added
    pct = lambda x, n: (x["close"].iloc[-1] / x["close"].iloc[-1 - n] - 1) * 100
    lead = {n: (pct(d, n), pct(q, n)) for n in (5, 20)}
    grades = [("Market", market != "risk_off", f"market {market}"),
              ("RSI", c["rsi_low"] <= s["rsi"] <= c["rsi_high"], f"RSI {s['rsi']:.1f}"),
              ("Support", gap is not None and gap <= c["support_atr"] and run < c["max_run"],
               (f"support {near:.2f}, {gap:.1f} ATR below the entry" if near else "no support below the price")
               + f"; {run} higher close{'' if run == 1 else 's'} in a row"),
              ("OBV", obv > 0, f"OBV {obv / 1e6:+.1f}M over 10 days"),
              ("Strength", all(a > b for a, b in lead.values()),
               ", ".join(f"{n} days {a:+.1f}% vs QQQ {b:+.1f}%" for n, (a, b) in lead.items()))]
    return price, musts, grades, entry, stop, target, [f"Read this filing first: {x}" for x in maybe]


def grade_replies(texts, cfg, ticker, now, vix_change, filed):
    """One grade from raw replies. Raises DataProblem when something is missing or old."""
    idx = list(cfg["market"]["index_etfs"])
    data_checks.check(texts, cfg, ticker, "catalyst", now)
    bars, quotes = lg.parse(texts)
    raw = data_checks._raw_bars(texts)
    if vix_change is None:
        raise lg.DataProblem("no VIX reading for the half-size rule")
    last = {t: lg._quote(quotes, t, now)["last"] for t in dict.fromkeys([ticker, "QQQ"] + idx)}
    book = lg._quote(quotes, ticker, now, need_book=True)
    if abs(book["ask"] / last[ticker] - 1) * 100 > cfg["catalyst"]["stale_quote_pct"]:
        raise lg.DataProblem(f"the {ticker} last trade {last[ticker]:.2f} doesn't fit the ask {book['ask']:.2f}")
    live = {t: lg._live_window(bars, t, last[t], now) for t in idx}
    lg._live_window(bars, ticker, last[ticker], now)         # today's range comes from these, so they must be fresh
    for t in idx + [ticker]:
        b = bars[(t, "5minute")]
        if not b.loc[b.index.date == now.date(), "volume"].sum() > 0:
            raise lg.DataProblem(f"no {t} volume today, so there's no VWAP")
        data_checks._check_gaps(t, raw[(t, "5minute")], cfg, now)
    first = bars[(ticker, "5minute")].index
    if first[first.date == now.date()][0].time() != dt.time(8, 30):
        raise lg.DataProblem(f"the {ticker} bars don't start at the open")     # today's range would be too small
    market, _ = rules.market_state(live, now, cfg)
    daily = {t: with_price(lg._daily(bars, quotes, t, now), last[t]) for t in (ticker, "QQQ")}
    price, musts, grades, entry, stop, target, notes = grade_bars(daily[ticker], daily["QQQ"], market, filed, cfg, now.date())
    spike = vix_change > cfg["market"]["vix_spike_pct"]
    if spike:
        notes.insert(0, f"VIX is up {vix_change:.0f}% today: half size.")
    fails = [n for n, ok, _ in musts if not ok]
    score = 10 - sum(not ok for _, ok, _ in grades)
    return lg._result(price, musts, grades, score, entry, stop, target,
                      f"{score}/10 before the news, market {market}" + (f", failed MUST: {', '.join(fails)}" if fails else ""),
                      market=market, risk_scale=0.5 if spike else 1.0, notes=notes)


def grade(cfg, ticker, now, fetcher=fetch, clock=None):
    """Fetch and grade, with one retry. The clock is read after the data arrives, so ages are real."""
    import data
    clock = clock or (lambda: dt.datetime.now(now.tzinfo))
    problem = ""
    for attempt in (1, 2):
        try:
            _, vix = data.vix_change(today_from=dt.time(8, 30))      # ideas run at 8:40, before scalps need today's
            texts = fetcher(plan(cfg, ticker, now), cfg)
            filed = filings(ticker, company_number(texts, ticker), sale_window(cfg, now.date()))
            return grade_replies(texts, cfg, ticker, clock(), vix, filed)
        except lg.DataProblem as e:
            problem = str(e)
        except Exception as e:                     # the agent call failed, or a reply had an unknown shape
            log.exception("lane 2 grade failed for %s", ticker)
            problem = f"data fetch failed ({type(e).__name__})"
        log.info("grade %s catalyst, try %s: %s", ticker, attempt, problem)
    return data_checks.not_graded(problem)
