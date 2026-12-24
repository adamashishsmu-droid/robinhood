"""Where the scalp trial stands, against the terms frozen in trial.toml (explained in TRIAL.md).

    python3 trial.py            real fills plus the backtest on unseen days (about a minute)
                                once a review is due, this decides it and saves the decision for good
    python3 trial.py --fills    real fills only
"""
import argparse
import datetime as dt
import json
import math
import os
import statistics
import tomllib
from pathlib import Path

import positions as pos
import signals

HERE = Path(__file__).resolve().parent
DECISIONS = HERE / "archive" / "trial_decisions.json"


def terms(path=None):
    return tomllib.loads(Path(path or HERE / "trial.toml").read_text())


def frozen_problem(cfg, t):
    """Why the frozen rules no longer match the code, or ""."""
    now = signals.rule_version(cfg, "scalp")
    return "" if now == t["scalp_version"] else (
        f"the scalp rules changed ({t['scalp_version']} is frozen, the code is {now}). "
        "Undo the change, or restart the trial: new version and new dates in trial.toml")


def fills(trades, t, opened=(), until="9999"):
    """Real scalps closed since the trial began. Trades opened before it are left out.
    Slippage is known at the buy, so it counts from `opened` without waiting for the sale."""
    mine = lambda rows: [x for x in rows if x["lane"] == "scalp" and x["opened"] >= t["fills_from"]
                         and x.get("date", "") <= until]
    rows = mine(trades)
    day, night = [x for x in rows if not x.get("overnight")], [x for x in rows if x.get("overnight")]
    slips = [round((x["entry"] - x["plan_ask"]) * 100, 1) for x in mine(opened) if x.get("plan_ask")]
    r = [x["r"] for x in day if x.get("r") is not None]
    total = worst = 0.0                 # the lowest the running total has been: later winners don't undo a stop
    for x in rows:
        total += x["pnl"]
        worst = min(worst, total)
    return dict(n=len(rows), worst=round(worst, 2), pnl=round(sum(x["pnl"] for x in rows), 2), own=sum(x.get("signal", "own") == "own" for x in rows),
                overnight=len(night), overnight_pnl=round(sum(x["pnl"] for x in night), 2), with_r=len(r),
                avg_r=round(sum(r) / len(r), 2) if r else None, slips=len(slips),
                median_slip=statistics.median(slips) if slips else None)


def stops(f, t):
    out = []
    if f["worst"] <= -t["max_loss"]:
        out.append(f"real scalps lost ${-f['worst']:,.2f} (limit ${t['max_loss']:,.0f})")
    if f["slips"] >= t["min_fills"] and f["median_slip"] > t["max_median_slip_cents"]:
        out.append(f"the typical fill is {f['median_slip']:.0f}c over the ask (limit {t['max_median_slip_cents']}c)")
    return out


def _decisions(t, path=None):
    """What this rule version's trial has already decided. A decision is written once and never changed."""
    try:
        return json.loads(Path(path or DECISIONS).read_text()).get(t["scalp_version"], {})
    except FileNotFoundError:
        return {}


def _write(path, every):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(every, indent=1))
    os.replace(tmp, path)


def keep(t, name, value, path=None):
    """Save a decision unless there is one already. Returns the one that stands."""
    path = Path(path or DECISIONS)
    path.parent.mkdir(exist_ok=True)
    with pos._lock(path):
        every = json.loads(path.read_text()) if path.exists() else {}
        mine = every.setdefault(t["scalp_version"], {})
        if name not in mine:
            mine[name] = dict(value, decided=dt.datetime.now().isoformat(timespec="seconds"))
            _write(path, every)
        return mine[name]


def undo_stop(why, book=pos.PATH, path=None):
    """Take back a stop that came from a wrong entry, once logs/trades.jsonl is corrected. Refused if the corrected
    trades reach a limit anyway, or if a review made the decision. What was undone stays on file."""
    t, path = terms(), Path(path or DECISIONS)
    trades = pos.journal(book)
    if len(why.split()) < 3:
        raise ValueError("say what was wrong, in a few words")
    with pos._lock(path):
        every = json.loads(path.read_text()) if path.exists() else {}
        mine = every.get(t["scalp_version"], {})
        if "stop" not in mine:
            raise ValueError("the trial isn't stopped")
        if mine["stop"].get("by") == "review":
            raise ValueError("a review stopped the trial, and that can't be undone")
        if stops(fills(trades, t, pos.opened_trades(book)), t):
            raise ValueError("the trades on file still reach a stop limit")
        mine.setdefault("undone", []).append(dict(mine.pop("stop"), undone_because=why, undone=str(dt.date.today())))
        _write(path, every)


def live_stop(book=pos.PATH, path=None):
    """Why no more scalps may be recommended, or "". Every scalp review asks this. A stop is permanent."""
    t = terms()
    try:
        kept = _decisions(t, path)
        if "stop" not in kept:
            why = stops(fills(pos.journal(book), t, pos.opened_trades(book)), t)
            if not why:
                return ""
            return keep(t, "stop", {"why": "; ".join(why), "on": dt.date.today().isoformat(), "by": "limit"}, path)["why"]
        return kept["stop"]["why"]
    except (OSError, ValueError, KeyError) as e:
        return f"its saved decisions can't be read ({type(e).__name__})"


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


def backtest(records, cfg, t, f, until):
    """(summary, live stats, lead stats) for the unseen days up to and including `until`."""
    import scalp_backtest as sb
    cents, since = cost(f, t), dt.date.fromisoformat(t["backtest_from"])
    s = sb.summarize(records, cfg, sorted({cents, t["stress_cents"]}), since, until)
    return s, s["live rules"][f"{cents}c"], sb.edge(records, cfg, cents, since, until)


