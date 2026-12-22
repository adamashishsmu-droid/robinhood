"""Phone commands over a private ntfy topic (sent from iPhone Shortcuts).

Commands (case doesn't matter):
    status              scanner health, market, MUU levels, agent reviews left
    scan                a fresh scalp scan, top setups with what failed
    check TICKER [LANE] full agent review (GO/NO + ticket); 5 a day, separate from the scanner's budget

Replies go to the normal alerts topic, so they show up in the ntfy app like any alert.
Read-only: nothing here can place, change or cancel an order. The topic name is random
and lives in local.toml ([commands] topic), which is never committed.
"""
import datetime as dt
import json
import logging
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger("scanner")
HERE = Path(__file__).parent
USAGE = HERE / "logs" / "command_usage.json"
LANES = ("scalp", "pullback", "catalyst", "earnings")
TICKER = re.compile(r"^[A-Z]{1,5}$")


def new_topic():
    return "desk-cmd-" + secrets.token_hex(8)


def parse(text):
    """('status'|'scan'|'check'|'help', args) or (None, reason)."""
    words = (text or "").strip().split()
    if not words:
        return None, "empty"
    cmd = words[0].lower()
    if cmd in ("status", "scan", "help") and len(words) == 1:
        return cmd, ()
    if cmd == "check" and len(words) in (2, 3):
        t = words[1].upper().lstrip("$")
        lane = words[2].lower() if len(words) == 3 else None
        if not TICKER.match(t) or (lane and lane not in LANES):
            return None, "bad ticker or lane"
        return "check", (t, lane)
    return None, "unknown command"


def checks_used(today, path=None):
    try:
        u = json.loads(Path(path or USAGE).read_text())
        return u["count"] if u.get("date") == today.isoformat() else 0
    except (OSError, ValueError, KeyError):
        return 0


def take_check(cfg, today, path=None):
    limit = cfg.get("commands", {}).get("checks_per_day", 5)
    used = checks_used(today, path)
    if used >= limit:
        return False, used, limit
    p = Path(path or USAGE)
    p.parent.mkdir(exist_ok=True)
    p.write_text(json.dumps({"date": today.isoformat(), "count": used + 1}))
    return True, used + 1, limit


