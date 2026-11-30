"""gyeongri 업로드·목록·색·담당자 판별 로직 (브라우저 없음): 파일·화면 대조, 저장 결과 해석, 중복 판단, 색 매핑,
목록 줄 요약, 업로드 뒤 DB 기록, 프로필 설정."""
import schema
import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from gyeongri import cli, record
from gyeongri import statements as st
from gyeongri import web as gw

FIX = Path(__file__).parent / "fixtures" / "gyeongri"


def S(day="2026-11-27", client="(주)선기산업", reg="134-81-73862", n=1, supply=478000, tax=47800):
    return {"date": day, "client": client, "reg_no": reg, "n_items": n, "supply": supply, "tax": tax,
            "total": supply + tax}


def cell_row(vals: dict, err: dict | None = None):
    """화면 표 한 줄 (HEADERS 순서 20칸)."""
    return [{"t": str(vals.get(h, "")), "e": (err or {}).get(h, "")} for h in st.HEADERS]


# ---------------------------------------------------------------- 파일 읽기
def test_read_xls_fixtures():
    a = st.read_xls_statements(FIX / "A_1줄.xls")
    assert a == [{"date": "2026-11-26", "client": "테스트거래처(삼화)", "reg_no": "247-81-03793", "n_items": 1,
                  "supply": 39290, "tax": 3929, "total": 43219}]
    b = st.read_xls_statements(FIX / "B_1장3줄.xls")
    assert len(b) == 1 and b[0]["n_items"] == 3 and b[0]["total"] == 153802
    c = st.read_xls_statements(FIX / "C_2장.xls")
    assert [x["total"] for x in c] == [89188, 151844]


def test_read_xls_rejects_wrong_header(tmp_path):
    import xlwt
    wb = xlwt.Workbook()
    wb.add_sheet("Sheet1").write(0, 0, "아무거나")
    f = tmp_path / "x.xls"
    wb.save(str(f))
    with pytest.raises(ValueError, match="헤더"):
        st.read_xls_statements(f)


# ---------------------------------------------------------------- 화면 표 → 명세표
def test_grid_statements_groups_and_errors():
    cells = [
        cell_row({"거래일자": "2026-11-27", "거래처명": "(주)선기산업", "사업자번호": "134-81-73862", "품목명": "시린더호닝",
                  "공급가액": "478000", "세액": "47800"}),
        cell_row({"품목월일": "1127", "품목명": "추가", "공급가액": "10,000", "세액": "1,000"},
                 {"단가": "단가를 확인하세요"}),
        cell_row({"거래일자": "2026-11-28", "거래처명": "율산정공", "사업자번호": "139-02-76699", "품목명": "호닝",
                  "공급가액": "130000", "세액": "13000"}),
    ]
    stmts, errs = st.grid_statements(cells)
    assert [(s["client"], s["n_items"], s["total"]) for s in stmts] == [("(주)선기산업", 2, 536800), ("율산정공", 1, 143000)]
    assert errs == ["2줄 단가: 단가를 확인하세요"]


# ---------------------------------------------------------------- 대조
def test_compare_upload_match_ignores_order_and_name_spacing():
    ours = [S(), S(client="율산정공", reg="139-02-76699", supply=130000, tax=13000)]
    grid = [S(client="율산 정공", reg="139-02-76699", supply=130000, tax=13000), S(client="㈜선기산업")]
    assert st.compare_upload(ours, grid) == []


def test_compare_upload_total_and_client_mismatch():
    assert st.compare_upload([S()], [S(supply=470000, tax=47000)]) == \
        ["합계 다름 (주)선기산업: 파일 525,800 / 화면 517,000"]
    probs = st.compare_upload([S()], [S(client="다른회사", reg="111-11-11111")])
    assert probs[0].startswith("화면에 없음: 2026-11-27 (주)선기산업") and probs[1].startswith("파일에 없는 줄이 화면에")


def test_compare_upload_count_items_and_grid_errors():
    probs = st.compare_upload([S()], [S(n=2)], ["1줄 단가: 오류"])
    assert probs == ["화면 오류 표시: 1줄 단가: 오류", "품목 수 다름 (주)선기산업: 파일 1 / 화면 2"]
    assert st.compare_upload([S(), S(day="2026-11-28")], [S()])[0] == "명세표 수 다름: 파일 2 / 화면 1"


