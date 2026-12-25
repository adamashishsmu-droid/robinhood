"""Loads the settings and names every mistake in them. A mistake blocks new recommendations, never your alerts.

config.toml has the rules. local.toml (private) has topics, keys and addresses, and can't change a rule.
"""
import datetime as dt
import math
import tomllib
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
CT = ZoneInfo("America/Chicago")
# Sections that decide what gets recommended. Only config.toml may set them.
RULES = ("schedule", "calendar", "market", "tickers", "scalp", "swing", "pullback", "catalyst", "earnings", "news")
PLACEHOLDER = "CHANGE-ME"


def load(folder=HERE):
    """config.toml, then local.toml on top (your ntfy topic lives there, so updates that replace config.toml
    never wipe it). A rule in local.toml that differs isn't used: it's listed under "conflicts" instead."""
    cfg = tomllib.loads((folder / "config.toml").read_text())
    local, conflicts = folder / "local.toml", []
    for section, values in (tomllib.loads(local.read_text()) if local.exists() else {}).items():
        if section in RULES:
            conflicts += [f"local.toml changes [{section}] {k}: rules can only be set in config.toml"
                          for k, x in values.items() if cfg.get(section, {}).get(k) != x]
        else:
            cfg.setdefault(section, {}).update(values)
    return dict(cfg, conflicts=conflicts) if conflicts else cfg


def hm(s):
    h, m = map(int, s.split(":"))
    return dt.time(h, m)


def session(day: dt.date, cfg):
    """(open, close) datetimes for the day, or None if the market is closed."""
    sc = cfg["schedule"]
    if day.weekday() >= 5 or day.isoformat() in sc["closed_days"]:
        return None
    close = sc.get("early_close", {}).get(day.isoformat(), sc["close"])
    mk = lambda t: dt.datetime.combine(day, hm(t), tzinfo=CT)
    return mk(sc["open"]), mk(close)


def windows(now, cfg):
    s = session(now.date(), cfg)
    if not s:
        return None
    o, c = s
    sc = cfg["schedule"]
    return dict(
        open=o, close=c,
        first_entry=o + dt.timedelta(minutes=sc["no_entries_first_minutes"]),
        last_entry=c - dt.timedelta(minutes=sc["last_entry_minutes_before_close"]),
        flat=c - dt.timedelta(minutes=sc["flat_minutes_before_close"]),
    )


def in_event_quiet(now, cfg):
    cal = cfg.get("calendar", {})
    for e in cal.get("events", []):
        t = dt.datetime.strptime(e, "%Y-%m-%d %H:%M").replace(tzinfo=CT)
        if t - dt.timedelta(minutes=cal.get("quiet_minutes_before", 15)) <= now < t:
            return e
    return None


def last_session(day, sched):
    """The trading day before `day`."""
    while True:
        day -= dt.timedelta(days=1)
        if day.weekday() < 5 and day.isoformat() not in sched["closed_days"]:
            return day


def has_topic(cfg):
    topic = str(cfg.get("alerts", {}).get("ntfy_topic") or "")
    return bool(topic) and PLACEHOLDER not in topic


def covered_through(cfg):
    """The last day the release calendar covers, or None if it's missing or can't be read."""
    x = (cfg or {}).get("calendar", {}).get("covered_through")
    try:
        return x if type(x) is dt.date else dt.date.fromisoformat(x)
    except (TypeError, ValueError):
        return None


def _number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _minutes(text):
    """Minutes after midnight from "HH:MM", or None."""
    try:
        t = dt.datetime.strptime(text, "%H:%M")
        return t.hour * 60 + t.minute
    except (TypeError, ValueError):
        return None


def problems(cfg):
    """Mistakes that would only show up in the middle of a trading day, or let a bad ticket through."""
    out, sched = list(cfg.get("conflicts", [])), cfg["schedule"]
    for what, days, form in (("release", cfg["calendar"]["events"], "%Y-%m-%d %H:%M"), ("closed day", sched["closed_days"], "%Y-%m-%d"),
                             ("half day", [f"{d} {t}" for d, t in sched["early_close"].items()], "%Y-%m-%d %H:%M")):
        for x in days:
            try:
                dt.datetime.strptime(x, form)
            except (TypeError, ValueError):
                out.append(f"{what} {x!r} can't be read")
    if covered_through(cfg) is None:
        out.append('[calendar] covered_through must be a date like "2027-01-31"')
    lanes = ("scalp", "pullback", "catalyst")
    for section in lanes + ("market", "schedule", "agents"):
        out += [f"[{section}] {k} must be a normal number" for k, x in cfg[section].items() if isinstance(x, float) and not math.isfinite(x)]
    for lane in lanes:
        out += [f"[{lane}] {k} must be above 0" for k in ("max_risk", "max_position") if not (_number(cfg[lane].get(k)) and cfg[lane][k] > 0)]
    limit, cap = cfg["scalp"].get("daily_loss_limit"), cfg["pullback"].get("combined_risk_cap")
    if not (_number(limit) and limit >= 0):
        out.append("[scalp] daily_loss_limit must be 0 or more")
    if not (_number(cap) and cap > 0):
        out.append("[pullback] combined_risk_cap must be above 0")
    elif any(_number(cfg[x].get("max_risk")) and cfg[x]["max_risk"] > cap for x in ("pullback", "catalyst")):
        out.append("one swing's max_risk is above [pullback] combined_risk_cap")
    for section, key in (("scalp", "min_score"), ("scalp", "score_after"), ("scalp", "strict_score"), ("pullback", "min_score"),
                         ("catalyst", "min_score")):
        if not (_number(cfg[section].get(key)) and 1 <= cfg[section][key] <= 10):
            out.append(f"[{section}] {key} must be from 1 to 10")
    a = cfg.get("agents", {})
    if any(not isinstance(a.get(k, 0), int) or a.get(k, 0) < 0 for k in ("daily_cap", "idea_reviews", "swing_reserve", "scalp_burst")):
        out.append("[agents] daily_cap and the other review counts must be whole numbers, 0 or more")
    out += _window_problems(sched)
    names = cfg["tickers"]["bull"] + cfg["tickers"]["inverse"]
    out += [f"{t} is listed twice" for t in sorted({t for t in names if names.count(t) > 1})]
    return out + [f"[news] underlying has no entry for {t}" for t in names if t not in cfg["news"]["underlying"]]


def _window_problems(sched):
    opens, closes = _minutes(sched["open"]), [_minutes(x) for x in [sched["close"], *sched["early_close"].values()]]
    if opens is None or None in closes:
        return ["[schedule] open and close must be times like 08:30"]
    first, last, flat = (sched.get(k) for k in ("no_entries_first_minutes", "last_entry_minutes_before_close", "flat_minutes_before_close"))
    if not all(_number(x) and x >= 0 for x in (first, last, flat)):
        return ["[schedule] the minutes must be 0 or more"]
    out = [] if last >= flat else ["[schedule] the last entry is after the time to be flat"]
    if any(opens + first >= x - last for x in closes):
        out.append("[schedule] there's no time left for an entry on some days")
    return out
