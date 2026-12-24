import datetime as dt
import json

import agents
import scanner

CFG = scanner.load_cfg()
HEARTBEAT = scanner.alerts.heartbeat           # conftest replaces it during tests
CFG["alerts"]["go_pushes"] = True              # most tests are about GOs; the switch has its own test
NOW = dt.datetime(2026, 12, 21, 11, 52, tzinfo=scanner.CT)
EMPTY = {"position": [], "watch": []}


def test_every_call_is_read_only(monkeypatch):
    seen = {}

    class Out:
        returncode, stderr = 0, ""
        stdout = json.dumps({"is_error": False, "result": '{"ok": true}'})
    monkeypatch.setattr(agents.subprocess, "run", lambda cmd, **k: seen.setdefault("cmd", cmd) and Out())
    agents.run_claude("hi", agents.MARKET_READ + [agents.RH + "place_equity_order"])
    cmd = seen["cmd"]
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
    blocked = cmd[cmd.index("--disallowedTools") + 1].split(",")
    assert agents.RH + "place_equity_order" not in allowed            # stripped even if listed
    assert agents.RH + "place_equity_order" in blocked
    assert not any(w in t for t in allowed for w in ("place_", "cancel_", "exercise", "create_", "delete_",
                                                       "update_", "add_to", "remove_", "get_accounts"))
    for lst in (agents.MARKET_READ, agents.NEWS_READ):
        assert not set(lst) & set(agents.BLOCKED)


def test_risk_manager_math():
    # UPS from today: entry 111.47, stop 106.33 -> risk/share 5.14, 300 // 5.14 = 58 shares
    t, probs = agents.risk_ticket(CFG, "pullback", 111.47, 106.33, 121.30, EMPTY, "UPS")
    assert t["shares"] == 58 and t["risk"] == 298.12 and t["reward"] == 570.14 and probs == []
    # scalp target is always entry +1.2%, size by $50 risk and $4,000 cash
    t, _ = agents.risk_ticket(CFG, "scalp", 53.77, 53.40, None, EMPTY, "TQQQ")
    assert t["target"] == 54.42 and t["shares"] == 74 and t["risk"] == 27.38   # 4000 // 53.77 = 74
    held = {"position": [{"ticker": "MUU", "lane": "earnings", "shares": 60, "entry": 16.52,
                          "stop": 12.56, "target": 21.48, "opened": "2026-12-17"}], "watch": []}
    _, probs = agents.risk_ticket(CFG, "pullback", 16.0, 15.0, 18.0, held, "MUU")
    assert any("already held" in p for p in probs)


def graded(musts=True, score=8, **extra):
    """Stands in for live_grades.grade: a finished Python grade."""
    return lambda cfg, ticker, lane, now: dict(
        price=111.43, score=score, musts_pass=musts, entry=111.47, stop=106.33, target=121.30, grader="python",
        checks=[{"name": "Pullback depth", "kind": "GRADE", "value": "51%", "pass": False}], summary="ok", **extra)


def fake_runner(verdict="GO", musts=True, score=8):
    def run(prompt, tools, model, timeout, builtin=""):
        if "Re-grade" in prompt:
            misses = [{"name": n, "kind": "GRADE", "value": "", "pass": i >= 10 - score}
                      for i, n in enumerate(("RSI", "Support", "OBV", "Strength", "Market"))]
            return {"price": 111.43, "score": 10, "musts_pass": True, "entry": 111.47, "stop": 106.33, "target": 121.30,
                    "checks": [{"name": n, "kind": "MUST", "value": "25", "pass": musts} for n in ("ADX", "SMA")] + misses, "summary": "ok"}
        if "News and catalyst" in prompt:
            assert "WebSearch" in tools and builtin == "WebSearch"
            return {"catalyst": "Investor day" if "(catalyst lane)" in prompt else None, "earnings_date": "2027-01-26",
                    "sentiment": "neutral", "red_flags": [], "blocks": [], "news_source": "news feed"}
        assert tools == []                                               # orchestrator gets no tools
        return {"verdict": verdict, "score": score, "reason": "Passes all musts on Robinhood data."}
    return run


