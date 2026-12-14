"""gyeongri sync 거래처 목록 보강 (gyeongri/clients_sync.py) — 신규 추가, 빈 칸만 채움, 삭제 없음, 이름 변경은 옛 이름 별칭."""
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
    assert rows["111-11-11111"] == ("가나 바뀐이름", "111-11-11111", "홍길동", "경기 시흥 1", "031-111-2222", "import", 5)
    assert rows["222-22-22222"][2:5] == ("김대표", "사람이 넣은 주소", "031-000-0000")       # 덮어쓰지 않음
    assert rows["444-44-44444"] == ("신규상사", "444-44-44444", "신대표", "부산 강서 2", "010-5555-6666", "list", 0)
    assert "333-33-33333" in rows and len(rows) == 4                                       # 삭제 없음
    assert st["added"] == 1 and st["skipped"] == 1 and st["new_address_regs"] == 2 and st["new_phone_regs"] == 2
    again = cs.merge(con, [raw("가나 바뀐이름", "1111111111", "x", "y", "0310000000")])
    assert again["filled_address"] == again["filled_phone"] == again["filled_ceo"] == 0
    assert cs.coverage(con) == {"rows": 4, "address": 3, "phone": 3}


def test_statement_import_keeps_address_and_phone():
    con = _db()
    cs.merge(con, [raw("가나", "1111111111", "홍", "경기 시흥 1", "0311112222")])
    feedback.replace_clients(con, [("(주)가나", "111-11-11111", 6, "2025-01-01", "2026-12-01")])
    assert con.execute("SELECT address, phone, ceo_name FROM clients WHERE reg_no='111-11-11111'").fetchone() == (
        "경기 시흥 1", "031-111-2222", "홍")


def test_same_name_ignores_space_and_corp_mark():
    assert cs.same_name("㈜가나 정밀", "(주)가나정밀")
    assert not cs.same_name("(주)가나", "가나")
    assert not cs.same_name("가나", "가나정밀")


def test_rename_keeps_old_name_as_alias():
    import watcher
    con = _db()
    st = cs.merge(con, [raw("가나테크", "1111111111"), raw("다라 정밀", "2222222222")])  # 공백 차이 → 그대로
    assert st["renamed"] == [("(주)가나", "가나테크", "111-11-11111")] and st["check"] == []
    names = {r for (r,) in con.execute("SELECT name FROM clients")}
    assert "가나테크" in names and "(주)가나" not in names and "다라정밀" in names
    assert con.execute("SELECT alias, reg_no, new_name FROM client_name_aliases").fetchall() == [
        ("(주)가나", "111-11-11111", "가나테크")]
    assert cs.rename_lines(st) == ["이름 변경 1곳 ((주)가나 → 가나테크)"]
    m = watcher.load_client_master(con)
    for text in ("(주)가나", "㈜ 가나", "가나테크"):
        r = m.resolve_full(text)
        assert (r.name, r.reg_no) == ("가나테크", "111-11-11111"), text
    again = cs.merge(con, [raw("가나 테크", "1111111111")])  # 공백 차이 → 바꾸지 않음
    assert again["renamed"] == []


def test_rename_survives_statement_import_and_rename_back():
    con = _db()
    cs.merge(con, [raw("가나테크", "1111111111", "홍")])
    feedback.replace_clients(con, [("(주)가나", "111-11-11111", 6, "2025-01-01", "2026-11-01"),
                                   ("가나테크", "111-11-11111", 1, "2026-12-01", "2026-12-01")])
    assert con.execute("SELECT name, n_statements, first_date, last_date, ceo_name FROM clients"
                       " WHERE reg_no='111-11-11111'").fetchall() == [("가나테크", 7, "2025-01-01", "2026-12-01", "홍")]
    st = cs.merge(con, [raw("(주)가나", "1111111111")])  # 경리나라에서 이름을 되돌림
    assert st["renamed"] == [("가나테크", "(주)가나", "111-11-11111")]
    assert con.execute("SELECT alias, new_name FROM client_name_aliases").fetchall() == [("가나테크", "(주)가나")]


def test_duplicate_reg_in_list_is_check_only():
    con = _db()
    st = cs.merge(con, [raw("가나A", "1111111111"), raw("가나B", "111-11-11111"), raw("다라정밀", "2222222222"),
                        raw("다라정밀", "2222222222")])
    assert st["renamed"] == []
    assert st["check"] == [("111-11-11111", ["가나A", "가나B"], "(주)가나")]   # 다라정밀 두 줄은 이름 같음 → 조용히
    assert con.execute("SELECT name FROM clients WHERE reg_no='111-11-11111'").fetchone() == ("(주)가나",)
    assert con.execute("SELECT COUNT(*) FROM client_name_aliases").fetchone() == (0,)
    assert cs.rename_lines(st) == ["확인 필요: 111-11-11111 경리나라에 2줄 (가나A / 가나B) — 이름 '(주)가나' 그대로 둠"]


def test_auto_alias_skipped_when_old_name_reused_by_other_client():
    import watcher
    con = _db()
    cs.merge(con, [raw("가나테크", "1111111111")])
    con.execute("INSERT INTO clients(name, reg_no, n_statements, source) VALUES('가나', '555-55-55555', 1, 'manual')")
    r = watcher.load_client_master(con).resolve_full("(주)가나")
    assert r.reg_no == "555-55-55555"
