"""Phone-friendly dashboard for the scanner, served from your Mac.

  python3 dashboard.py                 run it (install_dashboard.sh keeps it running for you)
  python3 dashboard.py --setup         make the access key, find your Tailscale address, print links
  python3 dashboard.py --setup --url http://my-mac:8765   set the address by hand
  python3 dashboard.py --link          print the link to open on your phone

It shows scanner status, positions with live P&L and today's move, today's alerts, the
morning list, and buttons for --checked / --skip / --add / --close. It never places orders.
Every request needs the access key from local.toml (the link sets it once, then a cookie).
"""
import argparse
import datetime as dt
import hmac
import html
import json
import logging
import os
import re
import secrets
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
    path = Path(path or HERE / "local.toml")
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

    def authorized(self, query, cookies, client=None):
        # requests from this Mac itself (your browser, VS Code's Simple Browser) don't need the key;
        # anything coming over a network (your phone via Tailscale) does
        if client in ("127.0.0.1", "::1"):
            return True
        given = query.get("k") or cookies.get("k") or ""
        return bool(self.token) and hmac.compare_digest(given, self.token)

    def handle(self, method, path, query, form, cookies, client=None):
        """Returns (status, headers dict, body str)."""
        if path in ("/manifest.json",):
            return 200, {"Content-Type": "application/manifest+json"}, json.dumps(
                {"name": "Trading desk", "short_name": "Desk", "display": "standalone", "start_url": "/",
                 "background_color": "#0f1115", "theme_color": "#0f1115"})
        if not self.authorized(query, cookies, client):
            return 403, {"Content-Type": "text/html; charset=utf-8"}, (
                "<meta name=viewport content='width=device-width'><p style='font:16px system-ui;padding:16px'>"
                "Open the dashboard with the link from <code>python3 dashboard.py --link</code>.</p>")
        set_cookie = {}
        if query.get("k") and self.token and hmac.compare_digest(query["k"], self.token):
            set_cookie = {"Set-Cookie": f"k={self.token}; Max-Age=31536000; Path=/; HttpOnly; SameSite=Lax"}
        if method == "GET" and path == "/":
            if query.get("k"):   # drop the key from the address bar once the cookie is set
                return 303, {**set_cookie, "Location": "/"}, ""
            return 200, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}, self.page(
                query.get("msg", ""))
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
            pos.close(t, path=p)
            return f"Closed {t}."
        if name == "unwatch":
            t = tickers(f.get("ticker"))[0]
            pos.remove_watch(t, path=p)
            return f"Stopped watching {t}."
        if name == "test-alert":
            alerts.push(self.cfg, "Dashboard test", "Tapping this should open the dashboard.", priority="default")
            return "Test alert sent."
        raise ValueError(f"unknown action {name}")

    # ----- HTML -----
    def page(self, msg=""):
        import scanner
        e = html.escape
        today = self.today_fn()
        now = dt.datetime.now(scanner.CT)
        book = pos.load(self.ppath)
        held = sorted(pos.held_tickers(book))
        watch = [w["ticker"] for w in book["watch"]]
        prices, refs = self.market.get(held + watch + ["SPY"], today)

        pid = scanner_running()
        w = scanner.windows(now, self.cfg)
        if w:
            ev = w["close"] + dt.timedelta(minutes=self.cfg["swing"]["evening_check_minutes_after_close"])
            session = (f"Market {scanner.clock(w['open'])}-{scanner.clock(w['close'])} CT · scalps "
                       f"{scanner.clock(w['first_entry'])}-{scanner.clock(w['last_entry'])} · evening check "
                       f"{scanner.clock(ev)}")
        else:
            session = "Market closed today"
        last = last_log_line()
        status = (f"<span class='dot ok'></span>Scanner running" if pid else
                  "<span class='dot off'></span>Scanner not running" +
                  (" (it starts 8:25 CT on trading days)" if w else ""))

        # positions
        rows, total = [], 0.0
        for p in book["position"]:
            t = p["ticker"]
            px = prices.get(t)
            pnl = (px - p["entry"]) * p["shares"] if px else None
            total += pnl or 0
            mv = ""
            if px and t in refs:
                prev, atr = refs[t]
                mv = f"{(px / prev - 1) * 100:+.1f}% · {(px - prev) / atr:+.1f} ATR"
            cls = "" if pnl is None else ("up" if pnl >= 0 else "down")
            stops = (f"stop {p['stop']:.2f} · target {p['target']:.2f}" if p["stop"] or p["target"]
                     else "no stop/target")
            rows.append(f"""
<div class=card>
  <div class=row><b>{e(t)}</b><span class=muted>{e(p['lane'])}</span>
    <span class='big {cls}'>{'' if pnl is None else money(pnl)}</span></div>
  <div class=row><span>{p['shares']} @ {p['entry']:.2f} → {f'{px:.2f}' if px else '?'}</span>
    <span class=muted>{e(mv)}</span></div>
  <div class=row><span class=muted>{e(stops)} · opened {e(str(p['opened']))}</span>
    <form method=post action=/api/close onsubmit="return confirm('Close {e(t)}? Only do this after you sold it on Fidelity.')">
      <input type=hidden name=from value=page><input type=hidden name=ticker value='{e(t)}'>
      <button class=small>Sold it</button></form></div>
</div>""")
        pos_html = "".join(rows) or "<p class=muted>No positions. Add one below.</p>"
        tot_cls = "up" if total >= 0 else "down"

        # alerts
        al = []
        for a in alerts.today_alerts(today=today)[:30]:
            m = re.search(r'send: "([^"]+)"', a["body"])
            ask = m.group(1) if m else ""
            if not ask and a["title"].startswith("Morning lists"):
                mt = morning_today(today)
                ask = "check morning list: " + " ".join(mt["names"]) if mt else ""
            copy = (f"<button class=small onclick=\"copyText(this, {e(json.dumps(ask))})\">Copy for Claude</button>"
                    if ask else "")
            al.append(f"""<details class=card><summary><span class=muted>{e(a['time'][11:16])}</span>
 {e(a['title'])}</summary><pre>{e(a['body'])}</pre>{copy}</details>""")
        alerts_html = "".join(al) or "<p class=muted>No alerts yet today.</p>"

        # morning list
        mt = morning_today(today)
        checked, skipped = pos.checked(book, today), pos.skipped(book, today)
        if mt:
            todo = [n for n in mt["names"] if n not in checked]
            morning_html = (f"<pre>Lane 2 (catalyst):\n{e(chr(10).join(mt['lane2']) or 'none')}\n\n"
                            f"Lane 3 (earnings):\n{e(chr(10).join(mt['lane3']) or 'none')}</pre>" +
                            (f"""<button class=small onclick="copyText(this, {e(json.dumps('check morning list: ' + ' '.join(todo)))})">Copy for Claude</button>
<form method=post action=/api/checked-morning class=inline><input type=hidden name=from value=page>
<button class=small>Mark all checked</button></form>""" if todo else "<p class=muted>All checked.</p>"))
        else:
            morning_html = "<p class=muted>No morning list today (it goes out at 8:40 CT when something qualifies).</p>"

        sk = "".join(f"""<form method=post action=/api/unskip class=chip><input type=hidden name=from value=page>
<input type=hidden name=ticker value='{e(t)}'>{e(t)} <button title='bring back'>×</button></form>""" for t in sorted(skipped))
        ck = " ".join(e(t) for t in sorted(checked))
        wl = "".join(f"""<form method=post action=/api/unwatch class=chip><input type=hidden name=from value=page>
<input type=hidden name=ticker value='{e(x['ticker'])}'>{e(x['ticker'])} {'above ' + str(x['above']) if 'above' in x else 'below ' + str(x.get('below'))}
{f"({prices[x['ticker']]:.2f})" if x['ticker'] in prices else ''} <button>×</button></form>""" for x in book["watch"])
        lanes = "".join(f"<option>{l}</option>" for l in pos.LANES)
        spy = f"SPY {prices['SPY']:.2f}" if "SPY" in prices else ""
        flash = f"<div class=flash>{e(msg)}</div>" if msg else ""

        return f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name=apple-mobile-web-app-capable content=yes><meta name=apple-mobile-web-app-title content="Desk">
