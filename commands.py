"""Phone commands over a private ntfy topic (sent from iPhone Shortcuts).

Commands (case doesn't matter):
    status              scanner health, market, MUU levels, agent reviews left
    scan                a fresh scalp scan, top setups with what failed
    check TICKER [LANE] full agent review (GO/NO + ticket), separate from the scanner's budget
    bought TICKER PRICE [SHARES]   log a fill: stop/target/shares come from a GO sent in the last 30 minutes
    sold TICKER PRICE              log the exit: P&L and R go to the journal and ledger
    skip TICKER [TICKER...] [DAYS] no new-setup alerts: scalp ETFs for today, others 7 days, or DAYS
    unskip TICKER [TICKER...]      bring it back early

Replies go to the normal alerts topic, so they show up in the ntfy app like any alert.
Nothing here can place, change or cancel an order: bought/sold only record what you
already did on Fidelity (positions.toml, the journal and LEDGER.md), and each one is
confirmed back to you. The topic name is random
and lives in local.toml ([commands] topic), which is never committed.
"""
import datetime as dt
import json
import os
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
TEST = "TEST"          # practice ticker for the Shortcuts: replies like a real fill, writes nothing
PRICE = re.compile(r"^\$?\d{1,6}(\.\d{1,4})?$")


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
    if cmd in ("bought", "sold") and len(words) in (3, 4) and not (cmd == "sold" and len(words) == 4):
        t, px = words[1].upper().lstrip("$"), words[2]
        sh = words[3] if len(words) == 4 else None
        if not TICKER.match(t) or not PRICE.match(px) or float(px.lstrip("$")) <= 0:
            return None, "bad ticker or price"
        if sh is not None and not (sh.isdigit() and 0 < int(sh) <= 100000):
            return None, "bad share count"
        return cmd, (t, float(px.lstrip("$"))) + ((int(sh),) if sh else ())
    if cmd in ("skip", "unskip") and len(words) >= 2:
        names, days = words[1:], None
        if cmd == "skip" and names[-1].isdigit():
            days = int(names.pop())
            if not 1 <= days <= 90:
                return None, "bad number of days"
        names = tuple(dict.fromkeys(n.upper().strip("$,") for n in names))
        if not 1 <= len(names) <= 5 or not all(TICKER.match(n) for n in names):
            return None, "bad ticker"
        return cmd, (names, days) if cmd == "skip" else (names,)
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
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"date": today.isoformat(), "count": used + 1}))
    os.replace(tmp, p)
    return True, used + 1, limit


