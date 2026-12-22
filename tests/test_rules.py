import datetime as dt

import numpy as np
import pandas as pd

import rules
import scanner
from tests.test_indicators import bars  # noqa: F401  (fixture)

CFG = scanner.load_cfg()
CT = scanner.CT


def test_tqqq_1223_matches_chat_verdict(bars):  # noqa: F811
    """At 12:23 CT Dec 21 the chat said: TQQQ fails only ADX (15.8)."""
    now = dt.datetime(2026, 12, 21, 12, 23, tzinfo=CT)
    # add the still-forming 12:20 bar (last trade 53.835 at 12:23)
    forming = pd.DataFrame({"open": [53.71], "high": [53.85], "low": [53.70], "close": [53.835],
                            "volume": [120_000.0]},
                           index=[pd.Timestamp("2026-12-21 12:20", tz=CT)])
    r = rules.chart_checks("TQQQ", "bull", pd.concat([bars, forming]), now, CFG)
    fails = [n for n, p, _ in r.musts if not p]
    assert fails == ["ADX"]
    assert not r.ticket


def trending_bars(now):
    """A clean intraday uptrend: steady higher highs/lows with rising volume."""
    idx = pd.date_range(end=now - dt.timedelta(minutes=5), periods=200, freq="5min", tz=CT)
    rng = np.random.default_rng(1)
    close = 50 + np.cumsum(0.03 + rng.normal(0, 0.04, len(idx)))
    df = pd.DataFrame({"close": close}, index=idx)
    df["open"] = df["close"].shift().fillna(df["close"].iloc[0] - 0.03)
    df["high"] = df[["open", "close"]].max(axis=1) + 0.03
    df["low"] = df[["open", "close"]].min(axis=1) - 0.03
    df["volume"] = 300_000.0
    df.iloc[-1, df.columns.get_loc("volume")] = 500_000.0
    return df[["open", "high", "low", "close", "volume"]]


def test_ticket_math():
    now = dt.datetime(2026, 12, 22, 10, 0, 30, tzinfo=CT)
    b = trending_bars(now)
    r = rules.chart_checks("TEST", "bull", b, now, CFG)
    assert r.musts_pass, r.musts
    last = b["close"].iloc[-1]
    rules.apply_quote_and_ticket(r, last - 0.01, last, "risk_on", now, CFG)
    t = r.ticket
    assert t, r.warnings
    assert t["entry"] == round(last + 0.05, 2)
    assert t["target"] == round(t["entry"] * 1.012, 2)
    assert t["stop"] < t["entry"] - r.stats["atr"] + 0.01      # >= 1 ATR away
    assert t["risk"] <= 50.0 and t["cost"] <= 4000.0
    assert t["risk"] == round(t["shares"] * (t["entry"] - t["stop"]), 2)
    text = rules.format_ticket(r, "2:25", 50)
    assert "plain stop" in text and f"BUY {t['shares']} TEST" in text


def test_market_against_costs_a_point():
    now = dt.datetime(2026, 12, 22, 10, 0, 30, tzinfo=CT)
    b = trending_bars(now)
    last = b["close"].iloc[-1]
    on = rules.apply_quote_and_ticket(rules.chart_checks("T", "bull", b, now, CFG), last - .01, last, "risk_on", now, CFG)
    off = rules.apply_quote_and_ticket(rules.chart_checks("T", "bull", b, now, CFG), last - .01, last, "risk_off", now, CFG)
    assert on.musts_pass and not off.musts_pass and ("Market", False) in [(n, p) for n, p, _ in off.musts]
    mixed = rules.apply_quote_and_ticket(rules.chart_checks("T", "bull", b, now, CFG), last - .01, last, "mixed", now, CFG)
    assert not mixed.musts_pass                                       # bull ETFs need risk-on
    inv = rules.apply_quote_and_ticket(rules.chart_checks("T", "inverse", b, now, CFG), last - .01, last, "mixed", now, CFG)
    assert ("Market", True) in [(n, p) for n, p, _ in inv.musts]     # inverse ETFs OK when not risk-on


def test_wide_spread_blocks_ticket():
    now = dt.datetime(2026, 12, 22, 10, 0, 30, tzinfo=CT)
    b = trending_bars(now)
    last = b["close"].iloc[-1]
    r = rules.apply_quote_and_ticket(rules.chart_checks("T", "bull", b, now, CFG), last - 0.10, last, "risk_on", now, CFG)
    assert not r.ticket


