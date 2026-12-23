"""IDs and versions that tie a signal to its verdict and to the fill.

Every flagged setup gets an ID in logs/signals.jsonl with the rule version that made it. The
agents' verdict keeps that ID, and buying within LINK_MINUTES of a GO links the trade to it.
A trade with no recent GO is tagged "own".
"""
import datetime as dt
import functools
import hashlib
import json
import logging
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOGS = HERE / "logs"
LINK_MINUTES = 30
log = logging.getLogger("scanner")

# what decides a grade in each lane: these files plus these config sections
CODE = {"scalp": ("rules.py", "indicators.py", "live_grades.py"),
        "pullback": ("swing.py", "indicators.py", "live_grades.py"),
        "catalyst": ("swing.py", "indicators.py", "RULES.md")}
SECTIONS = {"scalp": ("scalp", "market", "tickers"), "pullback": ("pullback", "market"),
            "catalyst": ("catalyst", "market")}


def rule_version(cfg, lane):
    """Short fingerprint of the lane's rules, e.g. scalp-1a2b3c4d. Any rule or grading change moves it."""
    if lane not in CODE:
        return lane
    h = hashlib.sha256()
    for name in CODE[lane]:
        h.update((HERE / name).read_bytes())
    h.update(json.dumps({s: cfg.get(s) for s in SECTIONS[lane]}, sort_keys=True, default=str).encode())
    return f"{lane}-{h.hexdigest()[:8]}"


@functools.lru_cache(maxsize=1)
def commit():
    """The code this program started with (read once), "+" when files were changed but not committed."""
    import research_store
    c, dirty = research_store.git_state()
    return (c[:7] + ("+" if dirty else "")) if c else None


def new_id(ticker, lane, now):
    return f"{now:%Y%m%d-%H%M%S}-{ticker}-{lane}"


def record(cfg, ticker, lane, now, path=None, **fields):
    """Append one signal and return its ID. Logging trouble never stops a scan."""
    sid = new_id(ticker, lane, now)
    try:
        p = Path(path or LOGS / "signals.jsonl")
        p.parent.mkdir(exist_ok=True)
        row = dict(id=sid, time=now.isoformat(), ticker=ticker, lane=lane,
                   rule_version=rule_version(cfg, lane), commit=commit(), **fields)
        with open(p, "a") as f:
            f.write(json.dumps(row, default=float) + "\n")
    except OSError:
        log.warning("couldn't save signal %s", sid)
    return sid


def recent_go(ticker, lane, now, path):
    """The latest GO for this stock and lane sent in the last LINK_MINUTES, or None."""
    best = None
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return None
    for ln in lines:
        try:
            v = json.loads(ln)
            sent = dt.datetime.fromisoformat(v.get("sent_at") or v["time"])
            if v["ticker"] == ticker and v["lane"] == lane and v["verdict"] == "GO" and v.get("ticket") \
                    and dt.timedelta(0) <= now - sent <= dt.timedelta(minutes=LINK_MINUTES):
                best = v
        except (ValueError, KeyError, TypeError):
            continue
    return best


def plan_fields(v):
    """What the position keeps from a GO, so R and slippage survive even with no stop placed."""
    if not v:
        return {"signal": "own"}
    k = v["ticket"]
    out = {"signal": v.get("signal_id") or f"{v['time']}|{v['ticker']}|{v['lane']}",
           "plan_entry": k["entry"], "plan_stop": k["stop"], "plan_target": k["target"]}
    ask = ((v.get("verifier") or {}).get("quote") or {}).get("ask")
    if ask:
        out["plan_ask"] = ask
    if v.get("rule_version"):
        out["rule_version"] = v["rule_version"]
    return out
