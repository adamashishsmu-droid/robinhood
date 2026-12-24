"""Backtest lane 1 (scalp) on saved 5-minute bars, with the scanner's own checks and ticket math.

Every bar in the entry window (earlier on half days) gets a record: its checks, score and what a
trade there would have made. A rule set is then a filter over those records, so the live rules and a naive baseline
are compared on the same bars. This is the cleaned-up version of the Dec 22, 2026 test.

- Entry: next bar, at its open or the ticket price if lower; skipped if the bar never gets there, or if
  the next 5 minutes had no trades. None in the quiet time before a CPI, jobs or Fed release.
- Exit: stop or target (both in one bar counts as the stop), else the close at the flat time. The first
  bar can't win unless it opened at the ticket price or lower: its high may have come before the fill.
- One trade per ticker at a time. Costs: cents per share, round trip, over that trade's own stop distance.
- Ranges resample whole days, because trades on the same day move together.

The checks, score and stop come from rules.grade, which the live reviews use too. What it can't
show: real spreads and fills, and news. The current rules were chosen on Oct 1 to Dec 22, 2026, so only
later days are a fair test of them.

This is method 2 (Dec 23, 2026). Records saved before it have no "risk" column and are still worked out
the old way, so the original test reproduces; TRIAL.md lists what changed.

    python3 scalp_backtest.py                     # all saved bars (archive/bars_5m)
    python3 scalp_backtest.py --since 2026-12-23  # only days the rules weren't chosen on
    python3 scalp_backtest.py --records FILE      # reuse saved records, such as the original test
"""
import argparse
import collections
import datetime as dt
import random
import statistics
import tomllib
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pandas as pd

import indicators as ind
import research_store as store
import rules

HERE = Path(__file__).resolve().parent
WINDOW = 150                      # bars each check sees (about 2 days), as in the original test
EXIT = (14, 20)                   # start of the last bar held on a normal day
METHOD = 2
BAR = dt.timedelta(minutes=5)
MIN_DAYS = 10                     # fewer days than this can't support a range
RECORD_COLS = ["ticker", "time", "market", "score", "vwap_ok", "ema_ok", "adx_ok", "price", "r", "why", "exit_time",
               "risk"]            # entry minus stop, in dollars a share


def sides(cfg):
    return {**{t: "bull" for t in cfg["tickers"]["bull"]}, **{t: "inverse" for t in cfg["tickers"]["inverse"]}}


def market_by_time(bars, cfg):
    """{bar time: risk_on | risk_off | mixed}, using only bars up to that time."""
    states = collections.defaultdict(list)
    for t in cfg["market"]["index_etfs"]:
        b = bars[t]
        for i in range(len(b)):
            w = b.iloc[max(0, i - WINDOW + 1):i + 1]
            p = w["close"].iloc[-1]
            vwap, e9 = ind.session_vwap(w).iloc[-1], ind.ema(w["close"], 9).iloc[-1]
            states[b.index[i]].append((p > vwap and p > e9, p < vwap and p < e9))
    n = len(cfg["market"]["index_etfs"])
    return {ts: "unknown" if len(s) < n else "risk_on" if all(a for a, _ in s)
            else "risk_off" if all(b for _, b in s) else "mixed" for ts, s in states.items()}


def play(future, entry, stop, target, exit_at=EXIT):
    """(R, why, exit time) for a ticket, or None if the next bar never reached the entry."""
    if future.empty or future["low"].iloc[0] > entry:
        return None
    fill = min(entry, float(future["open"].iloc[0]))
    if fill <= stop:                          # opened under the stop: out again at once
        return 0.0, "stop", future.index[0]
    out = None
    for j, (ts, bar) in enumerate(future.iterrows()):
        if (ts.hour, ts.minute) > exit_at:
            break
        if bar["low"] <= stop:
            out = (min(stop, float(bar["open"])), "stop", ts)
            break
        if bar["high"] >= target and (j or bar["open"] <= entry):
            out = (target, "target", ts)
            break
        out = (float(bar["close"]), "flat", ts)
    return ((out[0] - fill) / (entry - stop), out[1], out[2]) if out else None


