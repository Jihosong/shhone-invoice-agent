"""문자 알림 (notifier.py): 서명, SMS/LMS, 10분 묶음·중복 억제, 일일 한도, 조용 시간 이월, 요약 문구, 미설정 미전송."""
import schema
import base64
import hashlib
import hmac
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import pytest
from loguru import logger

import notifier
from watcher import SheetWriter, ensure_columns

CREDS = {"NCP_ACCESS_KEY": "AK", "NCP_SECRET_KEY": "SK", "NCP_SERVICE_ID": "ncp:sms:kr:1:svc",
         "SMS_FROM": "031-000-0000", "SMS_TO": "010-1111-2222, 01033334444"}
MON = datetime(2026, 11, 30, 9, 0)  # 월요일


class Clock:
    def __init__(self, t: datetime):
        self.t = t

    def __call__(self):
        return self.t

    def add(self, **kw):
        self.t += timedelta(**kw)


class Resp:
    def __init__(self, code=202, text='{"statusCode":"202"}'):
        self.status_code, self.text = code, text


class Post:
    def __init__(self, resp=None, exc=None):
        self.calls, self.resp, self.exc = [], resp or Resp(), exc

    def __call__(self, url, headers, json, timeout):
        self.calls.append({"url": url, "headers": headers, "json": json})
        if self.exc:
            raise self.exc
        return self.resp

    @property
    def bodies(self):
        return [c["json"]["content"] for c in self.calls]


@dataclass
class St:
    client: str
    supply: int
    tax: int


@pytest.fixture
def logs():
    msgs = []
    hid = logger.add(lambda m: msgs.append((m.record["level"].name, m.record["message"])), level="DEBUG")
    yield msgs
    logger.remove(hid)


def make(tmp_path, now=MON, creds=CREDS, post=None, rows=True, **opts):
    con = sqlite3.connect(":memory:")
    if rows:
        schema.migrate(con)
    clock = Clock(now)
    post = post or Post()
    n = notifier.Notifier({"notify": opts}, con, creds=dict(creds), now=clock, post=post, log_dir=tmp_path)
    return n, con, clock, post


def sms_log(con):
    return con.execute("SELECT kind, ok, n_to, type, body, detail FROM sms_log ORDER BY id").fetchall()


# ---------------------------------------------------------------- 서명·형식
def test_signature_matches_spec():
    msg = "POST /sms/v2/services/svc/messages\n1700000000000\nAK"
    want = base64.b64encode(hmac.new(b"SK", msg.encode(), hashlib.sha256).digest()).decode()
    assert notifier.make_signature("POST", "/sms/v2/services/svc/messages", "1700000000000", "AK", "SK") == want


def test_request_headers_and_payload(tmp_path):
    n, con, _, post = make(tmp_path)
    assert n.send("test", "안녕")
    c = post.calls[0]
    path = "/sms/v2/services/ncp:sms:kr:1:svc/messages"
    assert c["url"] == "https://sens.apigw.ntruss.com" + path
    h = c["headers"]
    assert h["x-ncp-iam-access-key"] == "AK"
    assert h["x-ncp-apigw-signature-v2"] == notifier.make_signature("POST", path, h["x-ncp-apigw-timestamp"], "AK", "SK")
    j = c["json"]
    assert j["type"] == "SMS" and "subject" not in j and j["from"] == "0310000000"
    assert j["messages"] == [{"to": "01011112222"}, {"to": "01033334444"}]
    assert j["content"] == "[삼화AI] 안녕"


def test_sms_lms_auto_select(tmp_path):
    short = "가" * 36            # [삼화AI](8) + 공백 + 72 = 81바이트 → LMS 경계 확인
    assert notifier.euckr_len("[삼화AI] " + "가" * 35) == 79
    assert notifier.message_type("[삼화AI] " + "가" * 35 + "a") == "SMS"   # 80바이트
    assert notifier.message_type("[삼화AI] " + short) == "LMS"
    n, con, _, post = make(tmp_path)
    n.send("test", "짧은 문자")
    n.send("test", short)
    assert post.calls[0]["json"]["type"] == "SMS"
    assert post.calls[1]["json"]["type"] == "LMS" and post.calls[1]["json"]["subject"] == "삼화AI"


