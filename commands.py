"""Phone commands over a private ntfy topic (sent from iPhone Shortcuts).

Commands (case doesn't matter):
    status              scanner health, market, MUU levels, agent reviews left
    scan                a fresh scalp scan, top setups with what failed
    check TICKER [LANE] full agent review (GO/NO + ticket), separate from the scanner's budget
    bought TICKER PRICE SHARES [LANE]  log a fill: lane, stop and target come from a GO sent in the last 30 minutes
    more TICKER PRICE SHARES           you bought more of something you hold
    sold TICKER PRICE [SHARES]         log the exit, or a part of it: P&L and R go to the journal and ledger
    skip TICKER [TICKER...] [DAYS] no new-setup alerts: scalp ETFs for today, others 7 days, or DAYS
    unskip TICKER [TICKER...]      bring it back early

Replies go to the normal alerts topic, so they show up in the ntfy app like any alert.
Nothing here can place, change or cancel an order: bought/sold only record what you
already did on Fidelity (positions.toml, the journal and LEDGER.md), and each one is
confirmed back to you. The topic name is random
and lives in local.toml ([commands] topic), which is never committed. Anyone who learns the topic could write to it, so
`python3 commands.py --key` makes a key that bought, more, sold, skip and unskip must be signed with from then on.
"""
import datetime as dt
import hashlib
import hmac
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
INBOX = HERE / "logs" / "inbox.json"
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
    lane = None
    if cmd == "bought" and len(words) == 5:
        lane = words.pop().lower()
        if lane not in LANES + ("hold",):
            return None, "bad lane"
    if cmd in ("bought", "sold", "more") and len(words) in (3, 4) and not (cmd == "more" and len(words) == 3):
        t, px = words[1].upper().lstrip("$"), words[2]
        sh = words[3] if len(words) == 4 else None
        if not TICKER.match(t) or not PRICE.match(px) or float(px.lstrip("$")) <= 0:
            return None, "bad ticker or price"
        if sh is not None and not (sh.isascii() and sh.isdigit() and 0 < int(sh) <= 100000):
            return None, "bad share count"
        return cmd, (t, float(px.lstrip("$"))) + ((int(sh),) if sh else ()) + ((lane,) if lane else ())
    if cmd in ("skip", "unskip") and len(words) >= 2:
        names, days = words[1:], None
        if cmd == "skip" and names[-1].isascii() and names[-1].isdigit():
            days = int(names.pop())
            if not 1 <= days <= 90:
                return None, "bad number of days"
        names = tuple(dict.fromkeys(n.upper().strip("$,") for n in names))
        if not 1 <= len(names) <= 5 or not all(TICKER.match(n) for n in names):
            return None, "bad ticker"
        return cmd, (names, days) if cmd == "skip" else (names,)
    return None, "unknown command"


RECORDS = ("bought", "more", "sold", "skip", "unskip")          # what changes your records
SIGNED = re.compile(r"^(.*\S)\s+#(\d{9,11})\s+([0-9a-f]{64})$", re.S)
SKEW, STALE = 300, 1800                     # seconds: how far off a signature's time may be, and when a change is too old


def signature(text, at, key):
    return hashlib.sha256(f"{key} {at} {text}".encode()).hexdigest()


def unsign(text, key, now):
    """(the command, True if it was signed with the key just now). "bought TQQQ 50 100 #1766600000 <hash>"."""
    m = SIGNED.match((text or "").strip())
    if not m:
        return (text or "").strip(), False
    said, at, given = m.group(1), int(m.group(2)), m.group(3)
    return said, bool(key) and hmac.compare_digest(given, signature(said, at, key)) and abs(now - at) <= SKEW


