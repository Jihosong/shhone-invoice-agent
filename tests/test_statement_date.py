"""명세표 일자 규칙 (issue.statement_date): issue = 파일 만드는 날(발행일, 기본) / intake = 블록 A열 입고일(예전).

발행일 적용·여러 입고일 묶음 → 한 날짜·intake 되돌림·기록(발행일·입고일)·중복 판정 강화(우리 명세표번호 제외, 같은 날 둘)·
월말 import 연결(link_issued)·시트 학습 줄 대체(row_id → 묶음 명세표 일자)·outbox archive.
"""
import json
import sqlite3
from datetime import date

import xlrd

import feedback
import sheet_lines
from gyeongri import record
from gyeongri import statements as st
from issuer.outbox import MANUAL_STATUS, Issuer, archive_manual
from tests import test_issuer as ti

ISSUE_DAY = date(2026, 11, 29)


def rig_for(rows, mode=None):
    rig = ti.Rig(rows)
    cfg = {"sheets": {"t": ti.SCFG}, "common": {"author_ai_value": "AI"}, "issue": {"memo_text": ti.MEMO}}
    if mode:
        cfg["issue"]["statement_date"] = mode
    rig.iss = Issuer(cfg, rig.w.con, today=ISSUE_DAY)
    return rig


def xls_rows(path):
    sh = xlrd.open_workbook(str(path)).sheet_by_index(0)
    return [sh.row_values(i) for i in range(1, sh.nrows)]


# ---------------------------------------------------------------- 발행일
def test_issue_date_used_for_statement_and_item_day(tmp_path):
    rig = rig_for([ti.r("11/24", ti.CLIENT, "80x90", "760", "1개")]).quoted().finish()
    path = rig.cycle(bundle=True, out=tmp_path)
    rows = xls_rows(path)
    assert rows[0][0] == "2026-11-29" and rows[0][7] == "1129"          # 거래일자·품목월일 = 발행일
    assert rig.db("SELECT block_date, intake_date FROM issue_file_blocks") == [("2026-11-29", "2026-11-24")]
    assert rig.db("SELECT issue_date, intake_dates FROM issue_files") == [("2026-11-29", "2026-11-24")]


def test_multi_line_block_one_date(tmp_path):
    rows = [ti.r("11/24", ti.CLIENT, "40x50", "500", "5개"), ti.r("", "", "50x60", "500", "2개"),
            ti.r("", "", "70x80", "500", "2개", "소관")]
    rig = rig_for(rows).quoted().finish()
    path = rig.cycle(bundle=True, out=tmp_path)
    got = xls_rows(path)
    assert got[0][0] == "2026-11-29" and [r[7] for r in got] == ["1129"] * 3


def test_blocks_of_different_intake_days_share_issue_day(tmp_path):
    rows = [ti.r("11/24", ti.CLIENT, "80x90", "760", "1개"), ti.r("11/25", ti.CLIENT, "40x50", "500", "5개")]
    rig = rig_for(rows).quoted().finish()
    path = rig.cycle(bundle=True, out=tmp_path)
    assert [s["date"] for s in st.read_xls_statements(path)] == ["2026-11-29", "2026-11-29"]
    assert sorted(rig.db("SELECT intake_date FROM issue_file_blocks")) == [("2026-11-24",), ("2026-11-25",)]
    assert rig.db("SELECT intake_dates FROM issue_files") == [("2026-11-24,2026-11-25",)]


def test_intake_setting_restores_old_behavior(tmp_path):
    rig = rig_for([ti.r("11/24", ti.CLIENT, "80x90", "760", "1개")], mode="intake").quoted().finish()
    path = rig.cycle(bundle=True, out=tmp_path)
    rows = xls_rows(path)
    assert rows[0][0] == "2026-11-24" and rows[0][7] == "1124"
    assert rig.db("SELECT block_date, intake_date FROM issue_file_blocks") == [("2026-11-24", "2026-11-24")]


def test_statement_date_mode_parse():
    con = sqlite3.connect(":memory:")
    base = {"sheets": {}, "common": {}}
    assert Issuer({**base, "issue": {}}, con).statement_date_mode == "issue"
    assert Issuer({**base, "issue": {"statement_date": "INTAKE"}}, con).statement_date_mode == "intake"
    assert Issuer({**base, "issue": {"statement_date": "엉뚱"}}, con).statement_date_mode == "issue"


# ---------------------------------------------------------------- 중복 판정
def S(client="(주)선기산업", reg="134-81-73862", total=525800, day="2026-11-29"):
    return {"date": day, "client": client, "reg_no": reg, "n_items": 1, "total": total}


def L(no, client="(주)선기산업", reg="1348173862", total=525800, day="2026-11-29"):
    return {"no": no, "date": day, "client": client, "reg_no": reg, "total": total}


def test_duplicates_exclude_our_recorded_numbers():
    listed = [L("N1")]
    assert st.find_duplicates([S()], listed, exclude_nos={"N1"}) == []      # 우리가 올린 것 → 중복 아님
    dups = st.find_duplicates([S()], listed + [L("X9")], exclude_nos={"N1"})
    assert [r["no"] for _, r in dups] == ["X9"]                             # 그래도 같은 게 있으면 중복 의심