def test_go_verdict_and_push(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "LOGS", tmp_path)
    v = agents.review(CFG, "UPS", "pullback", "~8/10", NOW, runner=fake_runner(), book=EMPTY, grader=graded())
    assert v["verdict"] == "GO"
    title, body = agents.format_verdict(v, dict(CFG, alerts=dict(CFG["alerts"], pullback_go=True)))
    assert title == "GO: UPS pullback 8/10, buy 58 @ 111.47"
    assert "OCO: target 121.30 / stop 106.33 (plain stop, not stop-limit)" in body
    assert "Risk $298.12" in body and "Earnings: 2027-01-26" in body
    assert (tmp_path / "verdicts.jsonl").exists()


def test_asked_for_pullback_check_is_info_only(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "LOGS", tmp_path)
    v = agents.review(CFG, "UPS", "pullback", "", NOW, runner=fake_runner(), book=EMPTY, grader=graded())
    title, body = agents.format_verdict(v, CFG)
    assert title == "Info only: UPS pullback 8/10, passes the rules (unproven)"
    assert body.startswith("Not a buy signal") and "Buy 58" not in body and "stop 106.33" in body
    assert agents.info_only({}, "pullback") and not agents.info_only(CFG, "scalp")       # missing setting = off


def test_pullback_scan_sends_no_push(tmp_path, monkeypatch):
    """A 10/10 pullback goes to the dashboard list only: no push, no review, no slot used, in either mode."""
    for i, mode in enumerate(("heads_up", "ticket")):
        s, pushes, recorded, reviews = handoff(tmp_path / str(i), monkeypatch)
        base = dict(s.cfg, alerts=dict(s.cfg["alerts"], mode=mode, pullback_go=False))
        r = res("UPS", 10)
        r.ticket = dict(entry=111.47, stop=106.33, target=121.30)
        monkeypatch.setattr(scanner.daily_jobs, "pullback_scan", lambda *a: ([(r, "UPS pullback", "BUY 58 UPS")], [], []))
        s.cfg, s.done = base, set()
        s.pullback_job(NOW)
        assert pushes == [] and reviews == []
        assert "unproven, info only: 10/10" in recorded[-1][1] and "stop 106.33" in recorded[-1][1]
        s.cfg, s.done = dict(base, alerts=dict(base["alerts"], pullback_go=True)), set()
        s.pullback_job(NOW)
        assert len(pushes) == 1                                           # the switch turns them back on


def test_code_overrules_a_bad_go(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "LOGS", tmp_path)
    v = agents.review(CFG, "UPS", "pullback", "", NOW, runner=fake_runner("GO"), book=EMPTY, grader=graded(score=7))
    assert v["verdict"] == "NO" and "overruled" in v["reason"]
    v = agents.review(CFG, "UPS", "pullback", "", NOW, runner=fake_runner("GO"), book=EMPTY, grader=graded(musts=False))
    assert v["verdict"] == "NO"
    late = NOW.replace(hour=13, minute=30)                                # scalp after 1:00 needs 8
    v = agents.review(CFG, "X", "scalp", "", late, runner=fake_runner("GO"), book=EMPTY, grader=graded(score=7))
    assert v["verdict"] == "NO"


def test_daily_cap(tmp_path):
    p = tmp_path / "u.json"
    cfg = {"agents": {"daily_cap": 2}}
    day = dt.date(2026, 12, 21)
    assert agents.take_slot(cfg, day, p)[0] and agents.take_slot(cfg, day, p)[0]
    assert agents.take_slot(cfg, day, p) == (False, "cap")
    assert agents.take_slot(cfg, day + dt.timedelta(days=1), p)[0]        # new day resets


