"""Where the scalp trial stands, against the terms frozen in trial.toml (explained in TRIAL.md).

    python3 trial.py            real fills plus the backtest on unseen days (about a minute)
                                once a review is due, this decides it and saves the decision for good
    python3 trial.py --fills    real fills only
"""
import argparse
import datetime as dt
import decimal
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


def _over_ask(x):
    """Exact cents a fill was over the ask: 50.03 - 50.01 is 2, not 2.0000000000024."""
    d = lambda v: decimal.Decimal(str(v))
    return (d(x["entry"]) - d(x["plan_ask"])) * 100


def _slip_stop(linked, t):
    """The first median over the limit once there are enough fills, or None. Judged as each fill came in, so better
    fills later don't undo it."""
    cents = [_over_ask(x) for x in linked]
    for n in range(t["min_fills"], len(cents) + 1):
        typical = statistics.median(cents[:n])
        if typical > t["max_median_slip_cents"]:
            return dict(median=float(typical), fills=n)
    return None


def fills(trades, t, opened=(), until="9999"):
    """Real scalps closed since the trial began. Trades opened before it are left out.
    Slippage is known at the buy, so it counts from `opened` without waiting for the sale."""
    mine = lambda rows: [x for x in rows if x["lane"] == "scalp" and x["opened"] >= t["fills_from"]
                         and x.get("date", "") <= until]
    rows = mine(trades)
    day, night = [x for x in rows if not x.get("overnight")], [x for x in rows if x.get("overnight")]
    linked = [x for x in mine(opened) if x.get("plan_ask")]
    slips = [round((x["entry"] - x["plan_ask"]) * 100, 1) for x in linked]
    r = [x["r"] for x in day if x.get("r") is not None]
    total = worst = 0.0                 # the lowest the running total has been: later winners don't undo a stop
    for x in rows:
        total += x["pnl"]
        worst = min(worst, total)
    return dict(n=len(rows), worst=round(worst, 2), pnl=round(sum(x["pnl"] for x in rows), 2), own=sum(x.get("signal", "own") == "own" for x in rows),
                overnight=len(night), overnight_pnl=round(sum(x["pnl"] for x in night), 2), with_r=len(r),
                avg_r=round(sum(r) / len(r), 2) if r else None, slips=len(slips),
                median_slip=statistics.median(slips) if slips else None,
                slip_stop=_slip_stop(linked, t))


def stops(f, t):
    out = []
    if f["worst"] <= -t["max_loss"]:
        out.append(f"real scalps lost ${-f['worst']:,.2f} (limit ${t['max_loss']:,.0f})")
    if f["slip_stop"]:
        out.append(f"the typical fill was {round(f['slip_stop']['median'], 2):g}c over the ask after {f['slip_stop']['fills']} fills "
                   f"(limit {t['max_median_slip_cents']}c)")
    return out


def _decisions(t, path=None):
    """What this rule version's trial has already decided. A decision is written once and never changed."""
    try:
        kept = json.loads(Path(path or DECISIONS).read_text()).get(t["scalp_version"], {})
    except FileNotFoundError:
        return {}
    if not isinstance(kept, dict):
        raise ValueError("not a list of decisions")
    return kept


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


def _review_stop(kept):
    """A review that said to stop does so by itself, even if a crash came before the stop was saved too."""
    for name, good in (("interim", ("Continue",)), ("final", ("PASS",))):
        if name in kept and not kept[name]["decision"].startswith(good):
            return f"{name} review: {kept[name]['decision']}"
    return ""


def review_due(today, path=None):
    """The review that has come due and isn't decided yet, as ("interim" or "final", its date), or None."""
    t = terms()
    kept = _decisions(t, path)
    return next(((n, t[f"{n}_review"]) for n in ("interim", "final")
                 if n not in kept and today.isoformat() >= t[f"{n}_review"] and "stop" not in kept), None)


