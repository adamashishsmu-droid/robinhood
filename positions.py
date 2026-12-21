"""Open positions and price watches, kept in positions.toml next to this file.

Add or close with the command line instead of editing by hand:
  python3 scanner.py --add MUU earnings 60 16.52 12.56 21.48
  python3 scanner.py --close MUU
"""
import datetime as dt
import tomllib
from pathlib import Path

PATH = Path(__file__).parent / "positions.toml"
LANES = ("scalp", "catalyst", "earnings", "pullback", "hold")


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
    return '"' + str(v).replace('"', "'") + '"'


def save(data, path=PATH):
    out = ["# Open positions and price watches. Use scanner.py --add / --close to change.", ""]
    for kind in ("position", "watch", "skip", "checked"):
        for item in data.get(kind, []):
            out.append(f"[[{kind}]]")
            out += [f"{k} = {_val(v)}" for k, v in item.items()]
            out.append("")
    path.write_text("\n".join(out))


def _log_trade(path, action, p):
    import json
    try:
        f = Path(path).parent / "logs" / "trades.jsonl"
        f.parent.mkdir(exist_ok=True)
        with open(f, "a") as fh:
            fh.write(json.dumps({"date": dt.date.today().isoformat(), "action": action, **p}) + "\n")
    except OSError:
        pass


def trades_on(day, path=PATH):
    """[(action, position dict)] logged on `day` (adds and closes)."""
    import json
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


def add(ticker, lane, shares, entry, stop, target, opened=None, path=PATH):
    if lane not in LANES:
        raise ValueError(f"lane must be one of {', '.join(LANES)}")
    data = load(path)
    ticker = ticker.upper()
    if any(p["ticker"] == ticker for p in data["position"]):
        raise ValueError(f"{ticker} is already open; --close it first")
    data["position"].append(dict(
        ticker=ticker, lane=lane, shares=int(shares), entry=float(entry), stop=float(stop),
        target=float(target), opened=opened or dt.date.today().isoformat()))
    save(data, path)
    _log_trade(path, "opened", data["position"][-1])
    return data


def close(ticker, path=PATH):
    data = load(path)
    gone = [p for p in data["position"] if p["ticker"] == ticker.upper()]
    data["position"] = [p for p in data["position"] if p["ticker"] != ticker.upper()]
    if not gone:
        raise ValueError(f"{ticker.upper()} isn't in positions.toml")
    save(data, path)
    for p in gone:
        _log_trade(path, "closed", p)
    return data


def swing_risk(data):
    """Open dollar risk across lanes 2 + 4 (zero once the stop is at or above entry)."""
    return sum(max(0.0, (p["entry"] - p["stop"]) * p["shares"])
               for p in data["position"] if p["lane"] in ("catalyst", "pullback"))


def held_tickers(data):
    return {p["ticker"] for p in data["position"]}


def add_watch(ticker, direction, level, note="", path=PATH):
    if direction not in ("above", "below"):
        raise ValueError("direction must be above or below")
    data = load(path)
    data["watch"].append({"ticker": ticker.upper(), direction: float(level), "note": note})
    save(data, path)
    return data


def remove_watch(ticker, path=PATH):
    data = load(path)
    data["watch"] = [w for w in data["watch"] if w["ticker"] != ticker.upper()]
    save(data, path)
    return data


def add_skip(ticker, days=7, today=None, path=PATH):
    """Hide a ticker from the swing scans for `days` calendar days (you passed on it)."""
    today = today or dt.date.today()
    data = load(path)
    data["skip"] = [k for k in data["skip"] if k["ticker"] != ticker.upper()]
    until = today + dt.timedelta(days=int(days))
    data["skip"].append({"ticker": ticker.upper(), "until": until.isoformat()})
    save(data, path)
    return until


def remove_skip(ticker, path=PATH):
    data = load(path)
    data["skip"] = [k for k in data["skip"] if k["ticker"] != ticker.upper()]
    save(data, path)


def skipped(data, today=None):
    today = today or dt.date.today()
    return {k["ticker"] for k in data.get("skip", []) if dt.date.fromisoformat(k["until"]) >= today}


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


def remove_checked(path=PATH):
    data = load(path)
    data["checked"] = []
    save(data, path)


def checked(data, today=None):
    today = today or dt.date.today()
    return {k["ticker"] for k in data.get("checked", []) if dt.date.fromisoformat(k["until"]) >= today}
