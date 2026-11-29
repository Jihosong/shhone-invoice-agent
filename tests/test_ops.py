"""ops.py: 실행 잠금(이중 실행 방지·죽은 PID·PID 재사용), 중지 요청, 로그 회전, 재시작 반복 감지, agent.py run 연결."""
import argparse
import os
import subprocess
import sys
from datetime import date, datetime, timedelta

import pytest

import ops


class Procs:
    """가짜 프로세스 표: pid → 생성 시각 (없으면 죽은 프로세스)."""

    def __init__(self, **alive):
        self.alive = {int(k[1:]): v for k, v in alive.items()}

    def __call__(self, pid):
        return self.alive.get(pid)


def sleeper():
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])


# ---------------------------------------------------------------- 잠금
def test_lock_acquire_writes_pid_and_release_deletes(tmp_path):
    path = tmp_path / "agent.lock"
    lock = ops.RunLock(path, pid=100, probe=Procs(p100=111))
    lock.acquire()
    assert ops.read_lock(path) == (100, 111)
    assert path.read_text().splitlines()[0] == "100"
    lock.release()
    assert not path.exists()


def test_lock_held_by_live_pid_refuses(tmp_path):
    path = tmp_path / "agent.lock"
    procs = Procs(p100=111, p200=222)
    ops.RunLock(path, pid=100, probe=procs).acquire()
    with pytest.raises(ops.AlreadyRunning) as e:
        ops.RunLock(path, pid=200, probe=procs).acquire()
    assert e.value.pid == 100 and str(e.value) == "이미 실행 중(PID 100)"
    assert ops.read_lock(path) == (100, 111)       # 남의 잠금은 그대로


def test_lock_dead_pid_overwritten(tmp_path):
    path = tmp_path / "agent.lock"
    path.write_text("100\n111\n")
    ops.RunLock(path, pid=200, probe=Procs(p200=222)).acquire()   # 100은 죽음
    assert ops.read_lock(path) == (200, 222)


def test_lock_reused_pid_treated_dead(tmp_path):
    """같은 PID가 다른 프로세스(생성 시각 다름)에 재사용 → 죽은 잠금."""
    path = tmp_path / "agent.lock"
    path.write_text("100\n111\n")
    ops.RunLock(path, pid=200, probe=Procs(p100=999, p200=222)).acquire()
    assert ops.read_lock(path) == (200, 222)


def test_lock_garbage_file_overwritten(tmp_path):
    path = tmp_path / "agent.lock"
    path.write_text("not a pid")
    ops.RunLock(path, pid=200, probe=Procs(p200=1)).acquire()
    assert ops.read_lock(path)[0] == 200


def test_release_leaves_others_lock(tmp_path):
    path = tmp_path / "agent.lock"
    lock = ops.RunLock(path, pid=100, probe=Procs(p100=1))
    lock.acquire()
    path.write_text("300\n3\n")                    # 누가 덮어씀
    lock.release()
    assert path.exists()


def test_real_process_probe():
    me = ops.process_create_time(os.getpid())
    assert me is not None
    assert ops.pid_alive(os.getpid(), me)
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    assert not ops.pid_alive(p.pid)


def test_real_lock_blocks_second_process(tmp_path):
    """실제 프로세스가 쥔 잠금 → AlreadyRunning, 그 프로세스가 죽으면 덮어씀."""
    path = tmp_path / "agent.lock"
    holder = sleeper()
    try:
        path.write_text(f"{holder.pid}\n{ops.process_create_time(holder.pid)}\n")
        with pytest.raises(ops.AlreadyRunning):
            ops.RunLock(path).acquire()
    finally:
        holder.kill()
        holder.wait()
    lock = ops.RunLock(path)
    lock.acquire()
    assert ops.read_lock(path)[0] == os.getpid()
    lock.release()


# ---------------------------------------------------------------- 중지 요청
def test_wait_or_stop(tmp_path):
    stop = tmp_path / "agent.stop"
    t = [0.0]

    def sleep(s):
        t[0] += s
        if t[0] >= 2:
            stop.write_text("x")

    assert ops.wait_or_stop(10, stop, step=0.5, sleep=sleep, clock=lambda: t[0]) is True
    assert t[0] == 2.0
    stop.unlink()
    t[0] = 0.0
    assert ops.wait_or_stop(1, stop, step=0.5, sleep=lambda s: t.__setitem__(0, t[0] + s),
                            clock=lambda: t[0]) is False
    stop.write_text("x")
    assert ops.wait_or_stop(-5, stop) is True       # 시간 지났어도 한 번은 확인
    ops.clear_stop(stop)
    assert not stop.exists()
    ops.clear_stop(stop)                            # 없어도 오류 없음