def test_duplicates_same_day_twice_each_row_once():
    ours = [S(), S()]
    assert [r["no"] for _, r in st.find_duplicates(ours, [L("A"), L("B")])] == ["A", "B"]
    assert [r["no"] for _, r in st.find_duplicates(ours, [L("A")])] == ["A"]   # 하나만 있으면 하나만 짝


def test_known_statement_nos():
    con = sqlite3.connect(":memory:")
    record.ensure_upload_columns(con)
    con.execute("INSERT INTO issue_files(file_name, statement_nos) VALUES('a', '[\"N1\", \"N2\"]')")
    con.execute("INSERT INTO issue_file_blocks(block_id, file_name, statement_no) VALUES('b', 'a', 'N3')")
    assert st.known_statement_nos(con) == {"N1", "N2", "N3"}
    assert st.known_statement_nos(sqlite3.connect(":memory:")) == set()


# ---------------------------------------------------------------- 월말 import 연결
def _import_db():
    con = sqlite3.connect(":memory:")
    record.ensure_upload_columns(con)
    feedback.ensure_columns(con)
    for bid, bdate, intake, reg, sup, tax, no, rids in (
            ("b1", "2026-11-29", "2026-11-24", "134-81-73862", 478000, 47800, "N1", ["r1"]),
            ("b2", "2026-11-29", "2026-11-25", "134-81-73862", 478000, 47800, "N2", ["r2"]),
            ("b3", "2026-11-28", "2026-11-20", "139-02-76699", 130000, 13000, None, ["r3"])):
        con.execute("INSERT INTO issue_file_blocks(block_id, file_name, block_date, intake_date, reg_no, supply, tax,"
                    " statement_no, row_ids) VALUES(?, 'f', ?, ?, ?, ?, ?, ?, ?)",
                    (bid, bdate, intake, reg, sup, tax, no, json.dumps(rids)))
    for d, reg, total, by in (("2026-11-29", "134-81-73862", 525800, "AI"), ("2026-11-29", "134-81-73862", 525800, "AI"),
                              ("2026-11-28", "139-02-76699", 143000, "AI"), ("2026-11-29", "139-02-76699", 143000, None),
                              ("2026-11-24", "134-81-73862", 525800, "AI")):
        con.execute("INSERT INTO statements(date, client, reg_no, total, issued_by) VALUES(?, 'x', ?, ?, ?)",
                    (d, reg, total, by))
    return con


def test_link_issued_by_statement_date_reg_total():
    con = _import_db()
    assert feedback.link_issued(con) == (3, 4)
    got = con.execute("SELECT date, intake_date, statement_no, block_id FROM statements ORDER BY id").fetchall()
    assert got == [("2026-11-29", "2026-11-24", "N1", "b1"), ("2026-11-29", "2026-11-25", "N2", "b2"),
                   ("2026-11-28", "2026-11-20", None, "b3"), ("2026-11-29", None, None, None),
                   ("2026-11-24", None, None, None)]      # 입고일(11-24)로는 짝짓지 않음


def test_replace_by_official_uses_block_statement_day():
    con = _import_db()
    feedback.ensure_columns(con)
    # 시트 학습 줄: 입고일(11-24)로 들어가 있던 r1, 묶음 명세표 일자는 11-29 / 공식 줄은 11-29
    con.execute("INSERT INTO lines(date, client, reg_no, dia, source, row_id, seq) VALUES"
                " ('2026-11-24', 'x', '134-81-73862', 160, 'sheet', 'r1', 1)")
    con.execute("INSERT INTO lines(date, client, reg_no, dia, source, row_id, seq) VALUES"
                " ('2026-11-24', 'x', '134-81-73862', 50, 'sheet', 'free', 1)")   # 파일에 없는 행 → 자기 날짜
    con.execute("INSERT INTO lines(date, client, reg_no, dia, source) VALUES ('2026-11-29', 'x', '134-81-73862', 160,"
                " 'export')")
    con.execute("INSERT INTO lines(date, client, reg_no, dia, source) VALUES ('2026-11-29', 'x', '134-81-73862', 50,"
                " 'export')")
    assert sheet_lines.replace_by_official(con) == 1
    assert [r[0] for r in con.execute("SELECT row_id FROM lines WHERE source='sheet'")] == ["free"]


# ---------------------------------------------------------------- outbox archive
def test_archive_manual(tmp_path):
    con = sqlite3.connect(":memory:")
    record.ensure_upload_columns(con)
    con.execute("INSERT INTO issue_files(file_name, created_at, path, n_blocks, n_lines, total)"
                " VALUES('20261126_1324.xls', 't', 'p', 1, 1, 0)")
    (tmp_path / "20261126_1324.xls").write_text("x")
    (tmp_path / "x.xls").write_text("x")
    msg = archive_manual(con, tmp_path, "20261126_1324.xls", now="2026-11-29T12:00:00")
    dest = tmp_path / "uploaded" / "manual_20261126_1324.xls"
    assert dest.exists() and not (tmp_path / "20261126_1324.xls").exists() and str(dest) in msg
    assert con.execute("SELECT path, auto_status, auto_at FROM issue_files").fetchone() == \
        (str(dest), MANUAL_STATUS, "2026-11-29T12:00:00")
    assert "이미 정리됨" in archive_manual(con, tmp_path, "20261126_1324.xls")
    assert "파일 없음" in archive_manual(con, tmp_path, "none.xls")
    assert "기록 없음" in archive_manual(con, tmp_path, "x.xls")
