"""경리나라 사용 잠금 data/gyeongri.lock — 에이전트 발행 바퀴와 CLI(gyeongri …·outbox archive)가 동시에 못 쓰게."""
import argparse
import json
import os

import pytest

import agent
from gyeongri import lock
from gyeongri.lock import GyeongriLock, cli_acquire
from issuer import web_mode
from tests import test_issuer as ti
from tests.test_issuer_web_mode import FakeUploader, WebRig, auto

OTHER = 999999


def alive_probe(pids):
    return lambda pid: 1 if pid in pids else None


def hold_other(owner="cli gyeongri upload", pid=OTHER):
    lock.LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock.LOCK_PATH.write_text(json.dumps({"pid": pid, "created": 1, "owner": owner, "at": "2026-11-30T17:00:00"}),
                              encoding="utf-8")


def test_acquire_release_and_reentrant():
    a = GyeongriLock("agent")
    assert a.try_acquire() and lock.read()["owner"] == "agent" and lock.read()["pid"] == os.getpid()
    b = GyeongriLock("agent")          # 같은 프로세스 겹쳐 잡기 → 통과, 풀어도 파일은 남김
    assert b.try_acquire() and b.nested
    b.release()
    assert lock.LOCK_PATH.exists()
    a.release()
    assert not lock.LOCK_PATH.exists()


def test_other_live_process_blocks_dead_one_is_stale():
    hold_other()
    live = GyeongriLock("agent", probe=alive_probe({OTHER, os.getpid()}))
    assert not live.try_acquire() and live.holder()["owner"] == "cli gyeongri upload"
    dead = GyeongriLock("agent", probe=alive_probe({os.getpid()}))   # OTHER 는 죽음 → 묵은 잠금 덮어씀
    assert dead.try_acquire() and lock.read()["owner"] == "agent"
    dead.release()


def test_cli_waits_then_gives_up_after_3min(monkeypatch):
    hold_other("agent")
    monkeypatch.setattr(lock.ops, "pid_alive", lambda pid, created=None, probe=None: True)
    t = [0.0]
    out = []
    got = cli_acquire("cli gyeongri print", out=out.append, sleep=lambda s: t.__setitem__(0, t[0] + s),
                      clock=lambda: t[0])
    assert got is None
    assert out[0] == "에이전트가 경리나라 작업 중 — 10초 뒤 다시" and len(out) == 19   # 18번 기다림 + 포기
    assert "180초 기다렸지만 안 풀림" in out[-1]


def test_cli_gets_lock_when_agent_releases(monkeypatch):
    hold_other("agent")
    monkeypatch.setattr(lock.ops, "pid_alive", lambda pid, created=None, probe=None: True)
    out = []

    def sleep(s):
        lock.LOCK_PATH.unlink()          # 그사이 에이전트가 바퀴를 끝냄

    got = cli_acquire("cli gyeongri print", out=out.append, sleep=sleep, clock=lambda: 0.0)
    assert got is not None and got.held and lock.read()["owner"] == "cli gyeongri print"
    assert out == ["에이전트가 경리나라 작업 중 — 10초 뒤 다시"]
    got.release()


# ---------------------------------------------------------------- 에이전트: CLI가 잡고 있으면 그 바퀴 발행 건너뜀
def test_agent_skips_round_while_cli_holds_then_publishes(tmp_path, monkeypatch):
    rig = WebRig(ti.A_ROWS, tmp_path).quoted().finish()
    hold_other()
    monkeypatch.setattr(lock.ops, "pid_alive", lambda pid, created=None, probe=None: pid == OTHER)
    assert rig.cycle(bundle=True, out=tmp_path) is None
    assert rig.iss.lock_skipped and FakeUploader.calls == [] and not list(tmp_path.glob("*.xls"))
    assert rig.db("SELECT COUNT(*) FROM issue_files") == [(0,)]
    lock.LOCK_PATH.unlink()               # CLI 끝
    path = rig.cycle(bundle=True, out=tmp_path)
    assert not rig.iss.lock_skipped and FakeUploader.calls == [path.name] and auto(rig, path.name)[0] == "성공"
    assert not lock.LOCK_PATH.exists()     # 바퀴 끝에 에이전트가 풀었음


def test_agent_holds_lock_during_upload(tmp_path):
    seen = []

    class Peek(FakeUploader):
        def upload(self, path, known_nos=()):
            seen.append(lock.read())
            return super().upload(path, known_nos)

    rig = WebRig(ti.A_ROWS, tmp_path, uploader=Peek()).quoted().finish()
    rig.cycle(bundle=True, out=tmp_path)
    assert seen and seen[0]["owner"] == "agent" and seen[0]["pid"] == os.getpid()
    assert not lock.LOCK_PATH.exists()


def test_count_print_waiting_skips_when_locked(monkeypatch):
    monkeypatch.setattr("gyeongri.web.headless_session", lambda: False)
    hold_other()
    monkeypatch.setattr(lock.ops, "pid_alive", lambda pid, created=None, probe=None: pid == OTHER)
    assert web_mode.count_print_waiting({}) is None


# ---------------------------------------------------------------- CLI 명령 감싸기
@pytest.mark.parametrize("argv, owner", [
    (["gyeongri", "upload", "a.xls"], "cli gyeongri upload"),
    (["gyeongri", "print", "1"], "cli gyeongri print"),
    (["gyeongri", "print-pending"], "cli gyeongri print-pending"),
    (["gyeongri", "login-test"], "cli gyeongri login-test"),
    (["outbox", "archive", "x.xls"], "cli outbox archive"),
    (["outbox"], None), (["gyeongri", "stamp-sample"], None), (["blocks"], None),
])
def test_lock_owner_for_commands(argv, owner):
    ns = argparse.Namespace(command=argv[0])
    if argv[0] == "gyeongri":
        ns.gyeongri_cmd = argv[1]
    if argv[0] == "outbox":
        ns.action, ns.files = (argv[1], argv[2:]) if len(argv) > 1 else (None, [])
    assert agent.gyeongri_lock_owner(ns) == owner


def test_cli_wrapper_exits_4_when_lock_not_obtained(monkeypatch):
    monkeypatch.setattr("gyeongri.web.headless_session", lambda: False)
    ran = []
    ns = argparse.Namespace(command="gyeongri", gyeongri_cmd="upload", func=lambda a: ran.append(1))
    with pytest.raises(SystemExit) as e:
        agent.run_with_gyeongri_lock(ns, acquire=lambda owner: None)
    assert e.value.code == 4 and ran == []
    ns.func = lambda a: ran.append(lock.read()["owner"])
    agent.run_with_gyeongri_lock(ns, acquire=lambda o: cli_acquire(o, out=print))
    assert ran == ["cli gyeongri upload"] and not lock.LOCK_PATH.exists()   # 실행 중 잠금, 끝나면 풂
