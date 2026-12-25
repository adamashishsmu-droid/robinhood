"""Phone-friendly dashboard for the scanner, served from your Mac.

  python3 dashboard.py                 run it (install_dashboard.sh keeps it running for you)
  python3 dashboard.py --setup         make the access key, find your Tailscale address, print links
  python3 dashboard.py --setup --url http://my-mac:8765   set the address by hand
  python3 dashboard.py --link          print the link to open on your phone
  python3 dashboard.py --new-key       replace the access key (old links and signed-in phones stop working)

It shows scanner status, positions with live P&L and today's move, today's alerts, the
morning list, and buttons for --checked / --skip / --add / --close. It never places orders.
Every request needs the access key from local.toml (the link sets it once, then a cookie).
Changes are only accepted from the dashboard's own page, never from another website.
"""
import argparse
import contextlib
import datetime as dt
import hmac
import html
import json
import logging
import os
import ipaddress
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import alerts
import positions as pos

HERE = Path(__file__).parent
LOGS = HERE / "logs"
log = logging.getLogger("dashboard")
DEFAULT_PORT = 8765


# ---------- config ----------
def load_cfg():
    import scanner
    return scanner.load_cfg()


def set_local_section(section, values, path=None):
    """Merge `values` into [section] of local.toml, keeping the other sections as written."""
    path = Path(path or HERE / "local.toml").resolve()       # a release folder only links to it
    text = path.read_text() if path.exists() else ""
    current = tomllib.loads(text).get(section, {}) if text else {}
    current.update(values)
    # drop the old section block, then append the merged one
    out, skip = [], False
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            skip = s == f"[{section}]"
        if not skip:
            out.append(ln)
    while out and not out[-1].strip():
        out.pop()
    out += ["", f"[{section}]"] + [f"{k} = {json.dumps(v)}" for k, v in current.items()]
    path.write_text("\n".join(out).lstrip("\n") + "\n")
    return current


def tailscale_name():
    """This Mac's Tailscale address (e.g. adams-macbook-air.tail1234.ts.net) or None."""
    for exe in ("/Applications/Tailscale.app/Contents/MacOS/Tailscale", "tailscale"):
        try:
            out = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=10)
            name = json.loads(out.stdout)["Self"]["DNSName"].rstrip(".")
            if name:
                return name
        except Exception:
            continue
    return None


def money(x):
    return f"{'-' if x < 0 else '+'}${abs(x):,.2f}"


# ---------- facts the page shows ----------
def scanner_running():
    """pid of the running scanner, or None. Reads the lock file without taking the lock."""
    try:
        pid = int((LOGS / "scanner.lock").read_text().strip())
        os.kill(pid, 0)
        cmd = subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout
        return pid if "scanner.py" in cmd else None
    except Exception:
        return None


def last_log_line():
    try:
        lines = (LOGS / "scanner.log").read_text(errors="replace").rstrip().splitlines()
        return lines[-1] if lines else ""
    except OSError:
        return ""


def morning_today(today):
    try:
        m = json.loads((LOGS / "morning_today.json").read_text())
        return m if m.get("date") == today.isoformat() else None
    except (OSError, ValueError):
        return None


class Market:
    """Live prices (cached 60 s) and yesterday's close + ATR (cached for the day)."""
    def __init__(self):
        self.lock = threading.Lock()
        self.prices, self.at, self.refs, self.refs_day = {}, 0.0, {}, None

    def get(self, tickers, today):
        import data
        import monitor
        tickers = sorted(set(tickers))
        with self.lock:
            try:
                if time.time() - self.at > 60 or not set(tickers) <= set(self.prices):
                    self.prices = data.get_last_prices(tickers) if tickers else {}
                    self.at = time.time()
                if self.refs_day != today or not set(tickers) <= set(self.refs):
                    self.refs = monitor.move_refs(data.get_daily(tickers, period="3mo"), today) if tickers else {}
                    self.refs_day = today
            except Exception as e:
                log.warning("market data failed: %s", e)
            return dict(self.prices), dict(self.refs)

    def vix(self):
        import data
        if time.time() - getattr(self, "_vix_at", 0) > 300:
            try:
                self._vix = data.vix_change()
            except Exception:
                self._vix = (None, None)
            self._vix_at = time.time()
        return self._vix


