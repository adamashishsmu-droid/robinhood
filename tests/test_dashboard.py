import datetime as dt
import json

import alerts
import dashboard
import positions as pos
import scanner

TODAY = dt.date(2026, 12, 21)


class FakeMarket:
    def get(self, tickers, today):
        return {"AMAT": 311.66, "SPY": 730.0}, {"AMAT": (328.26, 21.38)}


def make_app(tmp_path, monkeypatch):
    cfg = scanner.load_cfg()
    cfg["dashboard"] = {"token": "secret-key", "url": "http://my-mac:8765"}
    monkeypatch.setattr(dashboard, "LOGS", tmp_path)
    monkeypatch.setattr(alerts, "HISTORY", tmp_path / "alerts.jsonl")
    p = tmp_path / "positions.toml"
    pos.add("AMAT", "hold", 15, 401.60, 0, 0, "2026-12-01", path=p)
    return dashboard.App(cfg, market=FakeMarket(), positions_path=p, today_fn=lambda: TODAY), p


def test_needs_key(tmp_path, monkeypatch):
    app, _ = make_app(tmp_path, monkeypatch)
    assert app.handle("GET", "/", {}, {}, {})[0] == 403
    assert app.handle("GET", "/", {"k": "wrong"}, {}, {})[0] == 403
    status, headers, _ = app.handle("GET", "/", {"k": "secret-key"}, {}, {})
    assert status == 303 and "k=secret-key" in headers["Set-Cookie"]
    assert app.handle("GET", "/", {}, {}, {"k": "secret-key"})[0] == 200
    # this Mac itself (browser / VS Code Simple Browser) needs no key; other devices still do
    assert app.handle("GET", "/", {}, {}, {}, "127.0.0.1")[0] == 200
    assert app.handle("GET", "/", {}, {}, {}, "100.101.102.103")[0] == 403


def test_page_shows_position_and_move(tmp_path, monkeypatch):
    app, _ = make_app(tmp_path, monkeypatch)
    alerts.record("Check with Claude: SOXL scalp ~7/10", 'Don\'t buy yet.\nsend: "check SOXL scalp"')
    app.today_fn = lambda: dt.datetime.now(alerts.CT).date()    # alert is stamped with the real date
    _, _, body = app.handle("GET", "/", {}, {}, {"k": "secret-key"})
    assert "AMAT" in body and "-$1,349.10" in body          # (311.66 - 401.60) * 15 = -89.94 * 15
    assert "-5.1% · -0.8 ATR" in body
    assert "check SOXL scalp" in body                     # copy button for the alert


def test_buttons_change_positions_file(tmp_path, monkeypatch):
    app, p = make_app(tmp_path, monkeypatch)
    ck = {"k": "secret-key"}
    (tmp_path / "morning_today.json").write_text(json.dumps(
        {"date": TODAY.isoformat(), "names": ["META", "DIS"], "lane2": ["META 722"], "lane3": []}))
    s, _, msg = app.handle("POST", "/api/checked-morning", 
                           {"t": alerts.action_token(app.cfg, "checked-morning", TODAY)}, {}, {})   # ntfy action button
    assert s == 200 and "META" in msg
    assert pos.checked(pos.load(p), TODAY) == {"META", "DIS"}
    assert pos.checked(pos.load(p), TODAY + dt.timedelta(days=1)) == set()
    s, h, _ = app.handle("POST", "/api/skip", {}, {"from": "page", "csrf": app.csrf, "ticker": "ups", "days": "7"}, ck)
    assert s == 303 and "Skipping%20UPS" in h["Location"]
    app.handle("POST", "/api/add", {}, {"from": "page", "csrf": app.csrf, "ticker": "nvda", "lane": "pullback", "shares": "10",
                                        "entry": "100", "stop": "95", "target": "110"}, ck)
    assert "NVDA" in pos.held_tickers(pos.load(p))
    app.handle("POST", "/api/close", {}, {"from": "page", "csrf": app.csrf, "ticker": "NVDA"}, ck)
    assert "NVDA" in pos.held_tickers(pos.load(p))                  # an empty price is not a sale
    app.handle("POST", "/api/remove", {}, {"from": "page", "csrf": app.csrf, "ticker": "NVDA", "reason": "wrong ticker"}, ck)
    assert "NVDA" not in pos.held_tickers(pos.load(p))
    s, h, _ = app.handle("POST", "/api/add", {}, {"from": "page", "csrf": app.csrf, "ticker": "x"}, ck)
    assert "Error" in h["Location"]
    assert app.handle("POST", "/api/close", {}, {"ticker": "AMAT", "csrf": app.csrf}, {})[0] == 403


