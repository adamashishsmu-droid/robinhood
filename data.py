"""Free market data from Yahoo Finance (via yfinance). No account or API key needed.

Yahoo's data is unofficial: it can lag a few seconds, occasionally miss a bar, or
rate-limit heavy use. Quotes (bid/ask) are only fetched for tickers that already
pass the chart checks, to keep requests low.
"""
import datetime as dt
import json
import logging
import math
import os
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

import settings

CT = ZoneInfo("America/Chicago")
log = logging.getLogger("scanner")


def _raise_file_limit(want=4096):
    """Background (launchd) programs start with a 256 open-file limit; raise it."""
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        target = want if hard == resource.RLIM_INFINITY else min(want, hard)
        if soft < target:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (ImportError, ValueError, OSError):
        pass


_raise_file_limit()


# A few workers that live as long as the program. yfinance opens a cache file per thread, so
# starting new threads for each download leaked open files (Dec 22); reused workers don't.
_POOL = ThreadPoolExecutor(6, thread_name_prefix="yahoo")
_PRICE_POOL = ThreadPoolExecutor(3, thread_name_prefix="prices")      # what you hold never waits behind a long list


def _history(args):
    """One ticker's raw bars, or None if Yahoo fails (the others still come through)."""
    ticker, interval, period = args
    try:
        return yf.Ticker(ticker).history(interval=interval, period=period, auto_adjust=False, prepost=False)
    except Exception as e:
        log.warning("download failed for %s: %s", ticker, e)
        return None


def get_bars(tickers, interval="5m", period="5d", timeout=120, pool=None):
    """Return {ticker: DataFrame[open, high, low, close, volume]} indexed in Central time. What hasn't arrived after
    `timeout` seconds is left out."""
    args = [(t, interval, period) for t in dict.fromkeys(tickers)]
    out = {}
    jobs = [(pool or _POOL).submit(_history, a) for a in args]
    wait(jobs, timeout=timeout)
    for (t, _, _), job in zip(args, jobs):
        sub = job.result() if job.done() and not job.cancel() else None
        job.cancel()
        if sub is None or sub.empty:
            log.warning("no data for %s", t)
            continue
        sub = sub.rename(columns=str.lower)
        if "close" not in sub:
            continue
        sub = sub.dropna(subset=["close"])[["open", "high", "low", "close", "volume"]]
        if sub.empty:
            log.warning("no data for %s", t)
            continue
        idx = sub.index
        if idx.tz is None:
            idx = idx.tz_localize("America/New_York")
        if interval[-1] in "dk" or interval.endswith("mo"):
            # daily/weekly bars are stamped midnight New York; converting that to Central
            # would date today's bar as yesterday, so keep the trading date itself.
            sub.index = pd.DatetimeIndex(idx.tz_convert("America/New_York").date).tz_localize(CT)
        else:
            sub.index = idx.tz_convert(CT)
        out[t] = sub.astype(float)
    return out


def stale(bars, now, max_minutes=15):
    """True if the newest 5-minute bar started more than max_minutes ago (Yahoo stuck or lagging)."""
    return bars is None or bars.empty or now - bars.index[-1] > pd.Timedelta(minutes=max_minutes)


def get_quote(ticker):
    """Return (bid, ask, last) or (None, None, None) if Yahoo doesn't give them."""
    try:
        info = yf.Ticker(ticker).info
    except Exception as e:  # network hiccup, rate limit
        log.warning("quote failed for %s: %s", ticker, e)
        return None, None, None
    bid, ask = info.get("bid") or None, info.get("ask") or None
    last = info.get("regularMarketPrice") or info.get("currentPrice")
    return bid, ask, last


def vix_change(now=None, today_from=dt.time(8, 45)):
    """(VIX level, % change vs the close of the trading day before) or (None, None), also when there's no reading for
    today yet after `today_from`: yesterday's change would hide today's spike. If Yahoo's daily list skips the day
    before (it dropped Dec 22, 2026), that close comes from the 5-minute bars."""
    now = now or dt.datetime.now(CT)
    try:
        closes = get_bars(["^VIX"], interval="1d", period="5d")["^VIX"]["close"]
        if len(closes) < 2:
            return None, None
        if now.weekday() < 5 and now.time() >= today_from and closes.index[-1].date() < now.date():
            log.warning("VIX: the last reading is from %s", closes.index[-1].date())
            return None, None
        level, before = float(closes.iloc[-1]), settings.last_session(closes.index[-1].date(), settings.load()["schedule"])
        if closes.index[-2].date() == before:
            prior = float(closes.iloc[-2])
        else:
            five = get_bars(["^VIX"], interval="5m", period="5d").get("^VIX")
            five = five["close"][five.index.date == before] if five is not None else []
            if not len(five):
                log.warning("VIX: no close for %s", before)
                return None, None
            prior = float(five.iloc[-1])
        if not (math.isfinite(level) and math.isfinite(prior) and level > 0 and prior > 0):
            return None, None
        return level, (level / prior - 1) * 100
    except Exception as e:
        log.warning("VIX failed: %s", e)
        return None, None


