import datetime as dt

import scanner

CFG = scanner.load_cfg()
CT = scanner.CT


class FakeClock:
    def __init__(self, start):
        self.t = start

    def now(self):
        return self.t

    def sleep(self, secs):
        self.t += dt.timedelta(seconds=secs)


def stubbed(clock, tmp):
    s = scanner.Scanner(CFG, done_path=tmp / "done.txt")
    s._start = lambda fn: fn()                  # background jobs run in line, so the order is fixed
    ran = []
    for job in ("scan", "morning_job", "pullback_job", "monitor_job", "evening_job", "recap_job", "brief_job", "review_job", "ideas_job", "archive_job"):
        setattr(s, job, lambda now, *a, _j=job, **k: ran.append((_j, now)))
    return s, ran


def test_until_evening_stops_after_evening_check(monkeypatch, tmp_path):
    monkeypatch.setattr(scanner.alerts, "push", lambda *a, **k: None)
    monkeypatch.setattr(scanner.agents, "enabled", lambda cfg: True)
    clock = FakeClock(dt.datetime(2026, 12, 22, 8, 25, tzinfo=CT))
    s, ran = stubbed(clock, tmp_path)
    assert s.run_forever(until_evening=True, now_fn=clock.now, sleep=clock.sleep) == "done"
    names = [j for j, _ in ran]
    assert "morning_job" in names and names[-3:] == ["evening_job", "review_job", "archive_job"]
    assert names.index("brief_job") < names.index("morning_job")          # 8:35 brief before 8:40 list
    assert "scan" in names and "monitor_job" in names
    recaps = [t for j, t in ran if j == "recap_job"]
    assert len(recaps) == 1 and recaps[0].strftime("%H:%M") == "14:30"
    assert clock.t < dt.datetime(2026, 12, 22, 15, 20, tzinfo=CT)


def test_until_evening_exits_on_closed_day(tmp_path):
    clock = FakeClock(dt.datetime(2026, 12, 25, 8, 35, tzinfo=CT))   # Christmas
    s, ran = stubbed(clock, tmp_path)
    assert s.run_forever(until_evening=True, now_fn=clock.now, sleep=clock.sleep) == "closed"
    assert ran == []


def test_late_start_still_stops(tmp_path):
    clock = FakeClock(dt.datetime(2026, 12, 22, 19, 0, tzinfo=CT))
    s, ran = stubbed(clock, tmp_path)
    assert s.run_forever(until_evening=True, now_fn=clock.now, sleep=clock.sleep) == "done"


def test_lock_blocks_second_copy(tmp_path):
    p = tmp_path / "scanner.lock"
    first, _ = scanner.acquire_lock(p)
    assert first
    second, other = scanner.acquire_lock(p)
    assert second is None and other.isdigit()
    first.close()
    third, _ = scanner.acquire_lock(p)
    assert third


def test_done_survives_restart(tmp_path):
    p = tmp_path / "done.txt"
    today = dt.date(2026, 12, 21)
    d = scanner.DoneToday(p, today)
    d.add((today, "morning"))
    assert (today, "morning") in scanner.DoneToday(p, today)          # restart same day: remembered
    assert len(scanner.DoneToday(p, dt.date(2026, 12, 22))) == 0      # next day: fresh


def test_recap_on_half_day_is_before_early_close(monkeypatch, tmp_path):
    monkeypatch.setattr(scanner.alerts, "push", lambda *a, **k: None)
    clock = FakeClock(dt.datetime(2026, 12, 24, 8, 25, tzinfo=CT))   # closes 12:00
    s, ran = stubbed(clock, tmp_path)
    s.run_forever(until_evening=True, now_fn=clock.now, sleep=clock.sleep)
    assert [t.strftime("%H:%M") for j, t in ran if j == "recap_job"] == ["11:30"]


def run_day(tmp_path, monkeypatch, start=(8, 25), **jobs):
    """One day of the loop with some jobs replaced. Returns (what ran, pushes, scanner)."""
    pushes = []
    monkeypatch.setattr(scanner.alerts, "push", lambda cfg, title, *a, **k: pushes.append(title))
    monkeypatch.setattr(scanner.agents, "enabled", lambda cfg: True)
    clock = FakeClock(dt.datetime(2026, 12, 22, *start, tzinfo=CT))
    s, ran = stubbed(clock, tmp_path)
    for name, fn in jobs.items():
        def job(now, _fn=fn, _name=name):
            ran.append((_name, now))
            return _fn(clock, sum(j == _name for j, _ in ran))
        setattr(s, name, job)
    assert s.run_forever(until_evening=True, now_fn=clock.now, sleep=clock.sleep) == "done"
    return ran, pushes, s


