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