def test_missing_config_does_not_send(tmp_path, logs):
    for key in notifier.CRED_KEYS:
        creds = {**CREDS, key: ""}
        n, con, _, post = make(tmp_path, creds=creds)
        assert n.send("error", "오류: 테스트") is False
        assert post.calls == []
        n.save()
        (kind, ok, _, _, body, detail), = sms_log(con)
        assert ok == 0 and key in detail
    assert any(m == "[SMS-미설정] [삼화AI] 오류: 테스트" for _, m in logs)


def test_send_failure_never_raises(tmp_path):
    n, con, _, post = make(tmp_path, post=Post(exc=ConnectionError("down")))
    assert n.send("error", "x") is False
    n2, con2, _, _ = make(tmp_path, post=Post(resp=Resp(401, "unauthorized")))
    assert n2.send("error", "x") is False
    n.save()
    n2.save()
    assert sms_log(con)[0][1] == 0 and "ConnectionError" in sms_log(con)[0][5]
    assert "401" in sms_log(con2)[0][5]


# ---------------------------------------------------------------- 2. 확인 필요 묶음
def test_check_batch_10min_and_dedupe(tmp_path):
    n, con, clock, post = make(tmp_path)
    n.status_written("r1", "견적확인필요", "선기산업", "Ø160")
    n.status_written("r1", "견적확인필요", "선기산업", "Ø160")   # 같은 행·같은 상태 → 한 번
    n.status_written("r2", "견적확인필요", "한승", "")
    n.status_written("r3", "보류-미등록", "ABC정밀", "")
    n.status_written("r4", "견적완료", "무관", "")              # 대상 아님
    n.tick()
    assert post.calls == []                                     # 아직 10분 안 됨
    clock.add(minutes=9, seconds=59)
    n.tick()
    assert post.calls == []
    clock.add(seconds=1)
    n.tick()
    assert post.bodies == ["[삼화AI] 확인 3건: 견적확인필요 2(선기산업 Ø160, 한승) · 보류-미등록 1(ABC정밀) — 시트 상태 칸 확인"]
    clock.add(minutes=30)
    n.status_written("r1", "견적확인필요", "선기산업", "Ø160")   # 이미 알림 → 다시 안 보냄
    clock.add(minutes=11)
    n.tick()
    assert len(post.calls) == 1
    assert con.execute("SELECT COUNT(*) FROM notified").fetchone()[0] == 3


def test_check_realert_after_status_change(tmp_path):
    n, con, clock, post = make(tmp_path)
    n.status_written("r1", "견적확인필요", "가")
    clock.add(minutes=10)
    n.tick()
    n.status_written("r1", "견적완료(사람확인)", "가")         # 해소 → 기록 지움
    n.status_written("r1", "견적확인필요", "가")               # 다시 들어옴 → 다시 알림
    clock.add(minutes=10)
    n.tick()
    assert len(post.calls) == 2 and "견적확인필요 1(가)" in post.bodies[1]
    n.status_written("r1", "발행후수정-확인", "가")            # 다른 확인 상태도 새로
    clock.add(minutes=10)
    n.tick()
    assert "발행후수정-확인 1(가)" in post.bodies[2]


def test_check_skips_rows_already_resolved(tmp_path):
    n, con, clock, post = make(tmp_path)
    con.execute("INSERT INTO rows(row_id, status, client_resolved) VALUES('r1', '견적확인필요', '(주)선기산업')")
    con.execute("INSERT INTO rows(row_id, status) VALUES('r2', '견적확인필요')")
    n.status_written("r1", "견적확인필요", "선기", "Ø160")       # DB 거래처 이름이 우선
    n.status_written("r2", "견적확인필요", "한승")
    con.execute("UPDATE rows SET status='견적완료(사람확인)' WHERE row_id='r2'")  # 10분 안에 사람이 처리
    clock.add(minutes=10)
    n.tick()
    assert post.bodies == ["[삼화AI] 확인 1건: 견적확인필요 1((주)선기산업 Ø160) — 시트 상태 칸 확인"]


