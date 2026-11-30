"""미등록 거래처 사람 단가 학습 (sheet_lines) · 등록 시 자동 연결.

보류-미등록 행에 가견적이 적힌 뒤 사람이 단가를 고치거나 상태 칸에 '확인'(비움)하면 상태는 보류-미등록 그대로,
산출근거 '[가견적-미등록 거래처] 사람 수정 N (에이전트 M) | …' + lines(source='sheet')에 거래처 표기로 저장
(reg_no 없음, lines.unreg = 표기). 연결 전엔 일반 색인 밖, AI 프롬프트 '유사 사례(미등록 거래처)'에만.
그 이름이 clients add·import·별칭으로 등록되면 정규화 이름 전체 일치 또는 별칭 일치로 사업자번호에 연결.
견적 탭·당월 탭 둘 다.
"""
from datetime import date, timedelta

import agent
import sheet_lines
from cases import DbLine, LineIndex
from issuer.excel_upload import Line
from pricer_ai import build_user_message
from pricer_job import JobInput
from tests.test_post_quote_change import B, E50, ID, P, S
from tests.test_unreg_quote import NEW, CapAi, register, unreg_rig
from watcher import ST_QUOTED_EDIT, ST_QUOTED_OK, ST_UNREG, ClientMaster

REG_NEW = "999-99-99999"


def lines(con):
    return con.execute("SELECT client, reg_no, unreg, unit_price, note, source FROM lines ORDER BY id").fetchall()


def provisional():
    rig = unreg_rig()
    rig.quoted()
    assert (rig.row()[S], rig.row()[P]) == (ST_UNREG, "30000")
    assert lines(rig.w.con) == []
    return rig


# ---------------------------------------------------------------- 당월 탭: 학습
def test_human_edit_learns_without_reg_no():
    rig = provisional()
    rig.row()[P] = "12000"
    rig.cycle()
    assert rig.row()[S] == ST_UNREG and rig.row()[P] == "12000"   # 발행 차단 그대로
    assert "[가견적-미등록 거래처] 사람 수정 12000 (에이전트 30000) | AI-유사품" in rig.row()[B], rig.row()[B]
    assert lines(rig.w.con) == [(NEW, None, NEW, 12000, sheet_lines.UNREG_NOTE, "sheet")]
    # 일반 색인(동일품·유사품) 밖, 미등록 참고 목록에만
    idx = rig.p.job_index()
    assert idx.lines == [] and [ln.unit_price for ln in idx.unreg] == [12000]
    basis = rig.row()[B]
    rig.cycle()   # 다음 바퀴: 다시 학습·표시 안 함
    assert rig.row()[B] == basis and len(lines(rig.w.con)) == 1
    rig.row()[P] = "13000"   # 다시 고침 → 갱신 (에이전트 단가는 처음 것)
    rig.cycle()
    assert "사람 수정 13000 (에이전트 30000) | AI-유사품" in rig.row()[B] and "12000" not in rig.row()[B]
    assert [x[3] for x in lines(rig.w.con)] == [13000]


def test_human_ok_learns_written_price():
    rig = provisional()
    rig.row()[S] = "확인"
    rig.cycle()
    assert rig.row()[S] == ST_UNREG
    assert "[가견적-미등록 거래처] 사람 확인 | AI-유사품" in rig.row()[B], rig.row()[B]
    assert lines(rig.w.con) == [(NEW, None, NEW, 30000, sheet_lines.UNREG_NOTE, "sheet")]
    rig.row()[S] = "확인"   # 또 확인해도 그대로
    rig.cycle()
    assert rig.row()[B].count("사람 확인") == 1 and len(lines(rig.w.con)) == 1
    assert rig.p._ai.calls == 1


def test_register_links_and_confirms_human_price():
    rig = provisional()
    rig.row()[P] = "12000"
    rig.cycle()
    register(rig)
    rig.cycle()
    assert (rig.row()[S], rig.row()[P]) == (ST_QUOTED_EDIT, "12000")
    assert rig.row()[B].startswith(f"[{NEW} 11/26 1/1] 사람 수정 12000 (에이전트 30000) | AI-유사품"), rig.row()[B]
    assert [x[:4] for x in lines(rig.w.con)] == [(NEW, REG_NEW, None, 12000)]
    assert [ln.unit_price for ln in rig.p.job_index().lines] == [12000] and rig.p.job_index().unreg == []
    assert rig.p._ai.calls == 1


