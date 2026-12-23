"""Free market data from Yahoo Finance (via yfinance). No account or API key needed.

Yahoo's data is unofficial: it can lag a few seconds, occasionally miss a bar, or
rate-limit heavy use. Quotes (bid/ask) are only fetched for tickers that already
pass the chart checks, to keep requests low.
"""
import logging
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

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


def _history(args):
    """One ticker's raw bars, or None if Yahoo fails (the others still come through)."""
    ticker, interval, period = args
    try:
        return yf.Ticker(ticker).history(interval=interval, period=period, auto_adjust=False, prepost=False)
    except Exception as e:
        log.warning("download failed for %s: %s", ticker, e)
        return None


def get_bars(tickers, interval="5m", period="5d"):
    """Return {ticker: DataFrame[open, high, low, close, volume]} indexed in Central time."""
    args = [(t, interval, period) for t in dict.fromkeys(tickers)]
    out = {}
    for (t, _, _), sub in zip(args, _POOL.map(_history, args)):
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


def vix_change():
    """(VIX level, % change vs prior close) or (None, None)."""
    try:
        d = yf.download("^VIX", interval="1d", period="5d", progress=False, auto_adjust=False)
        closes = d["Close"].squeeze().dropna()
        if len(closes) < 2:
            return None, None
        return float(closes.iloc[-1]), float(closes.iloc[-1] / closes.iloc[-2] - 1) * 100
    except Exception as e:
        log.warning("VIX failed: %s", e)
        return None, None


def get_daily(tickers, period="1y"):
    """Daily bars (today's partial bar included during the session)."""
    return get_bars(tickers, interval="1d", period=period)


def get_last_prices(tickers):
    """{ticker: last price} from 1-minute bars (one batch request)."""
    bars = get_bars(tickers, interval="1m", period="1d")
    return {t: float(b["close"].iloc[-1]) for t, b in bars.items()}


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
