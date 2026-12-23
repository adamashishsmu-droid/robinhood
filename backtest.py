"""Backtest lane 4 (pullback swing) on daily bars.

Runs the scanner's own pullback_checks on every past day for the swing universe,
then plays out each ticket the way the rules say:

- Entry: buy stop at the ticket price, good for the next trading day only.
  Fills at the open if the stock gaps over it.
- Exits: plain stop and target (if one day hits both, count the stop).
  Stop moves to breakeven the day after +1R is reached.
  Sell at the close on a daily close under the 50 SMA, or after 15 trading days.
- One trade per stock at a time.

What it can't know: past earnings dates (no earnings filter, so some trades hold
through a report), VIX and the sector grade. Catalyst and scalp lanes need news or
5-minute history Yahoo doesn't keep, so they aren't backtested.

    python3 backtest.py            # 2 years, prints and saves logs/backtest.json
    python3 backtest.py --years 1
"""
import argparse
import datetime as dt
import json
import pathlib
import tomllib

import pandas as pd

import research_store
import swing

HERE = pathlib.Path(__file__).resolve().parent
OUT = HERE / "logs" / "backtest.json"


def market_flags(spy, qqq):
    """Per date: SPY and QQQ both close above their 20 SMA."""
    ok = None
    for d in (spy, qqq):
        if d is None:
            continue
        f = d["close"] > d["close"].rolling(20).mean()
        ok = f if ok is None else (ok & f.reindex(ok.index, fill_value=False))
    return ok


def candidates(d, p):
    """Rows where the cheap MUSTs pass, so pullback_checks only runs on those."""
    c = d["close"]
    s20, s50 = c.rolling(20).mean(), c.rolling(50).mean()
    m = (s20 > s50) & (s50 > s50.shift(10)) & (c > s50) & (c > d["high"].shift(1))
    return [i for i in range(70, len(d)) if m.iloc[i]]


def play(d, i, t, p, breakeven=True):
    """Play a ticket signalled at the close of row i. Returns a trade dict or None."""
    if i + 1 >= len(d):
        return None
    entry, stop, target = t["entry"], t["stop"], t["target"]
    nxt = d.iloc[i + 1]
    if nxt["high"] < entry:
        return None                                   # never triggered
    fill = max(entry, float(nxt["open"]))
    risk = entry - stop
    sma50 = d["close"].rolling(50).mean()
    cur_stop, be_hit = stop, False
    last = min(len(d) - 1, i + p["time_stop_days"])
    for j in range(i + 1, last + 1):
        bar = d.iloc[j]
        if j == i + 1 and fill > entry and fill >= target:
            return dict(fill=fill, exit=fill, why="gap over target", j=j)
        if bar["low"] <= cur_stop:
            px = min(cur_stop, float(bar["open"])) if j > i + 1 else cur_stop
            return dict(fill=fill, exit=px, why="breakeven" if be_hit else "stop", j=j)
        if bar["high"] >= target:
            px = max(target, float(bar["open"])) if j > i + 1 else target
            return dict(fill=fill, exit=px, why="target", j=j)
        if bar["close"] < sma50.iloc[j]:
            return dict(fill=fill, exit=float(bar["close"]), why="under 50 SMA", j=j)
        if breakeven and not be_hit and bar["high"] >= entry + risk:
            be_hit, cur_stop = True, max(cur_stop, entry)
    if last < i + p["time_stop_days"]:
        return dict(fill=fill, exit=float(d["close"].iloc[last]), why="open", j=last)
    return dict(fill=fill, exit=float(d["close"].iloc[last]), why="time stop", j=last)


def run(bars, cfg, market=None, breakeven=True):
    p = cfg["pullback"]
    trades = []
    for tk, d in bars.items():
        busy_until = -1
        for i in candidates(d, p):
            if i <= busy_until:
                continue
            day = d.index[i].date()
            mk = None
            if market is not None:
                v = market.get(d.index[i])
                mk = None if v is None or pd.isna(v) else bool(v)
            r = swing.pullback_checks(tk, d.iloc[:i + 1], cfg, earnings_date=None,
                                      market_ok=mk, today=day)
            if not r.ticket:
                continue
            t = r.ticket
            res = play(d, i, t, p, breakeven)
            if not res:
                continue
            busy_until = res["j"]
            risk = t["entry"] - t["stop"]
            trades.append(dict(
                ticker=tk, date=str(day), score=r.score, entry=t["entry"], stop=t["stop"],
                target=t["target"], fill=round(res["fill"], 2), exit=round(res["exit"], 2),
                why=res["why"], days=res["j"] - i,
                r=round((res["exit"] - res["fill"]) / risk, 2) if risk > 0 else 0.0,
                pnl=round((res["exit"] - res["fill"]) * t["shares"], 2)))
    return trades


