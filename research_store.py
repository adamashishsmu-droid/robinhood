"""Private research data: saved 5-minute bars and one file per backtest run (archive/, gitignored).

Yahoo only keeps about 60 days of 5-minute bars, so finished days are saved here for good.

  archive/bars_5m/2026-12-23.csv.gz     every scalp ticker plus SPY and QQQ, one file per day
  archive/no_trades.json                5-minute slots Robinhood confirmed had no trades
  archive/runs/<time>_<kind>.json       result + commit + settings + data fingerprint, never overwritten

  python3 research_store.py             save every finished day Yahoo still has (safe to repeat)
"""
import contextlib
import datetime as dt
import gzip
import hashlib
import json
import logging
import os
import subprocess
import threading
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
ARCHIVE = HERE / "archive"
COLS = ["open", "high", "low", "close", "volume"]
log = logging.getLogger("scanner")


def tickers(cfg):
    return cfg["tickers"]["bull"] + cfg["tickers"]["inverse"] + cfg["market"]["index_etfs"]


def _read_day(path):
    d = pd.read_csv(path)
    d["time"] = pd.to_datetime(d["time"], utc=True).dt.tz_convert("America/Chicago")
    return d


def _write_day(path, d):
    """Write to a temporary name first, so a crash can't leave half a file."""
    d = d.sort_values(["ticker", "time"])
    text = d.assign(time=[t.isoformat() for t in d["time"]])[["ticker", "time"] + COLS].to_csv(index=False)
    tmp = path.with_suffix(f".{os.getpid()}-{threading.get_ident()}.tmp")       # two savers can't share one
    tmp.write_bytes(gzip.compress(text.encode(), mtime=0))
    os.replace(tmp, path)


