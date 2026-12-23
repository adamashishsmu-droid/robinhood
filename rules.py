"""Lane 1 (day-trade scalp) checks, copied from LEDGER.md "Checks per lane".

MUST checks: any fail = no ticket.
GRADE checks: start at 10, each fail costs 1 point. Trading against the market is a MUST fail.
Score needed: see needed_score (7/10, 8/10 after 1:00 CT, 9/10 for the strict tickers).
"""
import math
from dataclasses import dataclass, field

import pandas as pd

import indicators as ind


@dataclass
class Result:
    ticker: str
    side: str
    price: float
    score: int = 0
    musts: list = field(default_factory=list)   # (name, passed, detail)
    grades: list = field(default_factory=list)  # (name, passed, detail)
    warnings: list = field(default_factory=list)
    ticket: dict | None = None
    stats: dict = field(default_factory=dict)

    @property
    def musts_pass(self):
        return all(p for _, p, _ in self.musts)


def completed(bars: pd.DataFrame, now, minutes=5) -> pd.DataFrame:
    """Drop the bar that is still forming."""
    return bars[bars.index + pd.Timedelta(minutes=minutes) <= now]


def market_state(bars_by_ticker, now, cfg, vwaps=None):
    """'risk_on' if SPY and QQQ are both above VWAP and their 9 EMA, 'risk_off' if both below."""
    states = {}
    for t in cfg["market"]["index_etfs"]:
        b = bars_by_ticker.get(t)
        if b is None or b.empty:
            return "unknown", states
        done = completed(b, now)
        price = b["close"].iloc[-1]
        vwap = (vwaps or {}).get(t) or ind.session_vwap(b).iloc[-1]
        e9 = ind.ema(done["close"], 9).iloc[-1]
        states[t] = dict(price=price, vwap=vwap, ema9=e9)
    above = [s["price"] > s["vwap"] and s["price"] > s["ema9"] for s in states.values()]
    below = [s["price"] < s["vwap"] and s["price"] < s["ema9"] for s in states.values()]
    if all(above):
        return "risk_on", states
    if all(below):
        return "risk_off", states
    return "mixed", states


def chart_checks(ticker, side, bars, now, cfg, vwap_1m=None, bar_vol=None, data_note=None, loose=False):
    """Everything that needs only bars (no quote). Returns a Result.

    vwap_1m: VWAP from 1-minute bars when available (closer to Robinhood/Fidelity
    than a 5-minute VWAP); falls back to the 5-minute VWAP."""
    s = cfg["scalp"]
    done = completed(bars, now)
    today = bars[bars.index.date == bars.index[-1].date()]  # latest session
    price = float(bars["close"].iloc[-1])
    r = Result(ticker, side, price)
    if len(done) < 60 or today.empty:
        r.musts.append(("data", False, "not enough bars"))
        return r

    vwap = float(vwap_1m) if vwap_1m else float(ind.session_vwap(bars).iloc[-1])
    e9 = float(ind.ema(done["close"], 9).iloc[-1])
    e20 = float(ind.ema(done["close"], 20).iloc[-1])
    adx = float(ind.adx(done, 14).iloc[-1])
    rsi = float(ind.rsi(done["close"], 14).iloc[-1])
    hist = ind.macd(done["close"])["hist"].iloc[-3:].tolist()
    atr = float(ind.atr(done, 14).iloc[-1])
    last = done.iloc[-1]
    bar_vol = float(last["volume"]) if bar_vol is None else float(bar_vol)
    bar_dollars = bar_vol * float(last["close"])
    if data_note:
        r.warnings.append(data_note)
    avg_vol = float(done["volume"].iloc[-21:-1].mean())
    relvol = bar_vol / avg_vol if avg_vol else 0.0
    r.stats = dict(vwap=vwap, ema9=e9, ema20=e20, adx=adx, rsi=rsi, macd_hist=hist,
                   atr=atr, bar_vol=bar_vol, bar_dollars=bar_dollars, relvol=relvol)

    # MUSTs
    pct_above = (price / vwap - 1) * 100
    if abs(pct_above) < s.get("vwap_close_call_pct", 0.2):
        r.warnings.append(f"VWAP close call ({pct_above:+.2f}%): confirm price is above VWAP "
                          "on the Fidelity chart before buying.")
    tol = s.get("heads_up_vwap_tolerance_pct", 1.0) if loose else 0.0
    r.musts.append(("VWAP", pct_above > -tol and pct_above <= s["max_pct_above_vwap"],
                    f"{price:.2f} vs VWAP {vwap:.2f} ({pct_above:+.2f}%)" + (" ~" if loose else "")))
    r.musts.append(("EMA", e9 > e20 and price > e9 and price > e20,
                    f"9 EMA {e9:.2f} / 20 EMA {e20:.2f}"))
    r.musts.append(("ADX", adx >= s["min_adx"], f"ADX {adx:.1f} (need {s['min_adx']})"))
    # No volume MUST (Dec 22 backtest: the 100k-share / $3M floor blocked trades without improving
    # results; the spread MUST covers liquidity for a $4,000 order). Volume is shown for reference.
    r.warnings.append(f"5-min bar volume {bar_vol:,.0f} sh / ${bar_dollars/1e6:.1f}M (reference only)")

    # GRADEs
    r.grades.append(("RSI", s["rsi_low"] <= rsi <= s["rsi_high"], f"RSI {rsi:.1f}"))
    r.grades.append(("RelVol", relvol >= s["min_relvol"], f"{relvol:.2f}x vs last 20 bars"))
    macd_ok = all(h > 0 for h in hist) and hist[2] >= hist[1] >= hist[0]
    r.grades.append(("MACD", macd_ok, "hist " + " -> ".join(f"{h:.3f}" for h in hist)))

    # Stop/target structure (needs ATR + recent lows; entry price filled in later)
    recent_low = float(done["low"].iloc[-6:].min())
    prior_low = float(done["low"].iloc[-12:-6].min())
    r.stats.update(recent_low=recent_low, prior_low=prior_low)
    return r