def test_local_toml_section_merge(tmp_path):
    f = tmp_path / "local.toml"
    f.write_text('[alerts]\nntfy_topic = "scalps-abc"\n')
    dashboard.set_local_section("dashboard", {"token": "t1", "port": 8765}, path=f)
    dashboard.set_local_section("dashboard", {"url": "http://m:8765"}, path=f)
    import tomllib
    d = tomllib.loads(f.read_text())
    assert d["alerts"]["ntfy_topic"] == "scalps-abc"
    assert d["dashboard"] == {"token": "t1", "port": 8765, "url": "http://m:8765"}


def test_push_adds_click_link(monkeypatch, tmp_path):
    sent = {}

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self): return b""
    monkeypatch.setattr(alerts, "HISTORY", tmp_path / "a.jsonl")
    monkeypatch.setattr(alerts.urllib.request, "urlopen", lambda req, timeout: sent.update(req.headers) or Resp())
    cfg = {"alerts": {"ntfy_server": "https://ntfy.sh", "ntfy_topic": "t"},
           "dashboard": {"url": "http://m:8765", "token": "abc"}}
    alerts.push(cfg, "Hi", "body", actions=["http, Mark all checked, http://m:8765/api/x?t=1, method=POST"])
    assert sent["Click"] == "http://m:8765"                       # the key never goes through ntfy
    assert sent["Actions"].startswith("http, Mark all checked")
    assert alerts.today_alerts(tmp_path / "a.jsonl")[0]["title"] == "Hi"


def test_rules_section(tmp_path, monkeypatch):
    app, _ = make_app(tmp_path, monkeypatch)
    _, _, body = app.handle("GET", "/", {}, {}, {"k": "secret-key"})
    assert "Lane rules" in body and "Lane 4: Pullback swing" in body
    assert "<span class='tag must'>MUST</span> 20 SMA above a rising 50 SMA." in body


def test_ledger_section(tmp_path):
    f = tmp_path / "LEDGER.md"
    f.write_text("# Trading ledger\n\nPrivate note.\n\n## Open positions\n\n| Ticker | Entry |\n|---|---|\n"
                 "| MUU | 16.52 |\n\n## Dec 20, 2026\n\n- old day\n\n## Dec 21, 2026\n\n- **UPS** skipped <script>\n")
    h = dashboard.ledger_html(f)
    assert "<td>MUU</td><td>16.52</td>" in h and "|---|" not in h
    assert "<b>UPS</b> skipped &lt;script&gt;" in h                      # escaped
    assert h.index("Dec 21, 2026") < h.index("Dec 20, 2026")              # newest day first
    assert "auto' open><summary><b>Dec 21, 2026" in h                     # latest day open
    assert "auto' open><summary><b>Open positions" in h
    assert "<details class='card ledger-sec'><summary><b>Dec 20" in h     # older days closed


def test_agent_reviews_card(tmp_path, monkeypatch):
    import agents
    monkeypatch.setattr(dashboard, "LOGS", tmp_path)
    monkeypatch.setattr(agents, "LOGS", tmp_path)
    cfg = scanner.load_cfg()
    day = dt.date(2026, 12, 22)
    (tmp_path / "verdicts.jsonl").write_text(json.dumps({
        "time": "2026-12-22T08:45:30-06:00", "ticker": "SPXS", "lane": "scalp", "verdict": "NO", "score": 8,
        "reason": "Liquidity MUST failed: 81k shares", "ticket": None, "problems": [],
        "verifier": {"checks": [{"name": "5-min bar volume", "kind": "MUST", "value": "81k sh", "pass": False}]},
        "news": {"earnings_date": None}}) + "\n")
    (tmp_path / "agent_events.jsonl").write_text("".join(json.dumps(x) + "\n" for x in [
        {"time": "2026-12-22T09:01:00-06:00", "ticker": "TECS", "lane": "scalp",
         "why": "scanner 7/10, below the 8/10 review bar"},
        {"time": "2026-12-22T08:40:00-06:00", "ticker": "SPXS", "lane": "scalp",   # reviewed at 8:45 after this
         "why": "scanner 7/10, below the 8/10 review bar"},
        {"time": "2026-12-22T09:02:00-06:00", "ticker": "TNA", "lane": "scalp", "why": "repeat: NO at 8:50"}]))
    agents.take_slot(cfg, day, tmp_path / "agent_usage.json", "scalp",
                     dt.datetime(2026, 12, 22, 8, 46, tzinfo=scanner.CT), None)
    h = dashboard.agent_reviews_html(cfg, day, dt.datetime(2026, 12, 22, 9, 5, tzinfo=scanner.CT))
    assert "<b>1</b> of 21 reviews used" in h
    assert "SPXS scalp 8/10" in h and "81k sh" in h and "✗" in h
    assert "TECS</b> scalp · scanner 7/10, below the 8/10 review bar" in h
    assert "SPXS</b> scalp · scanner" not in h and "TNA</b>" not in h      # reviewed later / repeat