def test_scalp_reviews_are_paced_across_the_day(tmp_path):
    p = tmp_path / "u.json"
    cfg = {"agents": {"daily_cap": 18, "idea_reviews": 3, "swing_reserve": 3, "scalp_burst": 2}}
    day = dt.date(2026, 12, 22)
    open_, close = (dt.datetime(2026, 12, 22, 8, 45, tzinfo=scanner.CT),
                    dt.datetime(2026, 12, 22, 14, 10, tzinfo=scanner.CT))
    win = (open_, close)
    take = lambda t, kind="scalp": agents.take_slot(cfg, day, p, kind, t, win)
    assert take(open_)[0] and take(open_)[0]                              # 2 at the open
    assert take(open_ + dt.timedelta(minutes=10)) == (False, "paced")     # this morning's problem, fixed
    nxt = agents.next_scalp_slot(cfg, 2, win)
    assert open_ < nxt < open_ + dt.timedelta(minutes=40)                 # 12 over 325 min: one every ~32 min
    assert take(nxt)[0]
    assert take(open_ + dt.timedelta(minutes=12), "swing")[0]             # swings aren't paced
    for _ in range(9):
        assert take(close)[0]                                             # rest available by 2:10
    assert take(close) == (False, "cap")                                  # 12 scalp reviews max
    assert agents.budget(cfg, open_ + (close - open_) / 2, win)["scalp"] == 7   # half way: 2 + floor(10*0.5)
def test_parse_json_from_chatty_reply():
    assert agents.parse_json('Here you go:\n{"verdict": "NO", "score": 6}') == {"verdict": "NO", "score": 6}


def test_verifier_retries_once_without_data(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "LOGS", tmp_path)
    calls = {"v": 0}
    good = fake_runner()

    def run(prompt, tools, model, timeout, builtin=""):
        if "Re-grade" in prompt:
            calls["v"] += 1
            if calls["v"] == 1:
                return {"score": 0, "musts_pass": False, "checks": []}
        return good(prompt, tools, model, timeout, builtin)
    v = agents.review(CFG, "UPS", "catalyst", "", NOW, runner=run, book=EMPTY)
    assert calls["v"] == 2 and v["verdict"] == "GO"


# ---------- hand-off from the scanner: repeats, quiet NOs, daily limit ----------
import rules  # noqa: E402


def handoff(tmp_path, monkeypatch, verdict="NO", cap=15):
    cfg = dict(CFG)
    cfg["agents"] = dict(CFG["agents"], daily_cap=cap, idea_reviews=0, swing_reserve=0, scalp_burst=cap)
    s = scanner.Scanner(cfg, done_path=tmp_path / "done.txt")
    s.agent_last.clear()
    s._start = lambda fn: fn()                                   # run reviews inline
    pushes, recorded, reviews = [], [], []
    monkeypatch.setattr(scanner.agents, "enabled", lambda c: True)
    monkeypatch.setattr(scanner.agents, "LOGS", tmp_path)
    monkeypatch.setattr(scanner.agents, "_usage_file", lambda: tmp_path / "usage.json")
    monkeypatch.setattr(scanner.alerts, "push", lambda c, t, b, **k: pushes.append((t, k.get("priority"))))
    monkeypatch.setattr(scanner.agents, "log_event", lambda t, l, why, now, path=None: recorded.append((t, why)))

    def fake_review(c, ticker, lane, note, now, scanner_score=None, **k):
        reviews.append(ticker)
        return dict(ticker=ticker, lane=lane, verdict=verdict, score=8, reason="r", ticket=None,
                    problems=[], verifier={"checks": []}, news={}, time=now.isoformat())
    monkeypatch.setattr(scanner.agents, "review", fake_review)
    monkeypatch.setattr(scanner.pos, "held_tickers", lambda d: set())   # don't depend on the real book
    return s, pushes, recorded, reviews


