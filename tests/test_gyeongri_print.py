"""명세표 인쇄 (gyeongri print / print-pending / web 모드 자동 인쇄) — 브라우저·프린터는 가짜.

대기열 관찰(들어왔다 빠짐·안 들어옴·용지 없음으로 막힘), 프린터 상태 글자, 성공 → 초록·명세표인쇄완료(AI)·printed_at,
실패 → 노랑·명세표발행완료(AI) 그대로 + 문자, 자동 인쇄 문자, PDF 쪽 수·SumatraPDF 명령.
"""
import sqlite3
from contextlib import contextmanager

import pytest

import notifier
from gyeongri import print_flow, record
from gyeongri import printer as pr
from gyeongri import web as gweb
from issuer import web_mode
from tests import test_issuer as ti
from tests.test_issuer_web_mode import FakeUploader, WebRig, auto
from watcher import ST_ISSUED, ST_PRINTED


@pytest.fixture(autouse=True)
def _clean():
    notifier.reset()
    notifier.sent.clear()
    FakeUploader.calls = []
    yield
    notifier.reset()


# ---------------------------------------------------------------- 프린터 상태·대기열
def test_printer_status_words():
    assert pr.blocking_reason(0) == ""
    assert pr.blocking_reason(0x10) == "용지 없음"
    assert pr.blocking_reason(0x80 | 0x40000) == "오프라인·토너 없음"
    assert pr.blocking_reason(0x20000) == ""                       # 토너 부족은 경고 — 인쇄는 함
    assert pr.blocking_reason(0, attributes=pr.PRINTER_ATTRIBUTE_WORK_OFFLINE) == "오프라인"
    assert pr.printer_problems(0x20000) == ["토너 부족"]


class FakeSpool:
    """win32print 흉내. script: 시각(초) → (작업 목록, 프린터 Status)."""

    def __init__(self, script, attributes=0):
        self.script = script
        self.t = 0.0
        self.attributes = attributes
        self.deleted = []

    def clock(self):
        return self.t

    def sleep(self, s):
        self.t += s

    def _now(self):
        keys = [k for k in sorted(self.script) if k <= self.t + 1e-9]
        return self.script[keys[-1]] if keys else ([], 0)

    def GetDefaultPrinter(self):
        return "Samsung M203x Series"

    def OpenPrinter(self, name):
        return name

    def ClosePrinter(self, h):
        pass

    def GetPrinter(self, h, level):
        return {"Status": self._now()[1], "Attributes": self.attributes}

    def EnumJobs(self, h, first, n, level):
        return [j for j in self._now()[0] if j["JobId"] not in self.deleted]

    def SetJob(self, h, jid, level, info, cmd):
        assert cmd == pr.JOB_CONTROL_DELETE
        self.deleted.append(jid)


def job(jid, status=0, doc="TaxPrint", pages=1):
    return {"JobId": jid, "Status": status, "pDocument": doc, "TotalPages": pages}


def queue(spool, counter=lambda: 5):
    return pr.PrinterQueue(api=spool, clock=spool.clock, sleep=spool.sleep, counter=counter)


def test_watch_job_in_then_out_is_success():
    old = job(7, doc="다른 사람 작업")
    spool = FakeSpool({0: ([old], 0), 2.0: ([old, job(8)], 0), 9.0: ([old], 0x20000)})
    q = queue(spool)
    before = q.job_ids()
    w = q.watch(before, timeout=60)
    assert w.ok and w.seen and w.job == "TaxPrint" and w.pages == 1
    assert 8.9 <= w.seconds <= 9.2
    assert "토너 부족" in w.notes and "성공" in w.summary()


def test_watch_no_job_appears():
    spool = FakeSpool({0: ([], 0)})
    w = queue(spool).watch(set(), timeout=60, appear_timeout=30)
    assert not w.ok and not w.seen and w.reason == "인쇄 작업이 대기열에 안 들어옴"
    assert 29.9 <= w.seconds <= 30.3


def test_watch_job_too_fast_for_queue_but_spooler_counted():
    """실제 NUC: 1쪽 작업이 0.1초 관찰 사이에 들어왔다 빠짐 → 스풀러 TotalJobsPrinted 증가로 성공."""
    spool = FakeSpool({0: ([], 0)})
    counts = iter([10] + [10] * 3 + [11] * 100)
    q = queue(spool, counter=lambda: next(counts))
    w = q.watch(q.job_ids(), timeout=60)
    assert w.ok and w.counted and not w.seen and w.seconds < 5 and "스풀러 인쇄 수 +1" in w.summary()


