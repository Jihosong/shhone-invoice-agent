"""다품목(+) 줄 정식 지원: 상속 파싱 · 갯수 규칙 · 3개 상한 · 조각별 high 합성 · 지시/사전단가 조각별 ·
W 수정 해석 · 명세표 펼치기(fixture D_다품목.xls) · 즉시 학습 조각별(seq) · 월말 대조 · issue 잠금."""
from datetime import date
from types import SimpleNamespace

import pytest
import xlrd

import pricer
import sheet_lines
from cases import LineIndex
from issuer.excel_upload import Line, LineError, job_lines
from pricer_job import (MULTI_QTY_UNKNOWN, MULTI_TOO_MANY, JobInput, item_qtys, merged_qty, multi_problem,
                        quote_ladder, split_items)
from tests.test_issuer import assert_like_fixture
from tests.test_issuer_job import JOB, MEMO, REG, con_db, ctx, get, issuer, job_row, snap
from tests.test_pricer_ai import job, ln, mk_pricer

CUT = date(2026, 6, 1)
EX3 = "SUS316 Ø63.5 +0~+0.02 / 432L / 2개 + 534L / 1개 + 711L / 1개"


# ---------------------------------------------------------------- 1. 상속 파싱
def test_inherit_material_dia_tol_each_own_length_qty():
    segs = split_items(job(EX3))
    assert [(s.material, s.dia, s.tol_lo, s.tol_hi, s.length, s.qty) for s in segs] == [
        (["SUS"], 63.5, 0.0, 0.02, 432.0, 2), (["SUS"], 63.5, 0.0, 0.02, 534.0, 1), (["SUS"], 63.5, 0.0, 0.02, 711.0, 1)]
    assert [s.raw["spec_qty"] for s in segs] == [
        "SUS316 Ø63.5 +0~+0.02 / 432L / 2개", "SUS316 Ø63.5 +0~+0.02 / 534L / 1개",
        "SUS316 Ø63.5 +0~+0.02 / 711L / 1개"]


def test_piece_with_own_dia_keeps_it():
    segs = split_items(job("SUS Ø35 +0~+0.03 / 330 / 1개 + Ø40 +0~+0.05 / 175 / 3개"))
    assert [(s.material, s.dia, s.tol_hi, s.length, s.qty) for s in segs] == [
        (["SUS"], 35.0, 0.03, 330.0, 1), (["SUS"], 40.0, 0.05, 175.0, 3)]


@pytest.mark.parametrize("e", ["Ø9.5504 -0.0076~+0.0076 / 156 / 2개 (Ø9.5428~Ø9.558)",
                               "Ra0.2 Ø76.08 -0.017~+0.017 / 12개 (Ø76.063~Ø76.097)"])
def test_dia_in_parens_is_a_note_not_an_item(e):
    assert len(split_items(job(e))) == 1 and multi_problem({"spec_qty": e}) is None


# ---------------------------------------------------------------- 1. 갯수 규칙 · 3개 상한
def test_qty_from_e_when_split_from_d_and_one_piece_missing():
    raw = {"main_msg": "Ø50 +0~+0.02 / 300 / 2개 + 400L", "spec_qty": "3개"}
    assert item_qtys(raw) == [2, 3] and multi_problem(raw) is None
    assert [s.qty for s in split_items(JobInput.from_raw(raw))] == [2, 3]


def test_e_qty_cannot_be_shared_by_several_pieces():
    raw = {"main_msg": "Ø50 +0~+0.02 / 300 + Ø60 / 400", "spec_qty": "4개"}
    assert item_qtys(raw) == [None, None] and multi_problem(raw) == MULTI_QTY_UNKNOWN
    assert multi_problem({"spec_qty": "Ø67 / 1개 + Ø45 + Ø25 / 3개"}) == MULTI_QTY_UNKNOWN


def test_each_qty_word_is_explicit():
    assert multi_problem({"spec_qty": "중요 Ø76.2 +0.0~+0.05 + Ø87.3+0.0~0.03 / 각10개"}) is None


def test_more_than_three_pieces():
    assert multi_problem({"spec_qty": EX3}) is None
    assert multi_problem({"spec_qty": EX3 + " + 800L / 1개"}) == MULTI_TOO_MANY
    assert MULTI_TOO_MANY == "[다품목 3개 초과 — 줄 나눠 주세요]"
    assert multi_problem({"spec_qty": "Ø50 / 2개"}) is None   # 한 품목은 해당 없음


