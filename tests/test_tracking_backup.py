"""명세표번호(TRANS_STAT_SEQ) 기준 추적 + DB 마이그레이션 자동 백업.

- 번호로 찾기: 조회 기간 단계(힌트 날짜 → 등록일 → 넓게), 날짜가 바뀌어도 번호로 찾음, 못 찾아도 오류 아님.
- sync 기록(apply_lookup)·월말 대조(link_issued)가 번호로 다시 읽은 지금 거래일·합계를 씀.
- dbmigrate: 바뀔 게 있을 때만 백업, 메모리·빈 DB 제외, 한 프로세스 중복 방지, 30개 넘으면 오래된 것부터 삭제.
"""
import json
import os
import sqlite3
import time
from datetime import date, datetime

import pytest

import dbmigrate
import feedback
import watcher
from gyeongri import record
from gyeongri import statements as st
from gyeongri.web import GyeongriWeb, StepResult

NO1 = "202611291205320310023177"
NO2 = "202611291211240310023178"


# ---------------------------------------------------------------- 번호로 찾기
def test_seq_day():
    assert st.seq_day(NO1) == date(2026, 11, 29)
    assert st.seq_day("abc") is None and st.seq_day("20261399000000") is None


def test_locate_ranges_narrow_to_wide():
    r = st.locate_ranges([NO1, "X"], {NO1: "2026-11-27"}, today=date(2026, 11, 29))
    assert r == [("2026-11-27", "2026-11-27", [NO1]), ("2026-11-29", "2026-11-29", [NO1]),
                 ("2026-08-29", "2026-12-30", [NO1, "X"])]


def _web_with(rows_by_range):
    w = GyeongriWeb.__new__(GyeongriWeb)
    calls = []

    def find(a, client=None, total=None, end=None):
        calls.append((a, end))
        return rows_by_range.get((a, end), [])
    w.find_statements = find
    return w, calls


def test_locate_follows_changed_date_by_number():
    # 사람이 거래일을 11-27 → 12-02 로 바꿈: 힌트(11-27)·등록일(11-29)엔 없고 넓은 범위에서 번호로 찾음
    moved = {"no": NO1, "date": "2026-12-02", "client": "(주)선기산업", "total": 525800}
    other_same = {"no": "OTHER", "date": "2026-11-27", "client": "(주)선기산업", "total": 525800}
    w, calls = _web_with({("2026-11-27", "2026-11-27"): [other_same],
                          ("2026-08-29", "2026-12-30"): [moved, other_same]})
    import gyeongri.statements as gs
    orig = gs.locate_ranges
    gs.locate_ranges = lambda nos, hints: orig(nos, hints, today=date(2026, 11, 29))
    try:
        got = w.locate([NO1], {NO1: "2026-11-27"})
    finally:
        gs.locate_ranges = orig
    assert got == {NO1: moved}                     # 같은 날·같은 거래처·같은 합계 다른 명세표(OTHER)는 무시
    assert calls == [("2026-11-27", "2026-11-27"), ("2026-11-29", "2026-11-29"), ("2026-08-29", "2026-12-30")]


def test_locate_stops_early_and_missing_is_not_error():
    found = {"no": NO1, "date": "2026-11-27", "client": "a", "total": 1}
    w, calls = _web_with({("2026-11-27", "2026-11-27"): [found]})
    assert w.locate([NO1], {NO1: "2026-11-27"}) == {NO1: found}
    assert len(calls) == 1
    w2, _ = _web_with({})
    assert w2.lookup_numbers([NO2], {}) == {NO2: None}


def test_locate_ui_failure_propagates():
    w = GyeongriWeb.__new__(GyeongriWeb)
    w.find_statements = lambda *a, **k: StepResult(False, "목록 화면 아님")
    assert isinstance(w.locate([NO1]), StepResult)


# ---------------------------------------------------------------- sync 기록·월말 대조
def _db():
    con = sqlite3.connect(":memory:")
    record.ensure_upload_columns(con)
    feedback.ensure_columns(con)
    con.execute("INSERT INTO issue_files(file_name, created_at, uploaded_at) VALUES('f', '2026-11-29T09:00', "
                "'2026-11-29T12:05')")
    for bid, no, bdate, sup, tax, client in (("b1", NO1, "2026-11-29", 478000, 47800, "(주)선기산업"),
                                             ("b2", NO2, "2026-11-29", 3300000, 330000, "엠디에스")):
        con.execute("INSERT INTO issue_file_blocks(block_id, file_name, block_date, reg_no, supply, tax, statement_no,"
                    " client, row_ids) VALUES(?, 'f', ?, '134-81-73862', ?, ?, ?, ?, '[]')",
                    (bid, bdate, sup, tax, no, client))
    return con