def res(ticker, score):
    return rules.Result(ticker=ticker, side="long", price=40.0, score=score)


def test_no_repeat_review_within_an_hour(tmp_path, monkeypatch):
    s, pushes, _, reviews = handoff(tmp_path, monkeypatch)
    t0 = NOW.replace(hour=9)
    assert s._send_to_agents(res("SOXS", 8), "scalp", t0)
    assert s._send_to_agents(res("SOXS", 8), "scalp", t0 + dt.timedelta(minutes=30))    # skipped
    assert s._send_to_agents(res("SOXS", 9), "scalp", t0 + dt.timedelta(minutes=35))    # score went up
    assert s._send_to_agents(res("SOXS", 9), "scalp", t0 + dt.timedelta(minutes=100))   # hour passed
    assert reviews == ["SOXS", "SOXS", "SOXS"]
    assert agents.used_today(NOW.date(), tmp_path / "usage.json") == 3                  # skips cost nothing


def test_restart_after_phone_check_does_not_crash_scan(tmp_path, monkeypatch):
    """Phone checks save scanner_score null; reloading one used to crash the next scan."""
    s, _, _, reviews = handoff(tmp_path, monkeypatch)
    now = dt.datetime.now(scanner.CT).replace(hour=9, minute=0)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "verdicts.jsonl").write_text(json.dumps(dict(
        ticker="SOXL", lane="scalp", verdict="NO", score=8, scanner_score=None, time=now.isoformat())) + "\n")
    monkeypatch.setattr(scanner, "HERE", tmp_path)
    monkeypatch.setattr(scanner, "windows", lambda n, c: None)
    s._load_agent_memory()
    later = now + dt.timedelta(minutes=30)
    assert s._send_to_agents(res("SOXL", 8), "scalp", later) and reviews == []           # a repeat
    assert s._send_to_agents(res("SOXL", 9), "scalp", later) and reviews == ["SOXL"]     # score went up


def test_no_is_silent_go_buzzes(tmp_path, monkeypatch):
    s, pushes, _, _ = handoff(tmp_path, monkeypatch, verdict="NO")
    s._send_to_agents(res("TZA", 8), "scalp", NOW.replace(hour=9))
    assert pushes[-1][1] == "low"
    s, pushes, _, _ = handoff(tmp_path / "b", monkeypatch, verdict="GO")
    s._send_to_agents(res("TZA", 8), "scalp", NOW.replace(hour=9))
    assert pushes[-1][1] == "high"


def test_one_notice_at_the_limit_then_dashboard_only(tmp_path, monkeypatch):
    s, pushes, recorded, reviews = handoff(tmp_path, monkeypatch, cap=1)
    t = NOW.replace(hour=9)
    for tk in "ABCD":
        assert s._send_to_agents(res(tk, 8), "scalp", t)
    assert reviews == ["A"]
    titles = [x for x, _ in pushes]
    assert titles.count("Agent limit reached for today") == 1 and len(pushes) == 2
    assert recorded == [("B", "daily agent limit reached"), ("C", "daily agent limit reached"),
                        ("D", "daily agent limit reached")]


def test_below_bar_setups_are_not_reviewed(tmp_path, monkeypatch):
    s, pushes, recorded, reviews = handoff(tmp_path, monkeypatch)
    assert s._send_to_agents(res("SQQQ", 6), "scalp", NOW.replace(hour=9))         # 6: dashboard only
    assert s._send_to_agents(res("SQQQ", 7), "scalp", NOW.replace(hour=13, minute=30))  # after 1:00 needs 8
    assert s._send_to_agents(res("NVDL", 8), "scalp", NOW.replace(hour=9))         # single-stock ETF needs 9
    assert reviews == [] and pushes == []
    assert recorded[0] == ("SQQQ", "scanner 6/10, below the 7/10 review bar")
    assert recorded[1] == ("SQQQ", "scanner 7/10, below the 8/10 review bar")
    assert recorded[2] == ("NVDL", "scanner 8/10, below the 9/10 review bar")