def fail_until(n):
    def fn(clock, count):
        if count < n:
            raise RuntimeError("Yahoo is down")
    return fn


def test_failed_jobs_are_retried_then_reported_once(tmp_path, monkeypatch):
    ran, pushes, s = run_day(tmp_path, monkeypatch, morning_job=fail_until(2), recap_job=fail_until(99),
                             evening_job=fail_until(3), archive_job=fail_until(99))
    times = lambda job: [t.strftime("%H:%M") for j, t in ran if j == job]
    assert times("morning_job") == ["08:40", "08:45"]                      # worked on the second try
    assert times("ideas_job") == ["08:45"]                                 # waited for the list
    assert times("recap_job") == ["14:30", "14:35", "14:40"]
    assert times("evening_job") == ["15:10", "15:15", "15:20"] and times("archive_job") == times("evening_job")
    assert times("review_job") == ["15:10"]                                # what worked isn't run again
    assert [p for p in pushes if "failed" in p] == ["Scanner: the recap job failed today", "Scanner: the archive job failed today"]
    assert "scan" in [j for j, _ in ran]                                   # the rest of the day went on


def test_ideas_do_not_wait_forever_for_the_brief(tmp_path, monkeypatch):
    s, ran = stubbed(FakeClock(None), tmp_path)
    s._start = lambda fn: None                                             # a brief that never comes back
    monkeypatch.setattr(scanner.alerts, "push", lambda *a, **k: None)
    monkeypatch.setattr(scanner.agents, "enabled", lambda cfg: True)
    clock = FakeClock(dt.datetime(2026, 12, 22, 8, 25, tzinfo=CT))
    day = clock.t.date()
    s.done.add((day, "morning"))
    s.running.add((day, "brief"))
    asked = []
    s._job = lambda now, name, at, fn, background=False: asked.append((name, now.strftime("%H:%M")))

    def stop(secs):
        clock.sleep(secs)
        if clock.t.hour >= 10:
            raise KeyboardInterrupt
    try:
        s.run_forever(now_fn=clock.now, sleep=stop)
    except KeyboardInterrupt:
        pass
    assert min(t for n, t in asked if n == "ideas") == "09:10"


def test_scan_uses_the_time_after_slow_jobs(tmp_path, monkeypatch):
    ran, _, _ = run_day(tmp_path, monkeypatch, pullback_job=lambda clock, n: clock.sleep(240))
    late = [t for j, t in ran if j == "scan" and t.strftime("%H:%M") in ("08:54", "08:55")]
    assert late                                                            # not stamped with the time before the job


def test_a_job_that_crashed_the_scanner_is_given_up(tmp_path, monkeypatch):
    done = scanner.DoneToday(tmp_path / "done.txt", dt.date(2026, 12, 22))
    for i in (1, 2, 3):
        done.add((dt.date(2026, 12, 22), f"morning try {i}"))
    monkeypatch.setattr(scanner, "DoneToday", lambda path: done)
    ran, pushes, _ = run_day(tmp_path, monkeypatch)
    assert "morning_job" not in [j for j, _ in ran] and "Scanner: the morning job failed today" in pushes


def test_done_list_survives_many_threads(tmp_path):
    import threading
    day = dt.date(2026, 12, 22)
    d = scanner.DoneToday(tmp_path / "d.txt", day)
    ts = [threading.Thread(target=lambda i=i: [d.add((day, f"{i}-{k}")) for k in range(20)]) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(scanner.DoneToday(tmp_path / "d.txt", day)) == 160


def test_evening_pushes_are_not_repeated_on_a_retry(tmp_path, monkeypatch):
    s = scanner.Scanner(CFG, done_path=tmp_path / "d.txt")
    now, pushes, calls = dt.datetime(2026, 12, 22, 15, 10, tzinfo=CT), [], []
    monkeypatch.setattr(scanner.alerts, "push", lambda cfg, title, *a, **k: pushes.append(title) or True)
    monkeypatch.setattr(scanner.daily_jobs, "evening", lambda *a: [("Evening check", "x")])
    monkeypatch.setattr(s, "earnings_warnings", lambda now: [])

    def pullback(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("Yahoo is down")
        return [], ["UPS turned up"]
    monkeypatch.setattr(s, "pullback_job", pullback)
    assert not s._safe(s.evening_job, now) and s._safe(s.evening_job, now)
    assert len(pushes) == 2 and pushes[0] == "Evening check" and pushes[1].startswith("Pullback watchlist")
