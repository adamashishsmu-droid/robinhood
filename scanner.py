"""Lane 1 scalp scanner: every 5 minutes during the session, run the LEDGER.md checks
and push a full ticket to your phone when something grades >= 8/10 (>= 9/10 after 1:00 CT).

It never places orders. You execute on Fidelity.

  python scanner.py               # run all day (Ctrl+C to stop)
  python scanner.py --once        # one scan now, print results (works outside hours too)
  python scanner.py --test-alert  # send a test push to your phone
"""
import argparse
import csv
import datetime as dt
import logging
import subprocess
import threading
import time
import tomllib
from pathlib import Path

import alerts
import data
import rules

HERE = Path(__file__).parent
CT = data.CT
log = logging.getLogger("scanner")


def load_cfg():
    with open(HERE / "config.toml", "rb") as f:
        return tomllib.load(f)


def hm(s):
    h, m = map(int, s.split(":"))
    return dt.time(h, m)


def clock(t):
    """12-hour clock without a leading zero, e.g. 2:25 (works on Windows too)."""
    return t.strftime("%I:%M").lstrip("0")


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


class Scanner:
    def __init__(self, cfg):
        self.cfg = cfg
        self.last_alert = {}        # ticker -> (time, score)
        self.reminded = set()       # dates the flatten reminder went out
        self.data_warned = set()    # dates the no-data warning went out
        self.log_path = HERE / "logs" / "scan_log.csv"
        self.log_path.parent.mkdir(exist_ok=True)

    def scan(self, now, push=True):
        cfg = self.cfg
        side_of = {t: "bull" for t in cfg["tickers"]["bull"]}
        side_of.update({t: "inverse" for t in cfg["tickers"]["inverse"]})
        bars = data.get_bars(list(side_of) + cfg["market"]["index_etfs"])
        if not bars:
            log.error("no market data this cycle (Yahoo down or blocked?)")
            if push and now.date() not in self.data_warned:
                alerts.push(cfg, "Scanner: no market data",
                            "Yahoo returned nothing. Scans are paused until data comes back; "
                            "use the chat scan meanwhile.", tags="warning")
                self.data_warned.add(now.date())
            return []
        mkt, states = rules.market_state(bars, now, cfg)
        vix, vix_chg = data.vix_change()
        risk_scale = 0.5 if vix_chg is not None and vix_chg > cfg["market"]["vix_spike_pct"] else 1.0
        log.info("market %s %s | VIX %s (%s%%)%s", mkt,
                 {k: f"{v['price']:.2f}/vwap {v['vwap']:.2f}" for k, v in states.items()},
                 f"{vix:.2f}" if vix else "?", f"{vix_chg:+.1f}" if vix_chg is not None else "?",
                 " -> HALF SIZE" if risk_scale < 1 else "")

        need = rules.needed_score(now, cfg)
        w = windows(now, cfg)
        flat_by = clock(w["flat"]) if w else "2:25"
        results = []
        for t, side in side_of.items():
            if t not in bars:
                continue
            r = rules.chart_checks(t, side, bars[t], now, cfg)
            if r.musts_pass:  # only spend a quote request on chart passes
                bid, ask, _ = data.get_quote(t)
                rules.apply_quote_and_ticket(r, bid, ask, mkt, now, cfg, risk_scale)
            results.append(r)
            self._log_row(now, r)

        for r in sorted(results, key=lambda r: (r.musts_pass, r.score), reverse=True):
            fails = [n for n, p, _ in r.musts if not p]
            status = f"{r.score}/10" if r.musts_pass else "fail " + ",".join(fails)
            log.info("  %-5s %8.2f  %s", r.ticker, r.price, status)

        for r in results:
            if r.ticket and r.score >= need and self._should_alert(r, now):
                body = rules.format_ticket(r, flat_by, cfg["scalp"]["max_risk"])
                title = f"{r.ticker} scalp {r.score}/10 - buy {r.ticket['shares']} @ {r.ticket['entry']:.2f}"
                log.info("TICKET\n%s\n%s", title, body)
                if push:
                    alerts.push(cfg, title, body)
                    self.last_alert[r.ticker] = (now, r.score)
                    if cfg["claude"]["enabled"]:
                        threading.Thread(target=self._claude_review, args=(title, body), daemon=True).start()
        return results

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

    def _claude_review(self, title, body):
        c = self.cfg["claude"]
        prompt = (
            "You are reviewing a day-trade scalp ticket produced by a rules scanner. "
            "Check for news or events in the next hour that make it a bad trade (halts, "
            "scheduled releases, sector news). Reply in 3 lines max: TAKE or SKIP, then why.\n\n"
            f"{title}\n{body}"
        )
        try:
            out = subprocess.run(c["command"] + [prompt], capture_output=True, text=True,
                                 timeout=c["timeout_seconds"]).stdout.strip()
        except Exception as e:
            out = f"Claude review failed: {e}"
        alerts.push(self.cfg, "Claude review: " + title.split(" -")[0], out or "(no reply)",
                    priority="default", tags="robot")

    def run_forever(self):
        cfg = self.cfg
        step = cfg["schedule"]["scan_every_minutes"]
        log.info("scanner started; Ctrl+C to stop")
        while True:
            now = dt.datetime.now(CT)
            w = windows(now, cfg)
            if w and w["first_entry"] <= now < w["last_entry"]:
                quiet = in_event_quiet(now, cfg)
                if quiet:
                    log.info("quiet: economic release at %s, no new tickets", quiet)
                else:
                    try:
                        self.scan(now)
                    except Exception:
                        log.exception("scan failed; will retry next cycle")
            if (w and cfg["alerts"]["flatten_reminder"] and now.date() not in self.reminded
                    and w["flat"] - dt.timedelta(minutes=5) <= now < w["close"]):
                alerts.push(cfg, f"Flatten scalps by {clock(w['flat'])} CT",
                            "Sell any open lane 1 scalp now. Swing/earnings positions keep their GTC OCO.",
                            tags="alarm_clock")
                self.reminded.add(now.date())
            time.sleep(self._seconds_to_next(now, step, w))

    @staticmethod
    def _seconds_to_next(now, step, w):
        # wake 20 s after each 5-min boundary so the bar is complete
        nxt = now.replace(second=20, microsecond=0)
        nxt += dt.timedelta(minutes=step - now.minute % step)
        if not w or now >= w["close"]:
            nxt = max(nxt, (now + dt.timedelta(minutes=30)).replace(second=0, microsecond=0))
        return max(5, (nxt - now).total_seconds())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="scan once now and print")
    ap.add_argument("--test-alert", action="store_true", help="send a test push")
    args = ap.parse_args()
    (HERE / "logs").mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S",
        handlers=[logging.StreamHandler(), logging.FileHandler(HERE / "logs" / "scanner.log")],
    )
    cfg = load_cfg()
    if "CHANGE-ME" in cfg["alerts"]["ntfy_topic"]:
        log.warning("Set alerts.ntfy_topic in config.toml or you won't get phone alerts.")
    s = Scanner(cfg)
    if args.test_alert:
        alerts.push(cfg, "Scanner test", "If you see this, phone alerts work.")
    elif args.once:
        s.scan(dt.datetime.now(CT), push=False)
    else:
        s.run_forever()


if __name__ == "__main__":
    main()
