"""Phone push via ntfy.sh (free, no account). Falls back to printing if it fails.

Every push is also saved to logs/alerts.jsonl so the dashboard can show today's alerts.
If [dashboard] url is set in local.toml, tapping a notification opens the dashboard.
"""
import datetime as dt
import hmac
import json
import logging
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

import settings

log = logging.getLogger("scanner")
CT = ZoneInfo("America/Chicago")
HISTORY = Path(__file__).parent / "logs" / "alerts.jsonl"
MISSED = "Alerts that didn't arrive"


def dashboard_link(cfg):
    """The dashboard's address, or None when it isn't set up. Never the key: pushes go through ntfy's servers.
    The phone is already signed in, from the link that dashboard.py --link prints."""
    d = cfg.get("dashboard", {})
    return (d.get("url", "").rstrip("/") or None) if d.get("token") else None


def action_token(cfg, name, day):
    """Lets one button do one thing on one day, so the button in a push doesn't carry the key."""
    key = cfg.get("dashboard", {}).get("token", "")
    return hmac.new(key.encode(), f"{name}:{day}".encode(), "sha256").hexdigest()[:32] if key else ""


def _ascii(s):
    return s.encode("ascii", "replace").decode()


def record(title, body, path=None, sent=True):
    path = Path(path or HISTORY)
    try:
        path.parent.mkdir(exist_ok=True)
        with open(path, "a") as f:
            f.write(json.dumps({"time": dt.datetime.now(CT).isoformat(timespec="seconds"),
                                "title": title, "body": body, **({} if sent else {"sent": False})}) + "\n")
    except OSError:
        log.warning("couldn't save alert history")


def push(cfg, title: str, body: str, priority: str = "high", tags: str = "chart_with_upwards_trend",
         actions=None, tries=3, ready=None, result=None):
    """Returns True only if ntfy accepted it; tries up to 3 times.
    ready() runs before every try; if it returns a reason, nothing more is sent and result["stopped"] has it.
    result["unsure"] is set when a try may have arrived although no answer came back (a timeout).
    actions: list of ntfy action strings, e.g. "http, Mark checked, <url>, method=POST, clear=true"."""
    a, result = cfg["alerts"], {} if result is None else result
    if not settings.has_topic(cfg):
        log.error("not sent, no ntfy topic in local.toml: %s", title)
        record(title, body, sent=False)
        return False
    url = f"{a['ntfy_server'].rstrip('/')}/{a['ntfy_topic']}"
    headers = {"Title": _ascii(title), "Priority": priority, "Tags": tags}
    link = dashboard_link(cfg)
    if link:
        headers["Click"] = link
    if actions:
        headers["Actions"] = _ascii("; ".join(actions[:3]))
    req = urllib.request.Request(url, data=body.encode("utf-8"), method="POST", headers=headers)
    for wait in (1, 3, None)[3 - tries:]:
        why = ready() if ready else ""
        if why:
            log.warning("not sent: %s (%s)", title, why)
            result["stopped"] = why
            return False
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
            log.info("pushed: %s", title)
            record(title, body)
            return True
        except Exception as e:
            refused = isinstance(e, urllib.error.HTTPError) or isinstance(getattr(e, "reason", e), (socket.gaierror, ConnectionRefusedError))
            if not refused:
                result["unsure"] = True
            if wait is None:
                log.error("push failed (%s); alert was:\n%s\n%s", e, title, body)
            else:
                time.sleep(wait)
    if not title.startswith(MISSED):         # that one repeats until it gets through
        record(title, body, sent=False)
    return False


def missed(path=None, today=None):
    """Today's pushes that failed and haven't been reported yet, oldest first. One that was tried again counts once, and
    not at all when it arrived in the end."""
    out = {}
    for a in today_alerts(path, today)[::-1]:
        if a["title"].startswith(MISSED):
            out = {}
        elif a.get("sent") is False:
            out[a["title"]] = a
        else:
            out.pop(a["title"], None)
    return list(out.values())


def today_alerts(path=None, today=None):
    """Today's pushes, newest first."""
    path = Path(path or HISTORY)
    today = (today or dt.datetime.now(CT).date()).isoformat()
    out = []
    try:
        for ln in path.read_text().splitlines():
            try:
                a = json.loads(ln)
            except ValueError:
                continue
            if a.get("time", "").startswith(today):
                out.append(a)
    except OSError:
        pass
    return out[::-1]


def heartbeat(cfg, wrong=()):
    """Ping the optional check-in URL (healthchecks.io) so your phone hears about it if the scanner
    stops checking in. Set [heartbeat] url in local.toml. Runs in the background; never blocks. When something is
    `wrong` (health_problems in scanner.py) it reports a failure, so a scanner that runs but sees nothing sets off the alarm too."""
    url = cfg.get("heartbeat", {}).get("url", "")
    if not url:
        return False
    import threading

    def ping():
        try:
            urllib.request.urlopen(url.rstrip("/") + ("/fail" if wrong else ""), timeout=10).read()
        except Exception as e:
            log.warning("heartbeat ping failed: %s", e)
    threading.Thread(target=ping, daemon=True).start()
    return True