# ---------------------------------------------------------------- 저장 결과 해석
@pytest.mark.parametrize("msgs, status, count", [
    (["2건이 정상적으로 등록되었습니다."], "성공", 2),
    (["거래명세표 1 건 저장 완료"], "성공", 1),
    (["등록되었습니다."], "성공", None),
    (["오류건이 있습니다. 엑셀 수정 후 다시 등록해 주세요."], "실패", None),
    (["1건 등록되었습니다.", "1건 실패"], "실패", None),
    (["저장 할 항목이 없습니다. 저장항목을 확인해주세요."], "실패", None),
    ([], "불명", None),
    (["처리중입니다"], "불명", None),
])
def test_interpret_save_result(msgs, status, count):
    r = st.interpret_save_result(msgs)
    assert (r["status"], r["count"]) == (status, count)


def test_final_upload_status():
    ok, fail, unk = ({"status": s} for s in ("성공", "실패", "불명"))
    assert st.final_upload_status(ok, 2, 2) == "성공"
    assert st.final_upload_status(unk, 2, 2) == "성공"     # 알림은 못 읽었어도 목록에 다 보이면
    assert st.final_upload_status(ok, 2, 1) == "불명"       # 일부만 보임 → 멈춤
    assert st.final_upload_status(unk, 1, 0) == "불명"
    assert st.final_upload_status(fail, 1, 0) == "실패"
    assert st.final_upload_status(fail, 1, 1) == "불명"     # 알림은 실패인데 목록엔 생김 → 사람 확인


# ---------------------------------------------------------------- 목록 줄·중복
ROW = {"TRANS_STAT_SEQ": "202611271633540310010874", "REGS_DATE": "20261127", "BUYR_CORP_NM": "주식회사 정화프레스",
       "BUYR_CORP_NO": "1438107274", "CHRG_AMT": "160000", "TAX_AMT": "16000", "SUM_AMT": "176000",
       "ITEM_NM_INFM": "BLOCK 막힘형호닝", "DTL_CNT": "1", "COLOR_NM": "하얀색", "SELR_CHRG_NM": "송홍조", "MEMO": "m"}


def test_row_summary():
    r = st.row_summary(ROW, "ico_memo color_yellow")
    assert r["no"] == "202611271633540310010874" and r["date"] == "2026-11-27" and r["total"] == 176000
    assert (r["color"], r["color_label"], r["color_nm"], r["manager"], r["n_items"]) == \
        ("yellow", "노랑", "하얀색", "송홍조", 1)


def test_match_row_by_reg_name_total():
    r = st.row_summary(ROW, "ico_memo color_white")
    assert st.match_row(r, "2026-11-27", "143-81-07274", 176000)
    assert st.match_row(r, "20261127", "정화프레스")
    assert st.match_row(r, None, "(주)정화프레스")
    assert not st.match_row(r, "2026-11-28")
    assert not st.match_row(r, None, None, 176001)
    assert not st.match_row(r, None, "143-81-00000")


def test_find_duplicates():
    listed = [st.row_summary(ROW)]
    ours = [S(client="주식회사 정화프레스", reg="143-81-07274", supply=160000, tax=16000), S()]
    dups = st.find_duplicates(ours, listed)
    assert len(dups) == 1 and dups[0][1]["no"] == ROW["TRANS_STAT_SEQ"]
    assert st.find_duplicates([S(client="정화프레스", reg="", supply=160000, tax=16000)], listed)  # 번호 없으면 이름
    assert not st.find_duplicates([S(client="주식회사 정화프레스", reg="143-81-07274", supply=160000, tax=0)], listed)


# ---------------------------------------------------------------- 색·담당자
@pytest.mark.parametrize("name, code", [("노랑", "yellow"), ("노란색", "yellow"), ("yellow", "yellow"),
                                        ("초록", "green"), ("빨간 색", "red"), ("하얀색", "white"), ("BLUE", "blue")])
def test_color_code(name, code):
    assert st.color_code(name) == code


def test_color_code_config_override_and_unknown():
    assert st.color_code("급함", {"급함": "red"}) == "red"
    with pytest.raises(ValueError, match="모르는 색"):
        st.color_code("보라")
    with pytest.raises(ValueError):
        st.color_code("급함", {"급함": "purple"})
    assert st.icon_color("ico_memo color_orange") == "orange" and st.icon_color("") == ""
    assert st.color_label("green") == "초록"


def test_manager_available():
    assert st.manager_available("송홍조", ["송홍조 (나)", "김철수"])
    assert not st.manager_available("AI", ["송홍조"])
    assert st.manager_available("AI", ["AI"])


