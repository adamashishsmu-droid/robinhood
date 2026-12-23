"""Where the scalp trial stands, against the terms frozen in trial.toml (explained in TRIAL.md).

    python3 trial.py            real fills plus the backtest on unseen days (about a minute)
    python3 trial.py --fills    real fills only
"""
import argparse
import datetime as dt
import json
import math
import statistics
import tomllib
from pathlib import Path

import positions as pos
import signals

HERE = Path(__file__).resolve().parent


def terms(path=None):
    return tomllib.loads(Path(path or HERE / "trial.toml").read_text())


def frozen_problem(cfg, t):
    """Why the frozen rules no longer match the code, or ""."""
    now = signals.rule_version(cfg, "scalp")
    return "" if now == t["scalp_version"] else (
        f"the scalp rules changed ({t['scalp_version']} is frozen, the code is {now}). "
        "Undo the change, or restart the trial: new version and new dates in trial.toml")


def fills(trades, t):
    """Real scalps closed since the trial began. Trades opened before it are left out."""
    rows = [x for x in trades if x["lane"] == "scalp" and x["opened"] >= t["fills_from"]]
    day, night = [x for x in rows if not x.get("overnight")], [x for x in rows if x.get("overnight")]
    slips = [x["slip_cents"] for x in rows if "slip_cents" in x]
    r = [x["r"] for x in day if x.get("r") is not None]
    return dict(n=len(rows), pnl=round(sum(x["pnl"] for x in rows), 2), own=sum(x.get("signal", "own") == "own" for x in rows),
                overnight=len(night), overnight_pnl=round(sum(x["pnl"] for x in night), 2), with_r=len(r),
                avg_r=round(sum(r) / len(r), 2) if r else None, slips=len(slips),
                median_slip=statistics.median(slips) if slips else None)


def stops(f, t):
    out = []
    if f["pnl"] <= -t["max_loss"]:
        out.append(f"real scalps have lost ${-f['pnl']:,.2f} (limit ${t['max_loss']:,.0f})")
    if f["slips"] >= t["min_fills"] and f["median_slip"] > t["max_median_slip_cents"]:
        out.append(f"the typical fill is {f['median_slip']:.0f}c over the ask (limit {t['max_median_slip_cents']}c)")
    return out


def cost(f, t):
    """Whole cents: the assumed cost, or the real typical slippage once it's known and higher."""
    known = f["median_slip"] if f["slips"] >= t["min_fills"] else 0
    return max(t["cost_cents"], math.ceil(known))


def decision(today, t, live, lead, stopped):
    """The verdict the frozen terms give today. live and lead are stats dicts, or None if not run."""
    if stopped:
        return "STOP: " + "; ".join(stopped)
    day = today.isoformat()
    if day < t["interim_review"]:
        return f"Running. Next decision on the edge: {t['interim_review']}."
    if not live or live.get("avg_r") is None:
        return "A review is due: run the backtest part too."
    if day < t["final_review"]:
        return ("STOP: 0R or less after costs at the interim review." if live["avg_r"] <= 0 else
                f"Continue. Final review: {t['final_review']}.")
    good = all(x and x.get("low") is not None and x["low"] > 0 for x in (live, lead))
    return "PASS" if good else "FAIL: the edge wasn't shown. Stop the lane or cut it to half risk."


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fills", action="store_true")
    args = ap.parse_args()
    cfg, t = tomllib.loads((HERE / "config.toml").read_text()), terms()
    f = fills(pos.journal(), t)
    print(f"Scalp trial, rules {t['scalp_version']}")
    problem = frozen_problem(cfg, t)
    if problem:
        print("!! " + problem)
    print(f"\nReal scalps opened since {t['fills_from']}: {f['n']}, P&L ${f['pnl']:,.2f}")
    if f["n"]:
        print(f"  same-day average {f['avg_r'] if f['avg_r'] is not None else '-'}R over {f['with_r']} with a known stop; "
              f"{f['own']} your own idea; {f['overnight']} held overnight (${f['overnight_pnl']:,.2f})")
        print(f"  typical fill vs the ask: {f['median_slip']:+.1f}c ({f['slips']} linked)" if f["slips"] else
              "  no fill is linked to a GO yet, so slippage is unknown")
    live = lead = None
    if not args.fills:
        import research_store as store
        import scalp_backtest as sb
        bars, files = store.load_bars()
        since, cents = dt.date.fromisoformat(t["backtest_from"]), cost(f, t)
        if bars and max(b.index[-1] for b in bars.values()).date() >= since:
            records = sb.build_records(bars, cfg)
            s = sb.summarize(records, cfg, sorted({cents, t["stress_cents"]}), since)
            live, lead = s["live rules"][f"{cents}c"], sb.edge(records, cfg, cents, since)
            store.save_run("trial", dict(summary=s, lead=lead, fills=f), dict(trial=t, scalp=cfg["scalp"]), store.fingerprint(files))
            print(f"\nBacktest on unseen days, from {since}\n" + sb.text(s))
            span = f"95% range {lead['low']:+.3f} to {lead['high']:+.3f}" if lead["low"] is not None else "too few days for a range"
            if lead["diff"] is not None:
                print(f"lead over the baseline after {cents}c: {lead['diff']:+.3f}R, {span}")
    print("\n" + decision(dt.date.today(), t, live, lead, stops(f, t)))


if __name__ == "__main__":
    main()
