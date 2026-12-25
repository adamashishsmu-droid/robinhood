"""Today's tickets: who may send one, how much swing risk each holds, and what became of it (logs/plans.json).

A ticket is reserved under a lock before it's sent, so two reviews can't both use the last of the $600.
  reserved   being sent right now (after a crash it stays this way and keeps holding its risk)
  accepted   the phone service took it
  unsure     a timeout: it may have arrived, so it holds its risk too
  released   refused or stopped before it went out: holds nothing
  consumed   you bought it: the position holds the risk from then on
Skipping a stock frees the risk of its ticket. Nothing here talks to a broker.
"""
import contextlib
import datetime as dt
import json
import os
from pathlib import Path

HOLDS = ("reserved", "accepted", "unsure")
KEEP_DAYS = 7
SENDING = dt.timedelta(minutes=10)          # longer than any send with its retries


def load(folder):
    """Every plan on file. Raises OSError or ValueError if the file is there but can't be used."""
    try:
        plans = json.loads((Path(folder) / "plans.json").read_text())["plans"]
    except FileNotFoundError:
        return []
    except (KeyError, TypeError) as e:
        raise ValueError(f"plans.json has an unknown shape ({type(e).__name__})")
    if not (isinstance(plans, list) and all(isinstance(p, dict) and {"id", "ticker", "state", "day", "risk"} <= set(p) for p in plans)):
        raise ValueError("plans.json has an unknown shape")
    return plans


@contextlib.contextmanager
def _changing(folder):
    """The plans, saved again at the end. One program at a time."""
    import fcntl
    folder = Path(folder)
    folder.mkdir(exist_ok=True)
    with open(folder / "plans.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        plans = load(folder)
        yield plans
        tmp = folder / "plans.tmp"
        with open(tmp, "w") as out:
            json.dump({"plans": plans}, out, indent=1)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, folder / "plans.json")


class Refused(Exception):
    pass


def reserve(folder, plan, at, look):
    """Take the plan's risk, unless look() names a reason not to. Returns "" or the reason. look() runs inside the lock,
    so it sees every other reservation."""
    try:
        with _changing(folder) as plans:
            if any(p["ticker"] == plan["ticker"] and p["state"] == "reserved" and at - dt.datetime.fromisoformat(p["at"]) < SENDING for p in plans):
                raise Refused(f"another {plan['ticker']} ticket is being sent")
            why = look()
            if why:
                raise Refused(why)
            oldest = (at.date() - dt.timedelta(days=KEEP_DAYS)).isoformat()
            plans[:] = [p for p in plans if p["day"] >= oldest]
            plans.append(dict(plan, state="reserved", at=at.isoformat(), day=at.date().isoformat()))
    except Refused as e:
        return str(e)
    return ""


def settle(folder, plan_id, state, why=""):
    """Record what became of a ticket. why: the reason it's no longer good, even if it may have arrived."""
    with _changing(folder) as plans:
        for p in plans:
            if p["id"] == plan_id:
                p.update(dict(state=state, why=why) if why else dict(state=state))


def shown(folder):
    """The ids of the tickets that reached the phone and weren't called back, for the dashboard."""
    try:
        return {p["id"]: p["state"] for p in load(folder)
                if p["state"] in ("accepted", "consumed") or (p["state"] == "unsure" and not p.get("why"))}
    except (OSError, ValueError):
        return {}


def holding(folder, day):
    """{ticker: (risk, when it was reserved)} for the day's swing tickets that may still be bought."""
    out = {}
    for p in load(folder):
        if p["day"] == day.isoformat() and p["state"] in HOLDS and p.get("lane") in ("catalyst", "pullback"):
            risk, at = out.get(p["ticker"], (0.0, p["at"]))
            out[p["ticker"]] = max(risk, float(p["risk"])), max(at, p["at"])
    return out