def spread_check(bid, ask, price, cfg):
    s = cfg["scalp"]
    spread = ask - bid
    spread_pct = spread / ask * 100
    cents = s.get("max_spread_cents_under_50", 1) if price < 50 else 1
    ok = spread_pct <= s["max_spread_pct"] or spread <= cents / 100 + 0.0001
    return ok, f"{spread*100:.0f}c ({spread_pct:.3f}%)"


def with_market(side, mkt):
    """Bull ETFs only when risk-on, inverse ETFs only when not risk-on."""
    return mkt == "risk_on" if side == "bull" else mkt in ("risk_off", "mixed")


def grade(ticker, side, bars, now, cfg, bid, ask, mkt, risk_scale=1.0):
    """The strict grade: every check, the score and the levels, even when a MUST fails.

    The live reviews and scalp_backtest.py both call this, so they can't drift apart.
    A failed MUST still means no trade: check musts_pass before using the ticket."""
    r = chart_checks(ticker, side, bars, now, cfg)
    if any(n == "data" for n, _, _ in r.musts):
        return r
    musts, r.musts = r.musts, []
    # price the ticket with a clean spread and no market rule, so neither hides the levels
    apply_quote_and_ticket(r, ask - 0.01, ask, "unknown", now, cfg, risk_scale)
    if (side == "bull" and mkt == "risk_off") or (side == "inverse" and mkt == "risk_on"):
        r.score -= 1
    r.musts = musts + [("Spread", *spread_check(bid, ask, r.price, cfg)),
                       ("Market", with_market(side, mkt), f"{side} ETF, market {mkt}")]
    return r