@pytest.mark.parametrize("e,tag", [(EX3 + " + 800L / 1개", MULTI_TOO_MANY),
                                   ("Ø67 / 1개 + Ø45 + Ø25 / 3개", MULTI_QTY_UNKNOWN)])
def test_problem_rows_not_quoted(e, tag):
    class NoAi:
        def quote_multi(self, *a, **k):
            raise AssertionError("AI를 부르면 안 됨")
    price, basis, st, method, conf = mk_pricer(NoAi()).quote_job_row(job(e), LineIndex.build([]), CUT)
    assert (price, st, method, conf) == ("", pricer.ST_CHECK, "다품목", "")
    assert basis.startswith(f"{tag} | 다품목 ")


# ---------------------------------------------------------------- 2. 단가: 지시·사전단가 조각별
def test_preset_one_for_all_or_per_piece():
    assert [s.raw["main_msg"] for s in split_items(job(EX3, d="6"))] == ["6", "6", "6"]
    assert [s.raw["main_msg"] for s in split_items(job(EX3, d="6/5.5/5.5"))] == ["6", "5.5", "5.5"]
    assert [s.raw["main_msg"] for s in split_items(job(EX3, d="6/5.5"))] == ["6/5.5"] * 3   # 개수 안 맞음 → 전체


def test_directive_one_for_all_or_per_piece():
    idx = LineIndex.build([])
    one = [quote_ladder(s, idx, CUT) for s in split_items(job(EX3, d="개당 50000원으로 해줘"))]
    assert [(q.method, q.unit_price) for q in one] == [("지시계산", 50000)] * 3
    per = [quote_ladder(s, idx, CUT) for s in split_items(job(EX3, d="개당 60000원 / 개당 55000원 / 개당 55000원"))]
    assert [q.unit_price for q in per] == [60000, 55000, 55000]
    price, basis, st, method, conf = mk_pricer(False).quote_job_row(
        job(EX3, d="개당 60000원 / 개당 55000원 / 개당 55000원"), idx, CUT)
    assert (price, st, method, conf) == ("60000/55000/55000", pricer.ST_QUOTED, "지시계산", "high")
    assert basis.startswith("[지시] 다품목 3품목: ① [지시] 지시계산 | 개당 60,000원")


def test_high_composition_three_pieces():
    hist = [ln(1, "2026-05-01", 60000, dia=63.5, length=432, lo=0, hi=0.02),
            ln(2, "2026-04-01", 55000, dia=63.5, length=534, lo=0, hi=0.02),
            ln(3, "2026-03-01", 55000, dia=63.5, length=711, lo=0, hi=0.02)]
    price, basis, st, _, conf = mk_pricer(False).quote_job_row(job(EX3), LineIndex.build(hist), CUT)
    assert (price, st, conf) == ("60000/55000/55000", pricer.ST_QUOTED, "high")
    assert "① 동일품" in basis and " ② 동일품" in basis and " ③ 동일품" in basis
    # 셋째 품목만 이력 없음 → AI 없으면 미결 → 단가 비우고 견적확인필요
    price, basis, st, _, _ = mk_pricer(False).quote_job_row(job(EX3), LineIndex.build(hist[:2]), CUT)
    assert (price, st) == ("", pricer.ST_CHECK) and basis.startswith("미결 | 다품목 3품목")


# ---------------------------------------------------------------- 2. W 수정 해석
@pytest.mark.parametrize("price,ok", [("55000", True), ("60000/55000/55000", True), ("60000/55000", False),
                                      ("1/2/3/4", False)])
def test_price_count_rule(price, ok):
    assert pricer.price_count_ok(price, 3) is ok


def test_mismatch_note_format_and_body_strip():
    assert pricer.mismatch_note(3, 2) == "[단가 개수 불일치: 품목 3, 단가 2]"
    for body in ("[가견적-mid] [단가 개수 불일치: 품목 3, 단가 2] | 다품목 3품목: x",
                 "[가견적-mid] 단가 개수 불일치 (단가 2개 ≠ 품목 3개) | 다품목 3품목: x",   # 옛 표기
                 "[다품목 갯수 불명] | 다품목 3품목: x"):
        assert pricer._job_body(body) == "다품목 3품목: x"


# ---------------------------------------------------------------- 3. 명세표 펼치기
def test_statement_lines_expand_per_piece():
    got = job_lines(get(EX3, price="60000/55000/55000"), ctx())
    assert got == [Line("SUS 시린더호닝", "Ø63.5 +0~+0.02 / 432L", 2, 60000),
                   Line("SUS 시린더호닝", "Ø63.5 +0~+0.02 / 534L", 1, 55000),
                   Line("SUS 시린더호닝", "Ø63.5 +0~+0.02 / 711L", 1, 55000)]
    assert [x.supply for x in got] == [120000, 55000, 55000]
    assert [x.unit_price for x in job_lines(get(EX3, price="55,000"), ctx())] == [55000] * 3


