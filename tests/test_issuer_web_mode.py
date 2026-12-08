"""발행기 web 모드 (issue.mode: web): outbox 파일을 만든 자리에서 자동 업로드 — 브라우저는 가짜(uploader mock).

성공 / 실패 / 불명 / 중복 의심 / 화면 없음 경로, 등록 전 단계 실패는 5분 뒤 자동 재시도 1회·등록 뒤 실패는 재시도 없음·
사람 마감(1단계 후퇴), 문자 문구, 일일 요약 집계.
"""
import schema
from datetime import date, datetime

import pytest

import notifier
from gyeongri.statements import read_xls_statements
from issuer import web_mode
from issuer.outbox import Issuer
from tests import test_issuer as ti
from watcher import ST_ISSUED, ST_PENDING

COLS = {**ti.COLS, "statement_no": 14}
SCFG = {**ti.SCFG, "columns": COLS}
C = {name: i for i, name in enumerate(COLS)}
HANDOFF = " → 드롭박스 00_AGENT\미업로드"   # 실패 문자 끝 (인계 폴더 기본값 = 테스트 임시 .../Dropbox/00_AGENT)


class FakeUploader:
    calls: list = []

    def __init__(self, status="성공", step="save", no="202611291205320310023177", color_ok=True):
        self.status, self.step, self.no, self.color_ok = status, step, no, color_ok
        self.colored = None
        self.closed = False

    def upload(self, path, known_nos=()):
        FakeUploader.calls.append(path.name)
        self.known = set(known_nos)
        ours = read_xls_statements(path)
        res = {"status": self.status, "step": self.step, "note": "가짜", "ours": ours}
        if self.status == "성공":
            res["matched"] = [(s, {"no": f"{self.no}{i}"}) for i, s in enumerate(ours)]
        if self.status == "중복 의심":
            res["duplicates"] = [(s, {"no": f"OLD{i}"}) for i, s in enumerate(ours)]
        return res

    def set_color(self, nos, dates):
        self.colored = (nos, dates)
        return self.color_ok

    def close(self):
        self.closed = True


class WebRig(ti.Rig):
    def __init__(self, rows, tmp_path, uploader=None, headless=False, mode="web"):
        super().__init__([list(r) + [""] for r in rows])   # 명세표번호 칸(14) 추가
        cfg = {"sheets": {"t": SCFG}, "common": {"author_ai_value": "AI"},
               "issue": {"memo_text": ti.MEMO, "mode": mode, "outbox_dir": str(tmp_path)}}
        self.iss = Issuer(cfg, self.w.con, today=ti.TODAY)
        self.up = uploader or FakeUploader()
        self.iss.web_uploader_factory = lambda: self.up
        self.iss.web_headless = lambda: headless
        self.tmp = tmp_path

    def cycle(self, bundle=False, out=None):
        self.w.process_sheet("t", SCFG)
        self.w.con.commit()
        self.p.run_once(self.w.snapshots)
        return self.iss.run_once(self.w.snapshots, bundle=bundle, out_dir=out)

    def col(self, name, rownums=None):
        rownums = rownums or range(2, len(self.values) + 1)
        return [self.values[n - 1][C[name]] for n in rownums]

    def set(self, rownum, name, value):
        self.values[rownum - 1][C[name]] = value


@pytest.fixture(autouse=True)
def _clean():
    notifier.reset()
    notifier.sent.clear()
    FakeUploader.calls = []
    yield
    notifier.reset()


def go(rows, tmp_path, **kw):
    rig = WebRig(rows, tmp_path, **kw).quoted().finish()
    path = rig.cycle(bundle=True, out=tmp_path)
    return rig, path


def auto(rig, name):
    return rig.db("SELECT auto_status, auto_step, statement_nos, uploaded_at IS NOT NULL FROM issue_files"
                  " WHERE file_name=?", name)[0]