def apply_quote_and_ticket(r: Result, bid, ask, mkt, now, cfg, risk_scale=1.0, loose=False):
    """Spread MUST, stop/target grade, market penalty, score and the ticket."""
    s = cfg["scalp"]
    if bid and ask and ask > bid:
        ok, detail = spread_check(bid, ask, r.price, cfg)
        if loose:
            r.warnings.append(f"Spread {detail} per Yahoo")
        else:
            r.musts.append(("Spread", ok, detail))
        if abs(ask / r.price - 1) * 100 > s.get("stale_ask_pct", 0.5):
            r.warnings.append(f"Yahoo ask {ask:.2f} is stale (last trade {r.price:.2f}): entry priced off the last trade")
            ask = r.price
    else:
        ask = r.price
        r.warnings.append("No live bid/ask from Yahoo: check the spread on Fidelity "
                          f"(must be <= {s['max_spread_pct']}%, or 1c; 2c under $50) before buying.")
    # trade with the market: bull ETFs only when risk-on, inverse ETFs only when not risk-on
    if mkt != "unknown":
        r.musts.append(("Market", with_market(r.side, mkt), f"{r.side} ETF, market {mkt}"))
    if not r.musts_pass:
        return r

    st = r.stats
    entry = round(ask + s["entry_cushion"], 2)
    swing_stop = st["recent_low"] - 0.01
    atr_stop = entry - st["atr"]
    stop = math.floor(round(min(swing_stop, atr_stop) * 100, 6)) / 100
    target = round(entry * (1 + s["target_pct"] / 100), 2)
    risk_ps = entry - stop
    risk_cap = s["max_risk"] * risk_scale
    shares = int(min(risk_cap // risk_ps, s["max_position"] // entry)) if risk_ps > 0 else 0

    higher_low = st["recent_low"] > st["prior_low"]
    tgt_atr = (target - entry) / st["atr"] if st["atr"] else 99
    r.grades.append(("Stop/Target", higher_low and tgt_atr <= s["max_target_atr"],
                     f"higher low {'yes' if higher_low else 'no'}, stop {risk_ps/st['atr']:.1f} ATR, "
                     f"target {tgt_atr:.1f} ATR"))

    score = 10 - sum(1 for _, p, _ in r.grades if not p)
    against = (r.side == "bull" and mkt == "risk_off") or (r.side == "inverse" and mkt == "risk_on")
    if against:
        score -= 1
        r.warnings.append(f"Market is {mkt}: -1 point")
    r.score = score

    if shares < 1:
        r.warnings.append("Stop too wide for the risk cap: no shares")
        return r
    r.ticket = dict(entry=entry, ask=ask, stop=stop, target=target, shares=shares,
                    risk=round(shares * (entry - stop), 2),
                    reward=round(shares * (target - entry), 2),
                    cost=round(shares * entry, 2))
    return r


def needed_score(now, cfg, heads_up=False, ticker=None):
    s = cfg["scalp"]
    h, m = map(int, s["stricter_after"].split(":"))
    base = s.get("score_after", 8) if (now.hour, now.minute) >= (h, m) else s["min_score"]
    if ticker in s.get("strict_tickers", []):
        base = max(base, s.get("strict_score", 9))
    return base - cfg["scalp"].get("heads_up_score_slack", 1) if heads_up else base


def format_ticket(r: Result, flat_by: str, max_risk: float) -> str:
    t = r.ticket
    mark = lambda p: "OK" if p else "X"
    lines = [
        f"BUY {t['shares']} {r.ticker} @ limit {t['entry']:.2f} (ask {t['ask']:.2f} + cushion), Trade type MARGIN",
        f"OCO within 60 s: target {t['target']:.2f} / stop {t['stop']:.2f} (plain stop, NOT stop-limit)",
        f"Risk ${t['risk']:.2f} | Reward ${t['reward']:.2f} | Cost ${t['cost']:,.2f}",
        f"Different fill? Keep stop {t['stop']:.2f}, target = fill x 1.012, shares <= ${max_risk:.0f} / (fill - stop).",
        f"Flat by {flat_by} CT.",
        "",
        "MUST: " + " | ".join(f"{mark(p)} {n} {d}" for n, p, d in r.musts),
        "GRADE: " + " | ".join(f"{mark(p)} {n} {d}" for n, p, d in r.grades),
    ]
    lines += [f"! {w}" for w in r.warnings]
    return "\n".join(lines)


def format_heads_up(r: Result, lane: str) -> tuple[str, str]:
    """Short push: a possible setup to bring to Claude, not a buy signal."""
    t = r.ticket or {}
    title = f"Check with Claude: {r.ticker} {lane} ~{r.score}/10"
    lines = [f"Possible {lane} setup on rough (Yahoo) data. Don't buy yet.",
             f'Open the Claude chat and send: "check {r.ticker} {lane}"']
    if t:
        lines.append(f"Rough idea: buy ~{t['shares']} @ {t['entry']:.2f}, stop {t['stop']:.2f}, "
                     f"target {t['target']:.2f}")
    fails = [n for n, ok, _ in r.grades if not ok]
    if fails:
        lines.append("Weak spots: " + ", ".join(fails))
    lines += [f"Note: {w}" for w in r.warnings if not w.startswith("Data check")]
    return title, "\n".join(lines)