def test_statement_piece_name_not_inherit_blind():
    got = job_lines(get("막힘 Ø63.5 +0~+0.01 / 1015 / 2개 + Ø46 -0.1~+0.1 / 110 / 2개", price="9000"), ctx())
    assert [x.name for x in got] == ["막힘 시린더호닝", "시린더호닝"]


def test_statement_qty_from_e_when_split_from_d():
    got = job_lines(get("3개", d="Ø50 +0~+0.02 / 300 / 2개 + 400L", price="9000"), ctx())
    assert [(x.spec, x.qty) for x in got] == [("Ø50 +0~+0.02 / 300", 2), ("Ø50 +0~+0.02 / 400L", 3)]


@pytest.mark.parametrize("e,price,msg", [(EX3 + " + 800L / 1개", "1", "3개 초과"),
                                         ("Ø67 / 1개 + Ø45 + Ø25 / 3개", "1", "갯수 불명"),
                                         (EX3, "1/2", "단가 2개 ≠ 품목 3개")])
def test_statement_blocked(e, price, msg):
    with pytest.raises(LineError, match=msg):
        job_lines(get(e, price=price), ctx())


def test_statement_file_matches_fixture_D(tmp_path):
    """1장 3품목 (첫 품목 2개) — 머리·공통메모는 첫 줄만, 공급가 = 수량 × 단가, 세액 10% 내림."""
    iss = issuer(con_db(), {"imgagong": JOB})
    path = iss.bundle({"imgagong": snap([job_row(EX3, "60000/55000/55000")], "가사", REG)}, out_dir=tmp_path)
    assert_like_fixture(path, "D_다품목.xls", {1: MEMO})
    sh = xlrd.open_workbook(str(path)).sheet_by_index(0)
    got = [[sh.cell_value(r, c) for c in (0, 2, 9, 10, 11, 13, 14, 15)] for r in range(1, sh.nrows)]
    assert got == [["2026-11-26", "가사", "SUS 시린더호닝", "Ø63.5 +0~+0.02 / 432L", 2, 60000, 120000, 12000],
                   ["", "", "SUS 시린더호닝", "Ø63.5 +0~+0.02 / 534L", 1, 55000, 55000, 5500],
                   ["", "", "SUS 시린더호닝", "Ø63.5 +0~+0.02 / 711L", 1, 55000, 55000, 5500]]


# ---------------------------------------------------------------- 즉시 학습 · 월말 대조 (조각별)
def test_sheet_lines_per_piece_with_seq():
    con = con_db()
    lines = job_lines(get(EX3, price="60000/55000/55000"), ctx())
    assert sheet_lines.add_sheet_lines(con, "R1", "가사", REG, date(2026, 11, 26), lines) == 3
    got = con.execute("SELECT row_id, seq, dia, length, qty, unit_price FROM lines WHERE source='sheet'"
                      " ORDER BY seq").fetchall()
    assert got == [("R1", 1, 63.5, 432.0, 2.0, 60000), ("R1", 2, 63.5, 534.0, 1.0, 55000),
                   ("R1", 3, 63.5, 711.0, 1.0, 55000)]


def test_learn_sheet_row_stores_each_piece(monkeypatch):
    con = con_db()
    p = pricer.Pricer({}, con)
    monkeypatch.setattr(p, "job_index", lambda: LineIndex.build([]))
    cols = JOB["columns"]
    row = job_row(EX3, "60000/55000/55000", status="견적완료(사람수정)")
    r = {"row_id": "R7", "client_resolved": "가사", "client_reg_no": REG, "block_date": "11/26"}
    p.learn_sheet_row(r, row, cols, "11월")
    assert con.execute("SELECT seq, length, unit_price FROM lines WHERE row_id='R7' ORDER BY seq").fetchall() == [
        (1, 432.0, 60000), (2, 534.0, 55000), (3, 711.0, 55000)]


def _export(con, d, length, price=55000, dia=63.5):
    con.execute("INSERT INTO lines(date, client, item, spec, qty, unit_price, supply, kind, dia, length, source,"
                " reg_no) VALUES(?, '가사', '시린더호닝', 's', 1, ?, ?, 'job', ?, ?, 'export', ?)",
                (d.isoformat(), price, price, dia, length, REG))