def ticker_records(args):
    import scanner
    ticker, side, b, market, cfg = args
    out, hours = [], {}
    for i in range(WINDOW, len(b) - 1):
        ts = b.index[i]
        now = ts + BAR
        if ts.date() not in hours:
            hours[ts.date()] = scanner.windows(ts, cfg)
        w = hours[ts.date()]
        if not w or not w["first_entry"] <= ts <= w["last_entry"] - BAR or b.index[i + 1] != now \
                or scanner.in_event_quiet(now, cfg):
            continue
        mk = market.get(ts, "unknown")
        price = float(b["close"].iloc[i])
        r = rules.grade(ticker, side, b.iloc[i - WINDOW + 1:i + 1], now, cfg, price - 0.01, price, mk)
        if not r.ticket:                     # not enough history, or the stop is too wide for the risk cap
            continue
        musts = {n: bool(ok) for n, ok, _ in r.musts}
        future = b.iloc[i + 1:i + 100]
        k, last = r.ticket, w["flat"] - BAR
        res = play(future[future.index.date == ts.date()], k["entry"], k["stop"], k["target"], (last.hour, last.minute))
        if res:
            out.append((ticker, ts, mk, r.score, musts["VWAP"], musts["EMA"], musts["ADX"], r.price, *res,
                        k["entry"] - k["stop"]))
    return out


def build_records(bars, cfg, workers=4):
    market = market_by_time(bars, cfg)
    jobs = [(t, s, bars[t], market, cfg) for t, s in sides(cfg).items() if t in bars]
    if workers > 1:
        with ProcessPoolExecutor(workers) as ex:
            parts = list(ex.map(ticker_records, jobs))
    else:
        parts = map(ticker_records, jobs)
    return pd.DataFrame([r for p in parts for r in p], columns=RECORD_COLS)


def read_records(path):
    d = pd.read_csv(path)
    for c in ("time", "exit_time"):
        d[c] = pd.to_datetime(d[c], utc=True).dt.tz_convert("America/Chicago")
    return d


def rule_sets(cfg):
    side = sides(cfg)

    def aligned(r):
        return rules.with_market(side[r.ticker], r.market)

    def musts(r):
        return r.vwap_ok and r.ema_ok and r.adx_ok and aligned(r)

    def live(r):
        decided = r.time + BAR if hasattr(r, "risk") else r.time       # the bar has to finish first
        return musts(r) and r.score >= rules.needed_score(decided, cfg, ticker=r.ticker)
    return {"live rules": live,
            "live rules, bull ETFs only": lambda r: side[r.ticker] == "bull" and live(r),
            "MUSTs only, score ignored": musts,
            "baseline: any bar, with the market": aligned}


def pick(records, keep):
    """Trades a rule set would take: in time order, one at a time per ticker."""
    out, busy = [], {}
    for r in records.sort_values(["ticker", "time"]).itertuples(index=False):
        if r.ticker in busy and r.time <= busy[r.ticker]:
            continue
        if keep(r):
            out.append(r)
            busy[r.ticker] = r.exit_time
    return out


def stop_fractions(records, target_pct):
    """Typical stop distance per ticker as a fraction of price, from trades that hit the target."""
    hit = records[(records["why"] == "target") & (records["r"] > 0.05)]
    return (target_pct / 100 / hit["r"]).groupby(hit["ticker"]).median().to_dict()


def after_costs(t, cents, fracs):
    """R after costs, or None for an old record whose stop size can't be worked out."""
    if hasattr(t, "risk"):
        return t.r - cents / 100 / t.risk
    return t.r - cents / 100 / (fracs[t.ticker] * t.price) if t.ticker in fracs else None


def between(records, since=None, until=None):
    day = records["time"].dt.date
    return records[(day >= (since or dt.date.min)) & (day <= (until or dt.date.max))]


def stats(trades, cents, fracs, draws=2000, seed=1):
    days = collections.defaultdict(list)
    for t in trades:
        r = after_costs(t, cents, fracs)
        if r is not None:
            days[t.time.date()].append(r)
    if not days:
        return dict(n=0, days=0, avg_r=None, low=None, high=None)
    sums = [(sum(v), len(v)) for v in days.values()]
    n = sum(b for _, b in sums)
    out = dict(n=n, days=len(days), avg_r=round(sum(a for a, _ in sums) / n, 4), low=None, high=None)
    if len(days) < MIN_DAYS:
        return out
    rnd = random.Random(seed)
    boots = []
    for _ in range(draws):
        s = rnd.choices(sums, k=len(sums))
        boots.append(sum(a for a, _ in s) / sum(b for _, b in s))
    cuts = statistics.quantiles(boots, n=40)
    return dict(out, low=round(cuts[0], 4), high=round(cuts[-1], 4))