# ---------------------------------------------------------------- 업로드 뒤 기록
def _db():
    con = sqlite3.connect(":memory:")
    schema.migrate(con)
    con.execute("INSERT INTO issue_files(file_name, created_at, path, n_blocks, n_lines, total)"
                " VALUES ('f.xls', 't', 'p', 2, 2, 0)")
    for bid, client, reg, day, sup, tax, rids in (("b1", "(주)선기산업", "134-81-73862", "2026-11-27", 478000, 47800,
                                                   ["r1", "r2"]),
                                                  ("b2", "율산정공", "139-02-76699", "2026-11-26", 130000, 13000, ["r3"])):
        con.execute("INSERT INTO issue_file_blocks(block_id, file_name, sheet, tab, client, reg_no, block_date, n_lines,"
                    " supply, tax, row_ids) VALUES (?, 'f.xls', 'imgagong', '당월', ?, ?, ?, 1, ?, ?, ?)",
                    (bid, client, reg, day, sup, tax, json.dumps(rids)))
    for rid, status in (("r1", "명세표발행대기"), ("r2", "명세표발행대기"), ("r3", "")):
        con.execute("INSERT INTO rows(row_id, sheet, status) VALUES (?, 'imgagong', ?)", (rid, status))
    return con


def test_match_blocks_and_record_upload_db():
    con = _db()
    blocks = record.file_blocks(con, "f.xls")
    matched = [(S(), {"no": "N1"}), (S(day="2026-11-26", client="율산정공", reg="139-02-76699",
                                       supply=130000, tax=13000), {"no": "N2"})]
    assigned, missing = record.match_blocks(blocks, matched)
    assert [(b["block_id"], b["no"]) for b in assigned] == [("b1", "N1"), ("b2", "N2")] and missing == []
    record.record_upload_db(con, "f.xls", assigned, "AI", now="2026-11-29T12:00:00")
    assert con.execute("SELECT uploaded_at, statement_nos FROM issue_files").fetchone() == \
        ("2026-11-29T12:00:00", '["N1", "N2"]')
    assert con.execute("SELECT block_id, statement_no, issued_at FROM issue_file_blocks ORDER BY block_id").fetchall() == \
        [("b1", "N1", "2026-11-29T12:00:00"), ("b2", "N2", "2026-11-29T12:00:00")]
    rows = dict((r[0], r[1:]) for r in con.execute("SELECT row_id, status, author, issued_at FROM rows"))
    assert rows["r1"] == ("명세표발행완료(AI)", "AI", "2026-11-29T12:00:00")     # 첫 행만 작성자 AI
    assert rows["r2"] == ("명세표발행완료(AI)", None, "2026-11-29T12:00:00")
    assert rows["r3"] == ("", None, None)                                      # 사람처리(빈 상태) 행은 그대로
    assert cli.statement_dates(con, ["N1", "X"]) == {"N1": "2026-11-27"}
    assert cli.uploads_today(con, date(2026, 11, 29)) == (1, 2)
    assert cli.uploads_today(con, date(2026, 11, 30)) == (0, 0)


def test_match_blocks_missing_when_total_differs():
    con = _db()
    assigned, missing = record.match_blocks(record.file_blocks(con, "f.xls"), [(S(supply=1), {"no": "N1"})])
    assert assigned == [] and [b["block_id"] for b in missing] == ["b1", "b2"]


def test_move_uploaded(tmp_path):
    con = _db()
    f = tmp_path / "f.xls"
    f.write_text("x")
    dest = record.move_uploaded(con, f, tmp_path)
    assert dest == tmp_path / "uploaded" / "f.xls" and dest.exists() and not f.exists()
    assert con.execute("SELECT path FROM issue_files").fetchone()[0] == str(dest)


# ---------------------------------------------------------------- 크롬 프로필 설정
def test_profile_prefs(tmp_path):
    assert not gw.profile_prefs_ok(tmp_path)
    assert gw.apply_profile_prefs(tmp_path)
    assert gw.profile_prefs_ok(tmp_path)
    assert not gw.apply_profile_prefs(tmp_path)   # 이미 적용됨
    p = gw.prefs_path(tmp_path)
    data = json.loads(p.read_text(encoding="utf-8"))
    data["profile"]["password_manager_enabled"] = True
    data["other"] = {"keep": 1}
    p.write_text(json.dumps(data), encoding="utf-8")
    assert gw.apply_profile_prefs(tmp_path)
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["profile"]["password_manager_enabled"] is False and data["credentials_enable_service"] is False
    assert data["other"] == {"keep": 1}


def test_load_config_new_sections():
    c = gw.load_config(Path("없는파일.yaml"))
    assert c["upload"]["file_input"] == "#ATTFILE" and c["color"]["save"] == "#memoSetBtn"
    assert c["list"]["start"] == "#txtSrcStartDt" and c["users"]["path"] == [["기초정보", "사용자관리"]]
    assert c["pace"] == [0.4, 1.5]