class Commands:
    """Handles one command at a time. `scanner` is the running scanner.Scanner."""

    def __init__(self, scanner, now_fn, push):
        self.s, self.now_fn, self.push = scanner, now_fn, push
        self.lock = threading.Lock()
        self.last = 0.0

    def handle(self, text):
        cmd, args = parse(text)
        if cmd is None:
            log.info("phone command ignored (%s): %r", args, (text or "")[:40])
            return
        if not self.lock.acquire(blocking=False):
            return self.push("Busy", "Still working on the last command. Try again in a minute.")
        try:
            if time.monotonic() - self.last < 15:
                return self.push("Slow down", "One command every 15 seconds.")
            self.last = time.monotonic()
            log.info("phone command: %s %s", cmd, " ".join(a for a in args if a))
            getattr(self, "do_" + cmd)(*args)
        except Exception as e:
            log.exception("phone command %s failed", cmd)
            self.push(f"{cmd} failed", f"{type(e).__name__}: {e}"[:300])
        finally:
            self.lock.release()

    def do_help(self):
        self.push("Desk commands", "status · scan · check TICKER [lane]\n"
                  "check uses a full agent review (about a minute), "
                  f"{self.s.cfg.get('commands', {}).get('checks_per_day', 5)} a day.")

    def do_status(self):
        import agents
        import data
        import positions as pos
        import rules
        import scanner as sc
        cfg, now = self.s.cfg, self.now_fn()
        bars = data.get_bars(cfg["market"]["index_etfs"])
        mkt, states = rules.market_state(bars, now, cfg)
        lines = ["Market " + mkt.replace("_", "-") + ": " + ", ".join(
            f"{k} {v['price']:.2f} (VWAP {v['vwap']:.2f}, 9 EMA {v['ema9']:.2f})" for k, v in states.items())]
        held = pos.load()["position"]
        if held:
            px = data.get_last_prices([p["ticker"] for p in held])
            for p in held:
                last = px.get(p["ticker"])
                if last is None:
                    continue
                pnl = (last - p["entry"]) * p["shares"]
                lines.append(f"{p['ticker']} {last:.2f}: P&L {sc.money_str(pnl)} · stop {p['stop']:.2f} "
                             f"({last - p['stop']:+.2f}) · target {p['target']:.2f} ({p['target'] - last:+.2f})")
        w = sc.windows(now, cfg)
        if w and cfg.get("agents", {}).get("enabled"):
            win = (w["first_entry"], w["last_entry"])
            used = agents._usage(now.date())
            b = agents.budget(cfg, now, win)
            scalp_used = used["by_kind"].get("scalp", 0)
            nxt = agents.next_scalp_slot(cfg, scalp_used, win)
            lines.append(f"Agent reviews: {used['count']} of {b['cap']} used · scalps {scalp_used}/{b['scalp']} "
                         f"unlocked ({b['scalp_total']} max)" + (f" · next {sc.clock(nxt)}" if nxt and nxt > now else ""))
        lines.append(f"Phone checks today: {checks_used(now.date())} of "
                     f"{cfg.get('commands', {}).get('checks_per_day', 5)}")
        self.push(f"Status {sc.clock(now)} CT · scanner running", "\n".join(lines))

    def do_scan(self):
        import rules
        import scanner as sc
        cfg, now = self.s.cfg, self.now_fn()
        results = self.s.scan(now, push=False)          # no alerts, no agent hand-offs
        if not results:
            return self.push(f"Scan {sc.clock(now)} CT", "No market data right now.")
        heads_up = cfg["alerts"].get("mode", "heads_up") == "heads_up"
        rows, passing = [], 0
        for r in sorted(results, key=lambda r: (r.musts_pass, r.score), reverse=True):
            need = rules.needed_score(now, cfg, False, r.ticker)
            fails = [n for n, p, _ in r.musts if not p]
            if r.musts_pass and r.score >= need:
                passing += 1
                rows.append(f"✓ {r.ticker} {r.score}/10 (need {need})")
            elif r.musts_pass:
                rows.append(f"· {r.ticker} {r.score}/10, below {need}")
            else:
                rows.append(f"✗ {r.ticker} {r.score or '-'}/10 fails {','.join(fails)}")
        mkt = next((d for r in results for n, p, d in r.musts if n == "Market"), "")
        title = f"Scan {sc.clock(now)} CT: {passing} pass" + (f" · {mkt.split('market ')[-1]}" if mkt else "")
        tail = ("\nPassing names go to the agents on the next scan." if passing and heads_up else "")
        self.push(title, "\n".join(rows[:8]) + tail)

    def do_check(self, ticker, lane=None):
        import agents
        import scanner as sc
        cfg, now = self.s.cfg, self.now_fn()
        scalp_names = set(cfg["tickers"]["bull"]) | set(cfg["tickers"]["inverse"])
        lane = lane or ("scalp" if ticker in scalp_names else "pullback")
        ok, used, limit = take_check(cfg, now.date())
        if not ok:
            return self.push(f"No phone checks left ({limit}/{limit})",
                             f'Send "check {ticker} {lane}" to Claude in VS Code instead.')
        self.push(f"Checking {ticker} {lane}…", f"Full agent review, about a minute. Phone check {used} of {limit} today.",
                  priority="low")
        v = agents.review(cfg, ticker, lane, "requested from the phone", now)
        w = sc.windows(now, cfg)
        title, body = agents.format_verdict(v, cfg, sc.clock(w["flat"]) if w else None)
        self.push(title, body, priority="high" if v["verdict"] == "GO" else "default")


def listen(cfg, handle, stop=None, opener=None, sleep=time.sleep):
    """Follow the command topic forever (ntfy JSON stream); call handle(text) per new message."""
    c = cfg.get("commands", {})
    topic = c.get("topic")
    if not topic:
        return
    server = cfg["alerts"].get("ntfy_server", "https://ntfy.sh").rstrip("/")
    since = str(int(time.time()))                # only commands sent after the scanner started
    opener = opener or urllib.request.build_opener()
    wait = 5
    while not (stop and stop.is_set()):
        url = f"{server}/{urllib.parse.quote(topic)}/json?since={since}"
        try:
            with opener.open(urllib.request.Request(url, headers={"User-Agent": "desk-scanner"}), timeout=90) as resp:
                wait = 5
                for raw in resp:
                    if stop and stop.is_set():
                        return
                    try:
                        m = json.loads(raw)
                    except ValueError:
                        continue
                    if m.get("event") != "message":
                        continue
                    since = m.get("id") or since
                    handle(m.get("message", ""))
        except Exception as e:
            log.info("command listener reconnecting in %ss (%s)", wait, type(e).__name__)
            sleep(wait)
            wait = min(wait * 2, 120)
