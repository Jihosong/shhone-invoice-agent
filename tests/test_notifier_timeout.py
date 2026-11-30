"""문자 전송 시간 제한·재시도·전송 스레드 분리 (notifier): 전송이 느리거나 멈춰도 메인 루프(tick)는 바로 돌아온다."""
import schema
import dbmigrate
import socket
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

import pytest
from loguru import logger

import notifier
from watcher import ensure_columns

CREDS = {"NCP_ACCESS_KEY": "AK", "NCP_SECRET_KEY": "SK", "NCP_SERVICE_ID": "svc",
         "SMS_FROM": "031-000-0000", "SMS_TO": "01011112222"}
MON = datetime(2026, 11, 30, 9, 0)


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t

    def add(self, **kw):
        self.t += timedelta(**kw)


class Resp:
    def __init__(self, code=202, text="{}"):
        self.status_code, self.text = code, text


@dataclass
class St:
    client: str
    supply: int
    tax: int


class Post:
    """script: 차례로 쓸 결과 (Resp 또는 예외). 다 쓰면 마지막 것을 반복. gate가 있으면 열릴 때까지 멈춤."""

    def __init__(self, *script, gate: threading.Event | None = None):
        self.script = list(script) or [Resp()]
        self.calls, self.timeouts, self.gate = [], [], gate

    def __call__(self, url, headers, json, timeout):
        self.calls.append(json["content"])
        self.timeouts.append(timeout)
        if self.gate is not None:
            self.gate.wait()
        r = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def logs():
    msgs = []
    hid = logger.add(lambda m: msgs.append((m.record["level"].name, m.record["message"])), level="DEBUG")
    yield msgs
    logger.remove(hid)


def make(post, background=False, now=MON):
    con = sqlite3.connect(":memory:", check_same_thread=True)
    schema.migrate(con)
    clock = Clock(now)
    n = notifier.Notifier({"notify": {}}, con, creds=dict(CREDS), now=clock, post=post, background=background,
                          retry_wait=0)
    return n, con, clock


def queue(con):
    return con.execute("SELECT kind, text, tries FROM notify_queue ORDER BY id").fetchall()


def log_rows(con):
    return con.execute("SELECT kind, ok, body, detail FROM sms_log ORDER BY id").fetchall()


def wait_until(fn, sec=3.0):
    end = time.monotonic() + sec
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.01)
    return False


# ---------------------------------------------------------------- 시간 제한·재시도
def test_timeout_is_connect5_read15():
    post = Post()
    n, con, _ = make(post)
    assert n.send("test", "x")
    assert post.timeouts == [(5, 15)]


def test_retry_once_on_connection_error_then_ok():
    post = Post(ConnectionError("reset"), Resp())
    n, con, _ = make(post)
    assert n.send("error", "x") is True
    assert len(post.calls) == 2
    n.save()
    (_, ok, _, detail), = log_rows(con)
    assert ok == 1 and "시도 2회" in detail


def test_retry_on_5xx_but_not_on_4xx():
    post = Post(Resp(503, "busy"), Resp(503, "busy"))
    n, con, _ = make(post)
    assert n.send("error", "x") is False and len(post.calls) == 2      # 첫 시도 + 재시도 1회만
    post4 = Post(Resp(401, "unauthorized"))
    n4, _, _ = make(post4)
    assert n4.send("error", "x") is False and len(post4.calls) == 1    # 키 오류는 다시 해도 같음


