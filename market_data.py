"""How long market data takes to arrive, and how a direct feed would compare. Reviews use one route only: Robinhood, through
live_grades.fetch. Nothing here changes a grade.

    python3 market_data.py                  how long the fetches took, and how many came back incomplete
    python3 market_data.py --compare SOXL   the same bars from Alpaca, next to Robinhood's (needs [alpaca] keys, one small Claude call)

Why the route hasn't changed: Alpaca's free plan has every exchange's trades only 15 minutes late, and its live feed is one
exchange with about 2-3% of the volume, so neither can grade a scalp now. Switching needs a live feed of all exchanges, and
matched sessions that show the same prices, volumes and decisions.
"""
import argparse
import datetime as dt
import json
import statistics
import time
from pathlib import Path

import pandas as pd

import alpaca

LOG = Path(__file__).resolve().parent / "logs" / "fetches.jsonl"
CT = "America/Chicago"
FIVE = pd.Timedelta(minutes=5)


def missing(calls, texts):
    """What was asked for and didn't come back."""
    import live_grades as lg
    bars, quotes = lg.parse(texts)
    return [f"{s} {args['interval']} bars" if "interval" in args else f"{s} quote" for _, args in calls for s in args["symbols"]
            if ((s, args["interval"]) not in bars if "interval" in args else s not in quotes)]


def timed(fetch, ticker, lane):
    """The same fetcher, with one line per attempt in logs/fetches.jsonl."""
    def go(calls, cfg):
        import signals
        row, t0 = dict(time=dt.datetime.now().astimezone().isoformat(), provider="robinhood", ticker=ticker, lane=lane, error=None), time.monotonic()
        try:
            texts = fetch(calls, cfg)
            row["missing"] = missing(calls, texts)
            return texts
        except Exception as e:
            row.update(error=type(e).__name__, missing=[])
            raise
        finally:
            signals.append(LOG, dict(row, seconds=round(time.monotonic() - t0, 2)))
    return go


def report(rows):
    done = sorted(r["seconds"] for r in rows)
    if not done:
        return "No fetches on file yet."
    p95 = done[-1] if len(done) < 20 else statistics.quantiles(done, n=20)[-1]
    bad = [r for r in rows if r["missing"]]
    return (f"{len(rows)} fetches from Robinhood: typical {statistics.median(done):.0f}s, slowest 5% over {p95:.0f}s\n"
            f"{len(bad)} of {len(rows)} came back incomplete, {sum(bool(r['error']) for r in rows)} failed or timed out"
            + "".join(f"\n  {r['time'][5:16].replace('T', ' ')} {r['ticker']}: no {', '.join(r['missing'])}" for r in bad[-5:]))


def alpaca_bars(cfg, symbol, start, end, fetch=None, tries=3, sleep=time.sleep):
    """5-minute bars of every exchange's trades from Alpaca, with where and when they came from. Read only."""
    out = dict(provider="alpaca sip", symbol=symbol, interval="5minute", start=start.isoformat(), end=end.isoformat(), bars=None, raw=None, error=None)
    for n in range(1, tries + 1):
        out.update(tries=n, asked_at=dt.datetime.now().astimezone().isoformat())
        t0 = time.monotonic()
        try:
            raw = alpaca.minute_bars(cfg, [symbol], start, end, "sip", fetch).get(symbol, [])
            out.update(raw=raw, error=None, seconds=round(time.monotonic() - t0, 2))
            break
        except Exception as e:                      # its text can quote the address, so only its name is kept
            out.update(error=type(e).__name__, seconds=round(time.monotonic() - t0, 2))
            if n < tries:
                sleep(2 ** n)
    if out["raw"]:
        d = pd.DataFrame(out["raw"], index=pd.to_datetime([b["t"] for b in out["raw"]], utc=True).tz_convert(CT))
        out["bars"] = d.groupby(d.index.floor("5min")).agg(open=("o", "first"), high=("h", "max"), low=("l", "min"), close=("c", "last"),
                                                           volume=("v", "sum"))
    return out


def differences(a, b):
    both = a.index.intersection(b.index)
    price = ((b.loc[both, "close"] / a.loc[both, "close"] - 1).abs() * 100).max() if len(both) else None
    total = a.loc[both, "volume"].sum()
    return dict(both=len(both), only_first=len(a.index.difference(b.index)), only_second=len(b.index.difference(a.index)),
                worst_price_pct=round(float(price), 3) if price is not None else None,
                volume_ratio=round(float(b.loc[both, "volume"].sum() / total), 3) if total else None)


def _score(cfg, ticker, bars, at):
    """The frozen grader on one feed's bars, both with the same made-up quote at the last price."""
    import live_grades as lg
    names = [ticker] + list(cfg["market"]["index_etfs"])
    last = {t: float(bars[t]["close"].iloc[-1]) for t in names}
    quotes = {t: dict(last=x, bid=x, ask=x, time=at.isoformat(), active=True) for t, x in last.items()}
    try:
        v = lg.grade_scalp({(t, "5minute"): bars[t] for t in names}, quotes, cfg, ticker, at, 0.0)
        return dict(score=v["score"], musts_pass=v["musts_pass"])
    except lg.DataProblem as e:
        return dict(score=None, musts_pass=False, problem=str(e))


def compare(cfg, ticker, now, fetch=None, alpaca_fetch=None):
    """The same finished bars from both feeds, and what the scalp grader says to each. Up to 16 minutes ago, which is as
    late as the free plan goes."""
    if not alpaca.enabled(cfg):
        raise ValueError("no Alpaca keys: add key_id and secret_key under [alpaca] in local.toml (a free account), then try again")
    import live_grades as lg
    calls = [c for c in lg.plan(cfg, ticker, "scalp", now) if c[0] == lg.HISTORICALS]
    t0 = time.monotonic()
    got = lg.parse((fetch or lg.fetch)(calls, cfg))[0]
    took, at = time.monotonic() - t0, (now - alpaca.SIP_DELAY).replace(second=0, microsecond=0)
    at -= dt.timedelta(minutes=at.minute % 5)
    first, second, out = {}, {}, dict(ticker=ticker, until=at.isoformat(), robinhood_seconds=round(took, 1), alpaca_seconds=0, bars={})
    for _, args in calls:
        t = args["symbols"][0]
        a = got.get((t, "5minute"))
        if a is None:
            raise ValueError(f"Robinhood sent no bars for {t}: try again")
        b = alpaca_bars(cfg, t, a.index[0].to_pydatetime(), at, alpaca_fetch)
        if b["bars"] is None:
            raise ValueError(f"Alpaca sent no bars for {t} ({b['error'] or 'empty answer'})")
        regular = lambda x: x[(x.index < at) & (x.index.time >= dt.time(8, 30)) & (x.index.time < dt.time(15, 0))]
        first[t], second[t] = regular(a), regular(b["bars"])
        out["bars"][t] = differences(first[t], second[t])
        out["alpaca_seconds"] = round(out["alpaca_seconds"] + b["seconds"], 1)
    return dict(out, robinhood=_score(cfg, ticker, first, at), alpaca=_score(cfg, ticker, second, at))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--compare", metavar="TICKER")
    args = ap.parse_args()
    if args.compare:
        import scanner
        try:
            print(json.dumps(compare(scanner.load_cfg(), args.compare.upper(), dt.datetime.now(scanner.CT)), indent=1))
        except ValueError as e:
            ap.exit(1, f"Not compared: {e}\n")
        return
    import signals
    print(report([r for r in signals._rows(LOG)]))


if __name__ == "__main__":
    main()
