"""Scorecard for the agents' calls: what happened after each GO and NO?

Each verdict is replayed with the agents' own entry / stop / target:
  scalps  the same way as scalp_backtest.py: the next 5-minute bar must reach the ticket price or
          it counts as "no fill" ("no data", looked at again later, if bars are missing), then stop, target or out at the flat time (2:25 CT)
  swings  on daily bars until the time stop (15 trading days pullback, 7 catalyst)
A bar that touches both the stop and the target counts as the stop (conservative), and a day that opens
under the stop is sold at that open. These are estimates: a 5-minute bar can't show whether an order filled within
a minute, and swing fills are assumed at the entry price. Every review is replayed, so tickets that reached you
("sent") are counted on their own. Swing results stay "open" until they finish, and are re-checked
each evening.

  python3 scorecard.py      update and print the scorecard
"""
import contextlib
import datetime as dt
import json
import logging
import os
from pathlib import Path

import pandas as pd

import research_store
import signals

HERE = Path(__file__).parent
METHOD = 5         # bump when the replay changes, so saved results are worked out again
LOGS = HERE / "logs"
log = logging.getLogger("scanner")


def vid(v):
    """A review's own ID. Reviews from before Dec 24, 2026 have none."""
    return v.get("review_id") or f"{v['time']}|{v['ticker']}|{v['lane']}"


def levels(v, cfg):
    """(entry, stop, target) from the ticket, else the verifier's proposal. None if unusable."""
    k = v.get("ticket") or {}
    ver = v.get("verifier") or {}
    entry, stop = k.get("entry") or ver.get("entry"), k.get("stop") or ver.get("stop")
    target = k.get("target") or ver.get("target")
    if v["lane"] == "scalp" and entry:
        target = round(entry * (1 + cfg["scalp"]["target_pct"] / 100), 2)
    try:
        entry, stop, target = float(entry), float(stop), float(target)
    except (TypeError, ValueError):
        return None
    return (entry, stop, target) if target > entry > stop > 0 else None


def replay(entry, stop, target, bars, last_bar_time=None, max_bars=None):
    """Walk bars (DataFrame with high/low/close, oldest first) after the entry.
    Returns (outcome, exit_price, R) with outcome target | stop | time | open."""
    risk = entry - stop
    for i, (ts, b) in enumerate(bars.iterrows()):
        if b["low"] <= stop:
            px = min(stop, float(b["open"])) if "open" in b else stop      # a gap: sold at the open
            return "stop", px, round((px - entry) / risk, 2)
        if b["high"] >= target:
            return "target", target, round((target - entry) / risk, 2)
        done = (last_bar_time is not None and ts >= last_bar_time) or (max_bars is not None and i + 1 >= max_bars)
        if done:
            px = float(b["close"])
            return "time", px, round((px - entry) / risk, 2)
    return "open", None, None


