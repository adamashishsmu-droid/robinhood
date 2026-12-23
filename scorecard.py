"""Scorecard for the agents' calls: what happened after each GO and NO?

Each verdict is replayed with the agents' own entry / stop / target:
  scalps  the same way as scalp_backtest.py: the next 5-minute bar must reach the ticket price or
          it counts as "no fill", then stop, target or out at the flat time (2:25 CT)
  swings  on daily bars until the time stop (15 trading days pullback, 7 catalyst)
A bar that touches both the stop and the target counts as the stop (conservative). Swing fills
are assumed at the entry price. Swing results stay "open" until they finish, and are re-checked
each evening.

  python3 scorecard.py      update and print the scorecard
"""
import datetime as dt
import json
import logging
from pathlib import Path

HERE = Path(__file__).parent
METHOD = 2         # bump when the replay changes, so saved results are worked out again
LOGS = HERE / "logs"
log = logging.getLogger("scanner")


def vid(v):
    return f"{v['time']}|{v['ticker']}|{v['lane']}"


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
            return "stop", stop, -1.0
        if b["high"] >= target:
            return "target", target, round((target - entry) / risk, 2)
        done = (last_bar_time is not None and ts >= last_bar_time) or (max_bars is not None and i + 1 >= max_bars)
        if done:
            px = float(b["close"])
            return "time", px, round((px - entry) / risk, 2)
    return "open", None, None


def evaluate(v, cfg, fetch=None, holidays=()):
    """Result dict for one verdict, or None when it has no usable levels."""
    import data
    import scalp_backtest
    import scanner
    lv = levels(v, cfg)
    if not lv:
        return None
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
            p = scalp_backtest.play(day, entry, stop, target, (last.hour, last.minute))
            res = (("no fill", None, None) if p is None else
                   ("time" if p[1] == "flat" else p[1], None, round(p[0], 2)))
    else:
        bars = fetch(v["ticker"], "1d", "6mo")
        if bars is None:
            return None
        after = bars[bars.index.date > t.date()]
        limit = cfg["pullback"]["time_stop_days"] if v["lane"] == "pullback" else cfg["catalyst"].get("time_stop_days", 7)
        res = replay(entry, stop, target, after, max_bars=limit)
    outcome, px, r = res
    return {"id": vid(v), "ticker": v["ticker"], "lane": v["lane"], "verdict": v["verdict"], "score": v.get("score"),
            "time": v["time"], "entry": entry, "stop": stop, "target": target,
            "outcome": outcome, "exit": px, "r": r, "method": METHOD,
            "signal_id": v.get("signal_id"), "rule_version": v.get("rule_version")}


def update(cfg, fetch=None, path=None, verdicts_path=None):
    """Re-check every verdict that isn't finished yet. Returns all results."""
    path = Path(path or LOGS / "scorecard.json")
    try:
        results = json.loads(path.read_text())
    except (OSError, ValueError):
        results = {}
    try:
        lines = Path(verdicts_path or LOGS / "verdicts.jsonl").read_text().splitlines()
    except OSError:
        lines = []
    for ln in lines:
        try:
            v = json.loads(ln)
        except ValueError:
            continue
        key = vid(v)
        if key in results and results[key]["outcome"] != "open" \
                and results[key].get("method") == METHOD:
            continue
        try:
            r = evaluate(v, cfg, fetch)
        except Exception as e:
            log.warning("scorecard: %s failed: %s", key, e)
            continue
        if r:
            results[key] = r
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(results, indent=1))
    return results


def summary(results):
    """Counts and average R for GOs, and what the NOs would have done."""
    out = {}
    for verdict in ("GO", "NO"):
        done = [r for r in results.values() if r["verdict"] == verdict and r["outcome"] not in ("open", "no fill")]
        rs = [r["r"] for r in done if r["r"] is not None]
        out[verdict] = {
            "n": len(done), "open": sum(1 for r in results.values() if r["verdict"] == verdict and r["outcome"] == "open"),
            "no_fill": sum(1 for r in results.values() if r["verdict"] == verdict and r["outcome"] == "no fill"),
            "target": sum(r["outcome"] == "target" for r in done), "stop": sum(r["outcome"] == "stop" for r in done),
            "time": sum(r["outcome"] == "time" for r in done),
            "wins": sum(1 for x in rs if x > 0), "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
            "total_r": round(sum(rs), 2) if rs else 0.0}
    return out


def text(s):
    g, n = s["GO"], s["NO"]
    lines = [f"GO calls: {g['n']} finished ({g['open']} open) · target {g['target']} · stop {g['stop']} · "
             f"time exit {g['time']} · no fill {g['no_fill']} · avg {g['avg_r'] if g['avg_r'] is not None else '-'}R · total {g['total_r']:+}R",
             f"NO calls, if taken anyway: {n['n']} finished · target {n['target']} · stop {n['stop']} · "
             f"time exit {n['time']} · avg {n['avg_r'] if n['avg_r'] is not None else '-'}R",
             "A good team has GOs with positive average R and NOs with negative average R."]
    return "\n".join(lines)


if __name__ == "__main__":
    import scanner
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(text(summary(update(scanner.load_cfg()))))