def test_agents_off_falls_back_to_heads_up(tmp_path, monkeypatch):
    s, *_ = handoff(tmp_path, monkeypatch)
    monkeypatch.setattr(scanner.agents, "enabled", lambda c: False)
    assert s._send_to_agents(res("X", 8), "scalp", NOW) is False


def test_pick_ideas_order_and_exclusions():
    brief = [{"ticker": "AMRZ", "why": "Elliott stake"}, {"ticker": "MUU", "why": "held"}]
    picks = agents.pick_ideas(brief, ["CCL", "AMRZ", "DG", "META"], {"MUU", "UPS"}, limit=3)
    assert picks == [("AMRZ", "Elliott stake"), ("CCL", "scanner lane 2 candidate (technicals pass)"),
                     ("DG", "scanner lane 2 candidate (technicals pass)")]


def test_catalyst_sizing_uses_300_risk():
    t, probs = agents.risk_ticket(CFG, "catalyst", 45.00, 43.70, 48.90, EMPTY, "AMRZ")
    assert t["shares"] == 222 and t["risk"] == 288.6 and probs == []      # 300//1.30=230 but $10k cash cap: 10000//45=222


def test_ideas_job_one_push_and_marks_checked(tmp_path, monkeypatch):
    s, pushes, _, reviews = handoff(tmp_path, monkeypatch, verdict="NO")
    cfg = dict(s.cfg)
    cfg["agents"] = dict(cfg["agents"], idea_reviews=2, daily_cap=18)
    s.cfg = cfg
    logs = tmp_path / "logs"
    logs.mkdir()
    monkeypatch.setattr(scanner, "HERE", tmp_path)
    today = NOW.date()
    (logs / "brief_today.json").write_text(json.dumps({"date": today.isoformat(), "ideas": [{"ticker": "AMRZ", "why": "x"}]}))
    (logs / "morning_today.json").write_text(json.dumps({"date": today.isoformat(), "names": ["AAA", "CCL", "DG"],
                                                        "lane2": ["CCL 25.10: ADX 30", "DG 90.00: ADX 28"], "lane3": ["AAA 5.00: earnings"]}))
    checked = []
    monkeypatch.setattr(scanner.pos, "load", lambda: EMPTY | {"skip": [], "checked": []})
    monkeypatch.setattr(scanner.pos, "add_checked", lambda names, days, day: checked.extend(names))
    s.ideas_job(NOW.replace(hour=8, minute=40))
    assert reviews == ["AMRZ", "CCL"]                                    # limited to 2
    assert len(pushes) == 1 and pushes[0][0] == "Morning ideas: no GO (AMRZ, CCL)" and pushes[0][1] == "low"
    assert checked == ["AMRZ", "CCL"]


# ---------- safety nets ----------
def test_earnings_warning_uses_underlying(tmp_path, monkeypatch):
    s = scanner.Scanner(CFG, done_path=tmp_path / "d.txt")
    book = {"position": [{"ticker": "MUU", "lane": "earnings", "shares": 60, "entry": 16.52, "stop": 12.56,
                          "target": 21.48, "opened": "2026-12-17"}], "watch": []}
    monkeypatch.setattr(scanner.pos, "load", lambda: book)
    asked = []
    soon = lambda t: asked.append(t) or dt.date(2026, 12, 24)
    w = s.earnings_warnings(NOW, lookup=soon)
    assert asked == ["MU"] and w[0][0] == "Earnings soon: MUU (MU reports) on Thu Dec 24"
    assert s.earnings_warnings(NOW, lookup=lambda t: dt.date(2027, 3, 1)) == []