def test_numbered_blocks_and_apply_lookup_notes():
    con = _db()
    blocks = record.numbered_blocks(con, "2026-11-01")
    assert [b["statement_no"] for b in blocks] == [NO1, NO2]
    assert record.numbered_blocks(con, "2026-12-01") == []
    found = {NO1: {"date": "2026-12-02", "total": 525800}, NO2: None}
    notes = record.apply_lookup(con, blocks, found, now="2026-12-03T10:00:00")
    assert notes == [f"{NO1} (주)선기산업: 거래일 2026-11-29 → 2026-12-02",
                     f"{NO2} 엠디에스: 경리나라 목록에서 못 찾음 (지워졌거나 조회 범위 밖)"]
    assert con.execute("SELECT block_id, gy_date, gy_total, gy_status FROM issue_file_blocks ORDER BY block_id").fetchall() \
        == [("b1", "2026-12-02", 525800, "있음"), ("b2", None, None, "못 찾음")]
    # 다시 돌려도 같은 값이면 설명 없음
    assert record.apply_lookup(con, record.numbered_blocks(con), found) == []


def test_link_issued_uses_current_date_from_number_lookup():
    con = _db()
    con.execute("INSERT INTO statements(date, client, reg_no, total, issued_by) VALUES"
                " ('2026-12-02', 'x', '134-81-73862', 525800, 'AI')")
    assert feedback.link_issued(con) == (0, 1)          # 우리가 올린 날짜(11-29)로는 못 짝지음 — 오류 아님
    record.apply_lookup(con, record.numbered_blocks(con), {NO1: {"date": "2026-12-02", "total": 525800}})
    assert feedback.link_issued(con) == (1, 1)          # 번호로 다시 읽은 지금 거래일로 연결
    assert con.execute("SELECT statement_no, block_id FROM statements").fetchone() == (NO1, "b1")


# ---------------------------------------------------------------- DB 마이그레이션 백업
@pytest.fixture(autouse=True)
def _reset():
    dbmigrate.reset()
    yield
    dbmigrate.reset()


def _old_db(path):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE rows(row_id TEXT PRIMARY KEY, sheet TEXT, tab TEXT, row_number INTEGER, fingerprint TEXT,"
                " first_seen TEXT, last_change TEXT, status TEXT, author TEXT, issued_at TEXT)")
    con.execute("INSERT INTO rows(row_id, sheet) VALUES('r1', 's')")
    con.commit()
    return con


def test_backup_before_schema_change(tmp_path):
    con = _old_db(tmp_path / "agent.db")
    watcher.ensure_columns(con)
    files = list((tmp_path / "backups").glob("agent_*.db"))
    assert len(files) == 1 and "_+issue_files+" in files[0].name
    old = sqlite3.connect(files[0])
    assert len([r[1] for r in old.execute("PRAGMA table_info(rows)")]) == 10            # 바뀌기 전 그대로
    assert "issue_files" not in {r[0] for r in old.execute("SELECT name FROM sqlite_master")}
    assert old.execute("SELECT row_id, sheet FROM rows").fetchall() == [("r1", "s")]
    old.close()
    dbmigrate.reset()
    watcher.ensure_columns(con)                          # 바뀔 것 없음 → 백업 없음
    assert len(list((tmp_path / "backups").glob("agent_*.db"))) == 1


def test_no_backup_for_memory_or_empty_db(tmp_path):
    watcher.ensure_columns(sqlite3.connect(":memory:"))
    watcher.ensure_columns(sqlite3.connect(tmp_path / "new.db"))
    assert not (tmp_path / "backups").exists()


def test_dedupe_within_process(tmp_path):
    con = _old_db(tmp_path / "agent.db")
    assert dbmigrate.before_migration(con, "CREATE TABLE IF NOT EXISTS a(x)") is not None
    con.execute("CREATE TABLE IF NOT EXISTS a(x)")
    assert dbmigrate.before_migration(con, "CREATE TABLE IF NOT EXISTS b(x)") is None   # 10분 안 → 한 번만
    dbmigrate.reset()
    assert dbmigrate.before_migration(con, "CREATE TABLE IF NOT EXISTS b(x)") is not None


def test_pending_and_names(tmp_path):
    con = _old_db(tmp_path / "agent.db")
    assert dbmigrate.pending(con, "CREATE TABLE IF NOT EXISTS rows(x); CREATE TABLE IF NOT EXISTS z(y)",
                             {"rows": {"sheet": "TEXT", "block_id": "TEXT"}, "nope": {"a": "TEXT"}}) == ["+z", "rows.block_id"]
    p = dbmigrate.backup(con, "issue files/새 칸", now=datetime(2026, 11, 29, 12, 0, 0))
    assert p.name == "agent_20261129_120000_issue_files_새_칸.db"
    assert dbmigrate.backup(con, "issue files/새 칸", now=datetime(2026, 11, 29, 12, 0, 0)).name == \
        "agent_20261129_120000_issue_files_새_칸_2.db"


def test_prune_keeps_newest_30(tmp_path):
    folder = tmp_path / "backups"
    folder.mkdir()
    for i in range(33):
        f = folder / f"agent_202611{i:02d}_000000_x.db"
        f.write_text("x")
        os.utime(f, (time.time() - (40 - i) * 60, time.time() - (40 - i) * 60))
    (folder / "other_1.db").write_text("x")
    gone = dbmigrate.prune(folder, "agent", keep=30)
    assert [p.name for p in gone] == ["agent_20261100_000000_x.db", "agent_20261101_000000_x.db",
                                      "agent_20261102_000000_x.db"]
    assert len(list(folder.glob("agent_*.db"))) == 30 and (folder / "other_1.db").exists()
