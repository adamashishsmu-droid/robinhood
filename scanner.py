"""Trading-desk scanner. Runs the LEDGER.md checks for all four lanes and pushes to your
phone. It never places orders: you execute on Fidelity.

  python3 scanner.py                 run all day (Ctrl+C to stop)
  python3 scanner.py --once          one scalp scan now (prints, no push)
  python3 scanner.py --pullback      one pullback-swing scan now
  python3 scanner.py --morning       lane 2 catalyst + lane 3 earnings lists now
  python3 scanner.py --evening       evening position check now
  python3 scanner.py --recap         today's progress recap (sent automatically at 2:30 CT)
  python3 scanner.py --positions     open positions with live P&L
  python3 scanner.py --add MUU earnings 60 16.52 12.56 21.48 [2026-12-17]
  python3 scanner.py --close MUU 18.40   after you sold it (the price is needed for P&L)
  python3 scanner.py --remove MUU typed the wrong ticker   takes out a wrong entry (not a sale)
  python3 scanner.py --records           do the positions and the trade journal agree?
  python3 scanner.py --records accept compared with Fidelity   repairs them, taking the positions as right
  python3 scanner.py --move-stop UPS 111.47
  python3 scanner.py --watch MU above 806 "MUU recovery level"
  python3 scanner.py --unwatch MU
  python3 scanner.py --skip UPS [DAYS]  stop alerting on a ticker you passed on (default 7 days)
  python3 scanner.py --unskip UPS
  python3 scanner.py --checked DIS CSCO   morning-list names Claude already checked (hidden today)
  python3 scanner.py --check SOXL SQQQ   VWAP data check vs your broker
  python3 scanner.py --test-alert
  python3 scanner.py --status        is everything running? (paste the output to Claude)
  python3 scanner.py --until-evening   run today, stop after the 3:10 evening check
"""
import argparse
import contextlib
import csv
import json
import os
import datetime as dt
import logging
import subprocess
import threading
import time
from pathlib import Path

import agents
import alerts
import alpaca
import daily_jobs
import data
import indicators as ind
import monitor
import positions as pos
import research_store
import rules
import scorecard
import settings
import signals
import term
import trial
import commands

HERE = Path(__file__).parent
CT = data.CT
log = logging.getLogger("scanner")


def load_cfg():
    return settings.load(HERE)


def money_str(x):
    return f"{'-' if x < 0 else '+'}${abs(x):,.2f}"


# The trading calendar is in settings.py. live_grades.py is frozen and asks for it here, so the names stay.
hm, session, windows, in_event_quiet = settings.hm, settings.session, settings.windows, settings.in_event_quiet


def clock(t):
    """12-hour clock without a leading zero, e.g. 2:25 (works on Windows too)."""
    return t.strftime("%I:%M").lstrip("0")


def review_window(now, cfg):
    """(start, end) over which scalp reviews unlock. It ends at the day's last scan, 5 minutes before the last
    entry, so the final review can be used."""
    w = windows(now, cfg)
    return (w["first_entry"], w["last_entry"] - dt.timedelta(minutes=cfg["schedule"]["scan_every_minutes"])) if w else None


FRESH = {"scan": 15, "monitor": 15, "phone": 10}       # minutes each may go without a success
SAY = {"scan": "no valid scan", "monitor": "no price for every position", "phone": "no connection for phone commands"}


def health_problems(marks, now, cfg, since=None):
    """What the scanner should have managed by now but hasn't, from logs/health.json ({part: time it last worked}).
    since: when this scanner started, so it gets a few minutes after a restart."""
    w = windows(now, cfg)
    if not w or not w["open"] <= now < w["close"]:
        return []
    # scans pause before a release, so their clock starts again at the release
    out_at = [dt.datetime.strptime(e, "%Y-%m-%d %H:%M").replace(tzinfo=CT) for e in cfg.get("calendar", {}).get("events", [])]
    due = {"scan": max([w["first_entry"]] + [t for t in out_at if t <= now]), "monitor": w["open"]}
    if cfg.get("commands", {}).get("topic"):
        due["phone"] = w["open"]
    out = []
    for part, start in due.items():
        if part == "scan" and (now >= w["last_entry"] or in_event_quiet(now, cfg)):
            continue
        try:
            last = dt.datetime.fromisoformat(marks[part])
        except (KeyError, TypeError, ValueError):
            last = None
        if now - max(start, last or start, since or start) > dt.timedelta(minutes=FRESH[part]):
            out.append(f"{SAY[part]} since {clock(last) if last and last.date() == now.date() else 'the start of the day'}")
    return out