# ---------------------------------------------------------------- 성공
def test_success_marks_issued_number_author_color_and_moves_file(tmp_path):
    rig, path = go(ti.B_ROWS, tmp_path)   # 1장 3줄
    name = path.name
    assert FakeUploader.calls == [name]
    assert not path.exists() and (tmp_path / "uploaded" / name).exists()
    no = "2026112912053203100231770"
    assert rig.col("status") == [ST_ISSUED] * 3
    assert rig.col("statement_no") == [no] * 3
    assert rig.col("author") == ["AI", "", ""]           # 첫 줄만 작성자 AI
    assert auto(rig, name) == ("성공", "", f'["{no}"]', 1)
    assert rig.db("SELECT statement_no FROM issue_file_blocks")[0][0] == no
    assert rig.up.colored == ([no], {no: "2026-11-26"}) and rig.up.closed
    total = sum(s["total"] for s in read_xls_statements(tmp_path / "uploaded" / name))
    assert notifier.sent == [f"[삼화AI] 명세표 등록: {ti.CLIENT} {total:,} — 인쇄 대기(노랑)"]
    # 다음 바퀴: watcher가 시트·DB 상태를 그대로 받아들임 (되돌리지 않음)
    rig.cycle(bundle=True, out=tmp_path)
    assert rig.col("status") == [ST_ISSUED] * 3 and FakeUploader.calls == [name]


def test_success_two_statements_message_counts(tmp_path):
    rig, path = go(ti.C_ROWS, tmp_path)   # 2장
    assert rig.col("statement_no") == ["2026112912053203100231770", "2026112912053203100231771"]
    assert notifier.sent[0].startswith(f"[삼화AI] 명세표 등록: {ti.CLIENT} ") and " 외 1장 — 인쇄 대기(노랑)" in notifier.sent[0]
    assert rig.col("author") == ["AI", "AI"]   # 묶음마다 첫 줄


def test_success_color_failure_noted(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader(color_ok=False))
    assert rig.col("status") == [ST_ISSUED]
    assert notifier.sent[0].endswith("— 인쇄 대기(색 지정 실패, 직접 노랑)")
    assert auto(rig, path.name)[:2] == ("성공", "색 실패")


# ---------------------------------------------------------------- 실패·불명 → 1단계로 후퇴
@pytest.mark.parametrize("status, step, label", [("실패", "compare", "대조"), ("실패", "save", "저장"),
                                                 ("불명", "save", "저장 — 결과 불명")])
def test_failure_keeps_file_and_pending_tags_basis(tmp_path, status, step, label):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader(status, step))
    assert path.exists() and not (tmp_path / "uploaded").exists()
    assert rig.col("status") == [ST_PENDING]
    assert rig.col("statement_no") == [""] and rig.col("author") == [""]
    assert rig.col("basis")[0].startswith("[") and f"[→ {path.name}]" in rig.col("basis")[0]
    assert rig.col("basis")[0].endswith(f"[자동업로드 실패: {label}]")
    assert auto(rig, path.name)[:2] == (status, label)
    assert notifier.sent == [f"[삼화AI] 자동 업로드 실패({label}) — 직접 업로드 필요: {path.name}" + HANDOFF]