def test_sheetwriter_flush_feeds_notifier(tmp_path):
    n, con, clock, post = make(tmp_path)
    cols = {"client": 1, "spec_qty": 2, "status": 3, "row_id": 4}

    class WS:
        def __init__(self):
            self.rows = [["hdr"], ["선기산업", "Ø160 +0.0~+0.03 / 720 × 2개", "", "aaaaaaaa"]]

        def get_all_values(self):
            return self.rows

        def batch_update(self, updates, value_input_option=None):
            self.updates = updates

    notifier._inst = n
    try:
        w = SheetWriter(cols, 2, ["client", "spec_qty"], "t")
        ws = WS()
        w.add(2, "status", "견적확인필요", ws.rows[1], row_id="aaaaaaaa")
        assert w.flush(ws) == 1
    finally:
        notifier.reset()
    clock.add(minutes=10)
    n.tick()
    assert post.bodies == ["[삼화AI] 확인 1건: 견적확인필요 1(선기산업 Ø160) — 시트 상태 칸 확인"]
    assert con.execute("SELECT row_id, status FROM status_events").fetchall() == [("aaaaaaaa", "견적확인필요")]


# ---------------------------------------------------------------- 1. 파일 생성
def test_file_created_immediate(tmp_path):
    n, con, clock, post = make(tmp_path)
    n.file_created("20261129_0912.xls", [St("현진기공", 727273, 72727), St("한승", 10000, 1000)])
    assert post.bodies == ["[삼화AI] 명세표 파일: 20261129_0912.xls / 현진기공 800,000 외 1장 → 업로드·인쇄 후 작성자 AI"]
    assert con.execute("SELECT COUNT(*) FROM notify_queue").fetchone()[0] == 0
    n.file_created("x.xls", [St("가", 1000, 100)])
    assert post.bodies[1].endswith("x.xls / 가 1,100 → 업로드·인쇄 후 작성자 AI")


def test_file_created_off(tmp_path):
    n, con, clock, post = make(tmp_path, file_created=False)
    n.file_created("a.xls", [St("가", 1, 0)])
    assert post.calls == []


# ---------------------------------------------------------------- 일일 한도
def test_daily_limit_excludes_summary_and_error(tmp_path, logs):
    n, con, clock, post = make(tmp_path, daily_limit=2)
    for i in range(3):
        n.file_created(f"{i}.xls", [St("가", 1000, 100)])
    assert len(post.calls) == 2
    assert any("[SMS-한도초과 2통]" in m and "2.xls" in m for _, m in logs)
    n.error("대량 재견적")
    n.send("summary", "요약")
    assert len(post.calls) == 4                          # 오류·요약은 한도 밖
    n.save()
    assert [r[1] for r in sms_log(con)] == [1, 1, 0, 1, 1]
    clock.add(days=1)                                    # 다음 날 다시 0부터
    n.file_created("next.xls", [St("가", 1000, 100)])
    assert len(post.calls) == 5


# ---------------------------------------------------------------- 조용 시간 이월
def test_quiet_hours_carry_over_one_message(tmp_path):
    n, con, clock, post = make(tmp_path, now=datetime(2026, 11, 30, 19, 5))
    n.file_created("20261130_1905.xls", [St("현진기공", 727273, 72727)])
    n.status_written("r1", "보류-미등록", "ABC정밀")
    n.error("시트 읽기 3회 연속 실패")                    # 오류는 조용 시간에도 즉시
    assert post.bodies == ["[삼화AI] 오류: 시트 읽기 3회 연속 실패"]
    clock.t = datetime(2026, 12, 1, 7, 29)
    n.tick()
    assert len(post.calls) == 1
    clock.t = datetime(2026, 12, 1, 7, 30)
    n.tick()
    assert len(post.calls) == 2
    assert post.bodies[1] == ("[삼화AI] 근무 외 시간 알림 / 명세표 파일 1개: 20261130_1905.xls / 현진기공 800,000"
                              " → 업로드·인쇄 후 작성자 AI / 확인 1건: 보류-미등록 1(ABC정밀) — 시트 상태 칸 확인")
    n.tick()
    assert len(post.calls) == 2