def test_month_import_reconciles_per_piece():
    con = con_db()
    d = date(2026, 11, 26)
    sheet_lines.add_sheet_lines(con, "R1", "가사", REG, d, job_lines(get(EX3, price="60000/55000/55000"), ctx()))
    _export(con, d, 432)
    _export(con, d, 711)
    assert sheet_lines.replace_by_official(con) == 2   # 534L 품목은 공식 줄이 없음 → 남김
    assert con.execute("SELECT seq, length FROM lines WHERE source='sheet'").fetchall() == [(2, 534.0)]
    _export(con, d, 534)
    assert sheet_lines.replace_by_official(con) == 1


def test_month_import_one_official_line_matches_one_piece_only():
    con = con_db()
    d = date(2026, 11, 26)
    sheet_lines.add_sheet_lines(con, "R1", "가사", REG, d, [Line("시린더호닝", "Ø63.5 / 432L", 1, 1),
                                                           Line("시린더호닝", "Ø63.5 / 440L", 1, 1)])
    _export(con, d, 435)
    assert sheet_lines.replace_by_official(con) == 1


# ---------------------------------------------------------------- 4. issue 잠금
def test_issue_exits_2_when_agent_running(monkeypatch, capsys):
    import agent
    import ops

    class Busy:
        def acquire(self):
            raise ops.AlreadyRunning(1234)

        def release(self):
            raise AssertionError("쥐지 않은 잠금을 풀면 안 됨")

    monkeypatch.setattr(ops, "RunLock", Busy)
    monkeypatch.setattr(agent, "_pipeline", lambda *a: pytest.fail("발행 파이프라인을 열면 안 됨"))
    with pytest.raises(SystemExit) as e:
        agent.cmd_issue(SimpleNamespace(dry_run=True))
    assert e.value.code == 2
    assert capsys.readouterr().out.strip() == "에이전트 실행 중 — 발행은 에이전트가 처리합니다"


def test_issue_holds_and_releases_lock(monkeypatch, tmp_path):
    import agent
    import ops

    path = tmp_path / "agent.lock"
    monkeypatch.setattr(ops, "LOCK_PATH", path)
    seen = []

    class Iss:
        def run_once(self, snaps, bundle):
            seen.append(path.exists())
            return None

    w = SimpleNamespace(snapshots={})
    monkeypatch.setattr(agent, "_pipeline", lambda dry: ({}, w, None, Iss()))
    monkeypatch.setattr(agent, "_guarded", lambda f: None)
    agent.cmd_issue(SimpleNamespace(dry_run=True))
    assert seen == [True] and not path.exists()


# ---------------------------------------------------------------- 갯수 불명 + 사람 단가 하나 = 한 품목 (구경 여럿)
# 수량 표기가 첫 조각에만 → 갯수 불명 (사람 단가 하나면 한 품목). 끝에 하나뿐이면 다홀품 (test_multi_hole.py)
UNK = "SUS Ø50 +0~+0.02 / 300 / 2개 + Ø60 + Ø70 / 400"


@pytest.mark.parametrize("raw,price,want", [
    ({"spec_qty": UNK}, "5000", 2),                                          # 수량 있는 조각 하나의 수량
    ({"spec_qty": UNK}, "5,000원", 2),
    ({"main_msg": "Ø50 / 300 + Ø60 / 400", "spec_qty": "4개"}, "9000", 4),    # D에서 나눔 → E 수량
    ({"spec_qty": UNK}, "5000/4000/3000", None),                             # '/' 여러 단가 → 여전히 갯수 불명
    ({"spec_qty": UNK}, "", None),
    ({"spec_qty": "Ø67 / 1개 + Ø45 + Ø25 / 3개"}, "1", None),                 # 수량 표기 둘 → 어느 것인지 모름
    ({"spec_qty": EX3 + " + 800L / 1개"}, "1", None),                        # 3개 초과는 단가와 무관
    ({"spec_qty": EX3}, "1", None),                                          # 갯수 아는 다품목은 해당 없음
])
def test_merged_qty(raw, price, want):
    assert merged_qty(raw, price) == want


def test_statement_merged_one_line():
    assert job_lines(get(UNK, price="5,000"), ctx()) == [
        Line("SUS 시린더호닝", "Ø50 +0~+0.02 / 300 + Ø60 + Ø70 / 400", 2, 5000)]
    assert job_lines(get("4개", d="Ø50 / 300 + Ø60 / 400", price="9000"), ctx()) == [
        Line("시린더호닝", "Ø50 / 300 + Ø60 / 400", 4, 9000)]
    with pytest.raises(LineError, match="갯수 불명"):
        job_lines(get(UNK, price="5000/4000/3000"), ctx())