@contextlib.contextmanager
def _one_saver(root):
    """From reading a day's file to replacing it, across programs, so no saver writes over another's bars."""
    import fcntl
    with open(root.with_name(root.name + ".lock"), "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def save_bars(cfg, now, fetch=None, root=None):
    """Save finished days. Bars already saved are never changed: a later download can only add
    missing ones. Returns {"days": files written, "added": bars added, "differ": saved bars that
    Yahoo now reports differently, "missing": tickers Yahoo didn't return}."""
    import data
    import scanner
    root = Path(root or ARCHIVE / "bars_5m")
    root.mkdir(parents=True, exist_ok=True)
    want = tickers(cfg)
    bars = (fetch or (lambda ts: data.get_bars(ts, interval="5m", period="60d")))(want)
    out = {"days": 0, "added": 0, "differ": 0, "missing": [t for t in want if t not in bars]}
    if not bars:
        return out
    new = pd.concat([b[COLS].rename_axis("time").reset_index().assign(ticker=t) for t, b in bars.items()])
    with _one_saver(root):
        for day, d in new.groupby(new["time"].dt.date):
            s = scanner.session(day, cfg)
            if day > now.date() or (day == now.date() and (not s or now < s[1] + dt.timedelta(minutes=10))):
                continue                                   # still trading: save it after the close
            path = root / f"{day}.csv.gz"
            if path.exists():
                old = _read_day(path)
                m = old.merge(d, on=["ticker", "time"], how="outer", suffixes=("", "_new"), indicator=True)
                both = m[m["_merge"] == "both"]
                changed = [(both[c] - both[c + "_new"]).abs() > 1e-6 for c in COLS]
                out["differ"] += int(pd.concat(changed, axis=1).any(axis=1).sum())
                keys = m.loc[m["_merge"] == "right_only", ["ticker", "time"]]
                add = d.merge(keys, on=["ticker", "time"])
                if add.empty:
                    continue
                d = pd.concat([old, add])
            else:
                add = d
            _write_day(path, d)
            out["days"] += 1
            out["added"] += len(add)
    return out


def load_bars(root=None):
    """{ticker: DataFrame} from every saved day, the same shape as data.get_bars."""
    files = sorted(Path(root or ARCHIVE / "bars_5m").glob("*.csv.gz"))
    if not files:
        return {}, []
    d = pd.concat([_read_day(f) for f in files])
    return {t: g.set_index("time")[COLS].sort_index() for t, g in d.groupby("ticker")}, files


SLOT = dt.timedelta(minutes=5)


def slots(day, cfg):
    """The start of every 5-minute bar of that trading day, or none when the market is closed."""
    import scanner
    s = scanner.session(day, cfg)
    return pd.date_range(s[0], s[1], freq=SLOT, inclusive="left") if s else pd.DatetimeIndex([])


def quiet_slots(root=None):
    """{ticker: {slot}} where Robinhood confirmed that nothing traded. Raises ValueError if the list is damaged."""
    try:
        raw = json.loads((Path(root or ARCHIVE) / "no_trades.json").read_text())
        return {t: {pd.Timestamp(x).tz_convert("America/Chicago") for x in rows} for t, rows in raw.items()}
    except FileNotFoundError:
        return {}
    except (AttributeError, TypeError) as e:
        raise ValueError(f"no_trades.json has an unknown shape ({type(e).__name__})")


def _impossible(b):
    """True for each bar that can't be right: a repeated or odd time, no real number, or prices outside its own range."""
    p, slack = b[["open", "high", "low", "close"]], 1e-4 * b["close"].abs()
    odd = b.index.duplicated(keep=False) | (b.index.minute % 5 != 0) | (b.index.second != 0)
    return odd | ~np.isfinite(b[COLS]).all(axis=1) | (p <= 0).any(axis=1) | (b["volume"] < 0) \
        | (b["low"] > p.min(axis=1) + slack) | (b["high"] < p.max(axis=1) - slack)


def gaps(bars, cfg, since, until, skip=(), known=None):
    """{day: {ticker: [slots with no usable bar]}}. A slot confirmed as quiet isn't a gap, and a repeated or impossible
    bar counts as one."""
    known, good, day, out = known or {}, {}, since, {}
    for t in tickers(cfg):
        b = bars.get(t)
        good[t] = set() if b is None or b.empty else set(b.index[~_impossible(b).to_numpy()])
    while day <= until:
        want = slots(day, cfg) if day not in skip else ()
        for t in tickers(cfg) if len(want) else ():
            gone = [x for x in want if x not in good[t] and x not in known.get(t, ())]
            if gone:
                out.setdefault(day, {})[t] = gone
        day += dt.timedelta(days=1)
    return out


def missing(bars, cfg, since, until, skip=(), known=None):
    """Trading days with an unexplained gap, as text. Every 5-minute bar must be there, or confirmed as one in which
    nothing traded: a missing last hour used to pass, and a trade was then sold at the wrong time."""
    return [f"{day}: " + ("everything" if len(by) == len(tickers(cfg)) and all(len(x) == len(slots(day, cfg)) for x in by.values())
                          else " ".join(by)) for day, by in gaps(bars, cfg, since, until, skip, known).items()]


def explain_gaps(bars, cfg, since, until, fetch=None, root=None, most=8):
    """Ask Robinhood about slots Yahoo left out, and save the ones it confirms had no trades (it marks those bars as
    fillers). A slot it does have a price for was lost by Yahoo, and stays a gap: the two sources are never mixed.
    Returns quiet_slots()."""
    import data_checks
    import live_grades as lg
    root = Path(root or ARCHIVE)
    known = quiet_slots(root)
    try:
        tries = json.loads((root / "gaps_asked.json").read_text())
    except (OSError, ValueError):
        tries = {}
    name = lambda t, x: f"{t} {x[0].isoformat()} {len(x)}"
    waiting = [(t, x) for by in gaps(bars, cfg, since, until, (), known).values() for t, x in by.items()]
    # the least asked first, then the newest, so a day Yahoo lost for good can't keep the others waiting
    asked = sorted(waiting[::-1], key=lambda g: tries.get(name(*g), 0))[:most]
    if not asked:
        return known
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / f"gaps_asked.{os.getpid()}.tmp"
    tmp.write_text(json.dumps({name(*g): tries.get(name(*g), 0) + (g in asked) for g in waiting}, indent=1))
    os.replace(tmp, root / "gaps_asked.json")
    utc = lambda t: t.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")
    calls = [(lg.HISTORICALS, dict(symbols=[t], interval="5minute", start_time=utc(x[0]), end_time=utc(x[-1] + SLOT))) for t, x in asked]
    raw = data_checks._raw_bars((fetch or lg.fetch)(calls, cfg))
    for t, x in asked:
        said = {pd.Timestamp(b["begins_at"]): b for b in raw.get((t, "5minute"), [])}
        quiet = {s for s in x if s in said and (said[s].get("interpolated") or float(said[s]["volume"]) == 0)}
        if quiet:
            known[t] = known.get(t, set()) | quiet
    tmp = root / f"no_trades.{os.getpid()}.tmp"
    tmp.write_text(json.dumps({t: sorted(x.isoformat() for x in v) for t, v in sorted(known.items())}, indent=1))
    os.replace(tmp, root / "no_trades.json")
    return known


def sessions_before(day, n, cfg):
    """The day n trading days before `day`: the indicators on `day` reach back that far."""
    while n:
        day -= dt.timedelta(days=1)
        n -= bool(len(slots(day, cfg)))
    return day


def leave_out(bars, days):
    """The bars without these days, so they feed no later indicator either."""
    return {t: b[~pd.Index(b.index.date).isin(list(days))] for t, b in bars.items()}


def up_to(bars, day):
    return {t: b[b.index.date <= day] for t, b in bars.items()}


def fingerprint(files):
    """One hash over the names and contents of the files a run used."""
    h = hashlib.sha256()
    for f in sorted(map(Path, files), key=lambda p: p.name):
        h.update(f.name.encode() + b"\0" + hashlib.sha256(f.read_bytes()).digest())
    return h.hexdigest()


def frames_fingerprint(frames):
    """The same idea for bars that were downloaded, not read from files."""
    h = hashlib.sha256()
    for t in sorted(frames):
        h.update(t.encode() + b"\0" + frames[t].to_csv().encode())
    return h.hexdigest()


def git_state():
    """(commit, True if tracked files had uncommitted changes); (None, None) without git. A release says it in COMMIT."""
    with contextlib.suppress(OSError):
        return (HERE / "COMMIT").read_text().strip(), False
    run = lambda *a: subprocess.run(["git", *a], cwd=HERE, capture_output=True, text=True, check=True).stdout.strip()
    try:
        return run("rev-parse", "HEAD"), bool(run("status", "--porcelain"))
    except (OSError, subprocess.CalledProcessError):
        return None, None


def save_run(kind, result, settings, data_fingerprint, root=None, now=None):
    """Keep one backtest run in its own file. Opening with "x" refuses to overwrite."""
    root = Path(root or ARCHIVE / "runs")
    root.mkdir(parents=True, exist_ok=True)
    commit, dirty = git_state()
    now = now or dt.datetime.now()
    path = root / f"{now:%Y-%m-%dT%H-%M-%S-%f}_{kind}.json"
    with open(path, "x") as f:
        json.dump(dict(kind=kind, run=now.isoformat(timespec="seconds"), commit=commit, uncommitted_changes=dirty,
                       settings=settings, data_fingerprint=data_fingerprint, result=result), f, indent=1, default=str)
    return path


def main():
    import scanner
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    print(save_bars(scanner.load_cfg(), dt.datetime.now(scanner.CT)))


if __name__ == "__main__":
    main()
