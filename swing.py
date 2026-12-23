"""Daily-bar lanes, copied from LEDGER.md "Checks per lane".

- Lane 4 pullback swing: full MUST/GRADE checks and a GTC OCO ticket.
- Lane 2 catalyst swing: technical MUSTs only. The catalyst itself needs judgment, so
  passing names go out as a candidate list for Claude to grade.
- Lane 3 earnings swing: names in an uptrend with earnings coming up, as a list.
"""
import datetime as dt
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

import indicators as ind


@dataclass
class SwingResult:
    ticker: str
    price: float
    musts: list = field(default_factory=list)
    grades: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    score: int = 0
    ticket: dict | None = None
    stats: dict = field(default_factory=dict)

    @property
    def musts_pass(self):
        return all(p for _, p, _ in self.musts)


def trading_days_between(start: dt.date, end: dt.date, holidays=()):
    return int(np.busday_count(start, end, holidays=list(holidays)))


def add_trading_days(start: dt.date, n: int, holidays=()):
    return np.busday_offset(start, n, roll="forward", holidays=list(holidays)).astype(dt.date)


def daily_stats(d: pd.DataFrame):
    close = d["close"]
    sma20 = close.rolling(20).mean()
    sma50 = close.rolling(50).mean()
    return dict(
        price=float(close.iloc[-1]),
        sma20=float(sma20.iloc[-1]), sma50=float(sma50.iloc[-1]),
        sma50_10ago=float(sma50.iloc[-11]),
        adx=float(ind.adx(d, 14).iloc[-1]),
        rsi=float(ind.rsi(close, 14).iloc[-1]), rsi_prev=float(ind.rsi(close, 14).iloc[-2]),
        atr=float(ind.atr(d, 14).iloc[-1]),
        avg_vol=float(d["volume"].iloc[-51:-1].mean()),
        prior_high=float(d["high"].iloc[-2]),
        sma20_series=sma20,
    )


def above_sma20(d: pd.DataFrame):
    return bool(d["close"].iloc[-1] > d["close"].rolling(20).mean().iloc[-1])