@pytest.fixture
def human_env(monkeypatch):
    from tests.test_pricer_ai import COLS, FakeWriter

    monkeypatch.setattr(pricer, "SheetWriter", FakeWriter)
    con = con_db()
    p = pricer.Pricer({}, con)
    p._ai = False
    return p, {"columns": COLS, "data_start_row": 3, "hash_columns": ["client", "main_msg", "spec_qty"]}, con


def _unknown_row(p, scfg):
    from tests.test_pricer_ai import FakeWriter, sheet_row
    from tests.test_sheet_lines import row_snap

    p.process_job("imgagong", scfg, row_snap((5, "R1", sheet_row(e=UNK), "확정")))
    w = FakeWriter.last.writes
    assert (w[(5, "unit_price")], w[(5, "status")]) == ("", pricer.ST_CHECK)
    assert w[(5, "basis")].startswith(f"{MULTI_QTY_UNKNOWN} | 다품목 3품목")
    return w[(5, "basis")]


@pytest.mark.parametrize("status,snap_st", [("견적확인필요", "견적확인필요"), ("", "확정")])   # 단가만 / 상태 칸도 비움
def test_human_single_price_on_unknown_row_is_one_item(human_env, status, snap_st):
    from tests.test_pricer_ai import FakeWriter, sheet_row
    from tests.test_sheet_lines import row_snap, sheet_rows

    p, scfg, con = human_env
    basis = _unknown_row(p, scfg)
    p.process_job("imgagong", scfg, row_snap((5, "R1", sheet_row(e=UNK, status=status, price="5,000", basis=basis),
                                               snap_st)))
    w = FakeWriter.last.writes
    assert w[(5, "status")] == pricer.ST_QUOTED_EDIT
    assert w[(5, "basis")] == f"사람 수정 5,000 (에이전트 없음) | 한 품목(구경 3개) | 다품목 3품목: {UNK}"
    # 즉시 학습: 한 품목(합친 규격) 한 줄
    assert [(r[4], r[5], r[6], r[7]) for r in sheet_rows(con)] == [
        ("SUS 시린더호닝", "Ø50 +0~+0.02 / 300 + Ø60 + Ø70 / 400", 2.0, 5000)]
    assert con.execute("SELECT human_price, method FROM job_quotes").fetchone() == ("5000", "사람수정")


def test_human_slash_prices_on_unknown_row_stays_unknown(human_env):
    from tests.test_pricer_ai import FakeWriter, sheet_row
    from tests.test_sheet_lines import row_snap, sheet_rows

    p, scfg, con = human_env
    basis = _unknown_row(p, scfg)
    p.process_job("imgagong", scfg, row_snap((5, "R1", sheet_row(e=UNK, status="견적확인필요", price="5000/4000/3000",
                                                               basis=basis), "견적확인필요")))
    assert FakeWriter.last.writes == {}   # 같은 표시 그대로 — 견적확인필요 유지
    assert sheet_rows(con) == []


def test_human_single_price_on_too_many_row_still_blocked(human_env):
    from tests.test_pricer_ai import FakeWriter, sheet_row
    from tests.test_sheet_lines import row_snap

    p, scfg, con = human_env
    e = EX3 + " + 800L / 1개"
    p.process_job("imgagong", scfg, row_snap((5, "R1", sheet_row(e=e), "확정")))
    basis = FakeWriter.last.writes[(5, "basis")]
    assert basis.startswith(MULTI_TOO_MANY)
    p.process_job("imgagong", scfg, row_snap((5, "R1", sheet_row(e=e, status="견적확인필요", price="5000", basis=basis),
                                               "견적확인필요")))
    assert FakeWriter.last.writes == {}


def test_statement_file_merged_one_line(tmp_path):
    iss = issuer(con_db(), {"imgagong": JOB})
    path = iss.bundle({"imgagong": snap([job_row(UNK, "5000")], "가사", REG)}, out_dir=tmp_path)
    sh = xlrd.open_workbook(str(path)).sheet_by_index(0)
    got = [[sh.cell_value(r, c) for c in (9, 10, 11, 13, 14)] for r in range(1, sh.nrows)]
    assert got == [["SUS 시린더호닝", "Ø50 +0~+0.02 / 300 + Ø60 + Ø70 / 400", 2, 5000, 10000]]
