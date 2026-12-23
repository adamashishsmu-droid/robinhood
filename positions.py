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
            fh.write(json.dumps({"date": dt.date.today().isoformat(), "time": f"{dt.datetime.now():%H:%M:%S}",
                                 "action": action, **p}) + "\n")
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


def _ledger(path, text):
    import ledger
    ledger.append(f"{dt.datetime.now():%H:%M} {text}", path=Path(path).parent / "LEDGER.md")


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
    if data["position"][-1]["opened"] == dt.date.today().isoformat():      # link it to the GO that led to it
        import signals
        go = signals.recent_go(ticker, lane, dt.datetime.now().astimezone(), Path(path).parent / "logs" / "verdicts.jsonl")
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


def close(ticker, exit_price=None, path=PATH):
    """Remove a position after you sold it. With exit_price, the journal records P&L and R."""
    data = load(path)
    gone = [p for p in data["position"] if p["ticker"] == ticker.upper()]
    data["position"] = [p for p in data["position"] if p["ticker"] != ticker.upper()]
    if not gone:
        raise ValueError(f"{ticker.upper()} isn't in positions.toml")
    save(data, path)
    for p in gone:
        rec = dict(p)
        if exit_price not in (None, ""):
            x = float(exit_price)
            rec["exit"] = x
            rec["pnl"] = round((x - p["entry"]) * p["shares"], 2)
            rec["r"], basis = r_multiple(p, x)
            if basis:
                rec["r_basis"] = basis
            if p.get("plan_ask"):
                rec["slip_cents"] = round((p["entry"] - p["plan_ask"]) * 100, 1)
            if p["lane"] == "scalp":
                rec["overnight"] = p["opened"] != dt.date.today().isoformat()
            r_txt = f", {rec['r']:+.2f}R" + (" vs the planned stop" if basis == "plan" else "") if rec["r"] is not None else ""
            _ledger(path, f"Sold {p['shares']} {p['ticker']} @ {x:.2f} ({p['lane']}): P&L "
                          f"{'-' if rec['pnl'] < 0 else '+'}${abs(rec['pnl']):,.2f}{r_txt} "
                          f"[({x:.2f} - {p['entry']:.2f}) x {p['shares']}].")
        else:
            _ledger(path, f"Removed {p['ticker']} ({p['lane']}) from tracking, no exit price given.")
        _log_trade(path, "closed", rec)
    return data


def move_stop(ticker, new_stop, path=PATH):
    """Change a stop (for example to breakeven at +1R). Keeps the original stop for R math."""
    data = load(path)
    for p in data["position"]:
        if p["ticker"] == ticker.upper():
            if p["stop"]:                  # a first stop on a trade that had none is the original
                p.setdefault("orig_stop", p["stop"])
            old, p["stop"] = p["stop"], float(new_stop)
            save(data, path)
            _log_trade(path, "stop", dict(p, old_stop=old))
            _ledger(path, f"Moved {p['ticker']} stop {old:.2f} -> {p['stop']:.2f} (OCO replaced on Fidelity).")
            return data
    raise ValueError(f"{ticker.upper()} isn't in positions.toml")


def journal(path=PATH):
    """Closed trades that have an exit price, oldest first."""
    import json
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
    """Hide a ticker from the swing scans and scalp alerts for `days` calendar days (you passed on it)."""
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