def test_weekend_sends_like_weekday(tmp_path):
    sat = datetime(2026, 12, 5, 10, 0)   # 토요일 — 평일과 똑같이 보냄
    n, con, clock, post = make(tmp_path, now=sat)
    n.file_created("20261205_1000.xls", [St("가", 1000, 100)])
    assert len(post.calls) == 1 and "20261205_1000.xls" in post.bodies[0]
    n.status_written("r1", "견적확인필요", "가")
    clock.add(minutes=10)
    n.tick()
    assert post.bodies[1] == "[삼화AI] 확인 1건: 견적확인필요 1(가) — 시트 상태 칸 확인"
    clock.t = datetime(2026, 12, 6, 6, 0)  # 일요일 조용 시간은 여전히 이월
    n.status_written("r2", "보류-미등록", "나")
    n.tick()
    assert len(post.calls) == 2
    clock.t = datetime(2026, 12, 6, 7, 30)
    n.tick()
    assert post.bodies[2] == "[삼화AI] 근무 외 시간 알림 / 확인 1건: 보류-미등록 1(나) — 시트 상태 칸 확인"


def test_holiday_listed_held(tmp_path):
    """holidays는 기본 빈 목록. 날짜를 넣은 날만 그날 하루 이월."""
    n, con, clock, post = make(tmp_path, now=datetime(2026, 12, 7, 10, 0), holidays=[date(2026, 12, 7)])
    n.status_written("r1", "견적확인필요", "가")
    clock.add(hours=3)
    n.tick()
    assert post.calls == []
    clock.t = datetime(2026, 12, 8, 7, 31)
    n.tick()
    assert post.bodies == ["[삼화AI] 근무 외 시간 알림 / 확인 1건: 견적확인필요 1(가) — 시트 상태 칸 확인"]


def test_default_holidays_empty():
    assert notifier.DEFAULTS["holidays"] == []
    import watcher
    assert (watcher.load_config().get("notify") or {}).get("holidays") in ([], None)


def test_quote_tab_rows_not_alerted(tmp_path):
    """견적 탭(check=False) 행은 확인 필요 문자 없음 — 일일 요약용 기록만. 당월 탭만 알림."""
    n, con, clock, post = make(tmp_path)
    n.status_written("q1", "견적확인필요", "가", check=False)
    n.status_written("r1", "견적확인필요", "나")
    clock.add(minutes=10)
    n.tick()
    assert post.bodies == ["[삼화AI] 확인 1건: 견적확인필요 1(나) — 시트 상태 칸 확인"]
    assert ("q1", "견적확인필요") in con.execute("SELECT row_id, status FROM status_events").fetchall()


def test_quote_tab_sheetwriter_skips_check(tmp_path):
    n, con, clock, post = make(tmp_path)
    cols = {"client": 1, "spec_qty": 2, "status": 3, "row_id": 4}

    class WS:
        rows = [["hdr"], ["선기산업", "Ø160", "", "aaaaaaaa"]]

        def get_all_values(self):
            return self.rows

        def batch_update(self, updates, value_input_option=None):
            pass

    notifier._inst = n
    try:
        w = SheetWriter(cols, 2, ["client", "spec_qty"], "t")
        w.quote = True
        w.add(2, "status", "견적확인필요", WS.rows[1], row_id="aaaaaaaa")
        assert w.flush(WS()) == 1
    finally:
        notifier.reset()
    clock.add(minutes=10)
    n.tick()
    assert post.calls == []


def test_notify_test_ignores_quiet_and_limit(tmp_path):
    n, con, clock, post = make(tmp_path, now=datetime(2026, 12, 5, 23, 0), daily_limit=1)
    n.file_created("a.xls", [St("가", 1, 0)])          # 조용 시간 → 큐
    clock.t = datetime(2026, 12, 6, 9, 0)
    n.tick()                                            # 한도 1통 사용
    n.file_created("b.xls", [St("가", 1, 0)])          # 한도 초과
    assert len(post.calls) == 1
    clock.t = datetime(2026, 12, 6, 23, 0)
    assert n.send("test", "시험") is True              # 조용 시간·한도 무관 즉시
    assert len(post.calls) == 2