def read_health(path=None):
    try:
        d = json.loads(Path(path or HERE / "logs" / "health.json").read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


class JobProblem(RuntimeError):
    """A job failed for a reason you can act on. Its text is written here, so it may go to the phone."""


def one_minute_vwaps(tickers):
    """Today's VWAP from 1-minute bars (closer to what Fidelity/Robinhood show)."""
    try:
        b1 = data.get_bars(tickers, interval="1m", period="1d")
    except Exception as e:
        log.warning("1-minute bars failed (%s); using 5-minute VWAP", e)
        return {}
    out = {}
    for t, b in b1.items():
        today = b[b.index.date == b.index[-1].date()]
        if not today.empty and today["volume"].sum() > 0:
            out[t] = float(ind.session_vwap(today).iloc[-1])
    return out


def holidays(cfg):
    return [dt.date.fromisoformat(d) for d in cfg["schedule"]["closed_days"]]


class Stages:
    """Seconds spent in each part of a job, for one "timing" line in the log."""
    def __init__(self, clock=time.perf_counter):
        self.clock = clock
        self.start = self.last = clock()
        self.parts = []

    def seconds(self):
        return self.clock() - self.start

    def mark(self, name):
        t = self.clock()
        self.parts.append(f"{name} {t - self.last:.1f}s")
        self.last = t

    def __str__(self):
        return " | ".join(self.parts + [f"total {self.last - self.start:.1f}s"])


class DoneToday(set):
    """The once-a-day jobs already run, saved to disk so restarting the scanner
    doesn't re-send the morning lists, pullback tickets, etc."""
    def __init__(self, path, today=None):
        super().__init__()
        self.path, self._lock = Path(path), threading.RLock()        # background jobs mark themselves done too
        today = (today or dt.date.today()).isoformat()
        try:
            for ln in self.path.read_text().splitlines():
                d, _, job = ln.partition("|")
                if d == today:
                    super().add((dt.date.fromisoformat(d), job))
        except (OSError, ValueError):
            pass

    def _save(self):
        try:
            newest = max((d for d, _ in self), default=None)
            self.path.parent.mkdir(exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text("".join(f"{d.isoformat()}|{j}\n" for d, j in sorted(self) if d == newest))
            os.replace(tmp, self.path)
        except OSError:
            log.warning("couldn't save %s", self.path)

    def add(self, key):
        with self._lock:
            super().add(key)
            self._save()

    def update(self, *keys):
        with self._lock:
            super().update(*keys)
            self._save()


class Scanner:
    def __init__(self, cfg, done_path=None):
        self.cfg = cfg
        self.last_alert = {}        # ticker -> (time, score)
        self.reminded = set()       # dates the flatten reminder went out
        self.data_warned = set()    # dates the no-data warning went out
        self.done = DoneToday(done_path or HERE / "logs" / "done_today.txt")   # (date, job) pairs already run today
        self.health_path = Path(done_path).with_name("health.json") if done_path else HERE / "logs" / "health.json"
        self._health_lock = threading.Lock()
        self.blind = {}             # held ticker -> loops in a row without a fresh price
        self.why = {}               # job -> why it last failed, when that's worth telling you
        self.running = set()        # (date, job) pairs running right now
        self.agent_last = {}        # (ticker, lane) -> (time, scanner score, verdict or "pending")
        self.retried = set()        # (ticker, lane) given a second review after its data or news couldn't be had
        self._agent_lock = threading.Lock()
        self._start = lambda fn: threading.Thread(target=fn, daemon=True).start()
        self.clock = lambda: dt.datetime.now(CT)      # what every ticket is checked against right before it's sent
        self._load_agent_memory()
        self.move_cache = {}        # date -> ({ticker: (prev_close, atr)}, {ticker: peak ATR move})
        self.log_path = HERE / "logs" / "scan_log.csv"
        self.log_path.parent.mkdir(exist_ok=True)

    def _mark(self, part, now=None):
        """Remember that this part worked just now."""
        with self._health_lock:
            marks = dict(read_health(self.health_path), **{part: (now or self.clock()).isoformat()})
            tmp = self.health_path.with_suffix(".tmp")
            try:
                tmp.write_text(json.dumps(marks))
                os.replace(tmp, self.health_path)
            except OSError:
                pass

    def _saved(self, now, name, make):
        """What make() returned today, kept in a file, so a second try after a failed push doesn't pay for it again."""
        path = self.health_path.with_name("today.json")
        try:
            kept = json.loads(path.read_text())
        except (OSError, ValueError):
            kept = {}
        if kept.get("date") != now.date().isoformat():
            kept = {"date": now.date().isoformat()}
        if name not in kept:
            kept[name] = make()
            with contextlib.suppress(OSError):
                path.write_text(json.dumps(kept))
        return kept[name]

    def scan(self, now, push=True):
        cfg = self.cfg
        stages = Stages()
        side_of = {t: "bull" for t in cfg["tickers"]["bull"]}
        side_of.update({t: "inverse" for t in cfg["tickers"]["inverse"]})
        bars = data.get_bars(list(side_of) + cfg["market"]["index_etfs"])
        stages.mark("5m bars")
        if not bars:
            log.error("no market data this cycle (Yahoo down or blocked?)")
            if push and now.date() not in self.data_warned:
                alerts.push(cfg, "Scanner: no market data",
                            "Yahoo returned nothing. Scans are paused until data comes back; "
                            "use the chat scan meanwhile.", tags="warning")
                self.data_warned.add(now.date())
            return []
        w_now = windows(now, cfg)
        if w_now and w_now["first_entry"] <= now < w_now["close"]:          # never grade old bars in market hours
            old = sorted(t for t, b in bars.items() if data.stale(b, now))
            if old:
                log.warning("old bars, left out: %s", ", ".join(old))
                bars = {t: b for t, b in bars.items() if t not in old}
            gone = [t for t in cfg["market"]["index_etfs"] if t not in bars]
            if gone:
                log.error("no fresh bars for %s: no scalp scan this time", ", ".join(gone))
                if push and self._once_today(now, "stale data", now):
                    alerts.push(cfg, "Scanner: price data is old",
                                f"No fresh 5-minute bars for {', '.join(gone)}. Scalp scans are paused until Yahoo "
                                "catches up. It keeps retrying every 5 minutes.", tags="warning")
                return []
        syms = [t for t in list(side_of) + cfg["market"]["index_etfs"] if t in bars]
        w0 = windows(now, cfg)
        av = alpaca.vwap_and_volume(cfg, syms, w0["open"], now) if (alpaca.enabled(cfg) and w0) else {}
        if av:
            vwaps = {t: v["vwap"] for t, v in av.items()}
            note = None
        else:
            vwaps = one_minute_vwaps(syms)
            note = None
        stages.mark("vwap")
        mkt, states = rules.market_state(bars, now, cfg, vwaps)
        vix, vix_chg = data.vix_change()
        stages.mark("vix")
        risk_scale = 0.5 if vix_chg is not None and vix_chg > cfg["market"]["vix_spike_pct"] else 1.0
        log.info("market %s %s | VIX %s (%s%%)%s", mkt,
                 {k: f"{v['price']:.2f}/vwap {v['vwap']:.2f}" for k, v in states.items()},
                 f"{vix:.2f}" if vix else "?", f"{vix_chg:+.1f}" if vix_chg is not None else "?",
                 " -> HALF SIZE" if risk_scale < 1 else "")

        heads_up = cfg["alerts"].get("mode", "heads_up") == "heads_up"
        need = rules.needed_score(now, cfg, heads_up)
        w = windows(now, cfg)
        flat_by = clock(w["flat"]) if w else "2:25"
        results = []
        for t, side in side_of.items():
            if t not in bars:
                continue
            r = rules.chart_checks(t, side, bars[t], now, cfg, vwaps.get(t),
                                   av.get(t, {}).get("bar_volume"), note, loose=heads_up)
            if r.musts_pass:  # only spend a quote request on chart passes
                bid, ask, _ = data.get_quote(t)
                rules.apply_quote_and_ticket(r, bid, ask, mkt, now, cfg, risk_scale, loose=heads_up)
            r.market = mkt
            results.append(r)
            self._log_row(now, r)
            if push and not r.ticket and signals.sample_reject(cfg, r, now, agents.LOGS / "rejects.jsonl"):
                self._grade_reject(r, now)
        if push and results:
            self._mark("scan", now)
        stages.mark("checks+quotes")
        log.info("timing: scan started %s | %s", now.strftime("%H:%M:%S"), stages)

        for r in sorted(results, key=lambda r: (r.musts_pass, r.score), reverse=True):
            fails = [n for n, p, _ in r.musts if not p]
            status = f"{r.score}/10" if r.musts_pass else "fail " + ",".join(fails)
            log.info("  %-5s %8.2f  %s", r.ticker, r.price, status)

        limit = cfg["scalp"].get("daily_loss_limit", 0)
        lost = pos.realized_low("scalp", now.date()) if limit else 0        # its lowest point: a winner doesn't undo it
        if limit and lost <= -limit:
            if push and self._once_today(now, "loss limit", now):
                alerts.push(cfg, f"Scalp loss limit hit ({money_str(lost)} today)",
                            f"Realized scalp P&L reached {money_str(lost)} today, past the ${limit:,.0f} daily limit. "
                            "No more scalp setups today. Swings and position alerts keep running.",
                            priority="high", tags="stop_sign")
            log.info("scalps paused: daily loss limit (%s)", money_str(lost))
            return results
        skips = pos.skipped(pos.load(), now.date())
        for r in results:
            if r.ticker in skips:             # you passed on it (--skip, dashboard or phone)
                if r.ticket:
                    log.info("skipped by you: %s %s/10, no alert", r.ticker, r.score)
                continue
            if r.ticket and r.score >= max(need, rules.needed_score(now, cfg, heads_up, r.ticker)) \
                    and self._should_alert(r, now):
                title, body = self._heads_up(r, "scalp")          # only a review makes a ticket
                log.info("SETUP\n%s\n%s", title, body)
                if push:
                    self.last_alert[r.ticker] = (now, r.score)
                    # the scan itself took time, and the cutoffs are checked against the clock
                    if self._send_to_agents(r, "scalp", now + dt.timedelta(seconds=stages.seconds()), flat_by):
                        continue
                    alerts.push(cfg, title, body)
        return results

    def _grade_reject(self, r, now):
        """Now and then, how a setup Yahoo's data ruled out grades on Robinhood's. Off unless [agents] reject_samples allows
        some a day: each is one small Claude call. It never reaches your phone."""
        key = lambda n: (now.date(), f"reject sample {n}")
        n = next((i for i in range(self.cfg.get("agents", {}).get("reject_samples", 0)) if key(i) not in self.done), None)
        if n is None or not agents.enabled(self.cfg):
            return
        self.done.add(key(n))

        def work():
            v = agents.python_grade(self.cfg, r.ticker, "scalp", now)
            signals.append(agents.LOGS / "reject_grades.jsonl", dict(time=now.isoformat(), ticker=r.ticker, yahoo=r.score, robinhood=v.get("score"),
                                                                    musts_pass=v.get("musts_pass"), problem=v.get("data_problem")))
        self._start(lambda: self._safe(work))

    def _load_agent_memory(self):
        """Today's reviews from logs/verdicts.jsonl, so a restart doesn't re-review the same names."""
        today = dt.datetime.now(CT).date().isoformat()
        try:
            for ln in (HERE / "logs" / "verdicts.jsonl").read_text().splitlines():
                v = json.loads(ln)
                if v.get("time", "").startswith(today):
                    t = dt.datetime.fromisoformat(v["time"])
                    # phone checks and morning ideas save scanner_score as null: use the review's own score
                    seen = v.get("scanner_score")
                    self.agent_last[(v["ticker"], v["lane"])] = (t, v["score"] if seen is None else seen, v["verdict"])
        except (OSError, ValueError, KeyError):
            pass

    @staticmethod
    def _heads_up(r, lane):
        """The "check with Claude" push without the rough price levels, for setups no review has passed."""
        title, body = rules.format_heads_up(r, lane)
        return title, "\n".join(ln for ln in body.splitlines() if not ln.startswith("Rough idea"))

    def _send_to_agents(self, r, lane, now, flat_by=None):
        """Hand a flagged setup to the Claude agent team (background thread).
        True = handled here (reviewed, skipped as a repeat, or held back after the daily limit).
        False = agents are off, so the caller pushes the plain heads-up instead."""
        k = r.ticket or {}
        sid = signals.record(self.cfg, r.ticker, lane, now, agents.LOGS / "signals.jsonl", score=r.score, price=r.price,
                             market=getattr(r, "market", None), entry=k.get("entry"), stop=k.get("stop"),
                             target=k.get("target"), failed=[n for n, ok, _ in r.musts + r.grades if not ok])
        if agents.info_only(self.cfg, lane):     # no proven edge: dashboard only, no review, no push
            agents.log_event(r.ticker, lane, f"unproven, info only: {r.score}/10 at {r.price:.2f}" + (
                f" (entry {k['entry']:.2f}, stop {k['stop']:.2f}, target {k['target']:.2f})" if k else ""), now)
            return True
        if not agents.enabled(self.cfg):
            return False
        try:
            held = pos.held_tickers(pos.load())
        except Exception:
            held = set()
        if r.ticker in held:     # one lane per stock: a review could only say NO, so save the slot
            agents.log_event(r.ticker, lane, f"you already hold {r.ticker}; no review (one lane per stock)", now)
            return True
        a = self.cfg.get("agents", {})
        key = (r.ticker, lane)
        window = review_window(now, self.cfg)
        # only real candidates get a review: swings 8+ on the scanner; scalps their lane bar
        # (7, 8 after 1:00 CT, 9 for the single-stock ETFs in [scalp] strict_tickers)
        floor = a.get("min_scanner_score", 8)
        if lane == "scalp":
            floor = rules.needed_score(now, self.cfg, heads_up=False, ticker=r.ticker)
        if r.score < floor:
            agents.log_event(r.ticker, lane, f"scanner {r.score}/10, below the {floor}/10 review bar", now)
            return True
        with self._agent_lock:
            last = self.agent_last.get(key)
            if last:
                t, score, verdict = last
                fresh = now - t < dt.timedelta(minutes=a.get("repeat_minutes", 60))
                if verdict == "pending" or (fresh and r.score <= score):
                    log.info("agents: skip %s %s (%s at %s, scanner %s/10, now %s/10)",
                             r.ticker, lane, verdict, clock(t), score, r.score)
                    agents.log_event(r.ticker, lane, f"repeat: {verdict} at {clock(t)}", now)
                    return True
            kind = "scalp" if lane == "scalp" else "swing"
            ok, why = agents.take_slot(self.cfg, now.date(), kind=kind, now=now, window=window)
            if not ok:
                if why == "paced":
                    self.last_alert.pop(r.ticker, None)      # not looked at: the next scan may offer it again
                    used = agents._usage(now.date())["by_kind"].get("scalp", 0)
                    nxt = agents.next_scalp_slot(self.cfg, used, window)
                    agents.log_event(r.ticker, lane, "held for pacing" + (f", next scalp review opens {clock(nxt)}"
                                                                          if nxt else ""), now)
                else:
                    self._agent_limit_reached(r, lane, now)
                return True
            self.agent_last[key] = (now, r.score, "pending")
        fails = [n for n, ok, _ in r.musts + r.grades if not ok]
        note = (f"~{r.score}/10 at {r.price:.2f}" + (f"; weak: {', '.join(fails)}" if fails else "")
                + "; Yahoo volume/VWAP are unreliable, so recheck them")

        def work():
            try:
                v = agents.review(self.cfg, r.ticker, lane, note, now, scanner_score=r.score,
                                  signal_id=sid, source="scanner")
                with self._agent_lock:
                    self.agent_last[key] = (now, r.score, v["verdict"])
                    if v.get("unlucky") and key not in self.retried:       # once, at the next scan
                        self.retried.add(key)
                        self.agent_last.pop(key)
                        self.last_alert.pop(r.ticker, None)
                title, body = agents.format_verdict(v, self.cfg, flat_by)
                log.info("AGENTS %s\n%s", title, body)
                go = agents.actionable(self.cfg, v)
                # GO buzzes; NO arrives silently (ntfy low priority = no sound)
                agents.publish(self.cfg, v, title, body, self._push, clock=self.clock, priority="high" if go else "low",
                               tags="white_check_mark" if go else "no_entry_sign")
            except Exception as e:
                log.exception("agent review failed")
                with self._agent_lock:
                    self.agent_last.pop(key, None)
                title, body = self._heads_up(r, lane)
                alerts.push(self.cfg, title, body + f"\n(Agent review failed: {str(e)[:80]})")
        self._start(work)
        return True

    def _push(self, title, body, **k):
        return alerts.push(self.cfg, title, body, **k)

    def _agent_limit_reached(self, r, lane, now):
        """One push when the daily limit is hit; after that, setups only go to the dashboard."""
        title = f"Not reviewed (daily agent limit): {r.ticker} {lane} ~{r.score}/10"
        body = (f"{r.ticker} {r.price:.2f}. The agents' {self.cfg.get('agents', {}).get('daily_cap', 15)} "
                f'reviews for today are used. Send "check {r.ticker} {lane}" to Claude if you want it checked.')
        if (now.date(), "agent limit") not in self.done:
            self.done.add((now.date(), "agent limit"))
            alerts.push(self.cfg, "Agent limit reached for today",
                        f"All {self.cfg.get('agents', {}).get('daily_cap', 15)} agent reviews are used. More setups "
                        "will be listed on the dashboard (Today's alerts) without a notification.\n\n" + body,
                        priority="default", tags="hourglass")
        agents.log_event(r.ticker, lane, "daily agent limit reached", now)
        log.info("agents: limit reached, %s %s listed on the dashboard only", r.ticker, lane)

    def check_setup(self, now):
        """One push a day when the settings, the trade records or the scalp rules can't be used (reviews say NO until it's
        fixed), and one when a trial review is due."""
        try:
            due = trial.review_due(now.date())
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            due = None                                       # live_stop already blocks scalps for this
        if due and self._once_today(now, "review due", now):
            alerts.push(self.cfg, f"Trial: the {due[0]} review is due", f"It was set for {due[1]}. Run python3 trial.py on the Mac. "
                        "Scalp GO alerts pause the day after that date until it's decided.", priority="default", tags="scales")
        bad = agents.setup_problems(self.cfg, "scalp")
        if bad and self._once_today(now, "setup", now):
            log.error("no tickets: %s", "; ".join(bad))
            alerts.push(self.cfg, "Scanner: no GO alerts until this is fixed",
                        "\n".join(f"- {x}" for x in bad[:6]) + "\nAlerts on what you hold keep running.", tags="warning")

    def brief_job(self, now, push=True):
        title, body, ideas = self._saved(now, "brief", lambda: agents.market_brief(self.cfg, now))
        log.info("BRIEF %s\n%s", title, body)
        try:
            (HERE / "logs" / "brief_today.json").write_text(json.dumps({"date": now.date().isoformat(), "ideas": ideas}))
        except OSError:
            pass
        if push:
            return self._push_once(now, title, body, priority="default", tags="newspaper")

    def ideas_job(self, now, push=True):
        """8:40: the agents review the brief's ideas plus the scanner's lane 2 candidates. Each GO is sent at once with its
        whole ticket; the summary at the end has no prices."""
        try:
            b = json.loads((HERE / "logs" / "brief_today.json").read_text())
            brief = b["ideas"] if b.get("date") == now.date().isoformat() else []
        except (OSError, ValueError, KeyError):
            brief = []
        try:
            m = json.loads((HERE / "logs" / "morning_today.json").read_text())
            # lane 2 only: the names reporting soon are for you to read, and a catalyst swing can't hold them
            names = [ln.split()[0] for ln in m["lane2"] if ln.strip()] if m.get("date") == now.date().isoformat() else []
        except (OSError, ValueError, KeyError):
            names = []
        book = pos.load()
        exclude = pos.held_tickers(book) | pos.skipped(book, now.date()) | set(self.cfg["swing"]["exclude"])
        picks = agents.pick_ideas(brief, names, exclude, self.cfg["agents"].get("idea_reviews", 3))
        if not picks:
            log.info("IDEAS: nothing to review")
            return []
        lines, verdicts, sent, t0 = [], [], [], time.monotonic()
        for t, why in picks:
            at = now + dt.timedelta(seconds=time.monotonic() - t0)       # each review takes a minute or more
            if not agents.take_slot(self.cfg, now.date(), kind="idea", now=now)[0]:
                break
            try:
                v = agents.review(self.cfg, t, "catalyst", f"morning idea: {why}", at, source="morning idea")
            except Exception as e:
                log.exception("idea review failed")
                lines.append(f"{t}: review failed ({str(e)[:60]})")
                continue
            verdicts.append(v)
            title, body = agents.format_verdict(v, self.cfg)
            if agents.actionable(self.cfg, v):
                if push and agents.publish(self.cfg, v, title, body, self._push, clock=self.clock, priority="high", tags="white_check_mark"):
                    sent.append(t)
                title = f"GO: {t} catalyst {v['score']}/10, " + ("sent as its own alert" if t in sent else
                                                                 f"no ticket ({v.get('not_sent') or 'it could not be delivered'})")
            lines.append(title + "\n  " + agents.plain(v.get("reason"))[:200] +
                         "".join(f"\n  Note: {x}" for x in v["verifier"].get("notes", [])[:3]))
        pos.add_checked([v["ticker"] for v in verdicts], 0, now.date())
        title = (f"Morning ideas: {len(sent)} GO" if sent else "Morning ideas: no GO") + \
            f" ({', '.join(v['ticker'] for v in verdicts) or 'none reviewed'})"
        body = "\n\n".join(lines) + "\n\nThese are now marked checked for today."
        log.info("IDEAS %s\n%s", title, body)
        if push and lines:
            self._push(title, body, priority="low", tags="bulb")
        return verdicts

    def review_job(self, now, push=True):
        def make():
            _, recap = self.recap_job(now, push=False)
            try:
                recap += "\n\nAGENT SCORECARD\n" + scorecard.report(scorecard.update(self.cfg))
            except Exception:
                log.exception("scorecard failed")
            return agents.performance_review(self.cfg, recap, now)
        title, body = self._saved(now, "review", make)
        log.info("REVIEW %s\n%s", title, body)
        if push:
            return self._push_once(now, title, body, priority="low", tags="bar_chart")

    def _should_alert(self, r, now):
        prev = self.last_alert.get(r.ticker)
        if not prev:
            return True
        t, score = prev
        return now - t >= dt.timedelta(minutes=self.cfg["alerts"]["repeat_minutes"]) or r.score > score

    def _log_row(self, now, r):
        new = not self.log_path.exists()
        with open(self.log_path, "a", newline="") as f:
            wr = csv.writer(f)
            if new:
                wr.writerow(["time", "ticker", "price", "vwap", "ema9", "ema20", "adx", "rsi",
                             "macd_hist", "bar_vol", "relvol", "musts_pass", "score", "failed"])
            s = r.stats
            failed = [n for n, p, _ in r.musts + r.grades if not p]
            wr.writerow([now.strftime("%Y-%m-%d %H:%M"), r.ticker, f"{r.price:.2f}",
                         *(f"{s.get(k, 0):.2f}" for k in ("vwap", "ema9", "ema20", "adx", "rsi")),
                         f"{s['macd_hist'][-1]:.4f}" if s.get("macd_hist") else "",
                         f"{s.get('bar_vol', 0):.0f}", f"{s.get('relvol', 0):.2f}",
                         r.musts_pass, r.score if r.musts_pass else "", ";".join(failed)])

    def _once_today(self, now, job, at: dt.datetime):
        key = (now.date(), job)
        if now >= at and key not in self.done:
            self.done.add(key)
            return True
        return False

    def _job(self, now, name, at, fn, background=False):
        """Run a once-a-day job when it's due. It counts as done only if it worked. A failed one is tried again
        at the next loops, TRIES times in all (kept over a restart), then one push says so."""
        day, key = now.date(), (now.date(), name)
        if now < at or key in self.done or key in self.running:
            return
        n = next((i for i in range(1, self.TRIES + 1) if (day, f"{name} try {i}") not in self.done), None)
        if n is None:                              # the last try never finished (crash or restart)
            return self._give_up(key)
        self.done.add((day, f"{name} try {n}"))
        self.running.add(key)

        def work():
            try:
                if self._safe(fn, now):
                    self.done.add(key)
                elif n == self.TRIES:
                    self._give_up(key)
            finally:
                self.running.discard(key)
        self._start(work) if background else work()

    TRIES = 3

    def _give_up(self, key):
        self.done.add(key)
        alerts.push(self.cfg, f"Scanner: the {key[1]} job failed today",
                    f"It failed {self.TRIES} times, so it won't run again today. Everything else keeps going. " +
                    (f"Reason: {self.why[key[1]]}" if key[1] in self.why else "The reason is in logs/scanner.log."), priority="default", tags="warning")

    def _push_once(self, now, title, body, **k):
        """True once it arrived. A second try of the job skips the pushes that already did."""
        key = (now.date(), "sent " + " ".join(title.split()))
        if key not in self.done and self._push(title, body, **k) is not False:
            self.done.add(key)
        return key in self.done

    def tell_health(self, wrong, now):
        """One push a day for each part that stopped working, so a second failure isn't hidden by the first."""
        key = lambda x: (now.date(), "health " + next(k for k, said in SAY.items() if x.startswith(said)))
        new = [x for x in wrong if key(x) not in self.done]
        if new and alerts.push(self.cfg, "Scanner: running, but " + new[0], "\n".join(wrong) + "\nWatch your positions on Fidelity until "
                               "it recovers. Details: python3 scanner.py --status", tags="warning") is not False:
            for x in new:
                self.done.add(key(x))

    def _report_missed(self, now):
        """After pushes failed, one push listing them once ntfy answers again."""
        lost = alerts.missed(today=now.date())
        if lost:
            alerts.push(self.cfg, f"{alerts.MISSED}: {len(lost)}", "These never reached your phone. Prices in them are "
                        "old by now; open the dashboard for the details.\n" +
                        "\n".join(f"{a['time'][11:16]} {a['title'].split(',')[0]}" for a in lost[-10:]),
                        priority="default", tags="warning", tries=1)

    def _safe(self, fn, *a):
        """Run it and log any error. Returns True if it worked: a job that returns False didn't (a push that failed).
        Nothing to do counts as worked."""
        name = getattr(fn, "__name__", fn)
        t0 = time.perf_counter()
        try:
            return fn(*a) is not False
        except Exception as e:
            if isinstance(e, JobProblem):
                self.why[str(name).removesuffix("_job")] = str(e)
            log.exception("%s failed", name)
            return False
        finally:
            log.info("timing: %s took %.1fs", name, time.perf_counter() - t0)

    def start_commands(self, now_fn):
        """Listen for phone commands (iPhone Shortcuts -> private ntfy topic) when one is set up."""
        if not self.cfg.get("commands", {}).get("topic"):
            return
        cmd = commands.Commands(self, now_fn, lambda title, body, **k: alerts.push(
            self.cfg, title, body, **dict(dict(priority="default", tags="robot"), **k)))
        box = commands.Inbox()
        box.news.set()                             # anything left from before a restart
        threading.Thread(target=box.run, args=(cmd,), daemon=True).start()
        threading.Thread(target=commands.listen, args=(self.cfg, box.receive), daemon=True,
                         kwargs=dict(since=box.since, alive=lambda: self._mark("phone"))).start()
        log.info("phone commands: listening (status, scan, check, bought, sold, skip, unskip)")

    def run_forever(self, until_evening=False, now_fn=None, sleep=time.sleep):
        """Main loop. With until_evening=True (what the auto-start uses) it exits on a
        closed day and right after the evening check, so it only runs during market hours."""
        cfg = self.cfg
        step = cfg["schedule"]["scan_every_minutes"]
        now_fn = self.clock = now_fn or (lambda: dt.datetime.now(CT))
        log.info("scanner started (all lanes)%s; Ctrl+C to stop",
                 ", will stop after the evening check" if until_evening else "")
        log.info("running commit %s, rules %s, review step %s", signals.commit(), signals.rule_version(cfg, "scalp"),
                 signals.review_version(cfg))
        self.start_commands(now_fn)
        began = now_fn()
        while True:
            now = now_fn()
            w = windows(now, cfg)
            wrong = health_problems(read_health(self.health_path), now, cfg, began)
            alerts.heartbeat(cfg, wrong)           # also on closed days, so a holiday isn't an alarm
            self.tell_health(wrong, now)
            pending = False
            if until_evening and not w:
                log.info("market closed today (%s): nothing to do, exiting", now.date())
                return "closed"
            if w:
                at = lambda hhmm: dt.datetime.combine(now.date(), hm(hhmm), tzinfo=CT)
                self._safe(self.check_setup, now)
                if w["open"] <= now < w["close"]:       # what you hold comes first
                    self._safe(self.monitor_job, now)
                if now < w["close"]:
                    morning, day = at(cfg["swing"]["morning_list"]), now.date()
                    if agents.enabled(cfg):             # up to a few minutes, so it doesn't hold up the rest
                        self._job(now, "brief", at(cfg["agents"].get("brief_at", "08:35")), self.brief_job, background=True)
                    self._job(now, "morning", morning, self.morning_job, background=True)      # what you hold is watched meanwhile
                    ready = (day, "morning") in self.done and (
                        (day, "brief") in self.done or now >= morning + dt.timedelta(minutes=30))
                    if agents.enabled(cfg) and ready:
                        self._job(now, "ideas", morning, self.ideas_job, background=True)
                    passed = [t for t in cfg["pullback"]["scan_times"] if at(t) <= now]
                    if passed:
                        self.done.update((day, "pullback " + t) for t in passed[:-1])
                        self._job(now, "pullback " + passed[-1], at(passed[-1]), self.pullback_job, background=True)
                now = now_fn()                          # the jobs above take time
                if w["first_entry"] <= now < w["last_entry"]:
                    quiet = in_event_quiet(now, cfg)
                    if quiet:
                        log.info("quiet: economic release at %s, no new tickets", quiet)
                    else:
                        self._safe(self.scan, now)
                now = now_fn()
                recap_at = w["close"] - dt.timedelta(minutes=cfg["alerts"].get("recap_minutes_before_close", 30))
                flatten = (now.date(), "flatten")
                if cfg["alerts"]["flatten_reminder"] and flatten not in self.done and \
                        w["flat"] - dt.timedelta(minutes=5) <= now < w["close"]:
                    if alerts.push(cfg, f"Flatten scalps by {clock(w['flat'])} CT",
                                   "Sell any open lane 1 scalp now. Swing/earnings positions keep their GTC OCO.",
                                   tags="alarm_clock") is not False:
                        self.done.add(flatten)              # if it didn't arrive, the next loop sends it again
                if cfg["alerts"].get("daily_recap", True) and now < w["close"]:
                    self._job(now, "recap", recap_at, self.recap_job)
                ev = w["close"] + dt.timedelta(minutes=cfg["swing"]["evening_check_minutes_after_close"])
                last = [("evening", self.evening_job)] + ([("review", self.review_job)] if agents.enabled(cfg) else []) + \
                       [("archive", self.archive_job)]
                if ev <= now < ev + dt.timedelta(hours=3):
                    for name, fn in last:
                        self._job(now, name, ev, fn)
                self._report_missed(now)                # after the jobs, which send their own again
                # stay up for a job still to be retried, or to tell you about pushes that didn't arrive
                pending = ev <= now < ev + dt.timedelta(hours=3) and (
                    any((now.date(), n) not in self.done for n, _ in last) or bool(alerts.missed(today=now.date())))
                if until_evening and now >= ev and not pending:
                    log.info("evening check done: scanner stopping until the next trading day")
                    return "done"
            sleep(self._seconds_to_next(now_fn(), step, w, pending))      # count from now, not from before the jobs

    # ----- jobs -----
    def morning_job(self, now, push=True):
        cands, earn = daily_jobs.morning_lists(self.cfg, now.date())
        if not cands and not earn:
            log.info("MORNING LISTS: nothing new (names Claude already checked are left out)")
            return
        names = sorted({ln.split()[0] for ln in cands + earn if ln.strip()})
        body = ("LANE 2 catalyst candidates (technicals pass; each needs a named catalyst, "
                "so send this list to Claude to grade):\n" + ("\n".join(cands) or "none") +
                "\n\nLANE 3 earnings in the next week (uptrend):\n" + ("\n".join(earn) or "none") +
                "\n\nAfter Claude checks them, tap Mark all checked (or run "
                f"python3 scanner.py --checked {' '.join(names)}) so they stop coming back today.")
        log.info("MORNING LISTS\n%s", body)
        try:
            (HERE / "logs" / "morning_today.json").write_text(json.dumps(
                {"date": now.date().isoformat(), "names": names, "lane2": cands, "lane3": earn}))
        except OSError:
            pass
        if push:
            acts = []
            link = alerts.dashboard_link(self.cfg)
            if link:
                t = alerts.action_token(self.cfg, "checked-morning", now.date())
                acts.append(f"http, Mark all checked, {link}/api/checked-morning?t={t}, method=POST, clear=true")
            return self._push_once(now, "Morning lists: catalyst + earnings", body, priority="default", tags="sunrise", actions=acts)

    def pullback_job(self, now, push=True, watchlist_mode=False):
        tickets, watch, lines = daily_jobs.pullback_scan(self.cfg, now.date(), holidays(self.cfg), watchlist_mode)
        for ln in lines:
            log.info("  %s", ln)
        for r, title, body in tickets:
            log.info("PULLBACK SETUP\n%s\n%s", title, body)
            key = (now.date(), "pb ticket " + r.ticker)
            if push and key not in self.done:
                self.done.add(key)
                if self._send_to_agents(r, "pullback", now):
                    continue
                alerts.push(self.cfg, *self._heads_up(r, "pullback"))
        if watch:
            log.info("PULLBACK WATCH\n%s", "\n".join(watch))
        if not tickets:
            log.info("pullback: no ticket")
        return tickets, watch

    def monitor_job(self, now, push=True):
        book = pos.load()
        tickers = sorted(pos.held_tickers(book) | {w["ticker"] for w in book["watch"]})
        if not tickers:
            self._mark("monitor", now)
            return []
        prices = data.get_last_prices(tickers)
        if push:
            self._watch_prices(sorted(pos.held_tickers(book)), prices, now)
        mine = lambda key: (now.date(), "monitor " + key)
        sent = {k[1].removeprefix("monitor ") for k in list(self.done) if k[0] == now.date() and k[1].startswith("monitor ")} if push else set()
        fresh = monitor.intraday_alerts(book, prices, self.cfg, sent)
        held = sorted(pos.held_tickers(book))
        refs, peaks = self.move_cache.get(now.date(), ({}, {}))
        if held and not set(held) <= set(refs):
            refs = monitor.move_refs(data.get_daily(held, period="3mo"), now.date())
            self.move_cache = {now.date(): (refs, peaks)}
        fresh += monitor.move_alerts(book, prices, refs, self.cfg, sent, peaks)
        for key, title, body in fresh:
            log.info("MONITOR %s: %s", title, body)
            if push:
                big = key.startswith("move:")
                if self._push(title, body, priority="high" if big else "default",
                              tags="rocket" if key.endswith((":up:1", ":up:2", ":up:3")) else "eyes") is False:
                    sent.discard(key)                  # it didn't arrive: the next loop tries again
        if push:
            for key in sent:
                if mine(key) not in self.done:
                    self.done.add(mine(key))           # kept over a restart
        return prices

    def _watch_prices(self, held, prices, now):
        """Say it once a day when something you hold has had no price newer than 20 minutes for two loops in a row."""
        at = getattr(prices, "at", {})
        old = {t for t in held if t not in prices or (t in at and now - at[t] > dt.timedelta(minutes=20))}
        self.blind = {t: self.blind.get(t, 0) + 1 for t in old}
        if not old:
            self._mark("monitor", now)
        for t in sorted(t for t, n in self.blind.items() if n >= 2):
            self._push_once(now, f"No fresh price for {t}", f"The newest one is from {clock(at[t])}. " if t in at else "Yahoo sends none. ", tags="warning")

    def recap_job(self, now, push=True):
        book = pos.load()
        held = sorted(pos.held_tickers(book))
        prices = data.get_last_prices(held) if held else {}
        refs = monitor.move_refs(data.get_daily(held, period="3mo"), now.date()) if held else {}
        w = windows(now, self.cfg)
        ev = (w["close"] + dt.timedelta(minutes=self.cfg["swing"]["evening_check_minutes_after_close"])) if w else None
        later = (f"evening check at {clock(ev)} (positions + tomorrow's pullback watchlist), "
                 "then the scanner stops until 8:25 next trading day") if ev else "nothing (market closed)"
        title, body = monitor.day_recap(book, prices, refs, alerts.today_alerts(today=now.date()),
                                        pos.trades_on(now.date()), pos.checked(book, now.date()),
                                        pos.skipped(book, now.date()), now, later)
        log.info("RECAP %s\n%s", title, body)
        if push and self._push(title, body, priority="default", tags="clipboard") is False:
            return False
        return title, body

    def earnings_warnings(self, now, lookup=None):
        """[(title, body)] for held positions (or their underlying) reporting within warn_days."""
        lookup = lookup or data.next_earnings
        m = self.cfg["monitor"]
        under = m.get("underlying", {})
        out = []
        for t in sorted(pos.held_tickers(pos.load())):
            src = under.get(t, t)
            try:
                d = lookup(src)
            except Exception:
                d = None
            if d and 0 <= (d - now.date()).days <= m.get("earnings_warn_days", 5):
                who = f"{t} ({src} reports)" if src != t else t
                out.append((f"Earnings soon: {who} on {d:%a %b %d}",
                            f"{src} reports on {d:%A %b %d}. A gap can jump past your stop. Decide before then "
                            f"whether to hold {t} through it."))
        return out

    def evening_job(self, now, push=True):
        items = daily_jobs.evening(self.cfg, now.date(), holidays(self.cfg))
        items += self.earnings_warnings(now)
        ok = True
        for title, body in items:
            log.info("EVENING %s\n%s", title, body)
            if push:
                ok &= self._push_once(now, title, body, priority="default", tags="crescent_moon")
        _, watch = self.pullback_job(now, push=False, watchlist_mode=True)
        if push and watch:
            note = " (unproven, info only)" if agents.info_only(self.cfg, "pullback") else ""
            ok &= self._push_once(now, "Pullback watchlist for tomorrow" + note, "\n".join(watch),
                                  priority="default", tags="crescent_moon")
        return ok

    def archive_job(self, now):
        """Keep the day's 5-minute bars for backtests (Yahoo drops them after about 60 days)."""
        r = research_store.save_bars(self.cfg, now)
        log.info("bars archive: %s day file(s) written, %s bars added%s%s", r["days"], r["added"],
                 f", {r['differ']} saved bars differ from Yahoo now (kept as saved)" if r["differ"] else "",
                 f", no data for {', '.join(r['missing'])}" if r["missing"] else "")
        if r["missing"]:             # the trial needs every day; what's there is saved, and a retry adds the rest
            raise JobProblem(f"no bars from Yahoo for {', '.join(r['missing'])}")
        bars, today = research_store.load_bars()[0], now.date()
        first = max(dt.date.fromisoformat(trial.terms()["backtest_from"]), today - dt.timedelta(days=50))
        since = research_store.sessions_before(first, 2, self.cfg)
        try:
            known = research_store.explain_gaps(bars, self.cfg, since, today)
        except Exception as e:                  # asking failed: the gaps just stay unexplained
            log.warning("couldn't ask Robinhood about missing bars (%s)", type(e).__name__)
            known = research_store.quiet_slots()
        bad = research_store.missing(bars, self.cfg, since, today, known=known)
        old = [x for x in bad if not x.startswith(str(today))]
        if old and today.weekday() == 4:        # still there on Friday: say so while Yahoo has the day
            self._push_once(now, "Price archive: bars are missing", "The trial can't be decided until these are filled or left out "
                            "with a reason:\n" + "\n".join(old[:10]), priority="default", tags="floppy_disk")
        if len(old) < len(bad):
            raise JobProblem("bars are missing for " + bad[-1])
        self._mark("archive", now)

    @staticmethod
    def _seconds_to_next(now, step, w, pending=False):
        # wake 20 s after each 5-min boundary so the bar is complete
        nxt = now.replace(second=20, microsecond=0) - dt.timedelta(minutes=now.minute % step)
        if (nxt - now).total_seconds() < 1:          # this one has passed (a slow loop may end just before it)
            nxt += dt.timedelta(minutes=step)
        if not pending and (not w or now >= w["close"] + dt.timedelta(minutes=15)):   # quiet hours: every 30 min
            nxt = max(nxt, (now + dt.timedelta(minutes=30)).replace(second=0, microsecond=0))
        return max(5, (nxt - now).total_seconds())


def acquire_lock(path=None):
    """Only one scanner at a time, so a manual run and the auto-start can't double-push.
    The OS drops the lock when the process ends, even after a crash."""
    import fcntl
    path = Path(path or HERE / "logs" / "scanner.lock")
    path.parent.mkdir(exist_ok=True)
    f = open(path, "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.seek(0)
        other = f.read().strip()
        f.close()
        return None, other
    f.seek(0)
    f.truncate()
    f.write(str(os.getpid()))
    f.flush()
    return f, None


def status(s, now):
    """One-screen health check: is it set up, running, scheduled, and getting data?"""
    import builtins
    import platform

    def print(*a, **k):      # colors the OK / !! / -- marker in a terminal; text unchanged
        builtins.print(*((term.status_line(str(a[0])),) + a[1:] if a else a), **k)
    cfg = s.cfg
    ok = lambda b: "OK " if b else "!! "
    print(f"Scanner status at {now:%a %b %d %I:%M %p} CT\n")
    topic = settings.has_topic(cfg)
    bad = agents.setup_problems(cfg, "scalp")
    print("!! No GO alerts until this is fixed: " + "; ".join(bad) if bad else "OK Settings and scalp rules can be used")
    marks = read_health()
    for x in health_problems(marks, now, cfg):
        print("!! " + x[0].upper() + x[1:])
    print("-- Last time each part worked: " + (", ".join(f"{k} {v[5:16].replace('T', ' ')}" for k, v in sorted(marks.items())) or "nothing yet"))
    print(ok(topic) + f"Phone alerts: topic {'set' if topic else 'NOT set (local.toml)'}"
          f", mode {cfg['alerts'].get('mode', 'heads_up')}")
    import dashboard
    pid = dashboard.scanner_running()     # reads the pid; never touches the lock
    if pid:
        print(f"OK Scanner is running (pid {pid})")
    elif w_today := windows(now, cfg):
        ev = w_today["close"] + dt.timedelta(minutes=cfg["swing"]["evening_check_minutes_after_close"])
        print("!! Scanner is NOT running right now" if now < ev else
              "-- Scanner stopped for the day (normal after the evening check)")
    else:
        print("-- Scanner not running (market closed today)")
    plist = Path.home() / "Library/LaunchAgents/com.tradingdesk.scanner.plist"
    if platform.system() == "Darwin":
        loaded = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/com.tradingdesk.scanner"],
                                capture_output=True).returncode == 0
        print(ok(plist.exists() and loaded) + "Auto-start: " + (
            "on (Mon-Fri 8:25 CT)" if plist.exists() and loaded else
            "plist exists but not loaded: run bash install_autostart.sh again" if plist.exists() else
            "off (bash install_autostart.sh turns it on)"))
        print(ok(str(HERE.resolve()).startswith(str(Path.home() / "Desktop")) is False) +
              f"Folder: {HERE.resolve()}")
    w = windows(now, cfg)
    if not w:
        print("-- Market closed today")
    else:
        ev = w["close"] + dt.timedelta(minutes=cfg["swing"]["evening_check_minutes_after_close"])
        print(f"-- Today: morning lists {clock(hm(cfg['swing']['morning_list']))}, pullback scans "
              f"{', '.join(clock(hm(t)) for t in cfg['pullback']['scan_times'])}, scalps "
              f"{clock(w['first_entry'])}-{clock(w['last_entry'])}, flat by {clock(w['flat'])}, "
              f"evening check {clock(ev)}")
    gap = agents.calendar_gap(cfg, now.date())
    print("!! " + gap if gap else "OK Release calendar has entries for the next 3 weeks")
    done = sorted(j for d, j in s.done if d == now.date())
    print("-- Already sent today: " + (", ".join(done) or "nothing yet"))
    book = pos.load()
    held = sorted(pos.held_tickers(book))
    print("-- Positions watched for big moves: " + (", ".join(held) or "none (add with --add)"))
    sk, ch = pos.skipped(book, now.date()), pos.checked(book, now.date())
    print("-- Skipped: " + (", ".join(sorted(sk)) or "none") + " | Checked (hidden from morning list): "
          + (", ".join(sorted(ch)) or "none"))
    try:
        px = data.get_last_prices(held + ["SPY"])
        got = [t for t in held + ["SPY"] if t in px]
        print(ok(len(got) == len(held) + 1) + "Market data: " + ", ".join(f"{t} {px[t]:.2f}" for t in got))
        refs = monitor.move_refs(data.get_daily(held, period="3mo"), now.date()) if held else {}
        for t in held:
            if t in refs and t in px:
                prev, atr = refs[t]
                print(f"     {t}: {(px[t] / prev - 1) * 100:+.1f}% today, {(px[t] - prev) / atr:+.1f} ATR "
                      f"(alerts at +/-{', '.join(str(x) for x in cfg.get('moves', {}).get('atr_steps', [1, 2, 3]))})")
    except Exception as e:
        print(f"!! Market data failed: {e}")
    d = cfg.get("dashboard", {})
    if not d.get("token"):
        print("-- Dashboard: not set up (bash install_dashboard.sh)")
    else:
        import urllib.request
        port = d.get("port", 8765)
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Cookie": f"k={d['token']}"})
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=20) as r:
                up = r.status == 200
        except Exception:
            up = False
        print(ok(up) + "Dashboard: " + ("answering on this Mac" if up else
              "NOT answering: launchctl kickstart -k gui/$(id -u)/com.tradingdesk.dashboard"))
        print(("OK Phone address: " + d["url"] + " (via Tailscale)") if d.get("url") else
              "-- Dashboard is laptop-only (python3 dashboard.py --open). Phone access is optional: see README")
        if d.get("url") and platform.system() == "Darwin":
            ts = subprocess.run(["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "status"],
                                capture_output=True, text=True)
            print(ok(ts.returncode == 0) + "Tailscale on this Mac: " + (
                "connected" if ts.returncode == 0 else "not connected: open the Tailscale app and sign in"))
        if d.get("url"):
            print("OK Notifications open the dashboard when tapped")
    logf = HERE / "logs" / "scanner.log"
    if logf.exists():
        last = logf.read_text(errors="replace").rstrip().splitlines()[-1:]
        print("-- Last log line: " + (last[0][:120] if last else "(empty)"))


def print_positions(s, now):
    book = pos.load()
    if not book["position"] and not book["watch"]:
        print("No positions or watches. Add one with --add / --watch.")
        return
    prices = data.get_last_prices(sorted(pos.held_tickers(book) | {w["ticker"] for w in book["watch"]}))
    for p in book["position"]:
        px = prices.get(p["ticker"])
        pnl = f"${(px - p['entry']) * p['shares']:+,.2f}" if px else "?"
        now_s = f"{px:.2f}" if px else "?"
        print(f"{p['ticker']:5s} {p['lane']:9s} {p['shares']} @ {p['entry']:.2f}  now {now_s}  P&L {pnl}  "
              f"stop {p['stop']:.2f} target {p['target']:.2f} opened {p['opened']}")
    for w in book["watch"]:
        lvl = f"above {w['above']}" if "above" in w else f"below {w['below']}"
        wp = prices.get(w["ticker"])
        print(f"watch {w['ticker']} {lvl} (now {f'{wp:.2f}' if wp else '?'}) {w.get('note', '')}")
    print(f"Open swing risk lanes 2+4: ${pos.swing_risk(book):,.2f} of ${s.cfg['pullback']['combined_risk_cap']:,.0f}")


def vwap_check(tickers, cfg):
    b5 = data.get_bars(tickers)
    v1 = one_minute_vwaps(tickers)
    now = dt.datetime.now(CT)
    w = windows(now, cfg)
    if alpaca.enabled(cfg) and w:
        av = alpaca.vwap_and_volume(cfg, tickers, w["open"], min(now, w["close"]))
        for t in tickers:
            a = av.get(t)
            print(f"{t}: Alpaca VWAP {a['vwap']:.3f}, last 5-min bar ~{a['bar_volume']:,.0f} sh "
                  f"(IEX x{a['scale']:.0f})" if a else f"{t}: Alpaca returned nothing")
    else:
        print("Alpaca keys not set: showing Yahoo only (volume/VWAP unreliable).")
    for t in tickers:
        b = b5.get(t)
        if b is None:
            print(t, "no data")
            continue
        today = b[b.index.date == b.index[-1].date()]
        print(f"{t}: price {b['close'].iloc[-1]:.2f} | VWAP 1-min {v1.get(t, float('nan')):.3f} | "
              f"VWAP 5-min {ind.session_vwap(b).iloc[-1]:.3f} | day volume {int(today['volume'].sum()):,} | "
              f"first bars {today['volume'].head(3).astype(int).tolist()}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="one scalp scan now")
    ap.add_argument("--pullback", action="store_true", help="one pullback scan now")
    ap.add_argument("--morning", action="store_true", help="catalyst + earnings lists now")
    ap.add_argument("--evening", action="store_true", help="evening position check now")
    ap.add_argument("--recap", action="store_true", help="today's progress recap now (add --push to send it)")
    ap.add_argument("--positions", action="store_true", help="show positions with live P&L")
    ap.add_argument("--add", nargs="+", metavar="X", help="TICKER LANE SHARES ENTRY STOP TARGET [OPENED]")
    ap.add_argument("--add-more", nargs="+", metavar="X", help="TICKER PRICE SHARES [sure]: more of something you hold")
    ap.add_argument("--close", nargs="+", metavar="X", help="TICKER EXIT_PRICE [SHARES] [sure] after you sold it, or a part of it")
    ap.add_argument("--remove", nargs="+", metavar="X", help="TICKER WHY: take out a wrong entry (not a sale)")
    ap.add_argument("--records", nargs="*", metavar="X", help="check the trade records; 'accept WHY' repairs them")
    ap.add_argument("--move-stop", nargs=2, metavar=("TICKER", "PRICE"), help="after you replaced the OCO")
    ap.add_argument("--watch", nargs="+", metavar="X", help="TICKER above|below LEVEL [note]")
    ap.add_argument("--unwatch", metavar="TICKER")
    ap.add_argument("--skip", nargs="+", metavar="X", help="TICKER [DAYS]: stop alerting on it (default 7 days)")
    ap.add_argument("--unskip", metavar="TICKER")
    ap.add_argument("--checked", nargs="+", metavar="TICKER",
                    help="names Claude already reviewed from the morning lists; hidden for the rest of today (add --days N for longer)")
    ap.add_argument("--days", type=int, default=0, help="with --checked: extra days to hide (0 = today only)")
    ap.add_argument("--unchecked", action="store_true", help="clear the --checked list")
    ap.add_argument("--check", nargs="+", metavar="TICKER", help="VWAP data check")
    ap.add_argument("--push", action="store_true", help="with --pullback/--morning/--evening: also push")
    ap.add_argument("--test-alert", action="store_true", help="send a test push")
    ap.add_argument("--status", action="store_true", help="health check: running, auto-start, data, positions")
    ap.add_argument("--until-evening", action="store_true",
                    help="run all day but exit after the evening check (and at once on closed days); used by auto-start")
    args = ap.parse_args()
    (HERE / "logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S",
        handlers=[term.console_handler("%(asctime)s %(message)s", "%H:%M:%S"),
                  logging.FileHandler(HERE / "logs" / "scanner.log")],
    )
    cfg = load_cfg()
    if not settings.has_topic(cfg):
        log.warning("No ntfy topic set: put it in local.toml (see README) or you won't get phone alerts.")
    s = Scanner(cfg)
    now = dt.datetime.now(CT)
    try:
        if args.test_alert:
            alerts.push(cfg, "Scanner test", "If you see this, phone alerts work. Tap it: the dashboard should open.")
            print("Test alert sent. Check your iPhone, then tap the notification.")
        elif args.status:
            status(s, now)
        elif args.once:
            s.scan(now, push=False)
        elif args.pullback:
            s.pullback_job(now, push=args.push)
        elif args.morning:
            s.morning_job(now, push=args.push)
        elif args.recap:
            print("\n".join(s.recap_job(now, push=args.push) or ["The recap didn't reach your phone."]))
        elif args.evening:
            s.evening_job(now, push=args.push)
        elif args.positions:
            print_positions(s, now)
        elif args.add:
            if len(args.add) not in (6, 7):
                ap.error("--add needs TICKER LANE SHARES ENTRY STOP TARGET [OPENED YYYY-MM-DD]")
            pos.add(*args.add)
            print(f"Added {args.add[0].upper()}.")
            print_positions(s, now)
        elif args.close:
            if len(args.close) > 4 or (len(args.close) == 4 and args.close[3] != "sure"):
                ap.error("--close needs TICKER EXIT_PRICE [SHARES] [sure]")
            sure = args.close[2:][-1:] == ["sure"]
            t, x, n = (args.close[:-1] if sure else args.close) + [None] * (3 - len(args.close) + sure)
            book = pos.close(t, x, sure=sure, shares=n)
            left = next((p["shares"] for p in book["position"] if p["ticker"] == t.upper()), 0)
            print(f"Sold {n} {t.upper()} at {x}, {left} left." if left else f"Closed {t.upper()} at {x}.")
        elif args.add_more:
            sure = args.add_more[3:] == ["sure"]
            if len(args.add_more) != 3 + sure:
                ap.error("--add-more needs TICKER PRICE SHARES")
            pos.more(*args.add_more[:3], sure=sure)
            print_positions(s, now)
        elif args.remove:
            pos.remove(args.remove[0], " ".join(args.remove[1:]))
            print(f"Removed {args.remove[0].upper()}. It isn't counted as a trade.")
        elif args.records is not None:
            if args.records[:1] == ["accept"]:
                pos.accept(" ".join(args.records[1:]))
            print("\n".join(pos.problems()) or "The positions and the trade journal agree.")
        elif args.move_stop:
            pos.move_stop(*args.move_stop)
            print(f"{args.move_stop[0].upper()} stop is now {float(args.move_stop[1]):.2f}.")
        elif args.watch:
            if len(args.watch) < 3:
                ap.error("--watch needs TICKER above|below LEVEL [note]")
            pos.add_watch(args.watch[0], args.watch[1], args.watch[2], " ".join(args.watch[3:]))
            print(f"Watching {args.watch[0].upper()} {args.watch[1]} {args.watch[2]}.")
        elif args.unwatch:
            pos.remove_watch(args.unwatch)
            print(f"Stopped watching {args.unwatch.upper()}.")
        elif args.skip:
            until = pos.add_skip(args.skip[0], args.skip[1] if len(args.skip) > 1 else 7, now.date())
            print(f"Skipping {args.skip[0].upper()} through {until:%a %b %d}. Undo with --unskip {args.skip[0].upper()}.")
        elif args.checked:
            until = pos.add_checked(args.checked, args.days, now.date())
            names = ", ".join(t.upper() for t in args.checked)
            when = "for the rest of today" if until == now.date() else f"through {until:%a %b %d}"
            print(f"Got it: {names} won't be in the morning lists {when}. New names will still alert.")
        elif args.unchecked:
            pos.remove_checked()
            print("Cleared: every name can show up in the morning lists again.")
        elif args.unskip:
            pos.remove_skip(args.unskip)
            print(f"{args.unskip.upper()} is back in the scans.")
        elif args.check:
            vwap_check([t.upper() for t in args.check], cfg)
        else:
            lock, other = acquire_lock()
            if not lock:
                log.warning("Another scanner is already running (pid %s). Not starting a second one.", other)
                return
            s.run_forever(until_evening=args.until_evening)
    except ValueError as e:
        ap.exit(1, f"error: {e}\n")


if __name__ == "__main__":
    main()
