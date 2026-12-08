"""보류-미등록 행 → 바퀴 끝 거래처 sync 자동 (unreg_sync.py): 30분 1회, 잠금 규칙, 새 거래처면 다음 바퀴 보통 견적."""
from tests.test_post_quote_change import P, S
from tests.test_unreg_quote import NEW, register, unreg_rig
from tests.test_watcher_settle import age_all
from watcher import ST_QUOTED, ST_UNREG

import unreg_sync


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Lock:
    def __init__(self, free=True, log=None):
        self.free, self.log = free, log if log is not None else []

    def try_acquire(self):
        self.log.append("acquire")
        return self.free

    def release(self):
        self.log.append("release")


def snaps(*statuses):
    return {"t": {"label": "임가공", "rows": [{"rownum": i + 2, "status": s} for i, s in enumerate(statuses)]}}


def make(runner=None, free=True, log=None):
    clock = Clock()
    calls = []

    def run():
        calls.append(clock.t)
        return (runner or (lambda: (0, ["거래처 목록 …"])))()
    u = unreg_sync.UnregSync(runner=run, lock_factory=lambda: Lock(free, log), clock=clock, headless=False)
    return u, clock, calls


def test_runs_only_when_unregistered_row_present():
    u, _, calls = make()
    assert u.maybe_run(snaps("견적완료", "확정")) == "none" and calls == []
    assert u.maybe_run({}) == "none"
    assert u.maybe_run(snaps("견적완료", ST_UNREG)) == "ok" and len(calls) == 1


def test_at_most_once_per_30_minutes_even_if_still_unregistered():
    u, clock, calls = make()
    assert u.maybe_run(snaps(ST_UNREG)) == "ok"
    clock.t += 29 * 60
    assert u.maybe_run(snaps(ST_UNREG)) == "wait" and len(calls) == 1      # sync 뒤에도 미등록 → 30분 안엔 안 돌림
    clock.t += 61
    assert u.maybe_run(snaps(ST_UNREG)) == "ok" and len(calls) == 2


def test_lock_busy_skips_without_counting_and_lock_released_after_run():
    log = []
    u, clock, calls = make(free=False, log=log)
    assert u.maybe_run(snaps(ST_UNREG)) == "busy" and calls == [] and u.last_run is None
    u2, _, calls2 = make(log=log)
    assert u2.maybe_run(snaps(ST_UNREG)) == "ok" and log[-2:] == ["acquire", "release"]


def test_failure_and_exception_never_raise_and_wait_30_minutes():
    u, clock, calls = make(runner=lambda: (1, ["실패"]))
    assert u.maybe_run(snaps(ST_UNREG)) == "fail"
    assert u.maybe_run(snaps(ST_UNREG)) == "wait"
    u2, _, _ = make(runner=lambda: (_ for _ in ()).throw(RuntimeError("크롬")))
    assert u2.maybe_run(snaps(ST_UNREG)) == "fail" and u2.last_run is not None


def test_new_client_from_sync_is_quoted_normally_next_cycle():
    rig = unreg_rig("6.5")
    rig.cycle()
    age_all(rig.w)
    rig.cycle()
    assert rig.row()[S] == ST_UNREG
    u, _, calls = make(runner=lambda: (register(rig, NEW), (0, ["신규 1곳"]))[1])   # sync 가 clients 에 넣음
    assert u.maybe_run(rig.w.snapshots) == "ok" and len(calls) == 1
    rig.cycle()
    assert (rig.row()[S], rig.row()[P]) == (ST_QUOTED, "65000")
    assert u.maybe_run(rig.w.snapshots) == "none"


def test_still_unregistered_after_sync_stays_on_hold():
    rig = unreg_rig("6.5")
    rig.cycle()
    age_all(rig.w)
    rig.cycle()
    u, _, calls = make()                                   # sync 했지만 그 거래처는 경리나라에도 없음
    assert u.maybe_run(rig.w.snapshots) == "ok"
    rig.cycle()
    assert rig.row()[S] == ST_UNREG and u.maybe_run(rig.w.snapshots) == "wait" and len(calls) == 1