def get_daily(tickers, period="1y"):
    """Daily bars (today's partial bar included during the session). Yahoo sometimes drops a whole
    recent day (Dec 22, 2026 for every stock), which would make "yesterday" the wrong day, so a
    missing day is rebuilt from 5-minute bars."""
    daily = get_bars(tickers, interval="1d", period=period)
    today = pd.Timestamp.now(CT).date()
    recent = [d.date() for d in pd.bdate_range(end=today, periods=5) if d.date() < today]
    gaps = [t for t, b in daily.items() if any(b.index[0].date() < d and d not in set(b.index.date) for d in recent)]
    if gaps:                                   # also true after a holiday; then there's nothing to add
        intraday = get_bars(gaps, interval="5m", period="5d")
        added = {}
        for t in gaps:
            if t in intraday:
                daily[t], days = fill_days(daily[t], intraday[t], today)
                for d in days:
                    added[d] = added.get(d, 0) + 1
        for d, n in sorted(added.items()):
            log.warning("Yahoo's daily data is missing %s for %d stock(s): rebuilt from 5-minute bars", d, n)
    return daily


def fill_days(daily, intraday, today):
    """(daily with missing past days added, the days added). Volume is only
    approximate: Yahoo's 5-minute volume is unreliable, so it's scaled to match the days both have."""
    g = intraday.groupby(intraday.index.date)
    built = g.agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"})
    built.index = pd.DatetimeIndex(built.index).tz_localize(CT)
    both = built.index[built.index.isin(daily.index) & (built.index.date < today)]
    ratio = (daily.loc[both, "volume"] / built.loc[both, "volume"]).median() if len(both) else 1.0
    built["volume"] *= ratio if ratio > 0 else 1.0
    new = built[~built.index.isin(daily.index) & (built.index.date < today) & (built.index > daily.index[0])]
    if new.empty:
        return daily, []
    return pd.concat([daily, new.astype(float)]).sort_index(), list(new.index.date)


class Prices(dict):
    """{ticker: last price}, with .at = {ticker: when that minute began}."""
    def __init__(self, prices, at):
        super().__init__(prices)
        self.at = at


def get_last_prices(tickers):
    """Prices from 1-minute bars, through their own workers and with a short deadline."""
    bars = get_bars(tickers, interval="1m", period="1d", timeout=20, pool=_PRICE_POOL)
    return Prices({t: float(b["close"].iloc[-1]) for t, b in bars.items()}, {t: b.index[-1].to_pydatetime() for t, b in bars.items()})


def next_earnings(ticker):
    """Next earnings date (datetime.date) or None if Yahoo doesn't know."""
    import datetime as dt
    try:
        cal = yf.Ticker(ticker).calendar
        dates = cal.get("Earnings Date") if isinstance(cal, dict) else None
        if not dates:
            return None
        today = dt.date.today()
        future = [d if isinstance(d, dt.date) else d.date() for d in dates]
        future = [d for d in future if d >= today]
        return min(future) if future else None
    except Exception as e:
        log.warning("earnings lookup failed for %s: %s", ticker, e)
        return None


# Headlines get their own workers, so a big price download can't hold them up.
_NEWS_POOL = ThreadPoolExecutor(4, thread_name_prefix="headlines")


def _news(ticker):
    return yf.Ticker(ticker).get_news(count=50)


def headlines(tickers, now, days=3, limit=25, timeout=8):
    """Yahoo headlines from the last few days, or None if Yahoo gave no news for any of the tickers.
    {"rows": [{"ticker", "time", "title", "source"}], newest first, "reached": [tickers], "failed": [tickers],
     "since": {ticker: oldest time covered}, only for a list that doesn't go back the full `days`}
    A ticker Yahoo has no articles for counts as failed, so "reached" with no rows means a quiet few days. `timeout` is for all of them together."""
    jobs = {t: _NEWS_POOL.submit(_news, t) for t in dict.fromkeys(tickers)}
    wait(jobs.values(), timeout=timeout)
    out = dict(rows=[], reached=[], failed=[], since={})
    for t, job in jobs.items():
        try:
            if not job.done():
                job.cancel()
                raise TimeoutError("too slow")
            raw = job.result() or []
        except Exception as e:
            log.warning("headlines failed for %s: %s", t, e)
            raw = []
        rows = []
        for r in raw:
            try:
                c = r["content"]
                at = dt.datetime.fromisoformat(c["pubDate"].replace("Z", "+00:00")).astimezone(CT)
                if at > now:                       # a wrong date says nothing about today's news
                    continue
                rows.append((at, dict(ticker=t, time=f"{at:%Y-%m-%d %H:%M}", title=" ".join(c["title"].split())[:200],
                                      source=str((c.get("provider") or {}).get("displayName") or "Yahoo"))))
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
        if not rows:
            out["failed"].append(t)
            continue
        out["reached"].append(t)
        rows.sort(key=lambda x: x[0], reverse=True)
        recent = [x for x in rows if now - x[0] <= dt.timedelta(days=days)]
        kept = recent[:limit]
        if kept and (len(recent) > limit or now - rows[-1][0] < dt.timedelta(days=days)):
            out["since"][t] = kept[-1][1]["time"]
        out["rows"] += [x[1] for x in kept]
    out["rows"].sort(key=lambda x: x["time"], reverse=True)
    return out if out["reached"] else None