def reviews(today, t, bars, records_fn, cfg, trades, opened, skip=(), path=None):
    """Decide each review that has come due and has no decision yet, using data up to its own date and
    nothing later. A decision is saved once, so running this again can't change it."""
    import research_store as store
    out = []
    for name in ("interim", "final"):
        kept, due = _decisions(t, path), dt.date.fromisoformat(t[f"{name}_review"])
        if today < due or kept.get("stop", {}).get("on", "9999") <= due.isoformat():
            break                        # not due, or already stopped by then; a later stop doesn't rewrite a review
        if name in kept:
            continue
        gaps = store.missing(bars, cfg, dt.date.fromisoformat(t["backtest_from"]), due, skip)
        if gaps:
            return out, (f"The {name} review ({due}) can't be decided: bars are missing for " + "; ".join(gaps[:5]) +
                         (f" and {len(gaps) - 5} more days" if len(gaps) > 5 else "") +
                         ". The evening job fills gaps for about 60 days. If a day is lost for good, leave it "
                         "out with --without YYYY-MM-DD; the decision records that.")
        f = fills(trades, t, opened, due.isoformat())
        _, live, lead = backtest(records_fn(skip), cfg, t, f, due)
        if live["avg_r"] is None:
            return out, f"The {name} review ({due}) can't be decided: no backtest trades."
        said = decision(due, t, live, lead, stops(f, t))
        keep(t, name, dict(decision=said, through=str(due), live=live, lead=lead, fills=f,
                           left_out=[str(d) for d in skip]), path)
        if said.startswith("STOP"):
            keep(t, "stop", {"why": f"{name} review: {said[6:]}", "on": due.isoformat(), "by": "review"}, path)
        out.append(f"{name} review: {said}")
    return out, ""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fills", action="store_true")
    ap.add_argument("--without", action="append", default=[], type=dt.date.fromisoformat, metavar="DAY",
                    help="leave out a day whose bars are lost for good")
    ap.add_argument("--undo-stop", metavar="WHY", help="after correcting a wrong trade in logs/trades.jsonl")
    args = ap.parse_args()
    if args.undo_stop:
        try:
            undo_stop(args.undo_stop)
        except ValueError as e:
            ap.exit(1, f"Not undone: {e}.\n")
        return print("The stop is undone. The reason is saved with it.")
    cfg, t = tomllib.loads((HERE / "config.toml").read_text()), terms()
    print(f"Scalp trial, rules {t['scalp_version']}")
    problem = frozen_problem(cfg, t)
    if problem:
        ap.exit(1, f"Can't judge the trial: {problem}\n")
    trades, opened, today = pos.journal(), pos.opened_trades(), dt.date.today()
    f = fills(trades, t, opened)
    print(f"\nReal scalps opened since {t['fills_from']}: {f['n']} closed, P&L ${f['pnl']:,.2f}")
    if f["n"]:
        print(f"  same-day average {f['avg_r'] if f['avg_r'] is not None else '-'}R over {f['with_r']} with a known stop; "
              f"{f['own']} your own idea; {f['overnight']} held overnight (${f['overnight_pnl']:,.2f})")
    print(f"  typical fill vs the ask: {f['median_slip']:+.1f}c ({f['slips']} linked)" if f["slips"] else
          "  no fill is linked to a GO yet, so slippage is unknown")
    waiting = ""
    if not args.fills:
        import research_store as store
        import scalp_backtest as sb
        bars, files = store.load_bars()
        since, built = dt.date.fromisoformat(t["backtest_from"]), []

        def records(skip=()):
            if not built:
                built.append(sb.build_records(bars, cfg))
            return built[0][~built[0]["time"].dt.date.isin(list(skip))]
        _, waiting = reviews(today, t, bars, records, cfg, trades, opened, args.without)
        last = max((b.index[-1] for b in bars.values()), default=None)
        if last is not None and last.date() >= since:
            s, live, lead = backtest(records(args.without), cfg, t, f, None)
            gaps = store.missing(bars, cfg, since, last.date(), args.without)
            store.save_run("trial", dict(summary=s, lead=lead, fills=f, missing=gaps),
                           dict(trial=t, scalp=cfg["scalp"], method=sb.METHOD, left_out=args.without), store.fingerprint(files))
            print(f"\nPROGRESS ONLY, not a decision. Backtest on unseen days, {since} to {last.date()}\n" + sb.text(s))
            span = f"95% range {lead['low']:+.3f} to {lead['high']:+.3f}" if lead["low"] is not None else "too few days for a range"
            if lead["diff"] is not None:
                print(f"lead over the baseline after {cost(f, t)}c: {lead['diff']:+.3f}R, {span}")
            if gaps:
                print("Bars missing for " + "; ".join(gaps))
    stopped, kept = live_stop(), _decisions(t)
    print()
    for name in ("interim", "final"):
        if name in kept:
            print(f"Decided {kept[name]['decided'][:10]}, {name} review: {kept[name]['decision']}")
    if stopped:
        print(f"STOP: {stopped}")
    elif waiting:
        ap.exit(1, waiting + "\n")
    elif "final" not in kept:
        nxt = "final" if "interim" in kept else "interim"
        due = t[f"{nxt}_review"]
        print(f"Running. Next decision on the edge: {due}." if today.isoformat() < due else "A review is due: run without --fills.")


if __name__ == "__main__":
    main()