def test_spooler_counter_parse():
    assert pr.spooler_jobs_printed("Samsung", runner=lambda ps: "2\r\n") == 2
    assert pr.spooler_jobs_printed("Samsung", runner=lambda ps: "") is None


def test_watch_stuck_paper_out_reason_and_job_deleted():
    spool = FakeSpool({0: ([], 0), 1.0: ([job(9)], 0), 3.0: ([job(9, status=0x40)], 0x10)})
    w = queue(spool).watch(set(), timeout=60)
    assert not w.ok and w.seen
    assert w.reason == "용지 없음 (대기열에서 지움)"
    assert spool.deleted == [9]


def test_watch_stuck_without_error_words():
    spool = FakeSpool({0: ([job(3)], 0)})
    w = queue(spool).watch(set(), timeout=60)
    assert w.reason == "대기열에서 60초 넘게 안 빠짐 (대기열에서 지움)"


def test_check_ready_blocks_offline():
    assert queue(FakeSpool({0: ([], 0x80)})).check_ready() == "오프라인"
    assert queue(FakeSpool({0: ([], 0)})).check_ready() == ""


# ---------------------------------------------------------------- PDF·SumatraPDF
def test_pdf_pages(tmp_path):
    one = tmp_path / "a.pdf"
    one.write_bytes(b"%PDF-1.4\n1 0 obj << /Type /Pages /Kids [2 0 R] >>\n2 0 obj << /Type /Page >>\n%%EOF")
    two = tmp_path / "b.pdf"
    two.write_bytes(b"%PDF-1.4 << /Type/Pages >> << /Type/Page >> << /Type /Page /X 1 >>")
    bad = tmp_path / "c.pdf"
    bad.write_bytes(b"<html>error</html>")
    assert pr.pdf_pages(one) == 1 and pr.pdf_pages(two) == 2
    assert pr.pdf_pages(bad) == 0 and pr.pdf_pages(tmp_path / "none.pdf") == 0


def test_sumatra_args_and_exit_codes(tmp_path):
    calls = []

    class Proc:
        def __init__(self, rc=0, hang=False):
            self.rc, self.hang, self.killed = rc, hang, False

        def wait(self, timeout):
            if self.hang:
                raise pr.subprocess.TimeoutExpired("x", timeout)
            return self.rc

        def kill(self):
            self.killed = True

    snd = pr.SumatraSender(exe=tmp_path / "SumatraPDF.exe", popen=lambda a, **kw: calls.append(a) or Proc())
    proc = snd.start(tmp_path / "x.pdf")
    assert calls[0][1:] == ["-print-to-default", "-silent", "-exit-when-done", str(tmp_path / "x.pdf")]
    assert snd.finish(proc) == (0, "")
    assert snd.finish(Proc(rc=1)) == (1, "SumatraPDF 종료 코드 1")
    hung = Proc(hang=True)
    assert snd.finish(hung)[1].endswith("응답 없음") and hung.killed


def test_ensure_sumatra_unpacks_from_zip(tmp_path):
    import zipfile
    z = tmp_path / "s.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("SumatraPDF-9-64.exe", b"MZ fake")
    exe = pr.ensure_sumatra(tmp_path / "SumatraPDF.exe", z)
    assert exe.read_bytes() == b"MZ fake"
    with pytest.raises(FileNotFoundError):
        pr.ensure_sumatra(tmp_path / "other.exe", tmp_path / "없음.zip")


def test_pdf_archive_path():
    from datetime import datetime
    w = gweb.GyeongriWeb(gweb.load_config())
    p = w.pdf_path("202611291353210310023210", "테스트거래처(삼화)", 165000, datetime(2026, 11, 29))
    assert p.parent.name == "202611" and p.parent.parent.name == "printed"
    assert p.name == "202611291353210310023210_테스트거래처_삼화__165000.pdf"