def live_stop(book=pos.PATH, path=None, today=None):
    """Why no more scalps may be recommended, or "". Every scalp review asks this. A stop is permanent. An undecided
    review or damaged records also pause them, until that's dealt with; neither is saved as a decision."""
    try:
        t = terms()
        kept = _decisions(t, path)
        if "stop" not in kept:
            said = _review_stop(kept)
            if said:
                return said
            bad = pos.problems(book)
            if bad:
                return f"the trade records need a look first: {bad[0]}"
            due = review_due(today or dt.date.today(), path)
            if due and (today or dt.date.today()).isoformat() > due[1]:
                return f"the {due[0]} review was due {due[1]} and isn't decided: run python3 trial.py"
            why = stops(fills(pos.journal(book), t, pos.opened_trades(book)), t)
            if not why:
                return ""
            return keep(t, "stop", {"why": "; ".join(why), "on": dt.date.today().isoformat(), "by": "limit"}, path)["why"]
        return kept["stop"]["why"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        return f"the trial's files can't be read ({type(e).__name__})"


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


def _left_out(asked, bars, cfg, known):
    """(days to leave out, why not). Only a day with a hole nobody can explain may go, and only with a reason."""
    import research_store as store
    for day, why in asked.items():
        if len(str(why or "").split()) < 3:
            return {}, f"To leave out {day}, say why in a few words: --because \"...\""
        if not store.missing(bars, cfg, day, day, (), known):
            return {}, f"{day} is complete, so it can't be left out."
    return dict(asked), ""


def _basis(t, cfg, bars, due, skip, cents, known):
    """Everything a decision rests on, saved with it."""
    import inspect
    import research_store as store
    import scalp_backtest as sb
    draws = inspect.signature(sb.stats).parameters
    return dict(trial=t["scalp_version"], method=sb.METHOD, since=t["backtest_from"], through=str(due), cost_cents=cents,
                seed=draws["seed"].default, draws=draws["draws"].default, commit=signals.commit(),
                settings={s: cfg[s] for s in ("scalp", "market", "tickers", "schedule", "calendar")},
                data_fingerprint=store.frames_fingerprint(store.up_to(store.leave_out(bars, skip), due)),
                quiet_slots=sum(map(len, known.values())), left_out={str(d): why for d, why in skip.items()})


def reviews(today, t, bars, records_fn, cfg, trades, opened, skip=None, path=None):
    """Decide each review that has come due and has no decision yet, using data up to its own date and
    nothing later. A decision is saved once, with what it rests on, so running this again can't change it.
    skip is {day: why}: a day left out of the first review stays out of the second."""
    import research_store as store
    out, known = [], store.quiet_slots()
    start = store.sessions_before(dt.date.fromisoformat(t["backtest_from"]), 2, cfg)      # the first indicators reach back that far
    for name in ("interim", "final"):
        kept, due = _decisions(t, path), dt.date.fromisoformat(t[f"{name}_review"])
        if today < due or kept.get("stop", {}).get("on", "9999") <= due.isoformat():
            break                        # not due, or already stopped by then; a later stop doesn't rewrite a review
        if name in kept:
            continue
        left, no = _left_out({d: why for d, why in (skip or {}).items() if d <= due}, bars, cfg, known)
        if no:
            return out, no
        before = (kept.get("interim", {}).get("basis") or {}).get("left_out", {})
        left = {**left, **{dt.date.fromisoformat(d): why for d, why in before.items()}}
        gaps = store.missing(bars, cfg, start, due, left, known)
        if gaps:
            return out, (f"The {name} review ({due}) can't be decided: bars are missing for " + "; ".join(gaps[:5]) +
                         (f" and {len(gaps) - 5} more days" if len(gaps) > 5 else "") +
                         ". The evening job fills gaps for about 60 days. If a day is lost for good, leave it "
                         "out with --without YYYY-MM-DD --because \"why\"; the decision records that.")
        f = fills(trades, t, opened, due.isoformat())
        _, live, lead = backtest(records_fn(left), cfg, t, f, due)
        if live["avg_r"] is None:
            return out, f"The {name} review ({due}) can't be decided: no backtest trades."
        said = decision(due, t, live, lead, stops(f, t))
        keep(t, name, dict(decision=said, through=str(due), live=live, lead=lead, fills=f,
                           basis=_basis(t, cfg, bars, due, left, cost(f, t), known)), path)
        if said.startswith("STOP"):
            keep(t, "stop", {"why": f"{name} review: {said[6:]}", "on": due.isoformat(), "by": "review"}, path)
        out.append(f"{name} review: {said}")
    return out, ""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--fills", action="store_true")
    ap.add_argument("--without", action="append", default=[], type=dt.date.fromisoformat, metavar="DAY",
                    help="leave out a day whose bars are lost for good")
    ap.add_argument("--because", default="", metavar="WHY", help="why that day can't be repaired; saved with the decision")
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
        since, built = dt.date.fromisoformat(t["backtest_from"]), {}
        without = {d: args.because for d in args.without}

        def records(skip=()):
            key = tuple(sorted(skip))
            if key not in built:                # rebuilt without those days, so they feed no later indicator
                built[key] = sb.build_records(store.leave_out(bars, key), cfg)
            return built[key]
        _, waiting = reviews(today, t, bars, records, cfg, trades, opened, without)
        last = max((b.index[-1] for b in bars.values()), default=None)
        if last is not None and last.date() >= since:
            s, live, lead = backtest(records(without), cfg, t, f, None)
            known = store.quiet_slots()
            gaps = store.missing(bars, cfg, since, last.date(), without, known)
            other = sb.scan_report(sb.build_scans(store.leave_out(bars, without), cfg, known), cfg, cost(f, t), since)
            store.save_run("trial", dict(summary=s, lead=lead, fills=f, missing=gaps, second_method=other),
                           dict(trial=t, scalp=cfg["scalp"], method=sb.METHOD, left_out={str(d): why for d, why in without.items()}), store.fingerprint(files))
            print(f"\nPROGRESS ONLY, not a decision. Backtest on unseen days, {since} to {last.date()}\n" + sb.text(s))
            span = f"95% range {lead['low']:+.3f} to {lead['high']:+.3f}" if lead["low"] is not None else "too few days for a range"
            if lead["diff"] is not None:
                print(f"lead over the baseline after {cost(f, t)}c: {lead['diff']:+.3f}R, {span}")
            m = other["live rules"]
            if m["avg_r"] is not None:
                print(f"\nFor information only, on the scanner's own clock (method 3): {m['avg_r']:+.3f}R over {m['n']} trades, "
                      f"{m['unresolved']} unresolved, {m['no_fill']} not filled" + (
                          "\nThe two methods disagree on whether the rules make money. The registered one still decides."
                          if s["live rules"][f"{cost(f, t)}c"]["avg_r"] is not None and
                          (m["avg_r"] > 0) != (s["live rules"][f"{cost(f, t)}c"]["avg_r"] > 0) else ""))
            if gaps:
                print("Bars missing for " + "; ".join(gaps))
    stopped, kept = live_stop(), _decisions(t)
    print()
    for name in ("interim", "final"):
        if name in kept:
            print(f"Decided {kept[name]['decided'][:10]}, {name} review: {kept[name]['decision']}")
    if stopped:
        print(f"{'STOP' if 'stop' in kept or _review_stop(kept) else 'PAUSED'}: {stopped}")
    if waiting:                                  # why a review can't be decided, which the pause alone doesn't say
        ap.exit(1, waiting + "\n")
    if not stopped and "final" not in kept:
        nxt = "final" if "interim" in kept else "interim"
        due = t[f"{nxt}_review"]
        print(f"Running. Next decision on the edge: {due}." if today.isoformat() < due else "A review is due: run without --fills.")


if __name__ == "__main__":
    main()
