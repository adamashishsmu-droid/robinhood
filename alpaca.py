"""Volume and VWAP from Alpaca's free market-data plan (Yahoo's intraday volume is wrong
for many ETFs, e.g. SOXL showed 503M shares on a 60M day).

Free plan limits:
- SIP (all exchanges, the real total) is available up to 15 minutes ago.
- IEX (one exchange, about 2-3% of volume) is real-time.
So: VWAP = SIP bars up to 16 min ago + the last 16 min of IEX bars scaled up to SIP size
(scale = SIP volume / IEX volume over the earlier part of the day). The last 5-min bar's
volume is the IEX volume times the same scale.

Keys: free account at alpaca.markets -> API keys. Put them in local.toml:
  [alpaca]
  key_id = "..."
  secret_key = "..."
"""
import datetime as dt
import json
import logging
import urllib.parse
import urllib.request

log = logging.getLogger("scanner")
BASE = "https://data.alpaca.markets/v2/stocks/bars"
SIP_DELAY = dt.timedelta(minutes=16)


def enabled(cfg):
    a = cfg.get("alpaca", {})
    return bool(a.get("key_id") and a.get("secret_key"))


def _get(cfg, params):
    a = cfg["alpaca"]
    url = BASE + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "APCA-API-KEY-ID": a["key_id"], "APCA-API-SECRET-KEY": a["secret_key"]})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read())


def minute_bars(cfg, symbols, start, end, feed, fetch=None):
    """{symbol: [bar dicts]} with keys t, o, h, l, c, v, vw. Follows pagination."""
    fetch = fetch or (lambda p: _get(cfg, p))
    params = {"symbols": ",".join(symbols), "timeframe": "1Min", "feed": feed, "limit": 10000,
              "start": start.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
              "end": end.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
              "adjustment": "raw"}
    out = {}
    while True:
        data = fetch(params)
        for sym, bars in (data.get("bars") or {}).items():
            out.setdefault(sym, []).extend(bars)
        tok = data.get("next_page_token")
        if not tok:
            return out
        params = {**params, "page_token": tok}


def _ts(bar):
    return dt.datetime.fromisoformat(bar["t"].replace("Z", "+00:00"))


def vwap_and_volume(cfg, symbols, session_open, now, fetch=None):
    """{symbol: dict(vwap, bar_volume, scale)} or {} on failure.

    bar_volume = estimated total volume of the last completed 5-minute bar."""
    try:
        cutoff = now - SIP_DELAY
        sip = minute_bars(cfg, symbols, session_open, cutoff, "sip", fetch) if cutoff > session_open else {}
        iex = minute_bars(cfg, symbols, session_open, now, "iex", fetch)
    except Exception as e:
        log.warning("Alpaca request failed (%s); falling back to Yahoo volume", e)
        return {}
    bar_end = now.replace(second=0, microsecond=0) - dt.timedelta(minutes=now.minute % 5)
    bar_start = bar_end - dt.timedelta(minutes=5)
    out = {}
    for s in symbols:
        sb, ib = sip.get(s, []), iex.get(s, [])
        sip_v = sum(b["v"] for b in sb)
        sip_pv = sum(b["vw"] * b["v"] for b in sb)
        sip_end = max((_ts(b) for b in sb), default=session_open - dt.timedelta(minutes=1))
        iex_early = sum(b["v"] for b in ib if _ts(b) <= sip_end)
        scale = sip_v / iex_early if iex_early else None
        if scale is None:          # very early in the day: no SIP yet; use IEX as-is
            scale = 1.0 if not sb else None
        if scale is None:
            continue
        recent = [b for b in ib if _ts(b) > sip_end]
        v = sip_v + scale * sum(b["v"] for b in recent)
        pv = sip_pv + scale * sum(b["vw"] * b["v"] for b in recent)
        if v <= 0:
            continue
        last_bar = sum(b["v"] for b in ib if bar_start <= _ts(b) < bar_end) * scale
        out[s] = dict(vwap=pv / v, bar_volume=last_bar, scale=scale)
    return out
