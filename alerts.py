"""Phone push via ntfy.sh (free, no account). Falls back to printing if it fails."""
import logging
import urllib.request

log = logging.getLogger("scanner")


def push(cfg, title: str, body: str, priority: str = "high", tags: str = "chart_with_upwards_trend"):
    a = cfg["alerts"]
    url = f"{a['ntfy_server'].rstrip('/')}/{a['ntfy_topic']}"
    req = urllib.request.Request(
        url, data=body.encode("utf-8"), method="POST",
        headers={"Title": title.encode("ascii", "replace").decode(), "Priority": priority, "Tags": tags},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
        log.info("pushed: %s", title)
    except Exception as e:
        log.error("push failed (%s); alert was:\n%s\n%s", e, title, body)