def test_pullbacks_are_listed_as_info_only(tmp_path, monkeypatch):
    import agents
    monkeypatch.setattr(dashboard, "LOGS", tmp_path)
    monkeypatch.setattr(agents, "LOGS", tmp_path)
    cfg = scanner.load_cfg()
    row = lambda t, tk, lane, why: json.dumps({"time": f"2026-12-22T{t}:00-06:00", "ticker": tk, "lane": lane, "why": why})
    (tmp_path / "agent_events.jsonl").write_text("\n".join(
        [row("08:50", "UPS", "pullback", "unproven, info only: 9/10 at 111.43")]
        + [row(f"09:{i:02d}", f"T{i}", "scalp", "scanner 6/10") for i in range(15)]))
    (tmp_path / "verdicts.jsonl").write_text(json.dumps({"time": "2026-12-22T10:00:00-06:00", "ticker": "HD",
                                                         "lane": "pullback", "verdict": "GO", "score": 8}))
    h = dashboard.agent_reviews_html(cfg, dt.date(2026, 12, 22), dt.datetime(2026, 12, 22, 11, 0, tzinfo=scanner.CT))
    assert "UPS</b> pullback · unproven, info only: 9/10" in h            # not crowded out by 15 later scalps
    assert "<span class=a-kind>INFO</span>" in h and "<span class=a-kind>GO</span>" not in h


def test_scorecard_card(tmp_path, monkeypatch):
    monkeypatch.setattr(dashboard, "LOGS", tmp_path)
    (tmp_path / "scorecard.json").write_text(json.dumps({"a": {
        "id": "a", "ticker": "SQQQ", "lane": "scalp", "verdict": "NO", "score": 8, "time": "2026-12-22T09:35:00-06:00",
        "entry": 1, "stop": 0.9, "target": 1.2, "outcome": "stop", "exit": 0.9, "r": -1.0}}))
    h = dashboard.scorecard_html()
    assert "NO calls, if taken (avg R)" in h and "-1.00R" in h and "<b>SQQQ</b> scalp" in h


def test_sold_with_exit_price_feeds_journal_and_ledger(tmp_path, monkeypatch):
    app, p = make_app(tmp_path, monkeypatch)
    ck = {"k": "secret-key"}
    app.handle("POST", "/api/add", {}, {"from": "page", "csrf": app.csrf, "ticker": "nvda", "lane": "pullback", "shares": "10",
                                        "entry": "100", "stop": "95", "target": "110"}, ck)
    app.handle("POST", "/api/move-stop", {}, {"from": "page", "csrf": app.csrf, "ticker": "NVDA", "stop": "100"}, ck)
    s, h, _ = app.handle("POST", "/api/close", {}, {"from": "page", "csrf": app.csrf, "ticker": "NVDA", "exit": "107.50"}, ck)
    assert "Sold%20NVDA%20at%20107.50" in h["Location"]
    j = pos.journal(p)
    assert j[-1]["pnl"] == 75.0 and j[-1]["r"] == 1.5           # (107.5-100)*10; R uses the ORIGINAL stop 95
    led = (tmp_path / "LEDGER.md").read_text()
    assert "Bought 10 NVDA @ 100.00 (pullback)" in led and "Moved NVDA stop 95.00 -> 100.00" in led
    assert "Sold 10 NVDA @ 107.50 (pullback): P&L +$75.00, +1.50R" in led
    body = dashboard.results_html(p)
    assert "pullback" in body and "100%" in body and "+$75.00" in body and "+1.50R" in body
