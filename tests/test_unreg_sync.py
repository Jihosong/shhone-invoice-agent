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


def make_slow(results, sent=None):
    """results: sync마다 낼 출력 줄 (순서대로, 끝나면 마지막 것 반복)."""
    clock = Clock()
    calls, sent = [], sent if sent is not None else []

    def run():
        calls.append(clock.t)
        return 0, [results[min(len(calls), len(results)) - 1]]
    u = unreg_sync.UnregSync(runner=run, lock_factory=lambda: Lock(), clock=clock, headless=False, alert=sent.append)
    return u, clock, calls, sent


def rows(*specs):
    """specs: (row_id, rownum, 거래처표기)."""
    return {"t": {"label": "임가공", "rows": [{"rownum": n, "row_id": rid, "status": ST_UNREG, "client_text": c}
                                            for rid, n, c in specs]}}


ZERO = "거래처 목록 120줄: 신규 0곳, 주소 새로 0곳·전화 새로 0곳"


def test_two_zero_syncs_slow_to_2_hours_and_one_sms():
    u, clock, calls, sent = make_slow([ZERO])
    s = rows(("a1", 12, "신규정밀"))
    assert u.maybe_run(s) == "ok" and sent == []                 # 1회째 0곳
    clock.t += 30 * 60
    assert u.maybe_run(s) == "ok" and len(calls) == 2            # 2회째 0곳 → 2시간·문자
    assert sent == ["임가공 12행 신규정밀 경리나라 미등록 또는 이름 불일치 — 등록하거나 alias 추가"]
    clock.t += 30 * 60
    assert u.maybe_run(s) == "wait"
    clock.t += 89 * 60
    assert u.maybe_run(s) == "wait" and len(calls) == 2
    clock.t += 61
    assert u.maybe_run(s) == "ok" and len(calls) == 3 and len(sent) == 1   # 2시간 뒤 다시, 문자는 한 번만


def test_new_unreg_row_returns_to_30_minutes_and_sms_only_new_rows():
    u, clock, calls, sent = make_slow([ZERO])
    one = rows(("a1", 12, "신규정밀"))
    u.maybe_run(one)
    clock.t += 30 * 60
    u.maybe_run(one)
    assert u.slow and len(sent) == 1
    two = rows(("a1", 12, "신규정밀"), ("b2", 20, "대한상사"))
    clock.t += 30 * 60
    assert u.maybe_run(two) == "ok" and not u.slow and len(sent) == 1   # 새 행 → 30분, 연속 횟수 처음부터
    clock.t += 30 * 60
    assert u.maybe_run(two) == "ok" and u.slow
    assert sent[1] == "임가공 20행 대한상사 경리나라 미등록 또는 이름 불일치 — 등록하거나 alias 추가"


def test_nonzero_or_unreadable_result_does_not_count():
    u, clock, calls, sent = make_slow([ZERO, "거래처 목록 121줄: 신규 1곳, 주소 새로 0곳", ZERO, "???", ZERO])
    s = rows(("a1", 12, "신규정밀"), ("a2", 13, "신규정밀"))
    for _ in range(4):                                             # 0 → 1(끊김) → 0 → 못 읽음(그대로)
        assert u.maybe_run(s) == "ok"
        clock.t += 30 * 60
    assert not u.slow and sent == []
    assert u.maybe_run(s) == "ok" and u.slow                       # 0 (연속 2회)
    assert sent == ["임가공 12·13행 신규정밀 경리나라 미등록 또는 이름 불일치 — 등록하거나 alias 추가"]


def test_failed_sync_not_counted_and_rows_gone_resets():
    u, clock, calls, sent = make_slow([ZERO])
    s = rows(("a1", 12, "신규정밀"))
    u.maybe_run(s)
    clock.t += 30 * 60
    u.runner = lambda: (1, ["실패"])
    assert u.maybe_run(s) == "fail" and u.zero_streak == 1 and not u.slow
    assert u.maybe_run({}) == "none" and u.zero_streak == 0


def test_unreg_alert_sms_follows_quiet_hours(tmp_path):
    from datetime import datetime

    from tests.test_notifier import make as make_notifier
    n, con, clock, post = make_notifier(tmp_path, now=datetime(2026, 12, 10, 14, 0))
    n.unreg_alert("임가공 12행 신규정밀 경리나라 미등록 또는 이름 불일치 — 등록하거나 alias 추가")
    assert len(post.calls) == 1 and "임가공 12행 신규정밀" in post.bodies[0]
    n2, _, clock2, post2 = make_notifier(tmp_path, now=datetime(2026, 12, 10, 20, 0))   # 조용 시간 → 이월
    n2.unreg_alert("임가공 5행 대한 경리나라 미등록 또는 이름 불일치 — 등록하거나 alias 추가")
    assert not post2.calls
    clock2.t = datetime(2026, 12, 11, 7, 40)
    n2.tick(summary=False)
    assert len(post2.calls) == 1 and "임가공 5행 대한" in post2.bodies[0]