def test_register_after_ok_confirms_as_human_ok():
    rig = provisional()
    rig.row()[S] = "확인"
    rig.cycle()
    register(rig)
    rig.cycle()
    assert (rig.row()[S], rig.row()[P]) == (ST_QUOTED_OK, "30000")
    assert lines(rig.w.con)[0][1] == REG_NEW


def test_other_row_same_name_gets_unreg_cases_in_prompt():
    """연결 전: 같은 미등록 거래처의 다음 행 가견적에 미등록 학습 줄이 참고로 (같은 거래처 표시)."""
    seen = []

    class SpyAi(CapAi):
        def quote(self, inp, index, cutoff, hint="", tag="", max_conf=None):
            seen.append((inp.unreg_name, [ln.unit_price for ln in index.unreg]))
            return super().quote(inp, index, cutoff, hint, tag, max_conf)

    rig = unreg_rig(ai=SpyAi())
    rig.quoted()
    rig.row()[P] = "12000"
    rig.cycle()
    new = list(rig.row())
    new[0] = new[1] = ""
    new[P], new[B], new[S], new[ID] = "", "", "", ""   # 행ID 비움 → 새 행
    new[4] = "Ø51 +0.0~+0.03 / 300 / 1개"
    rig.w.ws.values.append(new)
    rig.cycle()
    from tests.test_watcher_settle import age_all
    age_all(rig.w)
    rig.cycle()
    assert seen[-1] == (NEW, [12000])


# ---------------------------------------------------------------- 연결 규칙
def add_unreg(con, name, price=12000, row_id="r1"):
    sheet_lines.add_sheet_lines(con, row_id, name, "", date.today(), [Line("시린더호닝", "Ø50 / 300", 1, price)],
                                note=sheet_lines.UNREG_NOTE, unreg=True)


def master(con, aliases=None):
    rows = con.execute("SELECT name, reg_no, n_statements, last_date, NULL FROM clients").fetchall()
    return ClientMaster(rows, aliases)


def test_link_by_normalized_name_and_alias_only():
    rig = unreg_rig()
    con = rig.w.con
    add_unreg(con, "(주) 신규 정밀", row_id="a")      # 정규화하면 '신규정밀'
    add_unreg(con, "새한기계", row_id="b")             # 별칭으로만 연결
    add_unreg(con, "대한", row_id="c")                 # '대한정밀'의 앞부분 — 연결 안 함
    con.execute("INSERT INTO clients(name, reg_no, n_statements) VALUES ('신규정밀㈜', ?, 1)", (REG_NEW,))
    con.execute("INSERT INTO clients(name, reg_no, n_statements) VALUES ('한국정공', '888-88-88888', 1)")
    con.execute("INSERT INTO clients(name, reg_no, n_statements) VALUES ('대한정밀', '777-77-77777', 1)")
    got = sheet_lines.link_unreg_lines(con, master(con, {"새한기계": "한국정공"}))
    assert sorted((n, c, r, k) for n, c, r, k in got) == [
        ("(주) 신규 정밀", "신규정밀㈜", REG_NEW, 1), ("새한기계", "한국정공", "888-88-88888", 1)]
    rows = con.execute("SELECT row_id, client, reg_no, unreg, note FROM lines ORDER BY row_id").fetchall()
    assert rows[0][1:4] == ("신규정밀㈜", REG_NEW, None) and "등록 연결" in rows[0][4]
    assert rows[1][1:4] == ("한국정공", "888-88-88888", None)
    assert rows[2][1:4] == ("대한", None, "대한")
    assert sheet_lines.count_unreg(con) == 1


def test_homonym_ambiguous_not_linked():
    rig = unreg_rig()
    con = rig.w.con
    add_unreg(con, "동명상사")
    con.execute("INSERT INTO clients(name, reg_no, n_statements) VALUES ('동명상사', '111-11-11111', 1)")
    con.execute("INSERT INTO clients(name, reg_no, n_statements) VALUES ('동명상사', '222-22-22222', 1)")
    assert sheet_lines.link_unreg_lines(con, master(con)) == []
    assert sheet_lines.count_unreg(con) == 1