def evaluate(v, cfg, fetch=None, quiet=None):
    """Result dict for one verdict, or None when the prices can't be had. quiet: slots confirmed to have had no trades."""
    import data
    import scalp_backtest
    import scanner
    lv = levels(v, cfg)
    if not lv:
        return dict(_about(v), outcome="no levels", exit=None, r=None)
    entry, stop, target = lv
    t = dt.datetime.fromisoformat(v["time"])
    if t.tzinfo is None:
        t = t.replace(tzinfo=scanner.CT)
    t = t.astimezone(scanner.CT)
    fetch = fetch or (lambda tk, interval, period: data.get_bars([tk], interval=interval, period=period).get(tk))
    if v["lane"] == "scalp":
        bars = fetch(v["ticker"], "5m", "60d")
        if bars is None:
            return None
        sent = dt.datetime.fromisoformat(v.get("sent_at") or v["time"])
        sent = max(t, sent.astimezone(scanner.CT) if sent.tzinfo else t)
        day = bars[(bars.index.date == t.date()) & (bars.index > sent)]
        w = scanner.windows(t, cfg)
        if not w or dt.datetime.now(scanner.CT) < w["flat"]:
            res = ("open", None, None)
        else:
            last = w["flat"] - dt.timedelta(minutes=5)              # the bar that ends at the flat time
            day = day[day.index <= last]
            five = dt.timedelta(minutes=5)
            first = max(0, (sent - w["open"]) // five + 1)                # the first bar that starts after it was sent
            slots = max(0, (last - w["open"]) // five - first + 1)
            on_time = len(day) and day.index[0] == w["open"] + first * five
            p = scalp_backtest.play(day, entry, stop, target, (last.hour, last.minute)) if on_time else None
            start = w["open"] + first * five
            traded = on_time or pd.Timestamp(start) in (quiet or {}).get(v["ticker"], ())
            res = (("no data", None, None) if len(day) < 0.75 * slots or not traded else
                   ("no fill", None, None) if p is None else
                   ("time" if p[1] == "flat" else p[1], None, round(p[0], 2)))
    else:
        bars = fetch(v["ticker"], "1d", "6mo")
        if bars is None:
            return None
        after = bars[bars.index.date > t.date()]
        limit = cfg["pullback"]["time_stop_days"] if v["lane"] == "pullback" else cfg["catalyst"].get("time_stop_days", 7)
        res = replay(entry, stop, target, after, max_bars=limit)
    outcome, px, r = res
    return dict(_about(v), entry=entry, stop=stop, target=target, outcome=outcome, exit=px, r=r)


def _about(v):
    keep = ("ticker", "lane", "verdict", "score", "time", "graded_at", "sent_at", "signal_id", "rule_version", "source", "python_says", "model_says")
    return dict({k: v.get(k) for k in keep}, id=vid(v), method=METHOD, review_version=v.get("review_version") or v.get("commit"))


def update(cfg, fetch=None, path=None, verdicts_path=None):
    """Re-check every verdict that isn't finished yet. Returns all results."""
    path = Path(path or LOGS / "scorecard.json")
    try:
        results = json.loads(path.read_text())
    except (OSError, ValueError):
        results = {}
    old = {r.get("method", 1) for r in results.values()} - {METHOD}
    if old:                                         # worked out another way: kept in their own file, never mixed in
        with contextlib.suppress(FileExistsError), open(path.with_name(f"scorecard-method{max(old)}.json"), "x") as f:
            json.dump(results, f, indent=1)
        results = {k: r for k, r in results.items() if r.get("method") == METHOD}
    try:
        quiet = research_store.quiet_slots()
    except ValueError:
        quiet = {}
    try:
        lines = Path(verdicts_path or LOGS / "verdicts.jsonl").read_text().splitlines()
    except OSError:
        lines = []
    sent = {r.get("review_id"): r.get("sent_at") for r in signals._rows(Path(verdicts_path or LOGS / "verdicts.jsonl").with_name("sent.jsonl"))}
    for ln in lines:
        try:
            v = json.loads(ln)
        except ValueError:
            continue
        key = vid(v)
        if key in results and results[key]["outcome"] not in ("open", "no data") \
                and results[key].get("method") == METHOD:
            continue
        try:
            r = evaluate(v, cfg, fetch, quiet)
        except Exception as e:
            log.warning("scorecard: %s failed: %s", key, e)
            continue
        if r:
            results[key] = dict(r, sent=v.get("review_id") in sent, accepted_at=sent.get(v.get("review_id")))
    path.parent.mkdir(exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(results, indent=1))
    os.replace(tmp, path)
    return results


UNFINISHED = {"open": "open", "no_fill": "no fill", "no_data": "no data", "no_levels": "no levels"}


def _count(rows):
    done = [r for r in rows if r["outcome"] not in UNFINISHED.values()]
    rs = [r["r"] for r in done if r["r"] is not None]
    return dict({"n": len(done), "wins": sum(x > 0 for x in rs), "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
                 "total_r": round(sum(rs), 2) if rs else 0.0}, **{k: sum(r["outcome"] == k for r in done) for k in ("target", "stop", "time")},
                **{k: sum(r["outcome"] == x for r in rows) for k, x in UNFINISHED.items()})


def summary(results):
    """Counts and average R for the GOs, for what the NOs would have done, and for the tickets that reached the phone ("SENT")."""
    rows = list(results.values())
    return {"GO": _count([r for r in rows if r["verdict"] == "GO"]), "NO": _count([r for r in rows if r["verdict"] != "GO"]),
            "SENT": _count([r for r in rows if r.get("sent")])}


def text(s):
    avg = lambda x: x["avg_r"] if x["avg_r"] is not None else "-"
    g, n, t = s["GO"], s["NO"], s["SENT"]
    lost, bare = g["no_data"] + n["no_data"], g["no_levels"] + n["no_levels"]
    more = (f" · {lost} calls couldn't be checked (bars missing)" if lost else "") + (f" · {bare} had no price levels" if bare else "")
    ended = lambda x: f"target {x['target']} · stop {x['stop']} · time exit {x['time']}"
    return "\n".join([
        f"GO calls: {g['n']} finished ({g['open']} open) · {ended(g)} · no fill {g['no_fill']} · avg {avg(g)}R · total {g['total_r']:+}R",
        f"Tickets that reached you: {t['n']} finished ({t['open']} open) · {ended(t)} · no fill {t['no_fill']} · avg {avg(t)}R",
        f"NO calls, if taken anyway: {n['n']} finished · {ended(n)} · avg {avg(n)}R",
        "Replayed on market data before costs, not your real trades. A good team has GOs with positive "
        "average R and NOs with negative average R." + more])


def report(results):
    """text() for everything, then for each lane and each version of the review step, which are never blended."""
    out = [text(summary(results))]
    for name, key in (("Lane", lambda r: r["lane"]), ("Reviewed by", lambda r: r.get("review_version") or "older code")):
        for k in sorted({key(r) for r in results.values()}):
            out.append(f"{name} {k}\n" + text(summary({i: r for i, r in results.items() if key(r) == k})).rsplit("\n", 1)[0])
    return "\n\n".join(out)


if __name__ == "__main__":
    import scanner
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(report(update(scanner.load_cfg())))
