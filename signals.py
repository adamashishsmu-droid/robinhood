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
import secrets
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOGS = HERE / "logs"
LINK_MINUTES = 30
log = logging.getLogger("scanner")

# what decides a grade in each lane: these files plus these config sections
CODE = {"scalp": ("rules.py", "indicators.py", "live_grades.py"),
        "pullback": ("swing.py", "indicators.py", "live_grades.py"),
        "catalyst": ("lane2.py", "swing.py", "indicators.py", "live_grades.py", "RULES.md")}
SECTIONS = {"scalp": ("scalp", "market", "tickers"), "pullback": ("pullback", "market"),
            "catalyst": ("catalyst", "market")}


# What turns a grade into a GO or a NO. The scalp trial doesn't freeze these files, so each verdict says which
# version judged it. Read when the program starts: files edited later aren't what is running.
REVIEW = b"".join((HERE / f).read_bytes() for f in (
    "agents.py", "data_checks.py", "data.py", "positions.py", "signals.py", "settings.py", "trial.py", "alerts.py",
    "scanner.py", "commands.py", "lane2.py", "desk_store.py", "market_data.py", "trial.toml"))
RUNNING = {name: (HERE / name).read_bytes() for names in CODE.values() for name in names}


def review_version(cfg):
    """Short fingerprint of the review step: the code above and every setting that can turn a grade into a GO or
    decide who hears of it. Never a topic, key or address."""
    part = {s: cfg.get(s) for s in ("schedule", "calendar", "news", "agents", "pullback", "catalyst", "swing")}
    part["alerts"] = {k: cfg.get("alerts", {}).get(k) for k in ("mode", "go_pushes", "pullback_go")}
    return "review-" + hashlib.sha256(REVIEW + json.dumps(part, sort_keys=True, default=str).encode()).hexdigest()[:8]


def rule_version(cfg, lane):
    """Short fingerprint of the lane's rules, e.g. scalp-1a2b3c4d. Any rule or grading change moves it."""
    if lane not in CODE:
        return lane
    h = hashlib.sha256()
    for name in CODE[lane]:
        h.update(RUNNING[name])
    h.update(json.dumps({s: cfg.get(s) for s in SECTIONS[lane]}, sort_keys=True, default=str).encode())
    return f"{lane}-{h.hexdigest()[:8]}"


@functools.lru_cache(maxsize=1)
def commit():
    """The code this program started with (read once), "+" when files were changed but not committed."""
    import research_store
    c, dirty = research_store.git_state()
    return (c[:7] + ("+" if dirty else "")) if c else None


def new_id(ticker, lane, now):
    return f"{now:%Y%m%d-%H%M%S}-{ticker}-{lane}-{secrets.token_hex(2)}"      # two in one second stay apart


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


def _rows(path):
    try:
        lines = Path(path).read_text().splitlines()
    except OSError:
        return
    for ln in lines:
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        if isinstance(row, dict):
            yield row


def append(path, row):
    """Add one line to a log. Logging trouble never stops a scan."""
    try:
        Path(path).parent.mkdir(exist_ok=True)
        with open(path, "a") as f:
            f.write(json.dumps(row, default=float) + "\n")
    except OSError:
        log.warning("couldn't write to %s", Path(path).name)


def sample_reject(cfg, r, now, path):
    """Keep about 1 in 50 of the setups the first pass turned down. Its name and time decide which, never how it looked, so
    the sample says how many good ones Yahoo's data hides."""
    if int(hashlib.sha256(f"{r.ticker} {now:%Y-%m-%d %H:%M}".encode()).hexdigest(), 16) % 50:
        return False
    append(path, dict(time=now.isoformat(), ticker=r.ticker, score=r.score, price=r.price, market=getattr(r, "market", None),
                      failed=[n for n, ok, _ in r.musts + r.grades if not ok], rule_version=rule_version(cfg, "scalp")))
    return True


def mark_sent(v, path, at=None):
    """Remember that this GO reached ntfy, and when."""
    try:
        with open(path, "a") as f:
            f.write(json.dumps(dict(review_id=v["review_id"], sent_at=(at or dt.datetime.now().astimezone()).isoformat())) + "\n")
    except (OSError, KeyError):
        log.warning("couldn't record that a GO was sent")


def recent_go(ticker, now, path, lane=None, minutes=LINK_MINUTES):
    """The newest GO for this stock that reached the phone in the last `minutes`, or None.
    path is verdicts.jsonl; the deliveries are in sent.jsonl next to it."""
    sent = {r.get("review_id"): r.get("sent_at") for r in _rows(Path(path).with_name("sent.jsonl"))}
    found = []
    for v in _rows(path):
        try:
            if v["ticker"] == ticker and lane in (None, v["lane"]) and v["verdict"] == "GO" and v.get("ticket") \
                    and v.get("review_id") in sent:
                at = dt.datetime.fromisoformat(sent[v["review_id"]])
                if dt.timedelta(0) <= now - at <= dt.timedelta(minutes=minutes):
                    found.append((at, v))
        except (ValueError, KeyError, TypeError):
            continue
    return max(found, key=lambda x: x[0])[1] if found else None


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
    out.update({k: v[name] for k, name in (("rule_version", "rule_version"), ("review", "review_id"), ("review_version", "review_version"))
                if v.get(name)})
    return out