# ---------------------------------------------------------------- 로그 회전
def test_rotate_over_limit(tmp_path):
    log = tmp_path / "run_stdout.log"
    log.write_bytes(b"a" * 101)
    (tmp_path / "run_stdout.log.1").write_bytes(b"old")
    assert ops.rotate(log, 100) is True
    assert not log.exists()
    assert (tmp_path / "run_stdout.log.1").read_bytes() == b"a" * 101   # 기존 .1 덮어씀


def test_rotate_under_limit_or_missing(tmp_path):
    log = tmp_path / "run_stdout.log"
    assert ops.rotate(log, 100) is False            # 없음
    log.write_bytes(b"a" * 100)
    assert ops.rotate(log, 100) is False            # 딱 한도는 그대로
    assert log.exists() and not (tmp_path / "run_stdout.log.1").exists()


def test_rotate_cli(tmp_path):
    log = tmp_path / "x.log"
    log.write_bytes(b"a" * 20)
    assert ops.main(["rotate", str(log), "10"]) == 0
    assert (tmp_path / "x.log.1").exists()


def test_rotate_default_is_10mb():
    assert ops.ROTATE_BYTES == 10 * 1024 * 1024


# ---------------------------------------------------------------- 재시작 반복 감지
T0 = datetime(2026, 11, 30, 9, 0)


def test_restart_storm_alerts_once(tmp_path):
    path = tmp_path / "restarts.json"
    assert ops.record_start(path, T0) is None
    assert ops.record_start(path, T0 + timedelta(minutes=1)) is None
    assert not ops.storm_alerted(path)
    assert ops.record_start(path, T0 + timedelta(minutes=2)) == 3      # 10분 안 3회 → 알림
    assert ops.storm_alerted(path)
    for m in range(3, 30):                                              # 계속 반복돼도 다시 안 보냄
        assert ops.record_start(path, T0 + timedelta(minutes=m)) is None
    assert ops.storm_alerted(path)


def test_restart_spread_out_no_alert(tmp_path):
    path = tmp_path / "restarts.json"
    for i in range(6):                                                  # 6분 간격 → 10분 안 2회뿐
        assert ops.record_start(path, T0 + timedelta(minutes=6 * i)) is None


def test_restart_storm_rearms_after_stable(tmp_path):
    path = tmp_path / "restarts.json"
    for m in range(3):
        ops.record_start(path, T0 + timedelta(minutes=m))
    assert ops.storm_alerted(path)
    t1 = T0 + timedelta(hours=2)                                        # 한참 안정적으로 돈 뒤 재시작
    assert ops.record_start(path, t1) is None
    assert not ops.storm_alerted(path)                                  # 반복 끝 → 다시 알릴 준비
    assert ops.record_start(path, t1 + timedelta(minutes=1)) is None
    assert ops.record_start(path, t1 + timedelta(minutes=2)) == 3


def test_restart_file_corrupt_tolerated(tmp_path):
    path = tmp_path / "restarts.json"
    path.write_text("{garbage")
    assert ops.record_start(path, T0) is None


# ---------------------------------------------------------------- status 보조
def test_last_line_and_outbox(tmp_path):
    log = tmp_path / "agent.log"
    log.write_text("a\nb | 마지막\n\n", encoding="utf-8")
    assert ops.last_line(log) == "b | 마지막"
    assert ops.last_line(tmp_path / "none.log") == ""
    for n in ("20261130_0912.xls", "20261130_1400.xls", "20261129_0900.xls"):
        (tmp_path / n).write_text("x")
    assert ops.outbox_today(tmp_path, date(2026, 11, 30)) == 2


# ---------------------------------------------------------------- agent.py run 연결
@pytest.fixture
def run_env(tmp_path, monkeypatch):
    import agent
    import notifier

    monkeypatch.setattr(ops, "LOCK_PATH", tmp_path / "agent.lock")
    monkeypatch.setattr(ops, "STOP_PATH", tmp_path / "agent.stop")
    monkeypatch.setattr(ops, "RESTARTS_PATH", tmp_path / "restarts.json")
    monkeypatch.setattr(agent, "_file_log", lambda: None)
    alerts, fatals = [], []
    monkeypatch.setattr(notifier, "alert", lambda msg, cfg=None: alerts.append(msg))
    monkeypatch.setattr(notifier, "fatal", lambda reason, cfg=None: fatals.append(reason))
    monkeypatch.setattr(notifier, "tick", lambda summary=True: None)
    return agent, tmp_path, alerts, fatals


