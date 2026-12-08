"""gyeongri sync 거래처 목록 보강 (gyeongri/clients_sync.py) — 신규 추가, 빈 칸만 채움, 덮어쓰기·삭제 없음."""
import sqlite3

import feedback
import schema
from gyeongri import clients_sync as cs


def raw(name, reg, ceo="", addr="", tel="", cell="", dtl=""):
    return {"TRCO_CMNM": name, "TRCO_BSNN_NO": reg, "TRCO_RPPR_NM": ceo, "TRCO_RPRS_BSUN_POST_ADRS": addr,
            "TRCO_RPRS_BSUN_DTL_ADRS": dtl, "TRCO_RPRS_TLPH": tel, "TRCO_RPRS_CELL": cell}


def _db():
    con = sqlite3.connect(":memory:")
    schema.migrate(con)
    con.executemany("INSERT INTO clients(name, reg_no, n_statements, source, ceo_name, address, phone)"
                    " VALUES(?,?,?,?,?,?,?)", [
                        ("(주)가나", "111-11-11111", 5, "import", None, None, None),
                        ("다라정밀", "222-22-22222", 2, "import", "김대표", "사람이 넣은 주소", "031-000-0000"),
                        ("없는곳", "333-33-33333", 1, "manual", None, None, None),
                    ])
    con.commit()
    return con


def test_format_phone_and_entry():
    assert cs.format_phone("0319016874") == "031-901-6874"
    assert cs.format_phone("01088959354") == "010-8895-9354"
    assert cs.format_phone("0212345678") == "02-1234-5678"
    assert cs.format_phone("15881234") == "1588-1234"
    assert cs.format_phone("") == ""
    e = cs.entry_of(raw("가나", "1111111111", "홍", "경기 시흥", "", "01012345678", dtl="1동"))
    assert e == {"name": "가나", "reg_no": "111-11-11111", "ceo": "홍", "address": "경기 시흥 1동",
                 "phone": "010-1234-5678"}
    assert cs.entry_of(raw("개인", "")) is None


def test_merge_fills_only_empty_adds_new_never_overwrites_or_deletes():
    con = _db()
    st = cs.merge(con, [
        raw("가나 바뀐이름", "1111111111", "홍길동", "경기 시흥 1", "0311112222"),
        raw("다라정밀", "2222222222", "다른대표", "다른 주소", "0319999999"),
        raw("신규상사", "4444444444", "신대표", "부산 강서 2", "", "01055556666"),
        raw("사업자없음", "", "", "서울", "021234567"),
    ])
    rows = {r[1]: r for r in con.execute("SELECT name, reg_no, ceo_name, address, phone, source, n_statements FROM clients")}
    assert rows["111-11-11111"] == ("(주)가나", "111-11-11111", "홍길동", "경기 시흥 1", "031-111-2222", "import", 5)
    assert rows["222-22-22222"][2:5] == ("김대표", "사람이 넣은 주소", "031-000-0000")       # 덮어쓰지 않음
    assert rows["444-44-44444"] == ("신규상사", "444-44-44444", "신대표", "부산 강서 2", "010-5555-6666", "list", 0)
    assert "333-33-33333" in rows and len(rows) == 4                                       # 삭제 없음
    assert st["added"] == 1 and st["skipped"] == 1 and st["new_address_regs"] == 2 and st["new_phone_regs"] == 2
    again = cs.merge(con, [raw("가나", "1111111111", "x", "y", "0310000000")])
    assert again["filled_address"] == again["filled_phone"] == again["filled_ceo"] == 0
    assert cs.coverage(con) == {"rows": 4, "address": 3, "phone": 3}


def test_statement_import_keeps_address_and_phone():
    con = _db()
    cs.merge(con, [raw("가나", "1111111111", "홍", "경기 시흥 1", "0311112222")])
    feedback.replace_clients(con, [("(주)가나", "111-11-11111", 6, "2025-01-01", "2026-12-01")])
    assert con.execute("SELECT address, phone, ceo_name FROM clients WHERE reg_no='111-11-11111'").fetchone() == (
        "경기 시흥 1", "031-111-2222", "홍")