def summarize(trades):
    done = [t for t in trades if t["why"] != "open"]

    def stats(ts):
        if not ts:
            return dict(n=0, win=0.0, avg_r=0.0, total_r=0.0, pnl=0.0)
        wins = sum(1 for t in ts if t["r"] > 0)
        return dict(n=len(ts), win=round(100 * wins / len(ts), 1),
                    avg_r=round(sum(t["r"] for t in ts) / len(ts), 2),
                    total_r=round(sum(t["r"] for t in ts), 1),
                    pnl=round(sum(t["pnl"] for t in ts), 2))

    by_score = {s: stats([t for t in done if t["score"] == s])
                for s in sorted({t["score"] for t in done}, reverse=True)}
    exits = {}
    for t in done:
        exits[t["why"]] = exits.get(t["why"], 0) + 1
    return dict(all=stats(done), ticket=stats([t for t in done if t["score"] >= 8]),
                below=stats([t for t in done if t["score"] < 8]),
                by_score=by_score, exits=exits, open=len(trades) - len(done))


def text(result):
    s = result["summary"]
    a, tk, lo = s["all"], s["ticket"], s["below"]
    lines = [f"Pullback backtest {result['start']} to {result['end']}, {result['tickers']} stocks",
             f"8+/10 (would get a ticket): {tk['n']} trades, {tk['win']}% winners, "
             f"avg {tk['avg_r']:+.2f}R, total {tk['total_r']:+.1f}R",
             f"Under 8 (MUSTs pass, no ticket): {lo['n']} trades, {lo['win']}% winners, "
             f"avg {lo['avg_r']:+.2f}R"]
    for sc, st in s["by_score"].items():
        lines.append(f"  {sc}/10: {st['n']} trades, {st['win']}% win, avg {st['avg_r']:+.2f}R")
    lines.append("Exits: " + ", ".join(f"{k} {v}" for k, v in sorted(s["exits"].items(), key=lambda x: -x[1])))
    lines.append("No earnings filter in the past data, so some trades held through reports.")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=int, default=2)
    ap.add_argument("--no-breakeven", action="store_true", help="never move the stop to breakeven")
    args = ap.parse_args()
    import data
    cfg = tomllib.loads((HERE / "config.toml").read_text())
    uni = [t for t in cfg["swing"]["universe"] if t not in cfg["swing"].get("exclude", [])]
    bars = data.get_daily(uni + ["SPY", "QQQ"], period=f"{args.years + 1}y")
    data_print = research_store.frames_fingerprint(bars)
    mk = market_flags(bars.pop("SPY", None), bars.pop("QQQ", None))
    start = pd.Timestamp(dt.date.today() - dt.timedelta(days=365 * args.years)).tz_localize(data.CT)
    trades = [t for t in run(bars, cfg, mk, not args.no_breakeven) if pd.Timestamp(t["date"]).tz_localize(data.CT) >= start]
    result = dict(run=dt.datetime.now().isoformat(timespec="minutes"),
                  start=str(start.date()), end=str(dt.date.today()), tickers=len(bars),
                  breakeven=not args.no_breakeven, summary=summarize(trades), trades=trades)
    OUT.parent.mkdir(exist_ok=True)
    (OUT.with_name("backtest_no_be.json") if args.no_breakeven else OUT).write_text(json.dumps(result, indent=1))
    # the file above is the latest run for the dashboard; this one is kept for good
    research_store.save_run("pullback", result, dict(pullback=cfg["pullback"], swing=cfg["swing"], years=args.years,
                                                     breakeven=not args.no_breakeven), data_print)
    print(text(result))


if __name__ == "__main__":
    main()
