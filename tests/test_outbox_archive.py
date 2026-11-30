"""C: outbox archive 안전장치(경리나라 목록에 실제로 있는 명세표만 '사람 업로드'·번호 기록) + 일일 요약 '오래된 발행대기'."""
import schema
import json
import sqlite3
from datetime import datetime, timedelta

import notifier
from gyeongri import record
from gyeongri.web import StepResult
from issuer.outbox import archive_checked, old_pending
from watcher import ST_PENDING, ensure_columns


def setup_db(tmp_path, blocks, created="2026-11-29T20:23:34"):
    con = sqlite3.connect(":memory:")
    schema.migrate(con)
    con.execute("INSERT INTO issue_files(file_name, created_at, path, n_blocks, n_lines, total) VALUES(?,?,?,?,?,?)",
                ("f.xls", created, str(tmp_path / "f.xls"), len(blocks), len(blocks), 0))
    for bid, client, reg, total in blocks:
        con.execute("INSERT INTO issue_file_blocks(block_id, file_name, sheet, tab, client, reg_no, block_date, n_lines,"
                    " supply, tax, row_ids) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (bid, "f.xls", "imgagong", "당월", client, reg, "2026-11-29", 1, total, 0, json.dumps([bid])))
    con.commit()
    (tmp_path / "f.xls").write_bytes(b"x")
    return con


class FakeWeb:
    def __init__(self, listed):
        self.listed, self.calls = listed, []

    def find_statements(self, day, client, total):
        self.calls.append((day, client, total))
        if self.listed is None:
            return StepResult(False, "목록 안 열림", data={"step": "list"})
        return [r for r in self.listed if r["total"] == total]


def test_all_found_archives_and_records_numbers(tmp_path):
    con = setup_db(tmp_path, [("b1", "가사", "111-11-11111", 1000), ("b2", "나사", "222-22-22222", 2000)])
    web = FakeWeb([{"no": "N1", "total": 1000}, {"no": "N2", "total": 2000}])
    rc, out = archive_checked(con, tmp_path, ["f.xls"], web)
    assert rc == 0 and not (tmp_path / "f.xls").exists() and (tmp_path / "uploaded" / "manual_f.xls").exists()
    assert dict(con.execute("SELECT block_id, statement_no FROM issue_file_blocks")) == {"b1": "N1", "b2": "N2"}
    assert con.execute("SELECT auto_status FROM issue_files").fetchone() == ("사람 업로드",)
    assert web.calls[0] == ("2026-11-29", "111-11-11111", 1000)


def test_missing_keeps_file_and_says_upload(tmp_path):
    con = setup_db(tmp_path, [("b1", "가사", "111-11-11111", 1000), ("b2", "나사", "222-22-22222", 2000)])
    rc, out = archive_checked(con, tmp_path, ["f.xls"], FakeWeb([{"no": "N1", "total": 1000}]))
    assert rc == 1 and (tmp_path / "f.xls").exists()
    assert any("경리나라에 없음 — gyeongri upload 필요" in line for line in out)
    assert dict(con.execute("SELECT block_id, statement_no FROM issue_file_blocks")) == {"b1": "N1", "b2": None}


def test_already_used_number_not_reused_and_list_failure(tmp_path):
    con = setup_db(tmp_path, [("b1", "가사", "111-11-11111", 1000)])
    con.execute("INSERT INTO issue_file_blocks(block_id, file_name, statement_no) VALUES('old', 'g.xls', 'N1')")
    rc, _ = archive_checked(con, tmp_path, ["f.xls"], FakeWeb([{"no": "N1", "total": 1000}]))
    assert rc == 1 and (tmp_path / "f.xls").exists()   # 다른 묶음에 이미 쓴 번호 = 이 명세표 아님
    rc, out = archive_checked(con, tmp_path, ["f.xls"], FakeWeb(None))
    assert rc == 1 and any("목록 조회 실패" in line for line in out)


def test_old_pending_and_summary(tmp_path):
    con = setup_db(tmp_path, [("b9", "다사", "333-33-33333", 500)], created="2026-11-28T09:00:00")
    old = (datetime.now() - timedelta(hours=30)).isoformat(timespec="seconds")
    new = datetime.now().isoformat(timespec="seconds")
    con.executemany("INSERT INTO rows(row_id, block_id, client_resolved, status, pending_at) VALUES(?,?,?,?,?)",
                    [("r1", "B1", "가사", ST_PENDING, old), ("r2", "B1", "가사", ST_PENDING, old),
                     ("r3", "B2", "나사", ST_PENDING, new)])
    assert old_pending(con) == ["가사", "다사"]   # 묶음당 하나, 미업로드 파일 묶음 포함
    st = {"quotes": {"자동": 0, "확인": 0, "수정": 0}, "files": 0, "sheets": 0, "pending": {}, "ai_calls": 0,
          "ai_cost": 0.0, "errors": 0, "old_pending": old_pending(con)}
    assert "오래된 발행대기 2건(가사, 다사)" in notifier.summary_text(datetime.now().date(), st)


# ---------------------------------------------------------------- --no-file · 시트 W열
from issuer.outbox import archive_manual  # noqa: E402


def test_no_file_marks_manual_without_file(tmp_path):
    con = setup_db(tmp_path, [("b1", "가사", "111-11-11111", 1000)])
    con.execute("UPDATE issue_files SET auto_status='실패', auto_step='로그인'")
    (tmp_path / "f.xls").unlink()
    assert "파일 없음 — 건너뜀" in archive_manual(con, tmp_path, "f.xls")       # 옵션 없으면 그대로
    assert con.execute("SELECT auto_status FROM issue_files").fetchone() == ("실패",)
    msg = archive_manual(con, tmp_path, "f.xls", no_file=True)
    assert msg == "f.xls: 파일 없음 — issue_files '실패' → '사람 업로드' 표시"
    assert con.execute("SELECT auto_status, auto_step FROM issue_files").fetchone() == ("사람 업로드", "파일 없음")
    assert archive_manual(con, tmp_path, "f.xls", no_file=True) == "f.xls: 이미 '사람 업로드'"
    assert "기록 없음" in archive_manual(con, tmp_path, "zz.xls", no_file=True)


def test_no_file_excluded_from_old_pending(tmp_path):
    con = setup_db(tmp_path, [("b9", "다사", "333-33-33333", 500)], created="2026-11-28T09:00:00")
    assert old_pending(con) == ["다사"]
    (tmp_path / "f.xls").unlink()
    archive_manual(con, tmp_path, "f.xls", no_file=True)
    assert old_pending(con) == []   # 사람이 올렸다고 표시한 파일은 미업로드로 안 셈


def test_archive_writes_numbers_to_sheet(tmp_path):
    con = setup_db(tmp_path, [("b1", "가사", "111-11-11111", 1000), ("b2", "나사", "222-22-22222", 2000)])
    con.execute("UPDATE issue_file_blocks SET statement_no='N0' WHERE block_id='b2'")   # 아침에 번호만 기록됨
    got = []

    def write(blocks):
        got.extend((b["block_id"], b["no"], b["row_ids"]) for b in blocks)
        return {"imgagong/당월": [("W12", b["no"]) for b in blocks]}

    rc, out = archive_checked(con, tmp_path, ["f.xls"], FakeWeb([{"no": "N1", "total": 1000}]), write_numbers=write)
    assert rc == 0 and got == [("b1", "N1", ["b1"]), ("b2", "N0", ["b2"])]
    assert "  시트 명세표번호: imgagong/당월 W12=N1, imgagong/당월 W12=N0" in out


def test_archive_sheet_write_failure_is_warning_only(tmp_path):
    con = setup_db(tmp_path, [("b1", "가사", "111-11-11111", 1000)])

    def boom(blocks):
        raise RuntimeError("시트 안 열림")

    rc, out = archive_checked(con, tmp_path, ["f.xls"], FakeWeb([{"no": "N1", "total": 1000}]), write_numbers=boom)
    assert rc == 0 and (tmp_path / "uploaded" / "manual_f.xls").exists()
    assert any("시트 명세표번호 쓰기 실패" in line for line in out)


def test_write_sheets_numbers_only():
    """numbers_only: 명세표번호 칸만 (상태·작성자 안 씀)."""
    con = sqlite3.connect(":memory:")
    schema.migrate(con)
    con.execute("INSERT INTO rows(row_id, row_number, status) VALUES('abcd1234', 5, '견적완료')")
    cols = {"client": 2, "author": 12, "status": 20, "statement_no": 23, "row_id": 24}
    cfg = {"sheets": {"imgagong": {"columns": cols, "data_start_row": 3, "hash_columns": ["client"]}}}

    from tests.test_status_rename_cycle import RecWS
    rows = [[""] * 24 for _ in range(4)]   # 2~5행
    rows[3][23] = "abcd1234"
    ws = RecWS(rows, [""] * 24)
    ws.title = "당월"
    out = record.write_sheets(con, cfg, [{"sheet": "imgagong", "tab": "당월", "no": "N1", "row_ids": ["abcd1234"]}],
                              wss={"imgagong": ws}, numbers_only=True)
    assert [(u["range"], u["values"][0][0]) for b in ws.batches for u in b] == [("W5", "N1")]
    assert out == {"imgagong/당월": [("W5", "N1")]}