def pullback_checks(ticker, d: pd.DataFrame, cfg, earnings_date=None, market_ok=None,
                    sector_ok=None, today=None):
    """Lane 4 checks on daily bars. The last row is today (partial during the session)."""
    p = cfg["pullback"]
    today = today or dt.date.today()
    if len(d) < 70:
        r = SwingResult(ticker, float(d["close"].iloc[-1]))
        r.musts.append(("data", False, "not enough history"))
        return r
    s = daily_stats(d)
    price = s["price"]
    r = SwingResult(ticker, price, stats=s)

    # MUSTs
    rising50 = s["sma50"] > s["sma50_10ago"]
    r.musts.append(("Trend", s["sma20"] > s["sma50"] and rising50,
                    f"20 SMA {s['sma20']:.2f} > 50 SMA {s['sma50']:.2f}, 50 rising "
                    f"({s['sma50_10ago']:.2f} 10d ago)"))
    near = abs(price / s["sma20"] - 1) * 100 <= p["near_sma20_pct"]
    lows = d["low"].iloc[-p["touch_days"] - 1:-1]
    touched = bool((lows <= s["sma20_series"].iloc[-p["touch_days"] - 1:-1]).any())
    r.musts.append(("Near 20 SMA", (near or touched) and price > s["sma50"],
                    f"{(price / s['sma20'] - 1) * 100:+.1f}% from 20 SMA"
                    f"{', touched it' if touched else ''}; above 50 SMA {price > s['sma50']}"))
    r.musts.append(("ADX", s["adx"] >= p["min_adx"], f"daily ADX {s['adx']:.1f}"))
    r.musts.append(("Turned up", price > s["prior_high"],
                    f"{price:.2f} vs prior high {s['prior_high']:.2f}"))
    if earnings_date:
        days = (earnings_date - today).days
        r.musts.append(("Earnings", days > p["earnings_buffer_days"], f"earnings {earnings_date} ({days}d)"))
    else:
        r.warnings.append("Earnings date unknown: check it before buying (need ~15 trading days clear).")
    r.musts.append(("Liquidity", s["avg_vol"] >= p["min_avg_volume"] and price >= p["min_price"],
                    f"avg vol {s['avg_vol'] / 1e6:.1f}M, price {price:.2f}"))

    # Structure: swing high (T1), pullback low, advance low
    look = d.iloc[-21:-1]
    hi_pos = int(np.argmax(look["high"].values))
    swing_high = float(look["high"].iloc[hi_pos])
    hi_idx = len(d) - 21 + hi_pos
    since_high = d.iloc[hi_idx:-1] if hi_idx < len(d) - 1 else d.iloc[-2:-1]
    pull_low = float(min(since_high["low"].min(), d["low"].iloc[-1]))
    adv = d.iloc[max(0, hi_idx - 60):hi_idx + 1]      # the whole leg up (about 3 months)
    adv_low = float(adv["low"].min())

    entry = round(price + p["entry_cushion"], 2)
    stop = float(np.floor(round(min(pull_low - 0.01, entry - p["stop_atr_min"] * s["atr"]) * 100, 6)) / 100)
    risk_ps = entry - stop
    reward_r = (swing_high - entry) / risk_ps if risk_ps > 0 else 0
    r.musts.append(("Room to T1", reward_r >= p["min_r_to_t1"],
                    f"T1 {swing_high:.2f} = {reward_r:.1f}R (need {p['min_r_to_t1']})"))

    # GRADEs
    r.grades.append(("RSI", p["rsi_low"] <= s["rsi"] <= p["rsi_high"] and s["rsi"] > s["rsi_prev"],
                     f"RSI {s['rsi']:.1f} (was {s['rsi_prev']:.1f})"))
    pull_vol = float(since_high["volume"].mean())
    adv_vol = float(d["volume"].iloc[max(0, hi_idx - 10):hi_idx + 1].mean())
    r.grades.append(("Volume", pull_vol < adv_vol,
                     f"pullback avg {pull_vol / 1e6:.1f}M vs advance {adv_vol / 1e6:.1f}M"))
    depth = (swing_high - pull_low) / (swing_high - adv_low) if swing_high > adv_low else 1
    r.grades.append(("Depth", depth <= p["max_pullback_frac"], f"gave back {depth * 100:.0f}% of the advance"))
    stop_atr = risk_ps / s["atr"] if s["atr"] else 0
    r.grades.append(("Stop", p["stop_atr_min"] - 0.01 <= stop_atr <= p["stop_atr_max"] and stop < pull_low,
                     f"stop {stop:.2f} = {stop_atr:.1f} ATR, under pullback low {pull_low:.2f}"))
    if market_ok is not None:
        r.grades.append(("Market", market_ok, "SPY/QQQ above 20 SMA and VIX < 20"))
    if sector_ok is not None:
        r.grades.append(("Sector", sector_ok, "sector ETF above its 20 SMA"))
    r.score = 10 - sum(1 for _, ok, _ in r.grades if not ok)
    r.stats.update(swing_high=swing_high, pull_low=pull_low, adv_low=adv_low, entry=entry, stop=stop)

    shares = int(min(p["max_risk"] // risk_ps, p["max_position"] // entry)) if risk_ps > 0 else 0
    if risk_ps > 0 and p["max_position"] // entry < p["max_risk"] // risk_ps:
        r.warnings.append(f"Size capped by max_position ${p['max_position']:,.0f}: risk is under $300.")
    if r.musts_pass and shares >= 1:
        r.ticket = dict(entry=entry, stop=stop, target=round(swing_high, 2), shares=shares,
                        risk=round(shares * risk_ps, 2), reward=round(shares * (swing_high - entry), 2),
                        cost=round(shares * entry, 2), breakeven_at=round(entry + risk_ps, 2),
                        sma50=round(s["sma50"], 2))
    return r


def format_pullback(r: SwingResult, time_stop_date) -> str:
    t = r.ticket
    mark = lambda ok: "OK" if ok else "X"
    lines = [
        f"BUY {t['shares']} {r.ticker} @ limit {t['entry']:.2f}, Trade type MARGIN",
        f"GTC OCO: target {t['target']:.2f} (T1, prior swing high) / stop {t['stop']:.2f} (plain stop)",
        f"Risk ${t['risk']:.2f} | Reward ${t['reward']:.2f} | Cost ${t['cost']:,.2f}",
        f"At {t['breakeven_at']:.2f} (+1R): move the stop to your fill price.",
        f"Exit on a daily close below the 50 SMA (now {t['sma50']:.2f}). Time stop {time_stop_date}.",
        "Different fill? Keep the stop; shares <= $300 / (fill - stop), and within your cash cap.",
        "After you fill: python3 scanner.py --add so the monitor tracks it.",
        "",
        "MUST: " + " | ".join(f"{mark(ok)} {n} {d}" for n, ok, d in r.musts),
        "GRADE: " + " | ".join(f"{mark(ok)} {n} {d}" for n, ok, d in r.grades),
    ]
    return "\n".join(lines + [f"! {w}" for w in r.warnings])


def catalyst_technicals(ticker, d: pd.DataFrame, cfg):
    """Lane 2 technical MUSTs: price > 20 SMA > 50 SMA and daily ADX >= 20."""
    if len(d) < 60:
        return None
    s = daily_stats(d)
    ok = s["price"] > s["sma20"] > s["sma50"] and s["adx"] >= cfg["catalyst"]["min_adx"] \
        and s["avg_vol"] >= cfg["pullback"]["min_avg_volume"] and s["price"] >= cfg["pullback"]["min_price"]
    return s if ok else None


def uptrend(d: pd.DataFrame):
    if len(d) < 60:
        return False
    s = daily_stats(d)
    return s["price"] > s["sma50"] and s["sma20"] > s["sma50"]