def test_failure_not_retried_and_human_close_works(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", "save"))
    for _ in range(2):
        rig.cycle(bundle=True, out=tmp_path)
    assert FakeUploader.calls == [path.name]          # 같은 파일 자동 재시도 없음
    assert rig.col("status") == [ST_PENDING]
    assert rig.col("basis")[0].count("[자동업로드 실패") == 1
    rig.set(2, "author", "AI")                          # 사람이 직접 올리고 작성자 AI → 1단계 마감
    rig.cycle()
    assert rig.col("status") == [ST_ISSUED]


# ---------------------------------------------------------------- 중복 의심
def test_duplicate_suspected_stops_like_failure(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("중복 의심", "duplicate"))
    assert path.exists() and not (tmp_path / "uploaded").exists()
    assert rig.col("status") == [ST_PENDING] and rig.col("statement_no") == [""]
    assert rig.col("basis")[0].endswith("[자동업로드 실패: 중복 의심 — 확인]")
    assert auto(rig, path.name)[:2] == ("중복 의심", "중복 의심 — 확인")
    assert notifier.sent[0].startswith(f"[삼화AI] 자동 업로드 중단(중복 의심 — 확인): {path.name} — {ti.CLIENT} ")
    assert notifier.sent[0].endswith(" 기존 OLD0" + HANDOFF)


def test_known_numbers_passed_to_uploader(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path)
    assert rig.up.known == set()
    rig2 = WebRig(ti.C_ROWS, tmp_path / "b")
    from gyeongri import record
    schema.migrate(rig2.w.con)
    rig2.w.con.execute("INSERT INTO issue_files(file_name, created_at, path, n_blocks, n_lines, total, statement_nos)"
                       " VALUES('old.xls', 't', 'p', 1, 1, 0, '[\"N1\"]')")
    rig2.quoted().finish()
    rig2.cycle(bundle=True, out=tmp_path / "b")
    assert rig2.up.known == {"N1"}


# ---------------------------------------------------------------- 화면 없음
def test_headless_holds_without_upload(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, headless=True)
    assert FakeUploader.calls == [] and path.exists()
    assert rig.col("status") == [ST_PENDING]
    assert rig.col("basis")[0].endswith("[자동업로드 보류: 화면 없음]")
    assert auto(rig, path.name)[:2] == ("보류", "화면 없음")
    assert notifier.sent == [f"[삼화AI] 자동 업로드 보류(화면 없음) — 직접 업로드 필요: {path.name}" + HANDOFF]


# ---------------------------------------------------------------- file 모드 = 1단계 그대로
def test_file_mode_does_not_upload(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, mode="file")
    assert FakeUploader.calls == [] and path.exists() and rig.col("status") == [ST_PENDING]
    assert notifier.sent == []


def test_mode_parse_and_log(tmp_path):
    assert web_mode.mode({"issue": {"mode": "WEB"}}) == "web"
    assert web_mode.mode({"issue": {"mode": "이상"}}) == "file" and web_mode.mode({}) == "file"
    rig = WebRig(ti.A_ROWS, tmp_path)
    logs = []
    from loguru import logger
    hid = logger.add(lambda m: logs.append(m.record["message"]), level="INFO")
    try:
        rig.cycle()
        rig.cycle()
    finally:
        logger.remove(hid)
    assert sum(1 for m in logs if m.startswith("issuer 모드: web")) == 1


# ---------------------------------------------------------------- 문구
def test_messages():
    sts = [{"client": "(주)선기산업", "total": 525800}, {"client": "엠디에스 (MDS)", "total": 3630000}]
    assert web_mode.success_message(sts[:1]) == "[삼화AI] 명세표 등록: (주)선기산업 525,800 — 인쇄 대기(노랑)"
    assert web_mode.success_message(sts) == "[삼화AI] 명세표 등록: (주)선기산업 525,800 외 1장 — 인쇄 대기(노랑)"
    assert web_mode.duplicate_message("a.xls", [(sts[0], {"no": "N9"})]) ==         "[삼화AI] 자동 업로드 중단(중복 의심 — 확인): a.xls — (주)선기산업 525,800 기존 N9"
    assert web_mode.failure_message("저장", "20261129_0944.xls") == \
        "[삼화AI] 자동 업로드 실패(저장) — 직접 업로드 필요: 20261129_0944.xls"
    assert web_mode.step_label("excel_upload") == "엑셀일괄등록 이동" and web_mode.step_label("새단계") == "새단계"


# ---------------------------------------------------------------- 문자 큐·요약
class Resp:
    status_code = 202
    text = "ok"


def _notifier(con, now, mode="web"):
    notifier.ensure_tables(con)
    sent = []
    creds = {"NCP_ACCESS_KEY": "a", "NCP_SECRET_KEY": "b", "NCP_SERVICE_ID": "c", "SMS_FROM": "010", "SMS_TO": "010"}
    n = notifier.Notifier({"issue": {"mode": mode}, "notify": {}}, con, creds=creds, now=lambda: now,
                          post=lambda url, headers, json, timeout: (sent.append(json["content"]), Resp())[1])
    return n, sent


def test_uploaded_sms_sent_in_work_hours_and_failure_immediate(tmp_path):
    import sqlite3
    con = sqlite3.connect(":memory:")
    n, sent = _notifier(con, datetime(2026, 11, 29, 12, 0))
    n.uploaded("[삼화AI] 명세표 등록: (주)선기산업 525,800 — 인쇄 대기(노랑)")
    n.upload_failed("[삼화AI] 자동 업로드 실패(저장) — 직접 업로드 필요: a.xls")
    assert sent == ["[삼화AI] 명세표 등록: (주)선기산업 525,800 — 인쇄 대기(노랑)",
                    "[삼화AI] 자동 업로드 실패(저장) — 직접 업로드 필요: a.xls"]


def test_uploaded_sms_held_off_hours_combined(tmp_path):
    import sqlite3
    con = sqlite3.connect(":memory:")
    n, sent = _notifier(con, datetime(2026, 11, 29, 21, 0))
    n.uploaded("[삼화AI] 명세표 등록: 율산정공 143,000 — 인쇄 대기(노랑)")
    assert sent == []
    n.now = lambda: datetime(2026, 11, 30, 8, 0)
    n.tick(summary=False)
    assert sent == ["[삼화AI] 근무 외 시간 알림 / 명세표 등록: 율산정공 143,000 — 인쇄 대기(노랑)"]


def test_summary_web_counts(tmp_path):
    import sqlite3

    from gyeongri import record
    con = sqlite3.connect(":memory:")
    schema.migrate(con)
    rows = [("a.xls", "성공", '["N1","N2"]', "2026-11-29T10:00:00"), ("b.xls", "중복 의심", None, "2026-11-29T11:00:00"),
            ("m.xls", "사람 업로드", None, "2026-11-29T11:30:00"),
            ("c.xls", "실패", None, "2026-11-29T12:00:00"), ("d.xls", "보류", None, "2026-11-29T13:00:00"),
            ("e.xls", "성공", '["N9"]', "2026-11-28T13:00:00")]
    for fn, st, nos, at in rows:
        con.execute("INSERT INTO issue_files(file_name, created_at, path, n_blocks, n_lines, total, auto_status,"
                    " statement_nos, auto_at) VALUES(?,?,?,1,1,0,?,?,?)", (fn, at, "p", st, nos, at))
    con.execute("INSERT INTO issue_file_blocks(block_id, file_name, statement_no, printed_at)"
                " VALUES('k1','a.xls','N1','2026-11-29T10:05:00')")
    assert notifier.web_stats(con, date(2026, 11, 29)) == {"ok": 2, "fail": 3, "printed": 1, "handoff": 0,
                                                                  "envelopes": 0}
    n, _ = _notifier(con, datetime(2026, 11, 29, 17, 40))
    n.print_wait_counter = lambda: 4
    st = n.stats(date(2026, 11, 29))
    assert st["web"] == {"ok": 2, "fail": 3, "printed": 1, "handoff": 0, "envelopes": 0, "yellow": 4}
    text = notifier.summary_text(date(2026, 11, 29), st)
    assert " / 자동 등록 2건 / 실패 3건 / 미업로드 인계 0건 / 인쇄 1건 / 인쇄 대기(노랑) 4건 / 봉투 0장 / " in text
    n.print_wait_counter = None
    assert "인쇄 대기(노랑) ?건" in notifier.summary_text(date(2026, 11, 29), n.stats(date(2026, 11, 29)))
    n2, _ = _notifier(con, datetime(2026, 11, 29, 17, 40), mode="file")
    assert "자동 등록" not in notifier.summary_text(date(2026, 11, 29), n2.stats(date(2026, 11, 29)))


def test_headless_session_detection():
    from gyeongri.web import headless_session
    assert headless_session({"SSH_CONNECTION": "1 2 3 4"}, session_id=1)
    assert headless_session({}, session_id=0)
    assert not headless_session({}, session_id=1)


# ---------------------------------------------------------------- 등록 전 단계 실패 → 5분 뒤 자동 재시도 1회 (2026-11-30)
def _age(rig, name, minutes):
    """'재시도 대기' 기록 시각을 minutes 분 전으로."""
    from datetime import timedelta
    at = (datetime.now() - timedelta(minutes=minutes)).isoformat(timespec="seconds")
    rig.w.con.execute("UPDATE issue_files SET auto_at=? WHERE file_name=?", (at, name))
    rig.w.con.commit()


@pytest.mark.parametrize("step", ["login", "excel_upload", "upload", "file_chooser", "open", "list", "timeout"])
def test_pre_save_failure_waits_then_retry_succeeds(tmp_path, step):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", step))
    name = path.name
    assert auto(rig, name)[0] == "재시도 대기" and notifier.sent == []          # 문자 아직 없음
    assert rig.col("status") == [ST_PENDING] and path.exists()
    import re
    assert re.search(r"\[자동업로드 재시도 대기 \d\d:\d\d\]$", rig.col("basis")[0])
    rig.cycle()                                                                     # 5분 전 → 그대로
    assert FakeUploader.calls == [name]
    _age(rig, name, 6)
    rig.up = FakeUploader()                                                         # 이번엔 성공
    rig.cycle()
    assert FakeUploader.calls == [name, name]
    assert rig.col("status") == [ST_ISSUED] and auto(rig, name)[0] == "성공"
    assert "재시도 대기" not in rig.col("basis")[0]
    assert len(notifier.sent) == 1 and notifier.sent[0].startswith("[삼화AI] 명세표 등록:")
    rig.cycle()
    assert FakeUploader.calls == [name, name]


def test_retry_fails_again_sends_failure_once(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", "login"))
    name = path.name
    _age(rig, name, 5)
    rig.cycle()
    assert FakeUploader.calls == [name, name]
    assert auto(rig, name)[:2] == ("실패", "로그인")
    basis = rig.col("basis")[0]
    assert basis.endswith("[자동업로드 실패: 로그인]") and "재시도 대기" not in basis
    assert notifier.sent == [f"[삼화AI] 자동 업로드 실패(로그인) — 직접 업로드 필요: {name}" + HANDOFF]
    _age(rig, name, 30)
    rig.cycle()
    assert FakeUploader.calls == [name, name]                                     # 세 번째는 없음


def test_post_save_failure_no_retry(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("불명", "timeout"))   # 저장 누른 뒤 시간 초과
    assert auto(rig, path.name)[0] == "불명" and len(notifier.sent) == 1
    _age(rig, path.name, 10)
    rig.cycle()
    assert FakeUploader.calls == [path.name]


def test_retry_cancelled_when_human_closed_meanwhile(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", "excel_upload"))
    rig.set(2, "author", "AI")          # 사람이 직접 올리고 작성자 AI
    rig.cycle()
    _age(rig, path.name, 6)
    rig.cycle()
    assert FakeUploader.calls == [path.name] and notifier.sent == []
    assert auto(rig, path.name)[0] == "실패" and "재시도 취소" in auto(rig, path.name)[1]


def test_retry_survives_restart(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", "login"))
    rig.iss = Issuer(rig.iss.cfg, rig.w.con, today=ti.TODAY)       # 에이전트 재시작 — 기억은 DB에만
    rig.up = FakeUploader()
    rig.iss.web_uploader_factory = lambda: rig.up
    rig.iss.web_headless = lambda: False
    _age(rig, path.name, 6)
    rig.cycle()
    assert FakeUploader.calls == [path.name, path.name] and rig.col("status") == [ST_ISSUED]


def test_pre_save_failure_classifier():
    assert web_mode.pre_save_failure({"status": "실패", "step": "login"})
    assert web_mode.pre_save_failure({"status": "실패", "step": "timeout"})
    assert not web_mode.pre_save_failure({"status": "불명", "step": "timeout"})
    for step in ("save", "verify", "compare", "duplicate", "exception", "read_file"):
        assert not web_mode.pre_save_failure({"status": "실패", "step": step})


# ---------------------------------------------------------------- 한 바퀴의 파일 여러 개 → 탭 하나
class SeqUploader(FakeUploader):
    """upload 마다 statuses 에서 (status, step) 하나씩. close 횟수를 셈."""
    made = 0

    def __init__(self, statuses):
        super().__init__()
        SeqUploader.made += 1
        self.seq, self.n_close = statuses, 0

    def upload(self, path, known_nos=()):
        self.status, self.step = self.seq.pop(0)
        return super().upload(path, known_nos)

    def close(self):
        self.n_close += 1
        self.closed = True


@pytest.mark.parametrize("second, opened", [(("실패", "compare"), 1), (("실패", "exception"), 2)],
                         ids=["대조 실패 — 같은 탭 계속", "예외 — 다음 파일은 새 탭"])
def test_round_files_share_one_tab(tmp_path, second, opened):
    """1바퀴: 파일1 등록 전 실패(재시도 대기). 2바퀴: 새 파일2 + 재시도 파일1 → 업로더(탭) 하나로 순서대로,
    파일2 가 실패해도 파일1 은 계속, 바퀴 끝에 한 번 닫음."""
    SeqUploader.made = 0
    rig = WebRig(ti.C_ROWS, tmp_path).quoted().finish([2])
    ups = []
    rig.iss.web_uploader_factory = lambda: ups.append(SeqUploader(seqs.pop(0))) or ups[-1]
    seqs = [[("실패", "login")]]
    p1 = rig.cycle(bundle=True, out=tmp_path)
    assert auto(rig, p1.name)[0] == web_mode.RETRY_STATUS
    rig.finish([3])
    _age(rig, p1.name, 6)
    seqs = [[second, ("성공", "save")], [("성공", "save")]]
    p2 = rig.cycle(bundle=True, out=tmp_path)
    assert p2 is not None and p2.name != p1.name
    assert FakeUploader.calls == [p1.name, p2.name, p1.name]
    assert SeqUploader.made == 1 + opened
    assert all(u.n_close == 1 for u in ups)                     # 업로더마다 정확히 한 번 닫음
    assert auto(rig, p1.name)[0] == "성공" and auto(rig, p2.name)[0] == "실패"


def test_browser_uploader_reuses_web_until_close(monkeypatch, tmp_path):
    """같은 BrowserUploader 로 두 파일 → GyeongriWeb 하나(open 재사용), close 에서 detach 한 번."""
    from gyeongri import web as gweb
    made = []

    class FakeWeb:
        def __init__(self):
            made.append(self)
            self.files, self.detached = [], 0

        def upload_file(self, path, known_nos=()):
            self.files.append(path)
            return {"status": "성공"}

        def detach(self):
            self.detached += 1

    monkeypatch.setattr(gweb, "GyeongriWeb", FakeWeb)
    up = web_mode.BrowserUploader()
    up.upload(tmp_path / "a.xls")
    up.upload(tmp_path / "b.xls")
    assert len(made) == 1 and len(made[0].files) == 2 and made[0].detached == 0
    up.close()
    assert made[0].detached == 1 and up.web is None
