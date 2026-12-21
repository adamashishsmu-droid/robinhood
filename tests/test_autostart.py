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


def stubbed(clock):
    s = scanner.Scanner(CFG)
    ran = []
    for job in ("scan", "morning_job", "pullback_job", "monitor_job", "evening_job"):
        setattr(s, job, lambda now, *a, _j=job, **k: ran.append((_j, now)))
    return s, ran


def test_until_evening_stops_after_evening_check(monkeypatch):
    monkeypatch.setattr(scanner.alerts, "push", lambda *a, **k: None)
    clock = FakeClock(dt.datetime(2026, 12, 22, 8, 25, tzinfo=CT))
    s, ran = stubbed(clock)
    assert s.run_forever(until_evening=True, now_fn=clock.now, sleep=clock.sleep) == "done"
    names = [j for j, _ in ran]
    assert "morning_job" in names and names[-1] == "evening_job"
    assert "scan" in names and "monitor_job" in names
    assert clock.t < dt.datetime(2026, 12, 22, 15, 20, tzinfo=CT)


def test_until_evening_exits_on_closed_day():
    clock = FakeClock(dt.datetime(2026, 12, 25, 8, 35, tzinfo=CT))   # Christmas
    s, ran = stubbed(clock)
    assert s.run_forever(until_evening=True, now_fn=clock.now, sleep=clock.sleep) == "closed"
    assert ran == []


def test_late_start_still_stops():
    clock = FakeClock(dt.datetime(2026, 12, 22, 19, 0, tzinfo=CT))
    s, ran = stubbed(clock)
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