def _inline(s):
    """Escape, then allow **bold** and `code` from markdown."""
    s = html.escape(s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", s)


def _md_block(lines):
    """Small markdown renderer for the ledger: tables, bullet lists, paragraphs."""
    out, i = [], 0
    while i < len(lines):
        ln = lines[i].rstrip()
        if ln.startswith("|"):
            rows = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells):
                    rows.append(cells)
                i += 1
            if rows:
                head = "".join(f"<th>{_inline(c)}</th>" for c in rows[0])
                body = "".join("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in rows[1:])
                out.append(f"<div class=table-wrap><table class=ledger><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>")
            continue
        if ln.startswith("- "):
            items = []
            while i < len(lines) and lines[i].startswith("- "):
                items.append(f"<li>{_inline(lines[i][2:].strip())}</li>")
                i += 1
            out.append(f"<ul class=rules>{''.join(items)}</ul>")
            continue
        if ln.strip():
            out.append(f"<p>{_inline(ln.strip())}</p>")
        i += 1
    return "".join(out)


def ledger_html(path=None):
    """LEDGER.md (private, on this Mac only) as tap-to-open cards. Open positions and the
    latest day start open."""
    try:
        text = Path(path or HERE / "LEDGER.md").read_text()
    except OSError:
        return "<div class='card empty'>No LEDGER.md in the scanner folder yet.</div>"
    intro, sections, cur = [], [], None
    for ln in text.splitlines():
        if ln.startswith("## "):
            cur = [ln[3:].strip(), []]
            sections.append(cur)
        elif ln.startswith("# "):
            continue
        elif cur is None:
            intro.append(ln)
        else:
            cur[1].append(ln)
    is_day = lambda t: bool(re.match(r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]* \d", t))
    days = [s for s in sections if is_day(s[0])]
    latest = days[-1][0] if days else None
    out = [f"<div class=sub>{_md_block(intro)}</div>"] if any(l.strip() for l in intro) else []
    # newest day first, then the rest in file order
    ordered = [s for s in sections if not is_day(s[0])][:2] + days[::-1] + [s for s in sections if not is_day(s[0])][2:]
    for title, body in ordered:
        open_ = title.lower().startswith("open positions") or title == latest
        attr = " open" if open_ else ""
        out.append(f"<details class='card ledger-sec{' auto' if open_ else ''}'{attr}><summary><b>{html.escape(title)}</b></summary>"
                   f"{_md_block(body)}</details>")
    return "".join(out)


def _today_jsonl(name, today):
    out = []
    try:
        for ln in (LOGS / name).read_text().splitlines():
            try:
                x = json.loads(ln)
            except ValueError:
                continue
            if x.get("time", "").startswith(today.isoformat()):
                out.append(x)
    except OSError:
        pass
    return out


def agent_reviews_html(cfg, today, now=None):
    """Today's agent verdicts with every check, the budget, and setups that weren't reviewed."""
    import agents
    import desk_store
    import scanner
    e = html.escape
    now = now or dt.datetime.now(scanner.CT)
    a = cfg.get("agents", {})
    if not a.get("enabled"):
        return "<div class='card empty'>Agents are off (config.toml [agents] enabled).</div>"
    u = agents._usage(today)
    win = scanner.review_window(now, cfg) if now.date() == today else None
    b = agents.budget(cfg, now, win)
    scalp_used = u["by_kind"].get("scalp", 0)
    nxt = agents.next_scalp_slot(cfg, scalp_used, win) if win else None
    nxt_txt = (f" · next opens {scanner.clock(nxt)}" if nxt and nxt > now and scalp_used >= b["scalp"] else "")
    head = (f"<div class=budget><span><b>{u['count']}</b> of {b['cap']} reviews used</span>"
            f"<span>scalps {scalp_used}/{b['scalp']} unlocked ({b['scalp_total']} max){e(nxt_txt)}</span>"
            f"<span>swings {u['by_kind'].get('swing', 0)} · ideas {u['by_kind'].get('idea', 0)}/{b['idea']}</span></div>")
    cards = []
    verdicts = _today_jsonl("verdicts.jsonl", today)
    sent = desk_store.shown(LOGS)                   # a GO is shown as one only if its ticket went out
    reviewed = {}                                   # (ticker, lane) -> time of its latest review
    for v in verdicts:
        reviewed[(v["ticker"], v["lane"])] = max(reviewed.get((v["ticker"], v["lane"]), ""), v["time"])
    for v in reversed(verdicts):
        info = v.get("verdict") == "GO" and agents.info_only(cfg, v["lane"])
        test = v.get("verdict") == "GO" and not info and agents.go_off(cfg)
        wait = v.get("verdict") == "GO" and not info and not test and (agents.waits(v) or v.get("review_id") not in sent)
        go = v.get("verdict") == "GO" and not info and not test and not wait
        rows = "".join(
            f"<tr><td><span class='tag {'must' if c.get('kind') == 'MUST' else 'grade'}'>{e(str(c.get('kind', '')))}</span></td>"
            f"<td>{e(str(c.get('name', '')))}</td><td>{e(str(c.get('value', '')))}</td>"
            f"<td class={'up' if c.get('pass') else 'down'}>{'✓' if c.get('pass') else '✗'}</td></tr>"
            for c in v.get("verifier", {}).get("checks", []))
        n, k = v.get("news", {}), v.get("ticket")
        extra = []
        if k and not test and not wait:
            extra.append(f"<b>{'Levels' if info else 'Ticket'}:</b> {k['shares']} @ {k['entry']:.2f}, stop {k['stop']:.2f}, target {k['target']:.2f}, "
                         f"risk ${k['risk']:,.2f}")
        if wait:
            extra.append("<b>Ticket:</b> none to use: it wasn't sent, or it was called back.")
        elif go and sent[v["review_id"]] == "unsure":
            extra.append("The phone service didn't answer, so this may not have reached you.")
        for label, key in (("Catalyst", "catalyst"), ("Earnings", "earnings_date"), ("News", "summary")):
            if n.get(key):
                extra.append(f"<b>{label}:</b> {e(str(n[key]))}")
        extra += [f"<b>Note:</b> {e(str(x))}" for x in v.get("verifier", {}).get("notes", [])]
        extra += [f"<b>Flag:</b> {e(str(f))}" for f in v.get("problems", []) + n.get("red_flags", [])]
        cards.append(f"""<details class='alert k-{'go' if go else 'no'}'><summary>
  <span class=a-time>{e(v['time'][11:16])}</span><span class=a-kind>{'GO' if go else 'INFO' if info else 'TEST ONLY' if test else 'WAIT' if wait else 'NO'}</span>
  <span class=a-title>{e(v['ticker'])} {e(v['lane'])} {v.get('score', '?')}/10 · {e(v.get('reason', '')[:140])}</span></summary>
  <div class=review>{'<div class=table-wrap><table class=ledger><tbody>' + rows + '</tbody></table></div>' if rows else ''}
  {''.join(f'<p class=sub>{x}</p>' for x in extra)}
  <button class=ghost onclick="copyText(this, {e(json.dumps(f"check {v['ticker']} {v['lane']}"))})">Copy for Claude</button></div></details>""")
    latest = {}
    for ev in _today_jsonl("agent_events.jsonl", today):
        latest[(ev["ticker"], ev["lane"])] = ev
    # only setups that never got a look: drop repeats of a review, and skips a later review covered
    held = [ev for k, ev in latest.items()
            if not ev["why"].startswith("repeat") and reviewed.get(k, "") <= ev["time"]]
    held = sorted(held, key=lambda x: x["time"], reverse=True)
    unproven = [ev for ev in held if agents.info_only(cfg, ev["lane"])]      # own list, so scalps can't crowd it out
    held = [ev for ev in held if ev not in unproven][:12]
    items = lambda evs: "".join(f"<li><span class=sub>{e(x['time'][11:16])}</span> <b>{e(x['ticker'])}</b> {e(x['lane'])} · "
                                f"{e(x['why'])}</li>" for x in evs)
    unproven_html = ("<div class=sub style='margin-top:10px'>Pullback setups today (unproven, info only, no push):</div>"
                     f"<ul class=plain>{items(unproven)}</ul>") if unproven else ""
    held_html = ("<div class=sub style='margin-top:10px'>Not reviewed today (latest per ticker):</div><ul class=plain>" +
                 items(held) + "</ul>") if held else ""
    body = "".join(cards) or "<div class=sub>No agent reviews yet today.</div>"
    return f"<section class=card>{head}<div class=alerts style='margin-top:10px'>{body}</div>{unproven_html}{held_html}</section>"


def backtest_html():
    """Lane 4 backtest card from logs/backtest.json (run: python3 backtest.py)."""
    try:
        res = json.loads((LOGS / "backtest.json").read_text())
    except (OSError, ValueError):
        return "<div class='card empty'>No backtest yet. Run <code>python3 backtest.py</code>.</div>"
    s = res["summary"]

    def tile(label, x):
        cls = "up" if x["avg_r"] > 0 else "down" if x["avg_r"] < 0 else ""
        return (f"<div class=tile><div class=tile-label>{label}</div><div class='tile-value {cls}'>{x['avg_r']:+.2f}R</div>"
                f"<div class=tile-sub>{x['n']} trades · {x['win']}% winners · total {x['total_r']:+.1f}R</div></div>")
    rows = "".join(f"<tr><td>{sc}/10</td><td>{x['n']}</td><td>{x['win']}%</td>"
                   f"<td class={'up' if x['avg_r'] > 0 else 'down' if x['avg_r'] < 0 else ''}>{x['avg_r']:+.2f}R</td></tr>"
                   for sc, x in s["by_score"].items())
    exits = ", ".join(f"{k} {v}" for k, v in sorted(s["exits"].items(), key=lambda kv: -kv[1]))
    return (f"<section class=card><div class=score-grid>{tile('8+/10 tickets (avg R)', s['ticket'])}"
            f"{tile('Under 8, MUSTs pass', s['below'])}</div>"
            f"<p class=sub>{html.escape(res['start'])} to {html.escape(res['end'])}, {res['tickers']} stocks, daily bars. "
            f"Exits: {html.escape(exits)}. No past earnings filter. <b>Unproven:</b> a good result here did not hold up on "
            "stocks outside this list.</p>"
            "<div class=table-wrap><table class=ledger><thead><tr><th>Score</th><th>Trades</th><th>Winners</th>"
            f"<th>Avg R</th></tr></thead><tbody>{rows}</tbody></table></div></section>")


def scorecard_html():
    """Agent scorecard card from logs/scorecard.json (updated after the evening check)."""
    import scorecard
    e = html.escape
    try:
        res = json.loads((LOGS / "scorecard.json").read_text())
    except (OSError, ValueError):
        return "<div class='card empty'>No scorecard yet. It updates after the 3:10 evening check.</div>"
    s = scorecard.summary(res)

    def block(label, x, good_if_positive):
        avg = x["avg_r"]
        cls = "" if avg is None else ("up" if (avg > 0) == good_if_positive else "down")
        avg_txt = "—" if avg is None else f"{avg:+.2f}R"
        open_txt = f" · {x['open']} open" if x["open"] else ""
        return (f"<div class=tile><div class=tile-label>{label}</div><div class='tile-value {cls}'>{avg_txt}</div>"
                f"<div class=tile-sub>{x['n']} done · target {x['target']} · stop {x['stop']} · time {x['time']}"
                f"{open_txt}</div></div>")

    def r_cell(r):
        if r["r"] is None:
            return "<td></td>"
        return f"<td class={'up' if r['r'] > 0 else 'down' if r['r'] < 0 else ''}>{r['r']:+.2f}R</td>"
    rows = "".join(
        f"<tr><td>{e(r['time'][5:10])} {e(r['time'][11:16])}</td><td><b>{e(r['ticker'])}</b> {e(r['lane'])}</td>"
        f"<td>{e(r['verdict'])} {r.get('score', '')}</td><td>{e(r['outcome'])}</td>{r_cell(r)}</tr>"
        for r in sorted(res.values(), key=lambda r: r["time"], reverse=True)[:12])
    return (f"<section class=card><div class=score-grid>{block('GO calls (avg R)', s['GO'], True)}"
            f"{block('NO calls, if taken (avg R)', s['NO'], False)}</div>"
            "<p class=sub>Good agents: GOs above 0R, NOs below 0R. Replayed on market data, before costs; not your real trades.</p>"
            f"<div class=table-wrap><table class=ledger><thead><tr><th>When</th><th>Setup</th><th>Call</th><th>Result</th>"
            f"<th>R</th></tr></thead><tbody>{rows}</tbody></table></div></section>")


def fmt_r(x):
    return "—" if x is None else f"{x:+.2f}R"


def results_html(positions_path=None):
    """Realized results from the trade journal (closed trades with an exit price)."""
    e = html.escape
    trades = pos.journal(positions_path or pos.PATH)
    if not trades:
        return ("<div class='card empty'>No closed trades with an exit price yet. When you sell, enter the exit "
                "price on the position card and results show up here.</div>")
    res = pos.results(trades)
    rows = "".join(
        f"<tr><td><b>{e(k)}</b></td><td>{r['n']}</td><td>{r['win_rate']}%</td>"
        f"<td class={'up' if r['pnl'] >= 0 else 'down'}>{money(r['pnl'])}</td>"
        f"<td>{money(r['avg_win'])}</td><td>{money(r['avg_loss'])}</td>"
        f"<td>{fmt_r(r['avg_r'])}</td></tr>"
        for k, r in res.items())
    last = "".join(
        f"<li><span class=sub>{e(t['date'])}</span> <b>{e(t['ticker'])}</b> {e(t['lane'])} · {t['shares']} @ "
        f"{t['entry']:.2f} → {t['exit']:.2f} <span class={'up' if t['pnl'] >= 0 else 'down'}>{money(t['pnl'])}</span></li>"
        for t in reversed(trades[-8:]))
    return (f"<section class=card><div class=table-wrap><table class=ledger><thead><tr><th>Lane</th><th>Trades</th>"
            f"<th>Win rate</th><th>P&amp;L</th><th>Avg win</th><th>Avg loss</th><th>Avg R</th></tr></thead>"
            f"<tbody>{rows}</tbody></table></div><div class=sub>Recent</div><ul class=plain>{last}</ul></section>")


def rules_html(path=None):
    """RULES.md as one tap-to-open card per section."""
    e = html.escape
    try:
        text = Path(path or HERE / "RULES.md").read_text()
    except OSError:
        return "<p class=muted>RULES.md is missing.</p>"
    intro, sections, cur = [], [], None
    for ln in text.splitlines():
        if ln.startswith("## "):
            cur = [ln[3:].strip(), []]
            sections.append(cur)
        elif ln.startswith("- ") and cur:
            cur[1].append(ln[2:].strip())
        elif ln.strip() and not ln.startswith("# ") and cur is None:
            intro.append(ln.strip())

    def item(t):
        m = re.match(r"(MUST|GRADE|Trade|Timing):\s*(.*)", t)
        if m:
            return f"<li><span class='tag {m.group(1).lower()}'>{e(m.group(1))}</span> {e(m.group(2))}</li>"
        return f"<li>{e(t)}</li>"
    out = [f"<p class=muted>{e(' '.join(intro))}</p>"] if intro else []
    for title, items in sections:
        out.append(f"<details class=card><summary><b>{e(title)}</b></summary><ul class=rules>"
                   + "".join(item(i) for i in items) + "</ul></details>")
    return "".join(out)


# ---------- the app (no sockets here, so tests can call it directly) ----------
class App:
    def __init__(self, cfg, market=None, positions_path=None, today_fn=None):
        self.cfg = cfg
        self.market = market or Market()
        self.ppath = positions_path or pos.PATH
        self.today_fn = today_fn or dt.date.today
        self.token = cfg.get("dashboard", {}).get("token", "")
        self.csrf = secrets.token_urlsafe(18)      # in every form of this page. Another website can't read it

    def _is_key(self, given):
        return bool(self.token) and hmac.compare_digest((given or "").encode(), self.token.encode())

    def authorized(self, query, cookies, client=None, headers=None):
        # requests from this Mac itself (your browser, VS Code's Simple Browser) don't need the key;
        # anything coming over a network (your phone via Tailscale) does. A website that points its own
        # name at this Mac also arrives from 127.0.0.1, but with that name as the Host.
        host = urllib.parse.urlsplit("//" + (headers or {}).get("host", "localhost")).hostname
        if client in ("127.0.0.1", "::1") and host in ("localhost", "127.0.0.1", "::1"):
            return True
        return self._is_key(query.get("k") or cookies.get("k"))

    def handle(self, method, path, query, form, cookies, client=None, headers=None):
        """Returns (status, headers dict, body str). headers: the request's, with lower-case names."""
        headers = headers or {}
        if method == "POST" and path == "/api/checked-morning" and query.get("t"):      # the button in the push
            want = alerts.action_token(self.cfg, "checked-morning", self.today_fn())
            if not want or not hmac.compare_digest(query["t"].encode(), want.encode()):
                return 403, {"Content-Type": "text/plain"}, "That button has expired."
            return 200, {"Content-Type": "text/plain; charset=utf-8"}, self.action("checked-morning", {})
        origin = headers.get("origin")
        if method == "POST" and (headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none") or
                                 (origin and urllib.parse.urlsplit(origin).netloc != headers.get("host"))):
            return 403, {"Content-Type": "text/plain"}, "Blocked: that came from another website."
        if path in ("/manifest.json",):
            return 200, {"Content-Type": "application/manifest+json"}, json.dumps(
                {"name": "Trading desk", "short_name": "Desk", "display": "standalone", "start_url": "/",
                 "background_color": "#0f1115", "theme_color": "#0f1115"})
        if not self.authorized(query if method == "GET" else {}, cookies, client, headers):
            return 403, {"Content-Type": "text/html; charset=utf-8"}, (
                "<meta name=viewport content='width=device-width'><p style='font:16px system-ui;padding:16px'>"
                "Open the dashboard with the link from <code>python3 dashboard.py --link</code>.</p>")
        set_cookie = {}
        if self._is_key(query.get("k")):
            set_cookie = {"Set-Cookie": f"k={self.token}; Max-Age=31536000; Path=/; HttpOnly; SameSite=Lax"}
        if method == "GET" and path == "/":
            if query.get("k"):   # drop the key from the address bar once the cookie is set
                return 303, {**set_cookie, "Location": "/"}, ""
            return 200, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
                         "Referrer-Policy": "same-origin",      # and no other site may show it inside its own page
                         "Content-Security-Policy": "frame-ancestors 'self' vscode-webview: vscode-file:"}, self.page(
                query.get("msg", ""))
        if method == "POST" and not hmac.compare_digest(str(form.get("csrf", "")).encode(), self.csrf.encode()):
            return 403, {"Content-Type": "text/html; charset=utf-8"}, (
                "<meta name=viewport content='width=device-width'><p style='font:16px system-ui;padding:16px'>Nothing was changed: "
                "this page is out of date. <a href=/>Reload it</a> and try again.</p>")
        if method == "POST" and path.startswith("/api/"):
            try:
                msg = self.action(path[5:], form)
            except (ValueError, KeyError, TypeError) as e:
                msg = f"Error: {e}"
            if form.get("from") == "page":
                return 303, {**set_cookie, "Location": "/?msg=" + urllib.parse.quote(msg)}, ""
            return 200, {**set_cookie, "Content-Type": "text/plain; charset=utf-8"}, msg
        return 404, {"Content-Type": "text/plain"}, "not found"

    def action(self, name, f):
        today = self.today_fn()
        p = self.ppath
        # the same form sent twice (a double tap) is one trade; other numbers from the same page are another
        ref = " ".join(["page", f["once"], name] + [str(f.get(k) or "") for k in ("ticker", "exit", "sold", "price", "shares")]) if f.get("once") else None
        tickers = lambda s: [t for t in re.split(r"[\s,]+", (s or "").upper()) if t]
        if name == "checked-morning":
            m = morning_today(today)
            if not m or not m["names"]:
                return "No morning list today."
            pos.add_checked(m["names"], 0, today, path=p)
            return f"Checked for today: {' '.join(m['names'])}"
        if name == "checked":
            names = tickers(f.get("tickers"))
            if not names:
                raise ValueError("type at least one ticker")
            pos.add_checked(names, int(f.get("days") or 0), today, path=p)
            return f"Checked: {' '.join(names)}"
        if name == "unchecked":
            pos.remove_checked(path=p)
            return "Checked list cleared."
        if name == "skip":
            t = tickers(f.get("ticker"))[0]
            until = pos.add_skip(t, int(f.get("days") or 7), today, path=p)
            return f"Skipping {t} through {until:%a %b %d}."
        if name == "unskip":
            t = tickers(f.get("ticker"))[0]
            pos.remove_skip(t, path=p)
            return f"{t} is back in the scans."
        if name == "add":
            args = [f.get(k, "").strip() for k in ("ticker", "lane", "shares", "entry", "stop", "target")]
            if not all(args):
                raise ValueError("fill in every field")
            opened = f.get("opened", "").strip() or None
            pos.add(*args, opened, path=p)
            return f"Added {args[0].upper()}."
        if name == "close":
            t = tickers(f.get("ticker"))[0]
            x = (f.get("exit") or "").strip()
            n = (f.get("sold") or "").strip() or None
            left = next((q["shares"] for q in pos.close(t, x, path=p, shares=n, ref=ref)["position"] if q["ticker"] == t), 0)
            return f"Sold {n + ' ' if left else ''}{t} at {float(x):.2f}{f', {left} left' if left else ''}. Logged in the journal and ledger."
        if name == "more":
            t = tickers(f.get("ticker"))[0]
            held = next(q for q in pos.more(t, f.get("price"), f.get("shares"), path=p, ref=ref)["position"] if q["ticker"] == t)
            return f"{t}: now {held['shares']} shares, average {held['entry']:.2f}."
        if name == "remove":
            t = tickers(f.get("ticker"))[0]
            pos.remove(t, f.get("reason"), path=p)
            return f"Removed {t}. It isn't counted as a trade."
        if name == "move-stop":
            t = tickers(f.get("ticker"))[0]
            pos.move_stop(t, float(f.get("stop")), path=p)
            return f"{t} stop moved to {float(f.get('stop')):.2f}. Logged in the ledger."
        if name == "unwatch":
            t = tickers(f.get("ticker"))[0]
            pos.remove_watch(t, path=p)
            return f"Stopped watching {t}."
        if name == "test-alert":
            ok = alerts.push(self.cfg, "Dashboard test", "Tapping this should open the dashboard.", priority="default")
            return "Test alert sent." if ok else "Error: the test alert didn't go out; see logs/dashboard.log"
        raise ValueError(f"unknown action {name}")

    # ----- HTML -----
    def page(self, msg=""):
        mark = "<input type=hidden name=from value=page>"
        return self._page(msg).replace(mark, f"{mark}<input type=hidden name=csrf value='{self.csrf}'>"
                                       f"<input type=hidden name=once value='{secrets.token_hex(8)}'>")

    def _page(self, msg=""):
        import scanner
        e = html.escape
        today = self.today_fn()
        now = dt.datetime.now(scanner.CT)
        book = pos.load(self.ppath)
        held = sorted(pos.held_tickers(book))
        watch = [w["ticker"] for w in book["watch"]]
        prices, refs = self.market.get(held + watch + ["SPY", "QQQ"], today)
        vix = getattr(self.market, "vix", lambda: (None, None))()

        # ---------- header ----------
        pid = scanner_running()
        w = scanner.windows(now, self.cfg)
        ev = (w["close"] + dt.timedelta(minutes=self.cfg["swing"]["evening_check_minutes_after_close"])) if w else None
        if w and w["open"] <= now < w["close"]:
            mkt = f"<span class='pill live'><i></i>Market open · closes {scanner.clock(w['close'])}</span>"
        elif w and now < w["open"]:
            mkt = f"<span class=pill>Opens {scanner.clock(w['open'])} CT</span>"
        else:
            mkt = "<span class=pill>Market closed</span>"
        blind = scanner.health_problems(scanner.read_health(), now, self.cfg) if pid else []
        if blind:
            scn = "<span class='pill bad'><i></i>" + e("Scanner: " + "; ".join(blind)) + "</span>"
        elif pid:
            scn = "<span class='pill ok'><i></i>Scanner running</span>"
        elif w and ev and now < ev:
            scn = "<span class='pill bad'><i></i>Scanner stopped</span>"
        else:
            scn = "<span class=pill>Scanner off · starts 8:25 CT</span>" if not w or now >= ev else ""

        # ---------- positions ----------
        cards, total, day_total = [], 0.0, 0.0
        for p in book["position"]:
            t, px = p["ticker"], prices.get(p["ticker"])
            pnl = (px - p["entry"]) * p["shares"] if px else None
            total += pnl or 0
            lane = p["lane"]
            pct_entry = f" ({(px / p['entry'] - 1) * 100:+.1f}%)" if px else ""
            # today's move gauge (-3..+3 ATR)
            gauge = ""
            if px and t in refs:
                prev, atr = refs[t]
                n = (px - prev) / atr
                day_total += (px - prev) * p["shares"]
                pos_pct = 50 + max(-3.0, min(3.0, n)) / 3 * 50
                cls = "up" if n >= 0 else "down"
                gauge = f"""<div class=meter title="Alerts fire at ±1, 2, 3 ATR from yesterday's close">
  <div class=meter-track>{''.join(f"<span class=tick style='left:{50 + k / 3 * 50:.1f}%'></span>" for k in (-2, -1, 1, 2))}
    <span class=mid></span><span class='needle {cls}' style='left:{pos_pct:.1f}%'></span></div>
  <div class=meter-label><span>Today</span><b class={cls}>{(px / prev - 1) * 100:+.1f}% · {n:+.1f} ATR</b></div></div>"""
            # stop -> target bar
            bracket = ""
            if px and p["stop"] > 0 and p["target"] > p["stop"]:
                lo, hi = p["stop"], p["target"]
                at = lambda v: max(0.0, min(100.0, (v - lo) / (hi - lo) * 100))
                bracket = f"""<div class=bracket>
  <div class=bracket-track><span class=fill style='width:{at(px):.1f}%'></span>
    <span class=entry style='left:{at(p["entry"]):.1f}%'></span><span class=now style='left:{at(px):.1f}%'></span></div>
  <div class=bracket-labels><span>stop {lo:.2f}</span><span>entry {p['entry']:.2f}</span><span>target {hi:.2f}</span></div></div>"""
            opened = str(p["opened"])
            try:
                held_days = (today - dt.date.fromisoformat(opened)).days
                opened = f"opened {dt.date.fromisoformat(opened):%b %d} · {held_days}d"
            except ValueError:
                opened = f"opened {opened}"
            cls = "" if pnl is None else ("up" if pnl >= 0 else "down")
            cards.append(f"""
<article class='card pos lane-{e(lane)}'>
  <div class=pos-head>
    <div><div class=sym>{e(t)}</div><span class='chip lane-{e(lane)}'>{e(lane)}</span></div>
    <div class=right><div class='pnl {cls}'>{'—' if pnl is None else money(pnl)}</div>
      <div class=sub>{p['shares']} sh @ {p['entry']:.2f} → <b>{f'{px:.2f}' if px else '?'}</b>{pct_entry}</div></div>
  </div>
  {gauge}{bracket}
  <div class=pos-foot><span class=sub>{e(opened)}{'' if p['stop'] or p['target'] else ' · no stop/target'}</span>
  </div>
  <div class=pos-actions>
    <form method=post action=/api/close class=inline-form onsubmit="return confirm('Record {e(t)} as sold? Do this after it fills on Fidelity.')">
      <input type=hidden name=from value=page><input type=hidden name=ticker value='{e(t)}'>
      <input name=exit placeholder="Exit price" inputmode=decimal required>
      <input name=sold placeholder="Shares (all {p['shares']})" inputmode=numeric><button class=ghost>Sold it</button></form>
    <form method=post action=/api/more class=inline-form><input type=hidden name=from value=page><input type=hidden name=ticker value='{e(t)}'>
      <input name=price placeholder="Bought more at" inputmode=decimal required><input name=shares placeholder=Shares inputmode=numeric required>
      <button class=ghost>Add</button></form>
    <form method=post action=/api/remove class=inline-form><input type=hidden name=from value=page><input type=hidden name=ticker value='{e(t)}'>
      <input name=reason placeholder="Wrong entry? Say why" required><button class=ghost>Remove</button></form>
    {f"""<form method=post action=/api/move-stop class=inline-form><input type=hidden name=from value=page>
      <input type=hidden name=ticker value='{e(t)}'><input name=stop placeholder="New stop" inputmode=decimal required>
      <button class=ghost>Move stop</button></form>""" if p['stop'] > 0 else ""}
  </div>
</article>""")
        pos_html = "".join(cards) or "<div class='card empty'>No positions. Add a fill below and the scanner will watch it.</div>"

        # ---------- market tiles ----------
        def tile(label, value, sub="", cls=""):
            return f"<div class=tile><div class=tile-label>{label}</div><div class='tile-value {cls}'>{value}</div><div class=tile-sub>{sub}</div></div>"

        def idx(t):
            if t in prices and t in refs:
                ch = (prices[t] / refs[t][0] - 1) * 100
                return tile(t, f"{prices[t]:.2f}", f"<span class={'up' if ch >= 0 else 'down'}>{ch:+.2f}%</span>")
            return tile(t, f"{prices[t]:.2f}" if t in prices else "—")
        v, vch = vix
        tiles = (tile("Open P&L", money(total), f"{len(book['position'])} position{'s' if len(book['position']) != 1 else ''}",
                      "up" if total >= 0 else "down")
                 + tile("Today", money(day_total), "change since yesterday's close", "up" if day_total >= 0 else "down")
                 + idx("SPY") + idx("QQQ")
                 + tile("VIX", f"{v:.2f}" if v else "—",
                        (f"<span class={'down' if vch > 0 else 'up'}>{vch:+.1f}%</span>" if vch is not None else ""),
                        "warn" if v and v >= 20 else ""))

        # ---------- day timeline ----------
        timeline = ""
        if w:
            start, end = w["open"], (ev or w["close"]) + dt.timedelta(minutes=5)
            span = (end - start).total_seconds()
            x = lambda t: max(0.0, min(100.0, (t - start).total_seconds() / span * 100))
            at = lambda hhmm: dt.datetime.combine(now.date(), scanner.hm(hhmm), tzinfo=scanner.CT)
            recap = w["close"] - dt.timedelta(minutes=self.cfg["alerts"].get("recap_minutes_before_close", 30))
            events = ([("Morning list", at(self.cfg["swing"]["morning_list"]))]
                      + [("Pullback scan", at(t)) for t in self.cfg["pullback"]["scan_times"]]
                      + [("Flatten scalps", w["flat"]), ("Recap", recap), ("Close", w["close"]),
                         ("Evening check", ev)])
            events = [(n, t) for n, t in events if t and start <= t <= end]
            marks = "".join(f"<span class='ev{' past' if t <= now else ''}' style='left:{x(t):.1f}%' title='{e(n)} {scanner.clock(t)}'></span>"
                            for n, t in events)
            hours = "".join(f"<span class=hr style='left:{x(h):.1f}%'>{scanner.clock(h).split(':')[0]}</span>"
                            for h in (start.replace(minute=0) + dt.timedelta(hours=i) for i in range(1, 8))
                            if start < h < end)
            needle = f"<span class=nowline style='left:{x(now):.1f}%'></span>" if start <= now <= end else ""
            nxt = next(((n, t) for n, t in sorted(events, key=lambda a: a[1]) if t > now), None)
            if nxt:
                mins = int((nxt[1] - now).total_seconds() // 60)
                when = f"in {mins // 60}h {mins % 60}m" if mins >= 60 else f"in {mins} min"
                next_txt = f"Next: <b>{e(nxt[0])}</b> at {scanner.clock(nxt[1])} · {when}"
            else:
                next_txt = "Done for today. Scanner starts again 8:25 CT next trading day."
            timeline = f"""<section class='card timeline'>
  <div class=tl-head><span class=label>Today</span><span class=sub>{next_txt}</span></div>
  <div class=tl-track><span class=scalp style='left:{x(w["first_entry"]):.1f}%;width:{x(w["last_entry"]) - x(w["first_entry"]):.1f}%'
    title='Scalp window {scanner.clock(w["first_entry"])}-{scanner.clock(w["last_entry"])}'></span>{marks}{needle}</div>
  <div class=tl-hours>{hours}</div>
  <div class=tl-legend><span><i class=sw-scalp></i>Scalp window {scanner.clock(w["first_entry"])}–{scanner.clock(w["last_entry"])}</span>
    <span><i class=sw-ev></i>Scans, recap &amp; checks (hover for times)</span></div>
</section>"""

        # ---------- alerts ----------
        kinds = [("Check with Claude", "setup", "Setup"), ("Big move", "move", "Move"), ("Morning", "list", "List"),
                 ("Today's recap", "recap", "Recap"), ("Flatten", "remind", "Reminder"), ("Evening", "evening", "Evening"),
                 ("Pullback watchlist", "evening", "Watchlist")]
        al = []
        for a in alerts.today_alerts(today=today)[:30]:
            kind, label = next(((k, l) for pre, k, l in kinds if a["title"].startswith(pre)), ("other", "Note"))
            if kind == "move" and re.search(r" -\d", a["title"]):
                kind = "move down"
            m = re.search(r'send: "([^"]+)"', a["body"])
            ask = m.group(1) if m else ""
            if not ask and a["title"].startswith("Morning lists"):
                mt = morning_today(today)
                ask = "check morning list: " + " ".join(mt["names"]) if mt else ""
            copy = (f"<button class=ghost onclick=\"event.preventDefault();copyText(this, {e(json.dumps(ask))})\">Copy for Claude</button>"
                    if ask else "")
            lost = " <span class='tag must'>NEVER REACHED YOUR PHONE</span>" if a.get("sent") is False else ""
            al.append(f"""<details class='alert k-{kind.split()[0]}{' down' if 'down' in kind else ''}'><summary>
  <span class=a-time>{e(a['time'][11:16])}</span><span class='a-kind'>{label}</span><span class=a-title>{e(a['title'])}{lost}</span>{copy}</summary>
  <pre>{e(a['body'])}</pre></details>""")
        alerts_html = "".join(al) or "<div class='card empty'>No alerts yet today.</div>"

        # ---------- morning list ----------
        mt = morning_today(today)
        checked, skipped = pos.checked(book, today), pos.skipped(book, today)
        if mt:
            todo = [n for n in mt["names"] if n not in checked]
            rows = lambda xs: "".join(f"<li><b>{e(x.split()[0])}</b> {e(' '.join(x.split()[1:]))}</li>" for x in xs) or "<li class=sub>none</li>"
            morning_html = (f"<div class=sub>Lane 2 · catalyst</div><ul class=plain>{rows(mt['lane2'])}</ul>"
                            f"<div class=sub>Lane 3 · earnings</div><ul class=plain>{rows(mt['lane3'])}</ul>" +
                            (f"""<div class=actions><button class=ghost onclick="copyText(this, {e(json.dumps('check morning list: ' + ' '.join(todo)))})">Copy for Claude</button>
<form method=post action=/api/checked-morning><input type=hidden name=from value=page><button>Mark all checked</button></form></div>"""
                             if todo else "<div class='sub ok-text'>✓ All checked</div>"))
        else:
            morning_html = "<div class=sub>No morning list today. It goes out at 8:40 CT when something new qualifies.</div>"

        chips = lambda names, action: "".join(
            f"""<form method=post action=/api/{action} class=chip><input type=hidden name=from value=page>
<input type=hidden name=ticker value='{e(t)}'>{e(t)}<button title=remove>×</button></form>""" for t in sorted(names))
        ck = " ".join(f"<span class=chip>{e(t)}</span>" for t in sorted(checked))
        wl = "".join(f"""<form method=post action=/api/unwatch class=chip><input type=hidden name=from value=page>
<input type=hidden name=ticker value='{e(x['ticker'])}'>{e(x['ticker'])} {'≥ ' + str(x['above']) if 'above' in x else '≤ ' + str(x.get('below'))}
{f"<span class=sub>({prices[x['ticker']]:.2f})</span>" if x['ticker'] in prices else ''}<button>×</button></form>""" for x in book["watch"])
        lanes = "".join(f"<option>{l}</option>" for l in pos.LANES)
        flash = f"<div class=flash>{e(msg)}</div>" if msg else ""
        risk = pos.swing_risk(book)
        cap = self.cfg["pullback"]["combined_risk_cap"]

        return f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name=apple-mobile-web-app-capable content=yes><meta name=apple-mobile-web-app-title content="Desk">
<meta name=apple-mobile-web-app-status-bar-style content=black-translucent>
<link rel=manifest href=/manifest.json><title>Trading desk</title>
<style>{CSS}</style></head><body>
<header class=top><div class=brand><span class=logo>▲</span>Trading desk</div>
  <div class=pills>{mkt}{scn}<span class='pill clock'>{now:%a %b %d} · {scanner.clock(now)} CT</span></div></header>
{flash}
<section class=tiles>{tiles}</section>
{timeline}
<div class=grid>
<main>
  <h2>Positions <span class=sub>swing risk ${risk:,.0f} of ${cap:,.0f}</span></h2>
  {pos_html}
  <h2>Results <span class=sub>closed trades</span></h2>
  {results_html(self.ppath)}
  <h2>Agent reviews</h2>
  {agent_reviews_html(self.cfg, today)}
  <h2>Agent scorecard</h2>
  {scorecard_html()}
  <h2>Pullback backtest <span class=sub>lane 4, past 2 years</span></h2>
  {backtest_html()}
  <h2>Today's alerts</h2>
  <div class=alerts>{alerts_html}</div>
  <h2>Ledger <span class=sub>LEDGER.md · private, this Mac only</span></h2>
  {ledger_html()}
  <h2>Lane rules</h2>
  {rules_html()}
</main>
<aside>
  <h2>Morning list</h2>
  <section class=card>{morning_html}</section>
  <h2>Checked today</h2>
  <section class=card><div class=chips>{ck or "<span class=sub>none</span>"}</div>
    <form method=post action=/api/checked class=inline-form><input type=hidden name=from value=page>
      <input name=tickers placeholder="META DIS" autocapitalize=characters><button>Mark checked</button></form>
    {"<form method=post action=/api/unchecked><input type=hidden name=from value=page><button class=ghost>Clear list</button></form>" if checked else ""}</section>
  <h2>Skipped</h2>
  <section class=card><div class=chips>{chips(skipped, 'unskip') or "<span class=sub>none</span>"}</div>
    <form method=post action=/api/skip class=inline-form><input type=hidden name=from value=page>
      <input name=ticker placeholder=UPS autocapitalize=characters><input name=days type=number value=7 min=0 class=days title=days>
      <button>Skip</button></form></section>
  <h2>Price watches</h2>
  <section class=card><div class=chips>{wl or "<span class=sub>none</span>"}</div></section>
  <h2>Add a position</h2>
  <form method=post action=/api/add class='card add'><input type=hidden name=from value=page>
    <div class=sub>After it fills on Fidelity.</div>
    <div class=form-grid>
      <input name=ticker placeholder=Ticker autocapitalize=characters required><select name=lane>{lanes}</select>
      <input name=shares placeholder=Shares inputmode=numeric required><input name=entry placeholder="Fill price" inputmode=decimal required>
      <input name=stop placeholder="Stop (0 = none)" inputmode=decimal required><input name=target placeholder="Target (0 = none)" inputmode=decimal required>
      <input name=opened type=date value="{today.isoformat()}"><button>Add position</button></div></form>
  <h2>Tools</h2>
  <section class=card><form method=post action=/api/test-alert><input type=hidden name=from value=page>
    <button class=ghost>Send test alert to iPhone</button></form>
    <p class=sub>Never places orders. Trade on Fidelity, and send "check TICKER lane" to Claude before buying.</p></section>
</aside>
</div>
<script>
function copyText(btn, text) {{
  const done = () => {{ const t = btn.textContent; btn.textContent = 'Copied ✓'; setTimeout(() => btn.textContent = t, 1500); }};
  if (navigator.clipboard && window.isSecureContext) {{ navigator.clipboard.writeText(text).then(done, () => prompt('Copy this:', text)); return; }}
  const ta = document.createElement('textarea'); ta.value = text; ta.setAttribute('readonly', '');
  ta.style.position = 'fixed'; ta.style.opacity = '0'; document.body.appendChild(ta);
  ta.select(); ta.setSelectionRange(0, text.length); try {{ document.execCommand('copy'); done(); }} catch (e) {{ prompt('Copy this:', text); }}
  ta.remove();
}}
setInterval(() => {{
  const a = document.activeElement;
  if (a && (a.tagName === 'INPUT' || a.tagName === 'SELECT')) return;
  if (document.querySelector('details[open]:not(.auto)')) return;
  location.replace('/');
}}, 60000);
if (location.search.includes('msg=')) history.replaceState(null, '', '/');
</script></body></html>"""


CSS = """
:root{color-scheme:dark;--bg:#0a0d12;--card:#10151d;--card2:#161c26;--card3:#1b2230;--text:#dfe4ec;--muted:#7f8a9b;--faint:#566072;--line:#1e2633;--line2:#2a3445;
--up:#2fd08a;--up-bg:rgba(47,208,138,.10);--down:#ff5d6e;--down-bg:rgba(255,93,110,.10);--accent:#4f9dff;--on-accent:#06101f;--warn:#f3b44c;
--scalp:#f2a33a;--catalyst:#a68cff;--earnings:#2ccfbd;--pullback:#5aa7ff;--hold:#5b6577;--shadow:0 1px 0 rgba(255,255,255,.02) inset,0 8px 24px -12px rgba(0,0,0,.6);
--mono:"SF Mono",ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;--r:8px}
*{box-sizing:border-box} html{-webkit-text-size-adjust:100%;background:var(--bg)}
body{margin:0;background:var(--bg);color:var(--text);font:13.5px/1.45 -apple-system,BlinkMacSystemFont,"SF Pro Text","Inter","Segoe UI",system-ui,sans-serif;
padding:max(14px,env(safe-area-inset-top)) 18px 48px;max-width:1240px;margin:0 auto;font-variant-numeric:tabular-nums;-webkit-font-smoothing:antialiased}
::selection{background:color-mix(in srgb,var(--accent) 35%,transparent)}
.top{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin:0 -18px 14px;padding:4px 18px 12px;border-bottom:1px solid var(--line)}
.brand{font-size:14px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;display:flex;align-items:center;gap:10px}
.logo{display:inline-grid;place-items:center;width:24px;height:24px;border-radius:6px;background:linear-gradient(135deg,var(--accent),#2f6fe0);color:var(--on-accent);font-size:11px}
.pills{display:flex;gap:6px;flex-wrap:wrap}
.pill{display:inline-flex;align-items:center;gap:6px;font-size:11.5px;font-weight:500;padding:3px 9px;border-radius:5px;background:var(--card);border:1px solid var(--line);color:var(--muted)}
.pill.clock{font-family:var(--mono);font-size:11px;color:var(--text)}
.pill i{width:6px;height:6px;border-radius:50%;background:currentColor;box-shadow:0 0 6px currentColor}
.pill.live,.pill.ok{color:var(--up);background:var(--up-bg);border-color:color-mix(in srgb,var(--up) 25%,transparent)}
.pill.bad{color:var(--down);background:var(--down-bg);border-color:color-mix(in srgb,var(--down) 25%,transparent)}
.pill.live i{animation:pulse 2s infinite} @keyframes pulse{50%{opacity:.35}}
h2{font-size:10.5px;font-weight:600;text-transform:uppercase;letter-spacing:.11em;color:var(--muted);margin:22px 0 8px;display:flex;justify-content:space-between;align-items:baseline;gap:8px;
padding-left:8px;border-left:2px solid var(--accent);line-height:1.2}
h2 .sub{text-transform:none;letter-spacing:0;font-weight:400;font-size:11.5px;color:var(--faint)}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:12px 14px;margin:0 0 8px;box-shadow:var(--shadow)}
.empty{color:var(--muted);text-align:center;padding:18px;font-size:12.5px}
.sub{color:var(--muted);font-size:12px} .up{color:var(--up)} .down{color:var(--down)} .warn{color:var(--warn)} .ok-text{color:var(--up);margin-top:8px}
b,strong{font-weight:600;color:var(--text)}
.tiles{display:grid;grid-template-columns:repeat(5,1fr);gap:8px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:10px 14px 11px;box-shadow:var(--shadow);min-width:0;position:relative}
.tile:first-child{background:linear-gradient(160deg,var(--card3),var(--card))}
.tile-label{font-size:10.5px;color:var(--muted);font-weight:600;text-transform:uppercase;letter-spacing:.09em}
.tile-value{font:600 21px/1.25 var(--mono);letter-spacing:-.02em;margin-top:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tile:first-child .tile-value{font-size:24px} .tile-sub{font-size:11.5px;color:var(--muted);margin-top:2px}
.tile-sub.up,.tile-sub.down{font-family:var(--mono);font-size:11px}
.timeline{margin-top:8px} .tl-head{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:12px;font-size:12.5px}
.label{font-weight:600;font-size:10.5px;text-transform:uppercase;letter-spacing:.09em;color:var(--muted)}
.tl-track{position:relative;height:8px;border-radius:4px;background:var(--card2);border:1px solid var(--line)}
.tl-track .scalp{position:absolute;top:0;bottom:0;background:color-mix(in srgb,var(--scalp) 28%,transparent);border-radius:4px}
.tl-track .ev{position:absolute;top:50%;width:9px;height:9px;margin:-4.5px 0 0 -4.5px;border-radius:50%;background:var(--card);border:2px solid var(--accent)}
.tl-track .ev.past{background:var(--accent)}
.nowline{position:absolute;top:-6px;bottom:-6px;width:2px;margin-left:-1px;background:var(--down);border-radius:2px;box-shadow:0 0 8px var(--down)}
.nowline:after{content:"now";position:absolute;top:-16px;left:50%;transform:translateX(-50%);font:600 9.5px var(--mono);color:var(--down);text-transform:uppercase;letter-spacing:.06em}
.tl-hours{position:relative;height:16px;margin-top:6px} .hr{position:absolute;transform:translateX(-50%);font:10.5px var(--mono);color:var(--faint)}
.tl-legend{display:flex;gap:16px;flex-wrap:wrap;font-size:11.5px;color:var(--muted);margin-top:6px}
.tl-legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;vertical-align:-1px}
.sw-scalp{background:color-mix(in srgb,var(--scalp) 45%,transparent)} .sw-ev{border:2px solid var(--accent);border-radius:50%!important}
.grid{display:grid;grid-template-columns:minmax(0,1.65fr) minmax(0,1fr);gap:18px}
.pos{border-left:3px solid var(--hold)} .pos.lane-scalp{border-left-color:var(--scalp)} .pos.lane-catalyst{border-left-color:var(--catalyst)}
.pos.lane-earnings{border-left-color:var(--earnings)} .pos.lane-pullback{border-left-color:var(--pullback)}
.pos-head{display:flex;justify-content:space-between;gap:12px} .sym{font:700 18px/1.2 var(--mono);letter-spacing:.02em}
.pos-head .sub{font-family:var(--mono);font-size:11.5px}
.right{text-align:right} .pnl{font:600 21px/1.2 var(--mono);letter-spacing:-.02em}
.chip{display:inline-flex;align-items:center;gap:4px;font-size:11.5px;font-weight:600;padding:1px 8px;border-radius:4px;background:var(--card2);border:1px solid var(--line2);margin:2px 4px 2px 0;font-family:var(--mono)}
.chip.lane-scalp{color:var(--scalp);border-color:color-mix(in srgb,var(--scalp) 30%,transparent)} .chip.lane-catalyst{color:var(--catalyst);border-color:color-mix(in srgb,var(--catalyst) 30%,transparent)}
.chip.lane-earnings{color:var(--earnings);border-color:color-mix(in srgb,var(--earnings) 30%,transparent)}
.chip.lane-pullback{color:var(--pullback);border-color:color-mix(in srgb,var(--pullback) 30%,transparent)} .chip.lane-hold{color:var(--muted)}
.chip.lane-scalp,.chip.lane-catalyst,.chip.lane-earnings,.chip.lane-pullback,.chip.lane-hold{font-family:inherit;text-transform:uppercase;font-size:10px;letter-spacing:.08em;padding:2px 7px}
.chip button{background:none;border:0;color:var(--muted);padding:0 2px;font-size:13px;cursor:pointer} .chip button:hover{color:var(--down);filter:none}
form.chip{margin:2px 4px 2px 0} .chips{display:flex;flex-wrap:wrap;margin-bottom:8px}
.meter{margin-top:12px} .meter-track{position:relative;height:5px;border-radius:3px;
background:linear-gradient(90deg,color-mix(in srgb,var(--down) 35%,transparent),var(--card2) 40%,var(--card2) 60%,color-mix(in srgb,var(--up) 35%,transparent));border:1px solid var(--line)}
.meter .tick{position:absolute;top:-3px;bottom:-3px;width:1px;background:var(--line2)} .meter .mid{position:absolute;left:50%;top:-4px;bottom:-4px;width:2px;margin-left:-1px;background:var(--muted);opacity:.5}
.needle{position:absolute;top:50%;width:12px;height:12px;margin:-6px 0 0 -6px;border-radius:50%;border:2px solid var(--card);box-shadow:0 0 0 1px var(--line2)}
.needle.up{background:var(--up);box-shadow:0 0 8px var(--up)} .needle.down{background:var(--down);box-shadow:0 0 8px var(--down)}
.meter-label,.bracket-labels{display:flex;justify-content:space-between;font-size:11.5px;color:var(--muted);margin-top:6px}
.meter-label .up,.meter-label .down,.bracket-labels{font-family:var(--mono);font-size:11px}
.bracket{margin-top:12px} .bracket-track{position:relative;height:5px;border-radius:3px;background:var(--card2);border:1px solid var(--line)}
.bracket .fill{position:absolute;left:0;top:0;bottom:0;border-radius:3px;background:color-mix(in srgb,var(--earnings) 40%,transparent)}
.bracket .entry{position:absolute;top:-4px;bottom:-4px;width:2px;margin-left:-1px;background:var(--muted)}
.bracket .now{position:absolute;top:50%;width:11px;height:11px;margin:-5.5px 0 0 -5.5px;border-radius:50%;background:var(--text);border:2px solid var(--card)}
.pos-actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px} .pos-actions .inline-form{flex:1 1 300px;margin:0}
.pos-foot{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-top:12px;padding-top:10px;border-top:1px solid var(--line)}
.alerts{display:flex;flex-direction:column;gap:4px}
.alert{background:var(--card);border:1px solid var(--line);border-left:3px solid var(--hold);border-radius:6px}
.alert:hover{border-color:var(--line2)} .alert[open]{background:var(--card2)}
.alert summary{display:flex;align-items:baseline;gap:10px;padding:8px 12px;cursor:pointer;list-style:none;flex-wrap:wrap} .alert summary::-webkit-details-marker{display:none}
.alert pre{margin:0;padding:2px 12px 12px 60px;white-space:pre-wrap;font:12px/1.55 var(--mono);color:var(--muted)}
.a-time{color:var(--faint);font:11.5px var(--mono);width:38px;flex:none} .a-title{flex:1;min-width:160px;font-weight:500;font-size:13px}
.a-kind{font-size:9.5px;font-weight:700;text-transform:uppercase;letter-spacing:.09em;padding:2px 6px;border-radius:4px;background:var(--card3);color:var(--muted);min-width:34px;text-align:center;flex:none}
.k-go{border-left-color:var(--up)} .k-go .a-kind{color:var(--up);background:var(--up-bg)} .k-no{border-left-color:var(--down)} .k-no .a-kind{color:var(--down);background:var(--down-bg)}
.review{padding:0 12px 12px 60px} .review p{margin:6px 0;font-size:12.5px}
.score-grid{display:grid;grid-template-columns:1fr 1fr;gap:8px} .score-grid .tile{background:var(--card2);box-shadow:none}
.budget{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--muted);margin-bottom:8px;padding-bottom:8px;border-bottom:1px solid var(--line)} .budget b{color:var(--text);font-family:var(--mono)}
.k-setup{border-left-color:var(--scalp)} .k-setup .a-kind{color:var(--scalp)}
.k-move{border-left-color:var(--up)} .k-move .a-kind{color:var(--up)} .k-move.down{border-left-color:var(--down)} .k-move.down .a-kind{color:var(--down)}
.k-list{border-left-color:var(--catalyst)} .k-list .a-kind{color:var(--catalyst)}
.k-recap{border-left-color:var(--accent)} .k-recap .a-kind{color:var(--accent)}
.k-remind,.k-evening{border-left-color:var(--earnings)} .k-remind .a-kind,.k-evening .a-kind{color:var(--earnings)}
ul.plain{list-style:none;margin:4px 0 12px;padding:0} ul.plain li{padding:5px 0;border-bottom:1px solid var(--line);font-size:12.5px;color:var(--muted)}
ul.plain li b{font-family:var(--mono);color:var(--text);display:inline-block;min-width:46px}
.actions{display:flex;gap:8px;flex-wrap:wrap}
button,input,select{font:inherit;color:inherit}
button{background:var(--accent);color:var(--on-accent);border:1px solid transparent;border-radius:6px;padding:7px 13px;font-weight:600;font-size:12.5px;cursor:pointer;white-space:nowrap;flex:none;transition:filter .12s,background .12s}
button:hover{filter:brightness(1.1)} button.ghost{background:transparent;color:var(--accent);border:1px solid var(--line2);font-weight:500;padding:6px 11px}
button.ghost:hover{background:color-mix(in srgb,var(--accent) 10%,transparent);filter:none}
input,select{background:var(--bg);border:1px solid var(--line2);border-radius:6px;padding:7px 10px;min-width:0;width:100%;font-size:13px}
input::placeholder{color:var(--faint)}
input:focus,select:focus{outline:2px solid color-mix(in srgb,var(--accent) 40%,transparent);outline-offset:0;border-color:var(--accent)}
.inline-form{display:flex;gap:6px;margin-bottom:6px} .inline-form .days{width:64px;flex:none}
.form-grid{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:8px}
.flash{background:color-mix(in srgb,var(--accent) 14%,var(--card));color:var(--text);border:1px solid color-mix(in srgb,var(--accent) 40%,transparent);border-radius:var(--r);padding:9px 14px;margin:0 0 12px;font-weight:500}
details.card summary{cursor:pointer} .ledger-sec p{margin:8px 0}
.table-wrap{overflow-x:auto;margin:10px 0;border:1px solid var(--line);border-radius:6px} table.ledger{border-collapse:collapse;width:100%;font-size:12px}
table.ledger th{text-align:left;font-weight:600;font-size:10px;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);background:var(--card2);border-bottom:1px solid var(--line2);padding:6px 10px;white-space:nowrap;position:sticky;top:0}
table.ledger td{border-bottom:1px solid var(--line);padding:5px 10px;vertical-align:top;font-family:var(--mono);font-size:11.5px}
table.ledger tbody tr:nth-child(even) td{background:rgba(255,255,255,.015)} table.ledger tbody tr:hover td{background:var(--card3)}
table.ledger tbody tr:last-child td{border-bottom:0}
code{font:11.5px var(--mono);background:var(--card3);color:var(--text);padding:1px 5px;border-radius:4px;border:1px solid var(--line)} ul.rules{margin:10px 0 0;padding-left:18px} ul.rules li{margin:5px 0;font-size:12.5px}
.tag{display:inline-block;font-size:9.5px;font-weight:700;letter-spacing:.08em;border-radius:4px;padding:1px 6px;border:1px solid var(--line2);color:var(--muted)}
.tag.must{color:var(--down);border-color:color-mix(in srgb,var(--down) 45%,transparent);background:var(--down-bg)} .tag.grade{color:var(--accent);border-color:color-mix(in srgb,var(--accent) 45%,transparent);background:color-mix(in srgb,var(--accent) 10%,transparent)}
::-webkit-scrollbar{width:10px;height:10px} ::-webkit-scrollbar-thumb{background:var(--line2);border-radius:5px;border:2px solid var(--bg)} ::-webkit-scrollbar-track{background:transparent}
@media (max-width:860px){.grid{grid-template-columns:minmax(0,1fr);gap:0} .grid>*{min-width:0} .tiles{grid-template-columns:repeat(2,1fr)} .tile:first-child{grid-column:span 2}
body{padding-left:12px;padding-right:12px} .top{margin:0 -12px 12px;padding:4px 12px 10px}
.alert pre,.review{padding-left:12px} .score-grid{grid-template-columns:1fr}}
@media (max-width:420px){.tile-value{font-size:18px} .tile:first-child .tile-value{font-size:22px} .pnl{font-size:18px}}
"""


# ---------- HTTP wrapper ----------
def hide_key(line):
    return re.sub(r"([?&](?:k|t|csrf)=)[^&\s\"]+", r"\1***", line)


def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        def _go(self, method):
            u = urllib.parse.urlsplit(self.path)
            query = {k: v[-1] for k, v in urllib.parse.parse_qs(u.query).items()}
            form = {}
            if method == "POST":
                n = max(0, min(int(self.headers.get("Content-Length") or 0), 100_000))
                form = {k: v[-1] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace")).items()}
            cookies = {}
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k:
                    cookies[k] = v
            try:
                status, headers, body = app.handle(method, u.path, query, form, cookies, self.client_address[0],
                                                   {k.lower(): v for k, v in self.headers.items()})
            except Exception:
                log.exception("dashboard error")
                status, headers, body = 500, {"Content-Type": "text/plain"}, "Something went wrong; see logs/dashboard.log"
            data = body.encode("utf-8")
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

        def log_message(self, fmt, *args):
            log.info("%s %s", self.address_string(), hide_key(fmt % args))
    return Handler


PRIVATE = [ipaddress.ip_network(n) for n in ("100.64.0.0/10", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]      # the first is Tailscale


def addresses(cfg):
    """Where to listen: this Mac, plus the one private address your phone uses. Never every network."""
    out, host = ["127.0.0.1"], urllib.parse.urlsplit(cfg.get("dashboard", {}).get("url") or "").hostname
    if host:
        try:
            ip = socket.gethostbyname(host)
            if any(ipaddress.ip_address(ip) in n for n in PRIVATE):
                out.append(ip)
        except (OSError, ValueError):
            pass
    return out


def serve_phone(cfg, port, handler, sleep=time.sleep):
    """Listen on the phone's address too. Tailscale may start after the dashboard and a home address can change, so look
    again every minute."""
    told, server, at = False, None, None
    while True:
        ip = next(iter(addresses(cfg)[1:]), None)
        if server and ip and ip != at:
            server.shutdown()
            server.server_close()
            server = None
        if ip and not server:
            with contextlib.suppress(OSError):
                server, at = ThreadingHTTPServer((ip, port), handler), ip
                threading.Thread(target=server.serve_forever, daemon=True).start()
                log.info("dashboard on your private network too")
        if not server and not told:
            told = True
            log.warning("the phone address isn't up or isn't private: this Mac only, trying again every minute")
        sleep(60)


def links(cfg):
    d = cfg.get("dashboard", {})
    port = d.get("port", DEFAULT_PORT)
    out = [f"On this Mac:   http://localhost:{port}/"]
    if d.get("url"):
        out.append(f"On your phone: {d['url'].rstrip('/')}/?k={d.get('token', '')}")
    return out


def setup(url=None, new_key=False):
    cfg = load_cfg()
    d = dict(cfg.get("dashboard", {}))
    values = {"token": (not new_key and d.get("token")) or secrets.token_urlsafe(18), "port": d.get("port", DEFAULT_PORT)}
    if url:
        values["url"] = url.rstrip("/")
    elif not d.get("url"):
        name = tailscale_name()
        if name:
            values["url"] = f"http://{name}:{values['port']}"
    set_local_section("dashboard", values)
    cfg = load_cfg()
    if not cfg["dashboard"].get("url"):
        print("Laptop-only dashboard (no Tailscale found). Phone access later: install Tailscale on the Mac and "
              "iPhone, sign in to both, then run:  python3 dashboard.py --setup")
    print("\n".join(links(cfg)))
    if new_key:
        print("\nNew key saved. Restart the dashboard to use it, then open the phone link above once:\n"
              "  launchctl kickstart -k gui/$(id -u)/com.tradingdesk.dashboard")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--setup", action="store_true")
    ap.add_argument("--url", help="with --setup: the address your phone uses, e.g. http://my-mac:8765")
    ap.add_argument("--link", action="store_true")
    ap.add_argument("--new-key", action="store_true")
    ap.add_argument("--open", action="store_true", help="open the dashboard in your browser")
    args = ap.parse_args()
    LOGS.mkdir(exist_ok=True)
    if args.setup or args.new_key:
        return setup(args.url, args.new_key)
    cfg = load_cfg()
    if not cfg.get("dashboard", {}).get("token"):
        sys.exit("No access key yet. Run:  python3 dashboard.py --setup")
    if args.link:
        return print("\n".join(links(cfg)))
    if args.open:
        return subprocess.run(["open", f"http://localhost:{cfg['dashboard'].get('port', DEFAULT_PORT)}/"])
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S",
                        handlers=[logging.StreamHandler(), logging.FileHandler(LOGS / "dashboard.log")])
    port = cfg["dashboard"].get("port", DEFAULT_PORT)
    handler = make_handler(App(cfg))
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    log.info("dashboard on this Mac, port %s (Ctrl+C to stop)", port)
    if cfg["dashboard"].get("url"):
        threading.Thread(target=serve_phone, args=(cfg, port, handler), daemon=True).start()
    for ln in links(cfg):
        log.info(hide_key(ln))
    server.serve_forever()


if __name__ == "__main__":
    main()