class Commands:
    """Handles one command at a time. `scanner` is the running scanner.Scanner."""

    def __init__(self, scanner, now_fn, push):
        self.s, self.now_fn, self.push = scanner, now_fn, push
        self.lock = threading.Lock()             # slow commands: one at a time, 15 s apart
        self.records = threading.Lock()          # trade records: in order, never refused
        self.last = 0.0
        self.positions_path = self.verdicts_path = None      # tests point these at temp files

    def handle(self, text):
        cmd, args = parse(text)
        if cmd is None:
            log.info("phone command ignored (%s): %r", args, (text or "")[:40])
            return
        fast = cmd in ("bought", "sold", "skip", "unskip")      # never wait for a review or get turned away
        lock = self.records if fast else self.lock
        if not lock.acquire(blocking=fast):
            return self.push("Busy", "Still working on the last command. Try again in a minute.")
        try:
            if not fast:
                if self.last and time.monotonic() - self.last < 15:
                    return self.push("Slow down", "One check, scan or status every 15 seconds.")
                self.last = time.monotonic()
            log.info("phone command: %s %s", cmd, " ".join(str(a) for a in args if a is not None))
            getattr(self, "do_" + cmd)(*args)
        except Exception as e:
            log.exception("phone command %s failed", cmd)
            self.push(f"{cmd} failed", f"{type(e).__name__}: {e}"[:300])
        finally:
            lock.release()

    def do_help(self):
        self.push("Desk commands", "status · scan · check TICKER [lane]\n"
                  "bought TICKER PRICE [SHARES] · sold TICKER PRICE\n"
                  "skip TICKER [DAYS] · unskip TICKER\n"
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
                stop = f"stop {p['stop']:.2f} ({last - p['stop']:+.2f})" if p["stop"] else "no stop set"
                tgt = f"target {p['target']:.2f} ({p['target'] - last:+.2f})" if p["target"] else "no target set"
                lines.append(f"{p['ticker']} {last:.2f}: P&L {sc.money_str(pnl)} · {stop} · {tgt}")
        w = sc.windows(now, cfg)
        if w and cfg.get("agents", {}).get("enabled"):
            win = sc.review_window(now, cfg)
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
        w = sc.windows(now, cfg)
        window_open = bool(w) and w["first_entry"] <= now <= w["last_entry"]
        rows, passing = [], 0
        for r in sorted(results, key=lambda r: (r.musts_pass, r.score), reverse=True):
            need = rules.needed_score(now, cfg, False, r.ticker)
            fails = [n for n, p, _ in r.musts if not p]
            if r.musts_pass and r.score >= need and not window_open:
                rows.append(f"○ {r.ticker} {r.score}/10 (would pass; window closed)")
            elif r.musts_pass and r.score >= need:
                passing += 1
                rows.append(f"✓ {r.ticker} {r.score}/10 (need {need})")
            elif r.musts_pass:
                rows.append(f"· {r.ticker} {r.score}/10, below {need}")
            else:
                rows.append(f"✗ {r.ticker} {r.score or '-'}/10 fails {','.join(fails)}")
        mkt = next((d for r in results for n, p, d in r.musts if n == "Market"), "")
        mk = f" · {mkt.split('market ')[-1]}" if mkt else ""
        if window_open:
            title = f"Scan {sc.clock(now)} CT: {passing} pass{mk}"
        else:
            span = f" ({sc.clock(w['first_entry'])}-{sc.clock(w['last_entry'])})" if w else ""
            title = f"Scan {sc.clock(now)} CT: scalp window closed{span}, info only{mk}"
        tail = "\nRough scores on Yahoo data; Check stock gives the real grade."
        if passing and heads_up:
            tail = "\nPassing names go to the agents on the next scan." + tail
        self.push(title, "\n".join(rows[:8]) + tail)

    def do_check(self, ticker, lane=None):
        import agents
        import scanner as sc
        cfg, now = self.s.cfg, self.now_fn()
        scalp_names = set(cfg["tickers"]["bull"]) | set(cfg["tickers"]["inverse"])
        lane = lane or ("scalp" if ticker in scalp_names else "pullback")
        if lane == "earnings":
            return self.push(f"No check for {ticker} earnings", "Lane 3 is a list only, so it has no GO or NO. "
                             "Ask Claude to look at it instead. No check was used.")
        ok, used, limit = take_check(cfg, now.date())
        if not ok:
            return self.push(f"No phone checks left ({limit}/{limit})",
                             f'Send "check {ticker} {lane}" to Claude in VS Code instead.')
        self.push(f"Checking {ticker} {lane}…", f"Full agent review, about a minute. Phone check {used} of {limit} today.",
                  priority="low")
        now = self.now_fn()                                    # the push above can take a while
        v = agents.review(cfg, ticker, lane, "requested from the phone", now, source="phone")
        w = sc.windows(now, cfg)
        title, body = agents.format_verdict(v, cfg, sc.clock(w["flat"]) if w else None)
        go = v["verdict"] == "GO" and not agents.info_only(cfg, lane) and not agents.go_off(cfg)
        agents.publish(cfg, v, title, body, self.push, priority="high" if go else "default")

    def do_bought(self, ticker, price, shares=None):
        import positions as pos
        import scanner as sc
        import signals
        cfg, now = self.s.cfg, self.now_fn()
        if ticker == TEST:
            if not shares:
                return self.push("Test: shares missing", "The shortcut sent no share count. Check the Text box order: "
                                 "bought [stock] [price] [shares].")
            return self.push(f"Test OK: bought {shares} TEST @ {price:.2f}",
                             f"The shortcut works. Cost would be ${shares * price:,.2f}. Nothing was saved.")
        vpath = self.verdicts_path or HERE / "logs" / "verdicts.jsonl"
        go = signals.recent_go(ticker, now, vpath)
        # a swing's levels hold all day, so an older GO still gives the lane, stop and target (not the share count)
        today = now.hour * 60 + now.minute
        old = None if go else next((v for v in (signals.recent_go(ticker, now, vpath, lane, today)
                                                for lane in ("catalyst", "pullback")) if v), None)
        scalp_names = set(cfg["tickers"]["bull"]) | set(cfg["tickers"]["inverse"])
        notes = []
        if go:
            k, lane = go["ticket"], go["lane"]
            shares = shares or int(k["shares"])
            stop = float(k["stop"])
            # scalps: keep the ticket's stop, target = fill x 1.012 (the ticket's "different fill?" rule)
            target = round(price * (1 + cfg["scalp"]["target_pct"] / 100), 2) if lane == "scalp" else float(k["target"])
            if price > k["entry"] * 1.005:
                notes.append(f"Fill {price:.2f} is above the ticket's {k['entry']:.2f} limit.")
        elif old and shares:
            k, lane = old["ticket"], old["lane"]
            stop, target = float(k["stop"]), float(k["target"])
            notes.append(f"Stop and target are from today's earlier {lane} GO. Check the share count against your risk.")
        else:
            lane = "scalp" if ticker in scalp_names else "pullback"
            stop = target = 0.0
            notes.append(f"No GO for {ticker} in the last {signals.LINK_MINUTES} minutes, so no stop/target was set: "
                         "add them on the dashboard.")
            if not shares:
                return self.push(f"Not logged: {ticker}", f"No GO in the last {signals.LINK_MINUTES} minutes to take the share count from. "
                                 f"Send the price, a space, then shares, e.g. {price:.2f} 50.")
        if stop >= price:
            notes.append(f"Stop {stop:.2f} is at or above the fill: check it on Fidelity.")
        open_now = [p for p in pos.load(**self.pos_kw())["position"] if p["ticker"] == ticker]
        if open_now:
            p = open_now[0]
            return self.push(f"Not logged: {ticker} is already open",
                             f"On the desk: {p['shares']} @ {p['entry']:g}, stop {p['stop']:g}, target {p['target']:g}. "
                             "Fix it on the dashboard (Sold it, then add it again), or send Sold first.")
        pos.add(ticker, lane, shares, price, stop, target, now.date().isoformat(), **self.pos_kw())
        new = next(p for p in pos.load(**self.pos_kw())["position"] if p["ticker"] == ticker)
        if new.get("signal") == "own":
            notes.append("Logged as your own idea.")
        elif new.get("plan_ask"):
            notes.append(f"Linked to its GO. Fill vs the ask then: {(price - new['plan_ask']) * 100:+.0f}c.")
        risk = (price - stop) * shares if 0 < stop < price else None
        cap = cfg["scalp"]["max_risk"] if lane == "scalp" else cfg["pullback"]["max_risk"]
        if risk is not None and risk > cap + 0.005:
            notes.append(f"Risk {sc.money_str(risk)} is over the ${cap:,.0f} limit for this lane.")
        lines = [f"Cost ${shares * price:,.2f}" + (f" · risk ${risk:,.2f}" if risk is not None else "")]
        if stop or target:
            lines.append(f"OCO on Fidelity: target {target:.2f} / stop {stop:.2f} (plain stop)."
                         + (f" Flat by {sc.clock(sc.windows(now, cfg)['flat'])} CT." if lane == "scalp" and sc.windows(now, cfg) else ""))
        self.push(f"Logged: bought {shares} {ticker} @ {price:.2f} ({lane})", "\n".join(lines + notes))

    def do_sold(self, ticker, price):
        import positions as pos
        import scanner as sc
        if ticker == TEST:
            return self.push(f"Test OK: sold TEST @ {price:.2f}", "The shortcut works. Nothing was saved.")
        kw = self.pos_kw()
        held = [p for p in pos.load(**kw)["position"] if p["ticker"] == ticker]
        if not held:
            return self.push(f"Not logged: {ticker}", f"{ticker} isn't an open position on the desk.")
        p = held[0]
        pos.close(ticker, price, **kw)
        pnl = (price - p["entry"]) * p["shares"]
        r, basis = pos.r_multiple(p, price)
        lines = [f"P&L {sc.money_str(pnl)}"
                 + (f" ({r:+.2f}R{' vs the planned stop' if basis == 'plan' else ''})" if r is not None else "")
                 + f" = ({price:.2f} - {p['entry']:.2f}) x {p['shares']}"]
        if p["lane"] == "scalp":
            lines.append(f"Scalps today: {sc.money_str(pos.realized_today('scalp', self.now_fn().date(), **kw))}")
        self.push(f"Logged: sold {p['shares']} {ticker} @ {price:.2f}", "\n".join(lines))

    def do_skip(self, names, days=None):
        """Passed on it: no new-setup alerts. Alerts on a position you hold keep coming."""
        import positions as pos
        if TEST in names:
            return self.push("Test OK: skip TEST", "The shortcut works. Nothing was saved.")
        cfg, today, kw = self.s.cfg, self.now_fn().date(), self.pos_kw()
        scalps = set(cfg["tickers"]["bull"]) | set(cfg["tickers"]["inverse"])
        lines = []
        for t in names:
            until = pos.add_skip(t, days if days is not None else 0 if t in scalps else 7, today, **kw)
            lines.append(f"{t}: no new-setup alerts " + ("for the rest of today." if until == today
                                                         else f"through {until:%a %b %d}."))
        held = pos.held_tickers(pos.load(**kw)) & set(names)
        if held:
            lines.append(f"You hold {', '.join(sorted(held))}: its position alerts keep coming.")
        self.push(f"Skipping {', '.join(names)}", "\n".join(lines) + f"\nUndo: unskip {' '.join(names)}")

    def do_unskip(self, names):
        import positions as pos
        if TEST in names:
            return self.push("Test OK: unskip TEST", "The shortcut works. Nothing was saved.")
        for t in names:
            pos.remove_skip(t, **self.pos_kw())
        self.push(f"Back on: {', '.join(names)}", "New setups will alert again.")

    def pos_kw(self):
        return {"path": self.positions_path} if self.positions_path else {}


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