def test_real_http_read_timeout(monkeypatch):
    """응답 없는 서버 → requests 시간 제한으로 끊김 (멈추지 않음)."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    conns = []
    stop = threading.Event()

    def accept():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                conns.append(srv.accept()[0])    # 받기만 하고 답하지 않음
            except OSError:
                pass

    t = threading.Thread(target=accept, daemon=True)
    t.start()
    monkeypatch.setattr(notifier, "SENS_HOST", f"http://127.0.0.1:{srv.getsockname()[1]}")
    monkeypatch.setattr(notifier, "HTTP_TIMEOUT", (1, 1))
    try:
        con = sqlite3.connect(":memory:")
        notifier.ensure_tables(con)
        n = notifier.Notifier({}, con, creds=dict(CREDS), retry_wait=0)
        t0 = time.monotonic()
        assert n.send("error", "x") is False
        assert time.monotonic() - t0 < 6
        n.save()
        detail = con.execute("SELECT detail FROM sms_log").fetchone()[0]
        assert "Timeout" in detail and "시도 2회" in detail
    finally:
        stop.set()
        t.join(1)
        for c in conns:
            c.close()
        srv.close()


# ---------------------------------------------------------------- 실패한 묶음: 다음 묶음에 합쳐 최대 3회
def test_failed_batch_kept_and_merged_into_next():
    post = Post(ConnectionError("down"))
    n, con, clock = make(post)
    n.file_created("a.xls", [St("현진기공", 1000, 100)])
    assert queue(con) == [("file", "a.xls / 현진기공 1,100", 1)]          # 실패 → 큐에 남음
    post.script = [Resp()]
    clock.add(minutes=1)
    n.tick()
    assert queue(con)[0][2] == 1                                         # retry_at(10분) 전엔 혼자 안 감
    n.file_created("b.xls", [St("한승", 2000, 200)])                      # 새 문자가 나갈 때 합쳐서 한 통
    assert post.calls[-1] == ("[삼화AI] 알림(재전송) / 명세표 파일 2개: a.xls / 현진기공 1,100, b.xls / 한승 2,200"
                              " → 업로드·인쇄 후 작성자 AI")
    assert queue(con) == []


def test_failed_batch_retried_after_wait_alone():
    post = Post(ConnectionError("down"))
    n, con, clock = make(post)
    n.uploaded("[삼화AI] 명세표 등록: 가 1,100 — 인쇄 대기(노랑)")
    post.script = [Resp()]
    clock.add(minutes=10)
    n.tick()
    assert post.calls[-1].startswith("[삼화AI] 알림(재전송) / 명세표 등록: 가 1,100")
    assert queue(con) == []


def test_check_batch_gives_up_after_3_tries(logs):
    post = Post(ConnectionError("down"))
    n, con, clock = make(post)
    n.status_written("r1", "견적확인필요", "선기산업", "Ø160")
    for _ in range(3):
        clock.add(minutes=10)
        n.tick()
    assert queue(con) == []                                               # 3번째 실패 → 버림
    assert len(post.calls) == 3 * notifier.HTTP_TRIES
    assert any(lv == "WARNING" and "3회 전송 실패 → 버림" in m for lv, m in logs)
    clock.add(minutes=30)
    n.tick()
    assert len(post.calls) == 3 * notifier.HTTP_TRIES                     # 더는 안 보냄


def test_missing_creds_not_retried():
    n, con, _ = make(Post())
    n.creds["SMS_TO"] = ""
    n.file_created("a.xls", [])
    assert queue(con) == []          # 미설정은 다시 해도 같음 → 큐에서 뺌 (sms_log에 남음)


def test_queue_migration_adds_columns(tmp_path):
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE notify_queue(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, kind TEXT, ref TEXT,"
                " status TEXT, text TEXT)")
    con.execute("INSERT INTO notify_queue(at, kind, ref, status, text) VALUES('2026-11-29T12:55:00','file','x','','x')")
    con.commit()
    with pytest.raises(dbmigrate.SchemaNotReady):   # 런타임(Notifier)은 확인만 — 마이그레이션 안 함
        notifier.Notifier({}, con, creds=dict(CREDS))
    schema.migrate(con)                              # 시작 때 한 번
    notifier.Notifier({}, con, creds=dict(CREDS))
    cols = {r[1] for r in con.execute("PRAGMA table_info(notify_queue)")}
    assert {"tries", "retry_at"} <= cols
    assert con.execute("SELECT COALESCE(tries,0) FROM notify_queue").fetchone()[0] == 0


# ---------------------------------------------------------------- 전송 스레드: 메인 루프 안 막힘
def test_background_send_does_not_block_tick():
    gate = threading.Event()
    post = Post(Resp(), gate=gate)
    n, con, clock = make(post, background=True)
    t0 = time.monotonic()
    n.file_created("a.xls", [St("가", 1000, 100)])     # 전송은 스레드에서 멈춰 있음
    n.tick()
    assert time.monotonic() - t0 < 0.5
    assert wait_until(lambda: post.calls)
    assert queue(con) == [("file", "a.xls / 가 1,100", 0)]   # 결과 전 → 큐에 그대로, 다시 보내지 않음
    n.tick()
    assert len(post.calls) == 1
    gate.set()
    assert wait_until(lambda: n._results.qsize() == 1)
    n.tick()                                              # 다음 tick에 결과 반영
    assert queue(con) == []
    assert [(k, ok) for k, ok, _, _ in log_rows(con)] == [("file", 1)]
    n.close()


def test_background_error_and_summary_do_not_block():
    gate = threading.Event()
    post = Post(Resp(), gate=gate)
    n, con, clock = make(post, background=True)
    t0 = time.monotonic()
    n.error("시트 읽기 실패")
    n.error("또 실패")
    assert time.monotonic() - t0 < 0.5
    gate.set()
    n.close(wait=3)
    assert [b for _, ok, b, _ in log_rows(con) if ok] == ["[삼화AI] 오류: 시트 읽기 실패", "[삼화AI] 오류: 또 실패"]


def test_background_failure_requeues_with_tries():
    post = Post(ConnectionError("down"))
    n, con, clock = make(post, background=True)
    n.file_created("a.xls", [])
    assert wait_until(lambda: n._results.qsize() == 1)
    n.tick()
    assert queue(con) == [("file", "a.xls", 1)]


def test_stuck_sender_abandoned_and_new_thread_used(monkeypatch, logs):
    monkeypatch.setattr(notifier, "STUCK_SEC", 0.2)
    gate = threading.Event()                    # 첫 통은 영영 안 끝남
    stuck = Post(Resp(), gate=gate)
    n, con, clock = make(stuck, background=True)
    n.file_created("a.xls", [])
    assert wait_until(lambda: stuck.calls)
    time.sleep(0.3)
    good = Post(Resp())
    n._post = good
    t0 = time.monotonic()
    n.tick()                                    # 무응답 → 실패 처리 (tries 1), 메인은 바로 돌아옴
    assert time.monotonic() - t0 < 0.5
    assert queue(con) == [("file", "a.xls", 1)]
    assert any("무응답" in m for _, m in logs)
    n.file_created("b.xls", [])                 # 새 스레드가 보냄 (a는 합쳐서)
    assert wait_until(lambda: good.calls)
    n.close(wait=3)
    assert good.calls == ["[삼화AI] 알림(재전송) / 명세표 파일 2개: a.xls, b.xls → 업로드·인쇄 후 작성자 AI"]
    assert queue(con) == []
    gate.set()                                  # 버려진 스레드의 늦은 결과는 무시
    time.sleep(0.1)
    n.tick()
    assert sum(1 for _, ok, _, _ in log_rows(con) if ok) == 1


def test_module_close_without_setup_is_noop():
    notifier.reset()
    notifier.close()