def test_daily_loss_limit_pauses_scalps(tmp_path, monkeypatch):
    p = tmp_path / "positions.toml"
    for px in ("49.20", "49.10"):
        scanner.pos.add("TQQQ", "scalp", 100, 50.0, 49.5, 50.6, path=p)
        scanner.pos.close("TQQQ", px, path=p)
    assert scanner.pos.realized_today("scalp", dt.date.today(), path=p) == -170.0   # -80 + -90


def test_heartbeat_only_when_configured(monkeypatch):
    hits = []
    monkeypatch.setattr(scanner.alerts.urllib.request, "urlopen",
                        lambda url, timeout: hits.append(url) or type("R", (), {"read": lambda self: b""})())
    assert HEARTBEAT({}) is False
    assert HEARTBEAT({"heartbeat": {"url": "https://hc-ping.com/abc"}}) is True
    import time
    time.sleep(0.2)
    assert hits == ["https://hc-ping.com/abc"]


def test_rules_met_no_becomes_go(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "LOGS", tmp_path)
    v = agents.review(CFG, "UPS", "pullback", "", NOW, runner=fake_runner("NO"), book=EMPTY, grader=graded())
    assert v["verdict"] == "GO" and "8/10 rule" in v["reason"]


def test_named_rule_break_keeps_no(tmp_path, monkeypatch):
    monkeypatch.setattr(agents, "LOGS", tmp_path)
    base = fake_runner("NO", score=8)

    def run(prompt, tools, model, timeout, builtin=""):
        out = base(prompt, tools, model, timeout, builtin)
        if tools == []:
            out["rule_broken"] = "economic release within the hour"
        return out
    assert agents.review(CFG, "UPS", "pullback", "", NOW, runner=run, book=EMPTY, grader=graded())["verdict"] == "NO"
    # lane 2 catalyst stays a judgment call: no automatic GO
    assert agents.review(CFG, "UPS", "catalyst", "", NOW, runner=fake_runner("NO", score=8), book=EMPTY)["verdict"] == "NO"
    # a 7 is never turned into a GO
    assert agents.review(CFG, "UPS", "pullback", "", NOW, runner=fake_runner("NO"), book=EMPTY, grader=graded(score=7))["verdict"] == "NO"


def test_no_json_reply_retries_once(monkeypatch):
    calls = []

    class Out:
        returncode, stderr = 0, ""

        def __init__(self, text):
            self.stdout = json.dumps({"is_error": False, "result": text})

    def fake_run(cmd, **k):
        calls.append(cmd[cmd.index("-p") + 1])
        return Out("Here is my analysis, no JSON." if len(calls) == 1 else '{"ok": true}')
    monkeypatch.setattr(agents.subprocess, "run", fake_run)
    assert agents.run_claude("grade it", []) == {"ok": True}
    assert len(calls) == 2 and "ONLY the JSON" in calls[1]


def test_release_rule_matches_desk_rule():
    import datetime as dt
    now = dt.datetime(2026, 12, 23, 8, 48)
    cfg = {"calendar": {"events": ["2026-12-23 07:30", "2026-12-24 07:30"], "quiet_minutes_before": 15}}
    for p in (agents.news_prompt("TQQQ", "scalp", now, cfg),
              agents.orchestrator_prompt("TQQQ", "scalp", now, {}, {}, {}, [], 8, cfg)):
        assert "next hour" not in p
        assert "within the next 15 minutes" in p and "07:30" in p and "Minor reports" in p
    assert "2026-12-24" not in agents.release_rule(cfg, now)


def test_held_ticker_gets_no_review(tmp_path, monkeypatch):
    s, pushes, recorded, reviews = handoff(tmp_path, monkeypatch)
    monkeypatch.setattr(scanner.pos, "held_tickers", lambda d: {"SOXL"})
    assert s._send_to_agents(res("SOXL", 9), "scalp", NOW.replace(hour=9))
    assert reviews == [] and pushes == []
    assert "already hold SOXL" in recorded[-1][1]
    assert agents.used_today(NOW.date(), tmp_path / "usage.json") == 0