def test_clients_add_prints_linked_count(capsys):
    import feedback

    rig = unreg_rig()
    con = rig.w.con
    add_unreg(con, NEW, row_id="a")
    add_unreg(con, NEW, price=15000, row_id="b")
    add_unreg(con, "다른곳", row_id="c")
    msg, ok = feedback.add_manual_client(con, NEW, REG_NEW)
    assert ok
    assert agent.clients_add_link_line(con) == "미등록 거래처 학습 줄 연결: 2줄 (남은 미연결 1줄)"
    assert f"{NEW!r} → {NEW} {REG_NEW} (2줄)" in capsys.readouterr().out
    assert con.execute("SELECT COUNT(*) FROM lines WHERE reg_no=?", (REG_NEW,)).fetchone() == (2,)


def test_pricer_cycle_links_after_registration():
    """clients add 없이 DB에 등록만 생겨도(월간 import 등) 다음 pricer 바퀴에 연결."""
    rig = unreg_rig()
    add_unreg(rig.w.con, "다른곳")
    rig.w.con.execute("INSERT INTO clients(name, reg_no, n_statements) VALUES ('다른곳', '555-55-55555', 1)")
    rig.cycle()
    assert rig.w.con.execute("SELECT reg_no, unreg FROM lines").fetchall() == [("555-55-55555", None)]


# ---------------------------------------------------------------- AI 프롬프트
def unreg_line(i, client, dia, price, days=10):
    return DbLine(i, date(2026, 11, 28) - timedelta(days=days), client, "", "시린더호닝", f"Ø{dia:g}", 1, price, price,
                  dia, 300)


def test_prompt_unreg_section():
    idx = LineIndex.build([], [unreg_line(1, NEW, 80, 40000), unreg_line(2, "딴데", 50.5, 21000),
                               unreg_line(3, "먼데", 120, 90000)])
    inp = JobInput.from_raw({"spec_qty": E50}, "", "", date(2026, 11, 28))
    inp.unreg_name = f"{NEW} "
    msg = build_user_message(inp, idx, date(2026, 11, 28))
    assert "# 참고: 유사 사례(미등록 거래처) (2건 — 사람이 시트에서 정한 단가, 사업자번호 미연결)" in msg
    assert f"- (같은 거래처) 2026-11-18 (0개월 전) {NEW} |" in msg   # 같은 표기는 구경이 멀어도 먼저
    assert "딴데" in msg and "먼데" not in msg


def test_prompt_unchanged_without_unreg_lines():
    inp = JobInput.from_raw({"spec_qty": E50}, "가사", "", date(2026, 11, 28))
    assert "미등록 거래처" not in build_user_message(inp, LineIndex.build([]), date(2026, 11, 28))


# ---------------------------------------------------------------- 견적 탭
def test_quote_tab_unreg_human_price_learns_and_links():
    from tests.test_quote_tab import TODAY, Rig, job_row
    from tests.test_quote_tab import B as QB, P as QP, S as QS

    rig = Rig([job_row(TODAY, client=NEW)])
    rig.settle()
    assert rig.q()[QS] == ST_UNREG and rig.q()[QP] == "20000"
    rig.q()[QP] = "33000"
    rig.cycle()
    assert rig.q()[QS] == ST_UNREG and "사람 수정 33000 (에이전트 20000)" in rig.q()[QB]
    assert rig.w.con.execute("SELECT client, reg_no, unreg, unit_price FROM lines").fetchall() == [
        (NEW, None, NEW, 33000)]
    rig.w.con.execute("INSERT INTO clients(name, reg_no, n_statements) VALUES (?, ?, 1)", (NEW, REG_NEW))
    rig.cycle()
    assert rig.q()[QS] == ST_QUOTED_EDIT and rig.q()[QP] == "33000"
    assert rig.w.con.execute("SELECT reg_no, unreg FROM lines").fetchall() == [(REG_NEW, None)]
