"""Open positions and price watches, kept in positions.toml next to this file.

Add or close with the command line instead of editing by hand:
  python3 scanner.py --add MUU earnings 60 16.52 12.56 21.48
  python3 scanner.py --close MUU
"""
import contextlib
import datetime as dt
import functools
import json
import logging
import math
import os
import secrets
import tomllib
from pathlib import Path

PATH = Path(__file__).parent / "positions.toml"
LANES = ("scalp", "catalyst", "earnings", "pullback", "hold")
log = logging.getLogger("scanner")


@contextlib.contextmanager
def _lock(path):
    """One writer at a time, across threads and programs (scanner, dashboard, Terminal)."""
    import fcntl
    p = Path(path).parent / "logs" / "positions.lock"
    p.parent.mkdir(exist_ok=True)
    with open(p, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _one_at_a_time(fn):
    """Hold the lock from reading the file to saving it, so no change is lost."""
    @functools.wraps(fn)
    def run(*a, path=PATH, **k):
        with _lock(path):
            return fn(*a, path=path, **k)
    return run


def _num(x, name, above=None):
    v = float(x)
    if not math.isfinite(v) or v < 0 or (above is not None and v <= above):
        raise ValueError(f"{name} must be a number" + (" above 0" if above == 0 else ", 0 or more"))
    return v


def load(path=PATH):
    if not path.exists():
        return {"position": [], "watch": [], "skip": [], "checked": []}
    with open(path, "rb") as f:
        data = tomllib.load(f)
    data.setdefault("position", [])
    data.setdefault("watch", [])
    data.setdefault("skip", [])
    data.setdefault("checked", [])
    return data


def _val(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    return json.dumps(str(v), ensure_ascii=False).replace("\x7f", "")      # TOML escapes text the same way


def save(data, path=PATH):
    out = ["# Open positions and price watches. Use scanner.py --add / --close to change.", ""]
    for kind in ("position", "watch", "skip", "checked"):
        for item in data.get(kind, []):
            out.append(f"[[{kind}]]")
            out += [f"{k} = {_val(v)}" for k, v in item.items()]
            out.append("")
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")       # a crash leaves the old file whole
    try:
        tmp.write_text("\n".join(out))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _log_trade(path, action, p, must=False):
    """Append to the journal. must=True raises if it can't be written."""
    try:
        f = Path(path).parent / "logs" / "trades.jsonl"
        f.parent.mkdir(exist_ok=True)
        with open(f, "a") as fh:
            fh.write(json.dumps({"date": dt.date.today().isoformat(), "time": f"{dt.datetime.now():%H:%M:%S}",
                                 "action": action, **p}) + "\n")
    except OSError:
        if must:
            raise
        log.warning("couldn't write %s to the trade journal", action)


def trades_on(day, path=PATH):
    """[(action, position dict)] logged on `day` (adds and closes)."""
    out = []
    try:
        for ln in (Path(path).parent / "logs" / "trades.jsonl").read_text().splitlines():
            try:
                t = json.loads(ln)
            except ValueError:
                continue
            if t.get("date") == day.isoformat():
                out.append((t.pop("action"), t))
    except OSError:
        pass
    return out


def _ledger(path, text):
    import ledger
    ledger.append(f"{dt.datetime.now():%H:%M} {text}", path=Path(path).parent / "LEDGER.md")


@_one_at_a_time
def add(ticker, lane, shares, entry, stop, target, opened=None, path=PATH):
    if lane not in LANES:
        raise ValueError(f"lane must be one of {', '.join(LANES)}")
    ticker, n = ticker.upper(), int(shares)
    if n <= 0:
        raise ValueError("shares must be above 0")
    entry, stop, target = _num(entry, "entry", above=0), _num(stop, "stop"), _num(target, "target")
    opened = dt.date.fromisoformat(opened).isoformat() if opened else dt.date.today().isoformat()
    data = load(path)
    if any(p["ticker"] == ticker for p in data["position"]):
        raise ValueError(f"{ticker} is already open; --close it first")
    data["position"].append(dict(
        ticker=ticker, lane=lane, shares=n, entry=entry, stop=stop, target=target, opened=opened))
    if data["position"][-1]["opened"] == dt.date.today().isoformat():      # link it to the GO that led to it
        import signals
        go = signals.recent_go(ticker, dt.datetime.now().astimezone(), Path(path).parent / "logs" / "verdicts.jsonl", lane)
        data["position"][-1].update(signals.plan_fields(go))
    save(data, path)
    p = data["position"][-1]
    _log_trade(path, "opened", p)
    stops = (f"OCO stop {p['stop']:.2f} / target {p['target']:.2f}" if p["stop"] or p["target"] else "no stop/target")
    _ledger(path, f"Bought {p['shares']} {ticker} @ {p['entry']:.2f} ({lane}), {stops}. "
                  f"Cost ${p['shares'] * p['entry']:,.2f}.")
    return data


def r_multiple(p, exit_price):
    """(R, basis). Uses the stop you set, or the GO ticket's planned stop when none was logged."""
    for stop, basis in ((p.get("orig_stop") or p["stop"], "stop"), (p.get("plan_stop", 0), "plan")):
        if 0 < stop < p["entry"]:
            return round((exit_price - p["entry"]) / (p["entry"] - stop), 2), basis
    return None, None


def _closed(p, exit_price):
    """(journal record, ledger line) for a position being closed."""
    rec = dict(p)
    if exit_price is None:
        return rec, f"Removed {p['ticker']} ({p['lane']}) from tracking, no exit price given."
    rec["exit"] = exit_price
    rec["pnl"] = round((exit_price - p["entry"]) * p["shares"], 2)
    rec["r"], basis = r_multiple(p, exit_price)
    if basis:
        rec["r_basis"] = basis
    if p.get("plan_ask"):
        rec["slip_cents"] = round((p["entry"] - p["plan_ask"]) * 100, 1)
    if p["lane"] == "scalp":
        rec["overnight"] = p["opened"] != dt.date.today().isoformat()
    r_txt = f", {rec['r']:+.2f}R" + (" vs the planned stop" if basis == "plan" else "") if rec["r"] is not None else ""
    return rec, (f"Sold {p['shares']} {p['ticker']} @ {exit_price:.2f} ({p['lane']}): P&L "
                 f"{'-' if rec['pnl'] < 0 else '+'}${abs(rec['pnl']):,.2f}{r_txt} "
                 f"[({exit_price:.2f} - {p['entry']:.2f}) x {p['shares']}].")


def _already_logged(path, p):
    """True if this exact position's sale is the last thing in the journal for its stock: a crash came
    between the journal and the save, so logging it again would count the P&L twice."""
    last = None
    try:
        for ln in (Path(path).parent / "logs" / "trades.jsonl").read_text().splitlines():
            try:
                t = json.loads(ln)
            except ValueError:
                continue
            if t.get("ticker") == p["ticker"]:
                last = t
    except OSError:
        return False
    same = ("entry", "shares", "opened")
    return bool(last) and last.get("action") == "closed" and "exit" in last and all(last.get(k) == p[k] for k in same)


@_one_at_a_time
def close(ticker, exit_price=None, path=PATH, sure=False):
    """Remove a position after you sold it. With exit_price, the journal records P&L and R.
    The journal is written first: if that fails, the position stays open and nothing is lost."""
    x = None if exit_price in (None, "") else _num(exit_price, "exit price", above=0)
    data = load(path)
    gone = [p for p in data["position"] if p["ticker"] == ticker.upper()]
    if not gone:
        raise ValueError(f"{ticker.upper()} isn't in positions.toml")
    for p in gone:                      # a slipped decimal would put a huge false loss in the journal and the trial
        off = abs(x / p["entry"] - 1) if x and p["entry"] else 0
        if off > (0.25 if p["lane"] == "scalp" else 0.6) and not sure:
            raise ValueError(f"nothing saved: {x:g} is {off:.0%} away from your {p['entry']:g} entry. If it's right, run: "
                             f"python3 scanner.py --close {p['ticker']} {x:g} sure")
    data["position"] = [p for p in data["position"] if p["ticker"] != ticker.upper()]
    done = [_closed(p, x) for p in gone]
    for p, (rec, _) in zip(gone, done):
        if not _already_logged(path, p):
            _log_trade(path, "closed", rec, must=True)
    save(data, path)
    for _, line in done:
        _ledger(path, line)
    return data


@_one_at_a_time
def move_stop(ticker, new_stop, path=PATH):
    """Change a stop (for example to breakeven at +1R). Keeps the original stop for R math."""
    new_stop = _num(new_stop, "stop")
    data = load(path)
    for p in data["position"]:
        if p["ticker"] == ticker.upper():
            if p["stop"]:                  # a first stop on a trade that had none is the original
                p.setdefault("orig_stop", p["stop"])
            old, p["stop"] = p["stop"], new_stop
            save(data, path)
            _log_trade(path, "stop", dict(p, old_stop=old))
            _ledger(path, f"Moved {p['ticker']} stop {old:.2f} -> {p['stop']:.2f} (OCO replaced on Fidelity).")
            return data
    raise ValueError(f"{ticker.upper()} isn't in positions.toml")


def journal(path=PATH):
    """Closed trades that have an exit price, oldest first."""
    out = []
    try:
        for ln in (Path(path).parent / "logs" / "trades.jsonl").read_text().splitlines():
            try:
                t = json.loads(ln)
            except ValueError:
                continue
            if t.get("action") == "closed" and "exit" in t:
                out.append(t)
    except OSError:
        pass
    return out


def opened_trades(path=PATH):
    """Every fill logged so far, oldest first (still open or not)."""
    out = []
    try:
        for ln in (Path(path).parent / "logs" / "trades.jsonl").read_text().splitlines():
            try:
                t = json.loads(ln)
            except ValueError:
                continue
            if t.get("action") == "opened":
                out.append(t)
            elif t.get("action") == "closed" and not t.get("exit"):      # removed with no sale price: a wrong entry
                same = [x for x in out if all(x.get(k) == t.get(k) for k in ("ticker", "opened", "entry", "shares"))]
                if same:
                    out.remove(same[-1])
    except OSError:
        pass
    return out


def results(trades):
    """{lane or 'all': stats} from journal() rows."""
    groups = {"all": trades}
    for t in trades:
        groups.setdefault(t["lane"], []).append(t)
    out = {}
    for k, ts in groups.items():
        wins = [t["pnl"] for t in ts if t["pnl"] > 0]
        losses = [t["pnl"] for t in ts if t["pnl"] <= 0]
        rs = [t["r"] for t in ts if t.get("r") is not None]
        out[k] = {"n": len(ts), "wins": len(wins), "win_rate": round(len(wins) / len(ts) * 100) if ts else 0,
                  "pnl": round(sum(t["pnl"] for t in ts), 2),
                  "avg_win": round(sum(wins) / len(wins), 2) if wins else 0.0,
                  "avg_loss": round(sum(losses) / len(losses), 2) if losses else 0.0,
                  "avg_r": round(sum(rs) / len(rs), 2) if rs else None}
    return out


def realized_today(lane, day, path=PATH):
    return round(sum(t["pnl"] for t in journal(path) if t["lane"] == lane and t["date"] == day.isoformat()), 2)


def swing_risk(data):
    """Open dollar risk across lanes 2 + 4 (zero once the stop is at or above entry)."""
    return sum(max(0.0, (p["entry"] - p["stop"]) * p["shares"])
               for p in data["position"] if p["lane"] in ("catalyst", "pullback"))


def held_tickers(data):
    return {p["ticker"] for p in data["position"]}


@_one_at_a_time
def add_watch(ticker, direction, level, note="", path=PATH):
    if direction not in ("above", "below"):
        raise ValueError("direction must be above or below")
    data = load(path)
    data["watch"].append({"ticker": ticker.upper(), direction: _num(level, "level", above=0), "note": note})
    save(data, path)
    return data


@_one_at_a_time
def remove_watch(ticker, path=PATH):
    data = load(path)
    data["watch"] = [w for w in data["watch"] if w["ticker"] != ticker.upper()]
    save(data, path)
    return data


@_one_at_a_time
def add_skip(ticker, days=7, today=None, path=PATH):
    """Hide a ticker from the swing scans and scalp alerts for `days` calendar days (you passed on it)."""
    today = today or dt.date.today()
    data = load(path)
    data["skip"] = [k for k in data["skip"] if k["ticker"] != ticker.upper()]
    until = today + dt.timedelta(days=int(days))
    data["skip"].append({"ticker": ticker.upper(), "until": until.isoformat()})
    save(data, path)
    return until


@_one_at_a_time
def remove_skip(ticker, path=PATH):
    data = load(path)
    data["skip"] = [k for k in data["skip"] if k["ticker"] != ticker.upper()]
    save(data, path)


def skipped(data, today=None):
    today = today or dt.date.today()
    return {k["ticker"] for k in data.get("skip", []) if dt.date.fromisoformat(k["until"]) >= today}


@_one_at_a_time
def add_checked(tickers, days=0, today=None, path=PATH):
    """Names Claude already reviewed from the morning lists: leave them out of that push
    through today plus `days` more calendar days. They still count for the pullback scans."""
    today = today or dt.date.today()
    names = {t.upper() for t in tickers}
    data = load(path)
    data["checked"] = [k for k in data["checked"] if k["ticker"] not in names]
    until = (today + dt.timedelta(days=int(days))).isoformat()
    data["checked"] += [{"ticker": t, "until": until} for t in sorted(names)]
    save(data, path)
    return dt.date.fromisoformat(until)


@_one_at_a_time
def remove_checked(path=PATH):
    data = load(path)
    data["checked"] = []
    save(data, path)


def checked(data, today=None):
    today = today or dt.date.today()
    return {k["ticker"] for k in data.get("checked", []) if dt.date.fromisoformat(k["until"]) >= today}