def test_queue_survives_restart(tmp_path):
    n, con, clock, post = make(tmp_path, now=datetime(2026, 11, 30, 22, 0))
    n.status_written("r1", "견적확인필요", "가")
    n.save()
    post2 = Post()
    n2 = notifier.Notifier({}, con, creds=dict(CREDS), now=Clock(datetime(2026, 12, 1, 8, 0)), post=post2,
                           log_dir=tmp_path)
    n2.tick()
    assert len(post2.calls) == 1 and "견적확인필요 1(가)" in post2.bodies[0]


# ---------------------------------------------------------------- 3. 일일 요약
def test_summary_text_format():
    st = {"quotes": {"자동": 31, "확인": 8, "수정": 3}, "files": 6, "sheets": 14,
          "pending": {"견적확인필요": 1, "보류-미등록": 1}, "ai_calls": 27, "ai_cost": 0.157, "errors": 0, "warnings": 0}
    assert notifier.summary_text(date(2026, 11, 30), st) == (
        "[삼화AI] 11/30 요약: 견적 42(자동 31·확인 8·수정 3) / 명세표 파일 6개 14장"
        " / 미처리 확인 2건(견적확인필요 1·보류-미등록 1) / AI 27회 $0.16 / 오류 0")
    st.update(pending={}, warnings=4, errors=1)
    assert notifier.summary_text(date(2026, 11, 30), st).endswith("/ 미처리 확인 0건 / AI 27회 $0.16 / 오류 1·경고 4")


def test_summary_stats_from_db_and_logs(tmp_path):
    n, con, clock, post = make(tmp_path, now=datetime(2026, 11, 30, 17, 0))
    con.executemany("INSERT INTO issue_files(file_name, created_at, path, n_blocks, n_lines, total)"
                    " VALUES(?,?,?,?,?,?)",
                    [("a", "2026-11-30T09:00:00", "", 3, 4, 0), ("b", "2026-11-30T15:00:00", "", 2, 2, 0),
                     ("c", "2026-11-29T15:00:00", "", 9, 9, 0)])
    for rid, st in [("r1", "견적완료"), ("r2", "견적확인필요"), ("r2", "견적완료(사람확인)"), ("r3", "견적완료(사람수정)"),
                    ("r4", "견적완료"), ("r5", "보류-미등록")]:
        n.status_written(rid, st, "x")
    con.executemany("INSERT INTO rows(row_id, status) VALUES(?,?)",
                    [("r5", "보류-미등록"), ("r6", "견적확인필요"), ("r7", "견적확인필요")])
    con.execute("INSERT INTO rows(row_id, status, deleted_at) VALUES('r8', '견적확인필요', '2026-11-30')")
    (tmp_path / "ai_calls.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"ts": "2026-11-30T10:00:00", "source": "ops", "cost_usd": 0.1},
        {"ts": "2026-11-30T11:00:00", "source": "ops", "cost_usd": 0.06, "error": "x"},
        {"ts": "2026-11-30T11:00:00", "source": "backtest", "cost_usd": 5},
        {"ts": "2026-11-29T11:00:00", "source": "ops", "cost_usd": 5}]) + "\n", encoding="utf-8")
    (tmp_path / "agent.log").write_text(
        "2026-11-30 09:00:00.000 | WARNING  | watcher:x:1 - w\n"
        "2026-11-30 09:00:01.000 | ERROR    | watcher:x:1 - e\n"
        "Traceback (most recent call last):\n"
        "2026-11-29 09:00:01.000 | ERROR    | watcher:x:1 - old\n"
        "2026-11-30 09:00:02.000 | INFO     | watcher:x:1 - i\n", encoding="utf-8")
    ts = datetime(2026, 11, 30, 16, 0).timestamp()
    os.utime(tmp_path / "agent.log", (ts, ts))   # 그날 이전에 마지막으로 바뀐 로그 파일은 건너뜀
    assert n.summary() == ("[삼화AI] 11/30 요약: 견적 4(자동 2·확인 1·수정 1) / 명세표 파일 2개 5장"
                           " / 미처리 확인 3건(견적확인필요 2·보류-미등록 1) / AI 2회 $0.16 / 오류 1·경고 1")