SEC_MAP = Path(__file__).parent / "logs" / "sec_tickers.json"


def _contact():
    """The contact the SEC asks automated clients for, only if you put one in local.toml ([sec] contact = "...")."""
    return str(settings.load().get("sec", {}).get("contact") or "").strip()


def _sec_get(url, limit=30_000_000):
    """One file from the SEC. A busy answer is asked again, twice at most."""
    req = urllib.request.Request(url, headers={"User-Agent": " ".join(["scanner/1.0", _contact()]).strip()})
    for wait_for in (1, 3, None):
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.read(limit)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503) or wait_for is None:
                raise
            time.sleep(wait_for)


def _sec(url):
    return json.loads(_sec_get(url))


def cik(ticker):
    """The company's number from the SEC's own list, kept for a week. None without a contact (the SEC refuses the list
    then) or when the list can't be had."""
    if not _contact():
        return None
    try:
        try:
            old = time.time() - SEC_MAP.stat().st_mtime > 7 * 86400
        except OSError:
            old = True
        if old:
            rows = {r["ticker"]: int(r["cik_str"]) for r in _sec("https://www.sec.gov/files/company_tickers.json").values()}
            SEC_MAP.parent.mkdir(exist_ok=True)
            tmp = SEC_MAP.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(rows))
            os.replace(tmp, SEC_MAP)
        return json.loads(SEC_MAP.read_text()).get(ticker.replace(".", "-"))
    except Exception as e:
        log.warning("the SEC's ticker list can't be read (%s)", type(e).__name__)
        return None


class Filing(tuple):
    """(form, date filed), with what's needed to find the document again."""
    def __new__(cls, form, day, **more):
        self = super().__new__(cls, (form, day))
        self.__dict__.update(dict(company=0, accession="", document="", accepted="", items=""), **more)
        return self

    @property
    def link(self):
        return f"https://www.sec.gov/Archives/edgar/data/{self.company}/{self.accession.replace('-', '')}/{self.document}"


def sec_filings(ticker, company, since):
    """[Filing] on or after `since`, newest first, from the SEC. company is its SEC number (CIK).
    Raises if the list can't be read or doesn't reach back that far, so "no filings" is never a guess."""
    d = _sec(f"https://data.sec.gov/submissions/CIK{int(company):010d}.json")
    if ticker.replace(".", "-") not in d["tickers"]:               # BRK.B is BRK-B there
        raise ValueError(f"the SEC sent filings for {d['tickers']}, not {ticker}")
    recent = d["filings"]["recent"]
    forms, days = recent["form"], [dt.date.fromisoformat(x) for x in recent["filingDate"]]
    col = lambda name: recent.get(name) or [""] * len(forms)
    rows = [Filing(form, day, company=int(company), accession=a, document=doc, accepted=t, items=i) for form, day, a, doc, t, i in
            zip(forms, days, col("accessionNumber"), col("primaryDocument"), col("acceptanceDateTime"), col("items"), strict=True)]
    if not rows or (d["filings"].get("files") and min(days) > since):
        raise ValueError(f"the SEC list for {ticker} is cut short")
    return [f for f in rows if f[1] >= since]


EQUITY = r"\b(shares of (our |the company's )?(class [a-z] )?common (stock|shares)|common stock|ordinary shares|warrants|depositary shares|at.the.market)\b"
DEBT = r"\b((senior|subordinated|convertible|floating.rate|medium.term)[a-z ,]{0,30} notes|notes due 20\d\d|debentures|\d % notes)\b"


def offering_kind(text):
    """What a prospectus seems to sell: "shares", "bonds", "both" or "unknown". Only explains: any share-sale form is a NO."""
    plain = " ".join(re.sub(r"<[^>]+>|&[a-z#0-9]+;", " ", text or "").split())[:6000]       # the cover says it
    equity, debt = re.search(EQUITY, plain, re.I), re.search(DEBT, plain, re.I)
    return "both" if equity and debt else "shares" if equity else "bonds" if debt else "unknown"


def filing_kind(filing):
    """offering_kind() of a filing's document, or None if it can't be read."""
    if not filing.document:
        return None
    try:
        return offering_kind(_sec_get(filing.link, 400_000).decode("utf-8", "replace"))
    except Exception as e:
        log.info("filing not read (%s)", type(e).__name__)
        return None


SECTOR_ETF = {
    "Technology": "XLK", "Financial Services": "XLF", "Healthcare": "XLV",
    "Consumer Cyclical": "XLY", "Consumer Defensive": "XLP", "Industrials": "XLI",
    "Energy": "XLE", "Communication Services": "XLC", "Utilities": "XLU",
    "Real Estate": "XLRE", "Basic Materials": "XLB",
}


def sector_etf(ticker):
    try:
        return SECTOR_ETF.get(yf.Ticker(ticker).info.get("sector"))
    except Exception:
        return None