class Inbox:
    """Every phone command, saved before it's done (logs/inbox.json). Changes to your records are done one at a time in the
    order they came, once each, and one left over from a crash is done after the restart."""
    KEEP = 200

    def __init__(self, path=None):
        self.path = Path(path or INBOX)
        self.lock, self.news = threading.Lock(), threading.Event()
        try:
            d = json.loads(self.path.read_text())
            self.since, self.rows = d["since"], d["rows"]
        except (OSError, ValueError, KeyError, TypeError):
            self.since, self.rows = None, []

    def _save(self):
        self.path.parent.mkdir(exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump({"since": self.since, "rows": self.rows[-self.KEEP:]}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def add(self, mid, at, text):
        """Save one message. False if it was here before: ntfy can repeat one, and a signed one can be sent again by others."""
        m = SIGNED.match((text or "").strip())
        with self.lock:
            if any(r["id"] == mid or (m and r["sig"] == m.group(3)) for r in self.rows):
                return False
            self.rows.append(dict(id=mid, at=at, text=text, sig=m.group(3) if m else None, state="waiting"))
            before, self.since = self.since, mid
            try:
                self._save()
            except OSError:                        # ntfy will send it again, so it mustn't look like a repeat then
                self.rows.pop()
                self.since = before
                raise
        self.news.set()
        return True

    def receive(self, message):
        return self.add(message["id"], float(message.get("time") or time.time()), message.get("message", ""))

    def waiting(self):
        with self.lock:
            return [r for r in self.rows if r["state"] == "waiting"]

    def work(self, desk):
        """Do everything that's waiting, oldest first. A crash in the middle leaves it waiting: buying what is already open
        and selling what isn't are both refused, so doing it again is safe."""
        for r in self.waiting():
            try:
                desk.take(r)
            except Exception as e:                 # one bad message can't hold up a sale behind it
                log.exception("a phone command failed")
                desk.push("A phone command wasn't done", f"{type(e).__name__}. Check your records on the dashboard, then send it again.")
            with self.lock:
                r["state"] = "done"
                self._save()

    def run(self, desk):
        while True:
            self.news.wait()
            self.news.clear()
            try:
                self.work(desk)
            except Exception:
                log.exception("phone commands stopped for a moment")
                time.sleep(5)
                self.news.set()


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
        self.last, self.ref = 0.0, None
        self.positions_path = self.verdicts_path = None      # tests point these at temp files

    def take(self, row):
        """One saved message: check its signature and age, then do it. Reading (status, scan, check) goes to its own thread
        and is dropped when late; the lock keeps it to one at a time."""
        now, key = self.now_fn().timestamp(), str(self.s.cfg.get("commands", {}).get("key") or "")
        text, ok = unsign(row["text"], key, row["at"])
        cmd = parse(text)[0]
        late = now - row["at"]
        if cmd not in RECORDS:
            if late <= 120:
                threading.Thread(target=self.handle, args=(text,), daemon=True).start()
            return
        if key and not ok:
            log.warning("phone: a %s without the right signature was refused", cmd)
            return self.push("Refused: a change without the right signature", "Nothing was changed. If it was you, update the "
                             "Shortcut with the key, or make the change on the dashboard.")
        import positions as pos
        state = pos.recorded(row["id"], **self.pos_kw())
        if state == "whole":                       # it stopped before the reply went out
            return self.push(f"Already recorded: {text[:60]}", "It was saved before the scanner stopped. Nothing more to do.")
        if late > STALE and not state:             # one that's half recorded is always finished
            return self.push(f"Not done: {text[:60]}", f"It arrived {late / 60:.0f} minutes late, so nothing was changed. If it's "
                             "still right, send it again.")
        self.handle(text, row["id"])

    def handle(self, text, ref=None):
        """ref: the message's own id, kept with a trade so the same message can't be recorded twice."""
        cmd, args = parse(text)
        if cmd is None:
            log.info("phone command ignored (%s): %r", args, (text or "")[:40])
            return
        fast = cmd in RECORDS      # never wait for a review or get turned away
        lock = self.records if fast else self.lock
        if not lock.acquire(blocking=fast):
            return self.push("Busy", "Still working on the last command. Try again in a minute.")
        try:
            if not fast:
                if self.last and time.monotonic() - self.last < 15:
                    return self.push("Slow down", "One check, scan or status every 15 seconds.")
                self.last = time.monotonic()
            if fast:
                self.ref = ref
            log.info("phone command: %s %s", cmd, " ".join(str(a) for a in args if a is not None))
            getattr(self, "do_" + cmd)(*args)
        except Exception as e:
            log.exception("phone command %s failed", cmd)
            self.push(f"{cmd} failed", str(e)[:300] if type(e) is ValueError else       # ours; other errors can quote an address
                      f"{type(e).__name__}. The details are in logs/scanner.log on the Mac.")
        finally:
            lock.release()

    def do_help(self):
        self.push("Desk commands", "status · scan · check TICKER [lane]\n"
                  "bought TICKER PRICE SHARES [LANE] · more TICKER PRICE SHARES\n"
                  "sold TICKER PRICE [SHARES]\n"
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
        agents.publish(cfg, v, title, body, self.push, clock=self.now_fn, priority="high" if agents.actionable(cfg, v) else "default")

    def do_bought(self, ticker, price, shares=None, said=None):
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
        lane = said or ("scalp" if ticker in scalp_names else None)
        if not shares:                                         # a ticket is a plan, and part of it may have filled
            return self.push(f"Not logged: {ticker}", "Send the shares Fidelity filled too, e.g. bought "
                             f"{ticker} {price:g} {int(go['ticket']['shares']) if go else 50}." + (" That is the ticket's size." if go else ""))
        if said and said != (go or old or {}).get("lane"):
            go = old = None
        if go:
            k, lane = go["ticket"], go["lane"]
            stop = float(k["stop"])
            # scalps: keep the ticket's stop, target = fill x 1.012 (the ticket's "different fill?" rule)
            target = round(price * (1 + cfg["scalp"]["target_pct"] / 100), 2) if lane == "scalp" else float(k["target"])
            if price > k["entry"] * 1.005:
                notes.append(f"Fill {price:.2f} is above the ticket's {k['entry']:.2f} limit.")
        elif old:
            k, lane = old["ticket"], old["lane"]
            stop, target = float(k["stop"]), float(k["target"])
            notes.append(f"Stop and target are from today's earlier {lane} GO. Check the share count against your risk.")
        else:
            if not lane:
                return self.push(f"Not logged: {ticker}", f"There's no GO for it, so say which lane it is, e.g. bought {ticker} {price:g} {shares} "
                                 f"catalyst. Lanes: {', '.join(pos.LANES)}.")
            stop = target = 0.0
            notes.append(f"No GO for {ticker} in the last {signals.LINK_MINUTES} minutes, so no stop/target was set: "
                         "add them on the dashboard.")
        if stop >= price:
            notes.append(f"Stop {stop:.2f} is at or above the fill: check it on Fidelity.")
        open_now = [p for p in pos.load(**self.pos_kw())["position"] if p["ticker"] == ticker]
        if open_now:
            p = open_now[0]
            return self.push(f"Not logged: {ticker} is already open",
                             f"On the desk: {p['shares']} @ {p['entry']:g}, stop {p['stop']:g}, target {p['target']:g}. "
                             f"Bought more of it? Send: more {ticker} {price:g} {shares}. If the entry is wrong, remove it on the dashboard.")
        pos.add(ticker, lane, shares, price, stop, target, now.date().isoformat(), plan=go, ref=self.ref, **self.pos_kw())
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

    def do_more(self, ticker, price, shares):
        import positions as pos
        if ticker == TEST:
            return self.push(f"Test OK: bought {shares} more TEST @ {price:.2f}", "Nothing was saved.")
        kw = self.pos_kw()
        if ticker not in pos.held_tickers(pos.load(**kw)):
            return self.push(f"Not logged: {ticker}", f"{ticker} isn't an open position on the desk. For a new one, send bought.")
        p = next(p for p in pos.more(ticker, price, shares, ref=self.ref, **kw)["position"] if p["ticker"] == ticker)
        risk = (p["entry"] - p["stop"]) * p["shares"] if 0 < p["stop"] < p["entry"] else None
        cap = self.s.cfg["scalp" if p["lane"] == "scalp" else "pullback"]["max_risk"]
        self.push(f"Logged: bought {shares} more {ticker} @ {price:.2f}", f"{p['shares']} held, average {p['entry']:.2f}. Change the OCO on "
                  f"Fidelity to {p['shares']} shares." + (f"\nRisk ${risk:,.2f} is over the ${cap:,.0f} limit for this lane."
                                                          if risk and p["lane"] in ("scalp", "pullback", "catalyst") and risk > cap + 0.005 else ""))

    def do_sold(self, ticker, price, shares=None):
        import positions as pos
        import scanner as sc
        if ticker == TEST:
            return self.push(f"Test OK: sold TEST @ {price:.2f}", "The shortcut works. Nothing was saved.")
        kw = self.pos_kw()
        held = [p for p in pos.load(**kw)["position"] if p["ticker"] == ticker]
        if not held:
            return self.push(f"Not logged: {ticker}", f"{ticker} isn't an open position on the desk.")
        p = held[0]
        left = next((q["shares"] for q in pos.close(ticker, price, shares=shares, ref=self.ref, **kw)["position"] if q["ticker"] == ticker), 0)
        n = shares if left else p["shares"]
        pnl = (price - p["entry"]) * n
        r, basis = pos.r_multiple(p, price)
        lines = [f"P&L {sc.money_str(pnl)}"
                 + (f" ({r:+.2f}R{' vs the planned stop' if basis == 'plan' else ''})" if r is not None else "")
                 + f" = ({price:.2f} - {p['entry']:.2f}) x {n}"]
        if left:
            lines.append(f"{left} left: change the OCO on Fidelity to {left} shares.")
        elif p.get("parts"):
            whole = pos.journal(**kw)[-1]
            lines.append(f"Whole trade: {sc.money_str(whole['pnl'])}" + (f" ({whole['r']:+.2f}R)" if whole["r"] is not None else ""))
        if p["lane"] == "scalp":
            lines.append(f"Scalps today: {sc.money_str(pos.realized_today('scalp', self.now_fn().date(), **kw))}")
        self.push(f"Logged: sold {n} {ticker} @ {price:.2f}", "\n".join(lines))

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


def listen(cfg, handle, stop=None, opener=None, sleep=time.sleep, since=None, alive=lambda: None):
    """Follow the command topic forever (ntfy JSON stream); call handle(message) for each. It moves on only after handle
    returns, so a command that couldn't be saved is asked for again. since: the last one already saved."""
    c = cfg.get("commands", {})
    topic = c.get("topic")
    if not topic:
        return
    server = cfg["alerts"].get("ntfy_server", "https://ntfy.sh").rstrip("/")
    since = since or str(int(time.time()))       # the first time: only commands sent from now on
    headers = {"User-Agent": "desk-scanner", **({"Authorization": f"Bearer {c['token']}"} if c.get("token") else {})}
    opener = opener or urllib.request.build_opener()
    wait = 5
    while not (stop and stop.is_set()):
        url = f"{server}/{urllib.parse.quote(topic)}/json?since={since}"
        try:
            with opener.open(urllib.request.Request(url, headers=headers), timeout=90) as resp:
                wait = 5
                alive()
                for raw in resp:
                    if stop and stop.is_set():
                        return
                    alive()                      # ntfy sends something every 45 seconds
                    try:
                        m = json.loads(raw)
                    except ValueError:
                        continue
                    if m.get("event") != "message":
                        continue
                    handle(m)
                    since = m.get("id") or since
        except Exception as e:
            log.info("command listener reconnecting in %ss (%s)", wait, type(e).__name__)
            sleep(wait)
            wait = min(wait * 2, 120)


def make_key():
    import dashboard
    key = secrets.token_hex(16)
    dashboard.set_local_section("commands", {"key": key})
    return key


if __name__ == "__main__":
    import sys
    if sys.argv[1:] != ["--key"]:
        sys.exit("python3 commands.py --key    makes the key your Shortcuts sign changes with (README, Signed commands)")
    print(f"Key: {make_key()}\nSaved in local.toml. Restart the scanner after the Shortcuts use it: unsigned changes are refused from then on.")