# ---------------------------------------------------------------- 기록 (DB)
def _db_with_blocks():
    con = sqlite3.connect(":memory:")
    record.ensure_upload_columns(con)
    con.execute("INSERT INTO issue_files(file_name, created_at, path, n_blocks, n_lines, total, uploaded_at)"
                " VALUES('f.xls','2026-11-29T13:52:45','p',2,2,0,'2026-11-29T13:53:39')")
    for bid, no, rid, client, sup in (("b1", "N1", "r1", "테스트거래처(삼화)", 150000),
                                      ("b2", "N2", "r2", "테스트거래처(삼화)", 27500)):
        con.execute("INSERT INTO issue_file_blocks(block_id, file_name, sheet, tab, client, block_date, supply, tax,"
                    " row_ids, statement_no) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (bid, "f.xls", "t", "당월", client, "2026-11-29", sup, sup // 10, f'["{rid}"]', no))
        con.execute("INSERT INTO rows(row_id, status) VALUES(?, ?)", (rid, ST_ISSUED))
    con.commit()
    return con


def test_record_printed_marks_block_rows_and_file_when_all_done():
    con = _db_with_blocks()
    assert record.unprinted_numbers(con) == ["N1", "N2"]
    assert record.record_printed(con, ["N1"], now="2026-11-29T14:30:00") == ["r1"]
    assert con.execute("SELECT status FROM rows ORDER BY row_id").fetchall() == [(ST_PRINTED,), (ST_ISSUED,)]
    assert con.execute("SELECT printed_at FROM issue_files").fetchone()[0] is None   # 아직 1장 남음
    record.record_printed(con, ["N2"], now="2026-11-29T14:31:00")
    assert con.execute("SELECT printed_at FROM issue_files").fetchone()[0] == "2026-11-29T14:31:00"
    assert record.unprinted_numbers(con) == []
    b = record.blocks_by_numbers(con, ["N2", "없는번호"])
    assert list(b) == ["N2"] and b["N2"]["total"] == 30250


def test_record_printed_keeps_human_changed_status():
    con = _db_with_blocks()
    con.execute("UPDATE rows SET status='발행후수정-확인' WHERE row_id='r1'")
    assert record.record_printed(con, ["N1"]) == []
    assert con.execute("SELECT status FROM rows WHERE row_id='r1'").fetchone()[0] == "발행후수정-확인"


# ---------------------------------------------------------------- 뒤처리 (색·시트·문자)
class FakeWeb:
    def __init__(self, results=None, color_ok=True, step_fail=None):
        self.results = results or {}
        self.color_ok = color_ok
        self.step_fail = step_fail
        self.colored = []
        self.printed = []
        self.print_progress = None
        self.closed_viewers = 0

    @contextmanager
    def limit(self, sec):
        yield

    def begin_step(self, step):
        pass

    def print_statements(self, nos, dates=None, queue=None, sender=None):
        if self.step_fail:
            return gweb.StepResult(False, self.step_fail, data={"step": "printer"})
        out = []
        for n in nos:
            if self.print_progress:
                self.print_progress(f"인쇄 {n}")
            self.printed.append(n)
            ok, reason = self.results.get(n, (True, ""))
            out.append({"no": n, "ok": ok, "reason": reason, "seconds": 12.3, "queue": "가짜"})
        return out

    def set_color(self, nos, color, dates=None):
        self.colored.append((list(nos), color))
        return [{"no": n, "ok": self.color_ok, "note": ""} for n in nos]

    def close_viewers(self):
        self.closed_viewers += 1


def test_finish_success_green_and_record(monkeypatch):
    con = _db_with_blocks()
    writes = []
    monkeypatch.setattr(record, "write_sheets", lambda *a, **kw: writes.append((a[2], kw)) or {})
    web = FakeWeb()
    blocks = record.blocks_by_numbers(con, ["N1", "N2"])
    out = print_flow.finish(con, {}, web, web.print_statements(["N1", "N2"]), blocks)
    assert out["ok"] == ["N1", "N2"] and not out["fail"] and out["messages"] == []
    assert web.colored == [(["N1", "N2"], "초록")]
    assert writes[0][1]["status"] == ST_PRINTED and [b["no"] for b in writes[0][0]] == ["N1", "N2"]
    assert con.execute("SELECT COUNT(*) FROM rows WHERE status=?", (ST_PRINTED,)).fetchone()[0] == 2
    assert notifier.sent == []


def test_finish_failure_keeps_yellow_and_sends_message(monkeypatch):
    con = _db_with_blocks()
    monkeypatch.setattr(record, "write_sheets", lambda *a, **kw: {})
    web = FakeWeb(results={"N2": (False, "용지 없음 (대기열에서 지움)")})
    blocks = record.blocks_by_numbers(con, ["N1", "N2"])
    out = print_flow.finish(con, {}, web, web.print_statements(["N1", "N2"]), blocks)
    assert out["ok"] == ["N1"] and out["fail"] == [("N2", "용지 없음 (대기열에서 지움)")]
    assert web.colored == [(["N1"], "초록")]                              # 실패한 장은 색 안 바꿈 (노랑 그대로)
    assert con.execute("SELECT status FROM rows WHERE row_id='r2'").fetchone()[0] == ST_ISSUED
    assert notifier.sent == ["[삼화AI] 인쇄 실패(용지 없음 (대기열에서 지움)) — 직접 인쇄: 테스트거래처(삼화) 30,250"]


def test_step_failure_all_fail_one_message(monkeypatch):
    con = _db_with_blocks()
    web = FakeWeb(step_fail="프린터 오프라인")
    blocks = record.blocks_by_numbers(con, ["N1", "N2"])
    res = web.print_statements(["N1", "N2"])
    out = print_flow.finish(con, {}, web, print_flow.step_failure(res, ["N1", "N2"], blocks), blocks)
    assert out["ok"] == [] and web.colored == []
    assert notifier.sent == ["[삼화AI] 인쇄 실패(프린터 오프라인) — 직접 인쇄: 테스트거래처(삼화) 165,000 외 1장"]


# ---------------------------------------------------------------- web 모드: 업로드 직후 자동 인쇄
class PrintingUploader(FakeUploader):
    """업로드는 가짜, 인쇄는 진짜 BrowserUploader.print (브라우저만 가짜)."""
    print = web_mode.BrowserUploader.print

    def __init__(self, rig_holder, web, **kw):
        super().__init__(**kw)
        self.rig_holder = rig_holder
        self.web = web

    @property
    def con(self):
        return self.rig_holder[0].w.con

    @property
    def cfg_all(self):
        return self.rig_holder[0].iss.cfg


def _auto_rig(tmp_path, web, rows=ti.C_ROWS, auto_print=True):
    holder = []
    up = PrintingUploader(holder, web)
    rig = WebRig(rows, tmp_path, uploader=up)
    rig.iss.cfg["issue"]["auto_print"] = auto_print
    holder.append(rig)
    rig.quoted().finish()
    path = rig.cycle(bundle=True, out=tmp_path)
    return rig, path


def test_auto_print_success_green_printed_status_and_message(tmp_path):
    web = FakeWeb()
    rig, path = _auto_rig(tmp_path, web)
    nos = ["2026112912053203100231770", "2026112912053203100231771"]
    assert web.printed == nos
    assert web.colored == [(nos, "초록")]
    assert rig.col("status") == [ST_PRINTED, ST_PRINTED]                 # 시트 상태 칸
    assert rig.db("SELECT COUNT(*) FROM issue_file_blocks WHERE printed_at IS NOT NULL")[0][0] == 2
    assert rig.db("SELECT printed_at IS NOT NULL FROM issue_files")[0][0] == 1
    assert auto(rig, path.name)[0] == "성공"
    assert len(notifier.sent) == 1
    assert notifier.sent[0].startswith(f"[삼화AI] 명세표 등록·인쇄 완료: {ti.CLIENT} ") and notifier.sent[0].endswith(" 외 1장")
    # 다음 바퀴: watcher가 명세표인쇄완료(AI)를 그대로 둠
    rig.cycle(bundle=True, out=tmp_path)
    assert rig.col("status") == [ST_PRINTED, ST_PRINTED]


def test_auto_print_failure_register_message_plus_print_failure(tmp_path):
    no2 = "2026112912053203100231771"
    web = FakeWeb(results={no2: (False, "인쇄 작업이 대기열에 안 들어옴")})
    rig, path = _auto_rig(tmp_path, web)
    assert rig.col("status") == [ST_PRINTED, ST_ISSUED]                  # 실패한 장은 발행완료 그대로
    assert web.colored == [(["2026112912053203100231770"], "초록")]
    assert len(notifier.sent) == 2
    assert notifier.sent[0].startswith("[삼화AI] 인쇄 실패(인쇄 작업이 대기열에 안 들어옴) — 직접 인쇄: ")
    assert notifier.sent[1].startswith(f"[삼화AI] 명세표 등록: {ti.CLIENT} ") and "인쇄 대기(노랑)" in notifier.sent[1]


def test_auto_print_off_keeps_old_behaviour(tmp_path):
    web = FakeWeb()
    rig, path = _auto_rig(tmp_path, web, auto_print=False)
    assert web.printed == [] and rig.col("status") == [ST_ISSUED, ST_ISSUED]
    assert notifier.sent[0].endswith("인쇄 대기(노랑)")


def test_auto_print_exception_counts_as_failure(tmp_path):
    class Boom(FakeWeb):
        def print_statements(self, nos, dates=None, queue=None, sender=None):
            raise gweb.StepTimeout("print", "150초")

    web = Boom()
    rig, path = _auto_rig(tmp_path, web, rows=ti.B_ROWS)
    assert rig.col("status") == [ST_ISSUED] * 3 and web.closed_viewers == 1
    assert notifier.sent[0].startswith("[삼화AI] 인쇄 실패(시간 초과) — 직접 인쇄: ")


def test_summary_counts_printed():
    con = _db_with_blocks()
    record.record_printed(con, ["N1", "N2"], now="2026-11-29T14:30:00")
    from datetime import date
    assert notifier.web_stats(con, date(2026, 11, 29))["printed"] == 2