def args(**kw):
    return argparse.Namespace(**{"dry_run": False, "once": True, **kw})


def test_run_refuses_when_already_running(run_env, monkeypatch, capsys):
    agent, tmp, alerts, fatals = run_env
    holder = sleeper()
    try:
        (tmp / "agent.lock").write_text(f"{holder.pid}\n{ops.process_create_time(holder.pid)}\n")
        monkeypatch.setattr(agent, "_run_loop", lambda a: pytest.fail("루프가 돌면 안 됨"))
        with pytest.raises(SystemExit) as e:
            agent.cmd_run(args())
        assert e.value.code == 2
        assert f"이미 실행 중(PID {holder.pid})" in capsys.readouterr().out
        assert fatals == [] and alerts == []
        assert not (tmp / "restarts.json").exists()   # 거절된 시작은 재시작으로 안 셈
        assert (tmp / "agent.lock").exists()          # 남의 잠금 그대로
    finally:
        holder.kill()
        holder.wait()


def test_run_releases_lock_on_exit_crash_and_ctrl_c(run_env, monkeypatch):
    agent, tmp, alerts, fatals = run_env
    seen = []
    monkeypatch.setattr(agent, "_run_loop", lambda a: seen.append(ops.read_lock()[0]))
    agent.cmd_run(args())
    assert seen == [os.getpid()] and not (tmp / "agent.lock").exists()

    def boom(a):
        raise RuntimeError("터짐")

    monkeypatch.setattr(agent, "_run_loop", boom)
    with pytest.raises(RuntimeError):
        agent.cmd_run(args())
    assert not (tmp / "agent.lock").exists()
    assert fatals == ["RuntimeError: 터짐"]

    def ctrl_c(a):
        raise KeyboardInterrupt

    monkeypatch.setattr(agent, "_run_loop", ctrl_c)
    with pytest.raises(KeyboardInterrupt):
        agent.cmd_run(args())
    assert not (tmp / "agent.lock").exists()
    assert len(fatals) == 1                           # Ctrl+C는 문자 없음


def test_run_restart_storm_one_alert_and_mutes_fatal(run_env, monkeypatch):
    agent, tmp, alerts, fatals = run_env

    def boom(a):
        raise RuntimeError("시트 연결 실패")

    monkeypatch.setattr(agent, "_run_loop", boom)
    for _ in range(5):
        with pytest.raises(RuntimeError):
            agent.cmd_run(args())
    assert len(alerts) == 1 and "10분 안에 3회 재시작" in alerts[0]
    assert len(fatals) == 2                           # 반복 감지 전 2번만, 그 뒤 종료 문자 생략


def test_run_dry_run_not_counted(run_env, monkeypatch):
    agent, tmp, alerts, fatals = run_env
    monkeypatch.setattr(agent, "_run_loop", lambda a: None)
    for _ in range(4):
        agent.cmd_run(args(dry_run=True))
    assert alerts == [] and not (tmp / "restarts.json").exists()


def test_run_start_log_has_pid_and_version(run_env, monkeypatch):
    from loguru import logger

    agent, tmp, alerts, fatals = run_env
    msgs = []
    hid = logger.add(lambda m: msgs.append(m.record["message"]), level="INFO")
    try:
        monkeypatch.setattr(agent, "_run_loop", lambda a: None)
        agent.cmd_run(args())
    finally:
        logger.remove(hid)
    ver = ops.git_version()
    assert f"에이전트 시작 (PID {os.getpid()}, 버전 {ver})" in msgs
    assert len(ver) == 7 or ver == "unknown"


def test_run_stops_on_stop_file(run_env, monkeypatch):
    """data/agent.stop → 루프가 정상 종료하고 잠금·중지 파일 정리."""
    agent, tmp, alerts, fatals = run_env

    class W:
        snapshots = {}

        class api:
            @staticmethod
            def report():
                pass

    class Iss:
        def run_once(self, snaps, bundle):
            ops.request_stop()                        # 첫 바퀴 뒤 stop 요청

    cfg = {"common": {"poll_interval_sec": 15}, "issue": {}}
    monkeypatch.setattr(agent, "_pipeline", lambda dry: (cfg, W(), None, Iss()))
    monkeypatch.setattr(agent, "_guarded", lambda fn: None)
    agent.cmd_run(args(once=False))
    assert not (tmp / "agent.lock").exists() and not (tmp / "agent.stop").exists()
    assert fatals == []