def test_sessions():
    assert scanner.session(dt.date(2026, 12, 25), CFG) is None
    assert scanner.session(dt.date(2026, 12, 26), CFG) is None           # Saturday
    w = scanner.windows(dt.datetime(2026, 12, 24, 9, 0, tzinfo=CT), CFG)
    assert w["flat"].strftime("%H:%M") == "11:25"                      # early close 12:00
    w = scanner.windows(dt.datetime(2026, 12, 22, 9, 0, tzinfo=CT), CFG)
    assert (w["first_entry"].strftime("%H:%M"), w["last_entry"].strftime("%H:%M"),
            w["flat"].strftime("%H:%M")) == ("08:45", "14:10", "14:25")


def test_stricter_after_one():
    assert rules.needed_score(dt.datetime(2026, 12, 22, 12, 59, tzinfo=CT), CFG) == 7
    assert rules.needed_score(dt.datetime(2026, 12, 22, 13, 0, tzinfo=CT), CFG) == 8
    # single-stock ETFs that lost in the backtest need 9 all day
    assert rules.needed_score(dt.datetime(2026, 12, 22, 10, 0, tzinfo=CT), CFG, ticker="NVDL") == 9
    assert rules.needed_score(dt.datetime(2026, 12, 22, 10, 0, tzinfo=CT), CFG, ticker="SQQQ") == 7


def test_event_quiet():
    assert scanner.in_event_quiet(dt.datetime(2026, 12, 23, 7, 20, tzinfo=CT), CFG)
    assert not scanner.in_event_quiet(dt.datetime(2026, 12, 23, 7, 31, tzinfo=CT), CFG)


def test_heads_up_mode_is_looser_and_short():
    now = dt.datetime(2026, 12, 22, 10, 0, 30, tzinfo=CT)
    b = trending_bars(now)
    b.iloc[-1, b.columns.get_loc("volume")] = 10.0          # Yahoo says tiny volume
    last = b["close"].iloc[-1]
    strict = rules.chart_checks("T", "bull", b, now, CFG)
    assert "Volume" not in [n for n, _, _ in strict.musts]          # volume is reference only now
    assert any("reference only" in w for w in strict.warnings)
    loose = rules.chart_checks("T", "bull", b, now, CFG, vwap_1m=last * 1.005, loose=True)  # 0.5% under VWAP
    assert loose.musts_pass
    rules.apply_quote_and_ticket(loose, last - 0.10, last, "risk_on", now, CFG, loose=True)  # wide spread
    assert loose.ticket
    title, body = rules.format_heads_up(loose, "scalp")
    assert title.startswith("Check with Claude: T scalp")
    assert "Don't buy yet" in body and 'send: "check T scalp"' in body
    assert rules.needed_score(now, CFG, heads_up=True) == 6
    assert rules.needed_score(now.replace(hour=13), CFG, heads_up=True) == 7


def _spread_ok(price, bid, ask):
    r = rules.Result("T", "bull", price)
    r.musts.append(("chart", True, ""))
    r.stats.update(recent_low=price * 0.99, prior_low=price * 0.98, atr=price * 0.01)
    rules.apply_quote_and_ticket(r, bid, ask, "risk_on", dt.datetime(2026, 12, 22, 10, 0, tzinfo=CT), CFG)
    return dict((n, p) for n, p, _ in r.musts)["Spread"], r


def test_two_cent_spread_ok_under_50():
    assert _spread_ok(38.80, 38.79, 38.81)[0]            # 2c = 0.052%: passes under $50
    assert not _spread_ok(38.80, 38.78, 38.81)[0]        # 3c fails
    assert not _spread_ok(12.00, 11.97, 12.00)[0]        # 3c on $12 = 0.25%: fails


def test_stale_ask_prices_off_last_trade():
    ok, r = _spread_ok(11.08, 10.75, 10.76)               # MSTZ Dec 22: Yahoo ask 10.76, last 11.08
    assert r.ticket and r.ticket["entry"] == round(11.08 + CFG["scalp"]["entry_cushion"], 2)
    assert any("stale" in w for w in r.warnings)