def edge(records, cfg, cents, since=None, until=None, draws=2000, seed=1):
    """Live rules minus the baseline, resampling the same days for both."""
    fracs = stop_fractions(records, cfg["scalp"]["target_pct"])
    records = between(records, since, until)
    sets, days = rule_sets(cfg), collections.defaultdict(lambda: [0.0, 0, 0.0, 0])
    for k, name in ((0, "live rules"), (2, "baseline: any bar, with the market")):
        for t in pick(records, sets[name]):
            r = after_costs(t, cents, fracs)
            if r is not None:
                d = days[t.time.date()]
                d[k] += r
                d[k + 1] += 1
    rows = list(days.values())
    gap = lambda s: sum(d[0] for d in s) / sum(d[1] for d in s) - sum(d[2] for d in s) / sum(d[3] for d in s)
    if not sum(d[1] for d in rows) or not sum(d[3] for d in rows):
        return dict(days=len(rows), diff=None, low=None, high=None)
    out = dict(days=len(rows), diff=round(gap(rows), 4), low=None, high=None)
    if len(rows) >= MIN_DAYS:
        rnd = random.Random(seed)
        samples = (rnd.choices(rows, k=len(rows)) for _ in range(draws))
        cuts = statistics.quantiles([gap(s) for s in samples if sum(d[1] for d in s) and sum(d[3] for d in s)], n=40)
        out.update(low=round(cuts[0], 4), high=round(cuts[-1], 4))
    return out


def summarize(records, cfg, cents=(0, 1, 2), since=None, until=None):
    # For old records, stop sizes come from every record: a short period may have no winner for some ticker, and
    # leaving that ticker out would drop only losing trades.
    fracs = stop_fractions(records, cfg["scalp"]["target_pct"])
    records = between(records, since, until)
    out = {}
    for name, keep in rule_sets(cfg).items():
        trades = pick(records, keep)
        out[name] = {f"{c}c": stats(trades, c, fracs) for c in cents}
    return out


def text(summary):
    lines = []
    for name, by_cost in summary.items():
        n = next(iter(by_cost.values()))["n"]
        lines.append(f"{name} ({n} trades)")
        for c, s in by_cost.items():
            if s["n"]:
                span = (f"95% range {s['low']:+.3f} to {s['high']:+.3f}" if s["low"] is not None
                        else "too few days for a range")
                lines.append(f"  {c} costs: {s['avg_r']:+.3f}R, {span} ({s['days']} days)")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--records", help="reuse a saved records file instead of building from bars")
    ap.add_argument("--since", type=dt.date.fromisoformat, help="only trades from this day on")
    ap.add_argument("--until", type=dt.date.fromisoformat, help="only trades up to and including this day")
    args = ap.parse_args()
    cfg = tomllib.loads((HERE / "config.toml").read_text())      # never local.toml: runs save their settings
    if args.records:
        records, files = read_records(args.records), [args.records]
    else:
        bars, files = store.load_bars()
        if not bars:
            ap.exit(1, "No saved bars yet: run python3 research_store.py\n")
        records = build_records(bars, cfg)
    used = between(records, args.since, args.until)
    if used.empty:
        ap.exit(1, "No trades to test in that period yet.\n")
    result = dict(start=str(used["time"].min().date()), end=str(used["time"].max().date()),
                  records=len(used), summary=summarize(records, cfg, since=args.since, until=args.until))
    settings = dict(scalp=cfg["scalp"], tickers=cfg["tickers"], market=cfg["market"],
                    source=args.records or "archive/bars_5m", since=args.since, until=args.until, method=METHOD if "risk" in records else 1)
    path = store.save_run("scalp", result, settings, store.fingerprint(files))
    if not args.records:
        records.assign(time=[t.isoformat() for t in records["time"]],
                       exit_time=[t.isoformat() for t in records["exit_time"]]).to_csv(
                           path.with_suffix(".records.csv.gz"), index=False)
    print(f"Scalp backtest {result['start']} to {result['end']}, {len(used):,} bars")
    print(text(result["summary"]))
    print(f"Saved {path.relative_to(HERE)}")


if __name__ == "__main__":
    main()
