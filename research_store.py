"""Private research data: saved 5-minute bars and one file per backtest run (archive/, gitignored).

Yahoo only keeps about 60 days of 5-minute bars, so finished days are saved here for good.

  archive/bars_5m/2026-12-23.csv.gz     every scalp ticker plus SPY and QQQ, one file per day
  archive/runs/<time>_<kind>.json       result + commit + settings + data fingerprint, never overwritten

  python3 research_store.py             save every finished day Yahoo still has (safe to repeat)
"""
import collections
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


def missing(bars, cfg, since, until, skip=()):
    """Trading days that aren't fully saved, as text. TECS trades in as few as 79% of 5-minute slots on a
    normal day, so under 75% means the download was short."""
    import scanner
    out, day = [], since
    counts = {t: collections.Counter(b.index.date) for t, b in bars.items()}
    while day <= until:
        s = scanner.session(day, cfg)
        if s and day not in skip:
            slots = (s[1] - s[0]) / dt.timedelta(minutes=5)
            short = [t for t in tickers(cfg) if counts.get(t, {}).get(day, 0) < 0.75 * slots]
            if short:
                out.append(f"{day}: " + ("everything" if len(short) == len(tickers(cfg)) else " ".join(short)))
        day += dt.timedelta(days=1)
    return out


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
    """(commit, True if tracked files had uncommitted changes); (None, None) without git."""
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