<meta name=apple-mobile-web-app-status-bar-style content=black-translucent>
<link rel=manifest href=/manifest.json><title>Trading desk</title>
<style>
:root{{--bg:#f6f7f9;--card:#fff;--text:#14161a;--muted:#6b7280;--line:#e5e7eb;--up:#0a7d32;--down:#c0262d;--accent:#2457d6;--on-accent:#fff}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0f1115;--card:#181b21;--text:#e8eaed;--muted:#9aa0a6;--line:#2a2e35;--up:#3ccf6e;--down:#ff6b6b;--accent:#7aa2ff;--on-accent:#0f1115}}}}
*{{box-sizing:border-box}} body{{margin:0;background:var(--bg);color:var(--text);font:15px/1.4 -apple-system,system-ui,sans-serif;
padding:max(16px,env(safe-area-inset-top)) 16px 40px}} main{{max-width:640px;margin:0 auto}}
h1{{font-size:20px;margin:0 0 4px}} h2{{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);margin:24px 0 8px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px;margin:8px 0}}
.row{{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}}
.muted{{color:var(--muted);font-size:13px}} .big{{font-weight:600;font-variant-numeric:tabular-nums}}
.up{{color:var(--up)}} .down{{color:var(--down)}} pre{{white-space:pre-wrap;font:13px ui-monospace,Menlo,monospace;margin:8px 0}}
summary{{cursor:pointer}} .dot{{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:6px}}
.dot.ok{{background:var(--up)}} .dot.off{{background:var(--down)}}
button,input,select{{font:inherit;color:inherit}} button{{background:var(--accent);color:var(--on-accent);border:0;border-radius:8px;padding:8px 12px}}
button.small{{padding:5px 10px;font-size:13px}} input,select{{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:8px;min-width:0}}
form.inline{{display:inline}} .grid{{display:grid;grid-template-columns:1fr 1fr;gap:8px}} .grid input,.grid select{{width:100%}}
ul.rules{{margin:8px 0 0;padding-left:18px}} ul.rules li{{margin:4px 0}}
.tag{{display:inline-block;font-size:11px;font-weight:600;letter-spacing:.04em;border-radius:4px;padding:1px 5px;
border:1px solid var(--line);color:var(--muted)}} .tag.must{{color:var(--down);border-color:var(--down)}}
.tag.grade{{color:var(--accent);border-color:var(--accent)}}
.chip{{display:inline-flex;align-items:center;gap:4px;background:var(--card);border:1px solid var(--line);border-radius:16px;padding:2px 4px 2px 10px;margin:2px}}
.chip button{{background:none;color:var(--muted);padding:2px 6px}} .flash{{background:var(--accent);color:var(--on-accent);border-radius:8px;padding:8px 12px;margin:8px 0}}
</style></head><body><main>
<h1>Trading desk</h1>
<div class=muted>{status} · {e(session)}</div>
<div class=muted>Last log: {e(last[:110])}</div>
{flash}
<h2>Positions <span class='{tot_cls}' style='float:right'>{money(total)}</span></h2>
{pos_html}
<div class=muted>Open swing risk (lanes 2+4): ${pos.swing_risk(book):,.2f} of ${self.cfg['pullback']['combined_risk_cap']:,.0f} · {e(spy)} · prices refresh every minute</div>
<h2>Today's alerts</h2>
{alerts_html}
<h2>Morning list</h2>
<div class=card>{morning_html}</div>
<h2>Lane rules</h2>
{rules_html()}
<h2>Checked today</h2>
<div class=card><div class=muted>{ck or 'none'}</div>
<form method=post action=/api/checked class=row style=margin-top:8px><input type=hidden name=from value=page>
<input name=tickers placeholder="META DIS" autocapitalize=characters style=flex:1><button class=small>Mark checked</button></form>
{"<form method=post action=/api/unchecked><input type=hidden name=from value=page><button class=small>Clear</button></form>" if ck else ""}</div>
<h2>Skipped</h2>
<div class=card>{sk or "<span class=muted>none</span>"}
<form method=post action=/api/skip class=row style=margin-top:8px><input type=hidden name=from value=page>
<input name=ticker placeholder=UPS autocapitalize=characters style=flex:1><input name=days type=number value=7 min=0 style=width:70px>
<button class=small>Skip</button></form></div>
<h2>Price watches</h2><div class=card>{wl or "<span class=muted>none</span>"}</div>
<h2>Add a position (after it fills on Fidelity)</h2>
<form method=post action=/api/add class=card><input type=hidden name=from value=page><div class=grid>
<input name=ticker placeholder=Ticker autocapitalize=characters required><select name=lane>{lanes}</select>
<input name=shares placeholder=Shares inputmode=numeric required><input name=entry placeholder="Fill price" inputmode=decimal required>
<input name=stop placeholder="Stop (0 = none)" inputmode=decimal required><input name=target placeholder="Target (0 = none)" inputmode=decimal required>
<input name=opened type=date value="{today.isoformat()}"><button>Add</button></div></form>
<h2>Tools</h2>
<form method=post action=/api/test-alert class=inline><input type=hidden name=from value=page><button class=small>Send test alert</button></form>
<p class=muted>This page never places orders. Trade on Fidelity; send "check TICKER lane" to Claude before buying.</p>
</main>
<script>
function copyText(btn, text) {{
  const done = () => {{ const t = btn.textContent; btn.textContent = 'Copied'; setTimeout(() => btn.textContent = t, 1500); }};
  if (navigator.clipboard && window.isSecureContext) {{ navigator.clipboard.writeText(text).then(done); return; }}
  const ta = document.createElement('textarea'); ta.value = text; ta.setAttribute('readonly', '');
  ta.style.position = 'fixed'; ta.style.opacity = '0'; document.body.appendChild(ta);
  ta.select(); ta.setSelectionRange(0, text.length); try {{ document.execCommand('copy'); done(); }} catch (e) {{ prompt('Copy this:', text); }}
  ta.remove();
}}
// refresh every minute unless you're typing or have an alert open
setInterval(() => {{
  const a = document.activeElement;
  if (a && (a.tagName === 'INPUT' || a.tagName === 'SELECT')) return;
  if (document.querySelector('details[open]')) return;
  location.replace('/');
}}, 60000);
if (location.search.includes('msg=')) history.replaceState(null, '', '/');
</script></body></html>"""


# ---------- HTTP wrapper ----------
def make_handler(app):
    class Handler(BaseHTTPRequestHandler):
        def _go(self, method):
            u = urllib.parse.urlsplit(self.path)
            query = {k: v[-1] for k, v in urllib.parse.parse_qs(u.query).items()}
            form = {}
            if method == "POST":
                n = min(int(self.headers.get("Content-Length") or 0), 100_000)
                form = {k: v[-1] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace")).items()}
            cookies = {}
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k:
                    cookies[k] = v
            try:
                status, headers, body = app.handle(method, u.path, query, form, cookies, self.client_address[0])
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
            log.info("%s %s", self.address_string(), fmt % args)
    return Handler


def links(cfg):
    d = cfg.get("dashboard", {})
    port = d.get("port", DEFAULT_PORT)
    out = [f"On this Mac:   http://localhost:{port}/"]
    if d.get("url"):
        out.append(f"On your phone: {d['url'].rstrip('/')}/?k={d.get('token', '')}")
    return out


def setup(url=None):
    cfg = load_cfg()
    d = dict(cfg.get("dashboard", {}))
    values = {"token": d.get("token") or secrets.token_urlsafe(18), "port": d.get("port", DEFAULT_PORT)}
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


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--setup", action="store_true")
    ap.add_argument("--url", help="with --setup: the address your phone uses, e.g. http://my-mac:8765")
    ap.add_argument("--link", action="store_true")
    ap.add_argument("--open", action="store_true", help="open the dashboard in your browser")
    args = ap.parse_args()
    LOGS.mkdir(exist_ok=True)
    if args.setup:
        return setup(args.url)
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
    # laptop-only unless a phone address (Tailscale) is set up
    host = "0.0.0.0" if cfg["dashboard"].get("url") else "127.0.0.1"
    server = ThreadingHTTPServer((host, port), make_handler(App(cfg)))
    log.info("dashboard on %s:%s (Ctrl+C to stop)", "all networks" if host == "0.0.0.0" else "this Mac only", port)
    for ln in links(cfg):
        log.info(ln)
    server.serve_forever()


if __name__ == "__main__":
    main()