def test_daily_summary_once_per_day(tmp_path):
    n, con, clock, post = make(tmp_path, now=datetime(2026, 11, 30, 17, 29))
    n.tick()
    assert post.calls == []
    clock.add(minutes=1)
    n.tick()
    n.tick()
    assert len(post.calls) == 1 and post.bodies[0].startswith("[삼화AI] 11/30 요약: 견적 0")
    # 재시작해도 같은 날 다시 안 보냄
    post2 = Post()
    n2 = notifier.Notifier({}, con, creds=dict(CREDS), now=Clock(datetime(2026, 11, 30, 18, 0)), post=post2,
                           log_dir=tmp_path)
    n2.tick()
    assert post2.calls == []
    # 토요일에도 보냄 (주말 구분 없음)
    n2.now = Clock(datetime(2026, 12, 5, 18, 0))
    n2.tick()
    assert len(post2.calls) == 1 and post2.bodies[0].startswith("[삼화AI] 12/5 요약")


def test_summary_time_configurable(tmp_path):
    n, con, clock, post = make(tmp_path, now=datetime(2026, 11, 30, 16, 0), summary_time="16:00")
    n.tick()
    assert len(post.calls) == 1
    n2, _, _, post2 = make(tmp_path, now=datetime(2026, 11, 30, 18, 0), daily_summary=False)
    n2.tick()
    assert post2.calls == []


# ---------------------------------------------------------------- 4. 오류·모듈 API
def test_module_api_without_setup_records_only():
    notifier.reset()
    notifier.sent.clear()
    notifier.error("e")
    notifier.notify("w")
    notifier.status_written("r", "견적확인필요")
    notifier.tick()
    assert notifier.sent == ["e", "w"]


def test_warning_notify_never_sends(tmp_path):
    n, con, clock, post = make(tmp_path)
    notifier._inst = n
    try:
        notifier.notify("당월 탭 갱신 필요")
        notifier.error("당월 탭 2개")
    finally:
        notifier.reset()
    assert post.bodies == ["[삼화AI] 오류: 당월 탭 2개"]


def test_fatal_sends_and_saves(tmp_path):
    n, con, clock, post = make(tmp_path)
    notifier._inst = n
    try:
        notifier.fatal("중단: 재시작 후 대량 재견적 감지")
    finally:
        notifier.reset()
    assert post.bodies == ["[삼화AI] 오류: 에이전트 종료 — 중단: 재시작 후 대량 재견적 감지"]
    assert sms_log(con)[0][:2] == ("error", 1)


def test_error_log_survives_rollback(tmp_path):
    """대량 재견적 가드: 오류 문자 뒤 watcher가 rollback해도 sms_log는 다음 save에 남음."""
    n, con, clock, post = make(tmp_path)
    con.execute("INSERT INTO rows(row_id, status) VALUES('x', '확정')")
    n.error("대량 재견적")
    con.rollback()
    n.save()
    assert sms_log(con)[0][:2] == ("error", 1)
    assert con.execute("SELECT COUNT(*) FROM rows").fetchone()[0] == 0


def test_watcher_read_fail_alert_on_third(tmp_path):
    from tests.test_watcher_legacy import make_watcher

    w = make_watcher([])
    notifier.sent.clear()
    for _ in range(5):
        w.read_failed("t", {"label": "임가공"}, RuntimeError("503"))
    assert notifier.sent == ["[임가공] 시트 읽기 3회 연속 실패: RuntimeError: 503"]


def test_row_label():
    cols = {"client": 1, "spec_qty": 2, "main_msg": 3}
    assert notifier.row_label(["선기산업", "ø 160 +0.0~+0.03", ""], cols) == ("선기산업", "Ø160")
    assert notifier.row_label(["한승", "", "그냥"], cols) == ("한승", "")
    assert notifier.row_label(["가", "45x55"], {"client": 1, "size": 2}) == ("가", "45x55")
