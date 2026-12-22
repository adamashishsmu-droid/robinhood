"""Phone push via ntfy.sh (free, no account). Falls back to printing if it fails.

Every push is also saved to logs/alerts.jsonl so the dashboard can show today's alerts.
If [dashboard] url is set in local.toml, tapping a notification opens the dashboard.
"""
import datetime as dt
import json
import logging
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("scanner")
CT = ZoneInfo("America/Chicago")
HISTORY = Path(__file__).parent / "logs" / "alerts.jsonl"


def dashboard_link(cfg, path=""):
    """Full dashboard URL with the access key, or None when no dashboard is set up."""
    d = cfg.get("dashboard", {})
    url, key = d.get("url", "").rstrip("/"), d.get("token", "")
    if not url or not key:
        return None
    sep = "&" if "?" in path else "?"
    return f"{url}{path}{sep}k={key}"


def _ascii(s):
    return s.encode("ascii", "replace").decode()


def record(title, body, path=None):
    path = Path(path or HISTORY)
    try:
        path.parent.mkdir(exist_ok=True)
        with open(path, "a") as f:
            f.write(json.dumps({"time": dt.datetime.now(CT).isoformat(timespec="seconds"),
                                "title": title, "body": body}) + "\n")
    except OSError:
        log.warning("couldn't save alert history")


def push(cfg, title: str, body: str, priority: str = "high", tags: str = "chart_with_upwards_trend",
         actions=None):
    """actions: list of ntfy action strings, e.g. "http, Mark checked, <url>, method=POST, clear=true"."""
    record(title, body)
    a = cfg["alerts"]
    url = f"{a['ntfy_server'].rstrip('/')}/{a['ntfy_topic']}"
    headers = {"Title": _ascii(title), "Priority": priority, "Tags": tags}
    link = dashboard_link(cfg)
    if link:
        headers["Click"] = link
    if actions:
        headers["Actions"] = _ascii("; ".join(actions[:3]))
    req = urllib.request.Request(url, data=body.encode("utf-8"), method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
        log.info("pushed: %s", title)
    except Exception as e:
        log.error("push failed (%s); alert was:\n%s\n%s", e, title, body)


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


def heartbeat(cfg):
    """Ping the optional check-in URL (healthchecks.io) so your phone hears about it if the scanner
    stops checking in. Set [heartbeat] url in local.toml. Runs in the background; never blocks."""
    url = cfg.get("heartbeat", {}).get("url", "")
    if not url:
        return False
    import threading

    def ping():
        try:
            urllib.request.urlopen(url, timeout=10).read()
        except Exception as e:
            log.warning("heartbeat ping failed: %s", e)
    threading.Thread(target=ping, daemon=True).start()
    return True
