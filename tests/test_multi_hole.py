"""다홀품 (한 물건에 구멍 여럿) — pricer_job.multi_hole."""
from datetime import date

from cases import DbLine, LineIndex
from issuer.excel_upload import Line, job_lines
from pricer import GAGYEON_RE, with_hole_tag
from pricer_ai import build_user_message
from pricer_job import (JobInput, holes_same, item_count, item_qtys, multi_hole, multi_problem, quote_ladder,
                        same_item_lines, split_items)
from tests.test_issuer_job import ctx, get
from tests.test_pricer_ai import mk_pricer

CUT = date(2026, 12, 9)
CASE = "반반 작업 (2HOLE) Ø25.1 +0~+0.03 + Ø30.1 +0~+0.03 / 950 / 1개"
TWO = "Ø25.1 +0~+0.03 / 950 / 1개 + Ø30.1 +0~+0.03 / 950 / 1개"


def raw(e, d=""):
    return {"spec_qty": e, "main_msg": d}


def test_case_is_one_item_two_holes():
    mh = multi_hole(raw(CASE))
    assert (mh.n, mh.dims, mh.qty, mh.length, mh.marked) == (2, ("Ø25.1 +0~+0.03", "Ø30.1 +0~+0.03"), 1, 950.0, True)
    assert item_count(raw(CASE)) == 1 and item_qtys(raw(CASE)) == [1] and multi_problem(raw(CASE)) is None
    inp = JobInput.from_raw(raw(CASE))
    assert (inp.holes, inp.hole_dias, inp.qty, inp.length) == (2, [25.1, 30.1], 1, 950.0)
    assert split_items(inp) == [inp]


def test_no_mark_single_trailing_qty_is_multi_hole():
    e = "Ø25.1 +0~+0.03 + Ø30.1 +0~+0.03 / 950 / 1개"
    mh = multi_hole(raw(e))
    assert (mh.n, mh.marked, mh.qty) == (2, False, 1)
    assert multi_problem(raw(e)) is None   # 예전엔 '[다품목 갯수 불명]'


def test_each_piece_qty_is_two_items():
    assert multi_hole(raw(TWO)) is None
    assert item_count(raw(TWO)) == 2 and item_qtys(raw(TWO)) == [1, 1]
    assert multi_hole(raw("Ø25 + Ø30 / 950 / 각2개")) is None    # '각' = 품목마다


def test_mark_overrides_piece_count():
    mh = multi_hole(raw("4HOLE Ø25 +0~+0.03 + Ø30 +0~+0.03 / 950 / 2개"))
    assert (mh.n, mh.qty) == (4, 2)
    assert multi_hole(raw("Ø30 / 500 / 2개", d="3구멍")).n == 3          # D에 표기
    assert multi_hole(raw("Ø30 2홀 / 500 / 2개")).n == 2
    assert multi_hole(raw("Ø30 / 500 / 2개")) is None                    # 한 구멍 = 그냥 한 품목
    assert multi_hole(raw("Ø30 1HOLE / 500 / 2개")) is None
    assert multi_hole(raw("Ø95.35 / 160 / 1개", d="2구멍중1개 스크랏치많음")) is None   # 두 구멍 중 하나
    assert multi_hole(raw("4HOLE Ø80-0.01~-0.03 / 2개+2개")).qty == 4                  # 추가 수량은 합
    assert multi_hole(raw("2hole Ø225 / 1개 + Ø64.7 / 1개")).qty == 1                  # 구멍마다 같은 수량
    # 표기 있으면 수량 위치와 관계없이 다홀품
    assert item_count(raw("2HOLE " + TWO)) == 1


def test_plus_inferred_unaffected():
    e = "Ø130 +0.1~+0.12 / 190 / 4개 250 / 4개"
    assert multi_hole(raw(e)) is None and item_count(raw(e)) == 2


def test_statement_one_line_spec_joined():
    assert job_lines(get(CASE, price="45,000"), ctx()) == [
        Line("2HOLE 시린더호닝", "Ø25.1 +0~+0.03 + Ø30.1 +0~+0.03 / 950", 1, 45000)]
    assert job_lines(get("Ø25 + Ø30 / 950 / 2개", price="30000"), ctx()) == [
        Line("2HOLE 시린더호닝", "Ø25 + Ø30 / 950", 2, 30000)]
    assert [ln.spec for ln in job_lines(get(TWO, price="20000/25000"), ctx())] == [
        "Ø25.1 +0~+0.03 / 950", "Ø30.1 +0~+0.03 / 950"]


def _ln(i, spec, item="2HOLE 시린더호닝", dia=25.1):
    return DbLine(i, date(2026, 10, 1), "가사", "111", item, spec, 1, 40000, 40000, dia, 950.0, 0.0, 0.03)


def test_same_item_needs_same_holes_and_dims():
    inp = JobInput.from_raw(raw(CASE), "가사", "111", CUT)
    same = _ln(1, "Ø25.1 +0~+0.03 + Ø30.1 +0~+0.03 / 950")
    other_dim = _ln(2, "Ø25.1 +0~+0.03 + Ø32 +0~+0.03 / 950")
    three = _ln(3, "Ø25.1 + Ø30.1 + Ø30.1 / 950", item="3HOLE 시린더호닝")
    single = _ln(4, "Ø25.1 +0~+0.03 / 950", item="시린더호닝")
    assert [holes_same(inp, x) for x in (same, other_dim, three, single)] == [True, False, False, False]
    idx = LineIndex.build([same, other_dim, three, single])
    assert [x.id for x in same_item_lines(inp, idx, CUT)] == [1]
    q = quote_ladder(inp, idx, CUT)
    assert q.unit_price == 40000
    # 한 구멍짜리 행은 다홀 줄을 동일품으로 쓰지 않음
    one = JobInput.from_raw(raw("Ø25.1 +0~+0.03 / 950 / 1개"), "가사", "111", CUT)
    assert [x.id for x in same_item_lines(one, idx, CUT)] == [4]


def test_ai_message_says_holes_per_piece_price():
    msg = build_user_message(JobInput.from_raw(raw(CASE), "가사", "111", CUT), LineIndex.build([]), CUT)
    assert "한 물건에 구멍 2개(치수 Ø25.1 +0~+0.03 + Ø30.1 +0~+0.03)" in msg and "개당 단가" in msg
    assert "한 행에 품목이" not in msg


def test_basis_hole_tag():
    inp = JobInput.from_raw(raw(CASE))
    assert with_hole_tag("동일품 …", inp) == "[다홀 2] 동일품 …"
    tagged = with_hole_tag("[가견적-mid] AI …", inp)
    assert tagged == "[가견적-mid] [다홀 2] AI …" and GAGYEON_RE.match(tagged)   # 사람 확인 판정 유지
    assert with_hole_tag("동일품", JobInput.from_raw(raw("Ø30 / 1개"))) == "동일품"


def test_quote_row_has_hole_tag_and_one_price():
    inp = JobInput.from_raw(raw(CASE), "가사", "111", CUT)
    idx = LineIndex.build([_ln(1, "Ø25.1 +0~+0.03 + Ø30.1 +0~+0.03 / 950")])
    price, basis, st, _m, _c = mk_pricer(None).quote_job_row(inp, idx, CUT)
    assert str(price) == "40000" and basis.startswith("[다홀 2] ")
