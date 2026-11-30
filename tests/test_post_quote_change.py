"""견적완료 이후 변경 처리 (임가공).

모든 견적완료 이후 변경: 산출근거 끝 '[변경 11/27 14:05: H -0.3 추가]'(최근 3개).
post_quote_recheck: false — 견적완료(자동·사람확인·사람수정)·명세표발행대기·발행완료 행은 단가·상태 유지.
post_quote_recheck: true(기본) — 큰 변경(D·E·F·Q, H는 크기와 상관없이): 자동 행 재견적(AI에 변경 명시,
high → 견적완료 '연마량 반영 재견적 a→b', 아니면 견적확인필요), 사람 단가 행 단가 유지 + 견적확인필요.
post_quote_chidae_ratio > 0이면 기준 미만 H는 표시만. 견적 전 행은 재견적. 파일에 담긴 뒤는 발행후수정-확인.
(테스트 리그의 세부정보 칸은 19열 'S' — 운영 시트는 Q)
"""
import schema
import re

import pytest
from gspread.utils import a1_to_rowcol

import feedback
import pricer
import watcher
from pricer_job import Quote
from tests.test_human_quote_status import StubAi
from tests.test_issuer_job import REG
from tests.test_status_rename_cycle import RecWS
from tests.test_watcher_legacy import make_watcher
from tests.test_watcher_settle import age_all
from watcher import (CHIDAE_DEFAULTS, ST_CHECK, ST_ISSUED, ST_PENDING, ST_POST_EDIT, ST_QUOTED, ST_QUOTED_EDIT,
                     ST_QUOTED_OK, ST_TYPING, append_change_tag, human_stock_change, load_config, stock_change)

COLS = {"date": 1, "client": 2, "main_msg": 4, "spec_qty": 5, "difficulty": 6, "stock_removal": 8, "work_end": 10,
        "author": 15, "pre_note": 19, "status": 22, "unit_price": 23, "basis": 24,
        "row_id": 26}
SCFG = {"spreadsheet_id": "x", "label": "임가공", "kind": "job", "data_start_row": 3, "columns": COLS,
        "hash_columns": ["client", "main_msg", "spec_qty", "difficulty", "stock_removal"],
        "item_columns": ["spec_qty", "main_msg"]}
S, P, B, ID = COLS["status"] - 1, COLS["unit_price"] - 1, COLS["basis"] - 1, COLS["row_id"] - 1
D, E, H, PRE = COLS["main_msg"] - 1, COLS["spec_qty"] - 1, COLS["stock_removal"] - 1, COLS["pre_note"] - 1
E50 = "Ø50 +0.0~+0.03 / 300 / 2개"
E50B = "Ø50 +0.0~+0.03 / 300 / 3개"
E300 = "Ø300 +0.0~+0.05 / 500 / 1개"
STAMP = r"\d{1,2}/\d{1,2} \d{2}:\d{2}"


def tag_re(text):
    return re.compile(rf"\[변경 {STAMP}: {re.escape(text)}\]$")


class HighAi(StubAi):
    """Ø50 → 30000 high (견적완료), 그 밖 → 20000 low (견적확인필요)."""
    def quote(self, inp, index, cutoff, hint="", tag="", max_conf=None):
        if "Ø50" in inp.raw.get("spec_qty", ""):
            return Quote("AI-유사품", 30000, "high", "자동")
        return super().quote(inp, index, cutoff)


class Rig:
    def __init__(self, *specs, ai=None):
        rows = [[""] * 28]
        for i, spec in enumerate(specs):
            row = [""] * 28
            if i == 0:
                row[0], row[1] = "11/26", "가사"
            row[E], row[9] = spec, "FALSE"
            rows.append(row)
        self.w = make_watcher(rows, clients=[("가사", REG, 5)], scfg=SCFG, header=[""] * 28)
        self.w.ws = RecWS(self.w.ws.values[1:], [""] * 28)
        self.w.gc.ws = self.w.ws
        self.w.cfg = {"sheets": {"imgagong": SCFG}}
        self.w.common["status_values"] = load_config()["common"]["status_values"]
        self.w.post_quote = watcher.post_quote_states(self.w.common["status_values"])
        self.w.defer_flush = True
        schema.migrate(self.w.con)
        self.p = pricer.Pricer({"sheets": {"imgagong": SCFG}}, self.w.con)
        self.p._ai = ai or StubAi()

    def row(self, i=0):
        return self.w.ws.values[2 + i]

    def cycle(self):
        self.w.ws.batches.clear()
        self.w.process_sheet("imgagong", SCFG)
        self.p.run_once(self.w.snapshots)
        self.w.flush_writes()
        self.w.con.commit()
        return [u["values"][0][0] for b in self.w.ws.batches for u in b if a1_to_rowcol(u["range"])[1] == S + 1]

    def quoted(self):
        self.cycle()
        age_all(self.w)
        self.cycle()
        return self


def auto():
    rig = Rig(E50, ai=HighAi()).quoted()
    assert (rig.row()[S], rig.row()[P]) == (ST_QUOTED, "30000")
    return rig


def human_ok():
    rig = Rig(E50).quoted()
    assert rig.row()[S] == ST_CHECK
    rig.row()[S] = "확인"
    rig.cycle()
    assert (rig.row()[S], rig.row()[P]) == (ST_QUOTED_OK, "20000")
    return rig


def human_edit(spec=E50):
    rig = Rig(spec).quoted()
    rig.row()[P] = "5000"
    rig.cycle()
    assert (rig.row()[S], rig.row()[P]) == (ST_QUOTED_EDIT, "5000")
    return rig


def recheck_on(monkeypatch):
    monkeypatch.setattr(watcher, "load_config", lambda: {"pricing": {"post_quote_recheck": True}})


def chidae_ratio(monkeypatch, ratio=0.004):
    """예전 기준(|치대| ÷ 구경 ≥ ratio일 때만 재견적, 미만은 표시만)."""
    monkeypatch.setattr(watcher, "load_config", lambda: {"pricing": {"post_quote_recheck": True,
                                                                     "post_quote_chidae_ratio": ratio}})


def recheck_off(monkeypatch):
    monkeypatch.setattr(watcher, "load_config", lambda: {"pricing": {"post_quote_recheck": False}})


# ---------------------------------------------------------------- recheck 꺼짐: 견적완료 이후 = 유지 + 변경 표시
@pytest.mark.parametrize("make", [auto, human_ok, human_edit], ids=["자동", "사람확인", "사람수정"])
@pytest.mark.parametrize("col, value, desc", [
    (D, "급함", "D 급함 추가"),
    (E, E50B, f"E {E50[:20]}…→{E50B[:20]}…"),
    (H, "-0.3", "H -0.3 추가"),
    (PRE, "입구 찍힘", "S 입구 찍힘 추가"),
])
def test_quoted_row_change_keeps_price_and_status(make, col, value, desc, monkeypatch):
    recheck_off(monkeypatch)
    rig = make()
    status, price = rig.row()[S], rig.row()[P]
    rig.row()[col] = value
    assert rig.cycle() == []  # 상태 칸 쓰기 없음 (입력중으로 안 돌아감)
    assert (rig.row()[S], rig.row()[P]) == (status, price)
    assert tag_re(desc).search(rig.row()[B]), rig.row()[B]
    assert rig.row()[B].startswith("[가사 11/26 1/1] ")
    basis = rig.row()[B]
    assert rig.cycle() == [] and rig.row()[B] == basis  # 다음 바퀴 그대로 (같은 표시 다시 안 붙음)


def test_change_tags_accumulate_up_to_three(monkeypatch):
    recheck_off(monkeypatch)
    rig = human_edit()
    for v in ("-0.1", "-0.2", "-0.3", "-0.4"):
        rig.row()[H] = v
        rig.cycle()
    tags = re.findall(r"\[변경 [^\]]*\]", rig.row()[B])
    assert [t.split(": ", 1)[1] for t in tags] == ["H -0.1→-0.2]", "H -0.2→-0.3]", "H -0.3→-0.4]"]
    assert "사람 수정 5000" in rig.row()[B] and rig.row()[S] == ST_QUOTED_EDIT


def test_several_columns_in_one_tag_and_delete(monkeypatch):
    recheck_off(monkeypatch)
    rig = auto()
    rig.row()[H], rig.row()[PRE] = "-0.2", "메모"
    rig.cycle()
    assert tag_re("H -0.2 추가, S 메모 추가").search(rig.row()[B])
    rig.row()[H] = ""
    rig.cycle()
    assert tag_re("H -0.2 삭제").search(rig.row()[B])


def test_append_change_tag_keeps_last_three():
    body = "AI-유사품 [변경 1/1 00:00: a] [변경 1/1 00:01: b] [변경 1/1 00:02: c]"
    assert append_change_tag(body, "[변경 1/1 00:03: d]") == \
        "AI-유사품 [변경 1/1 00:01: b] [변경 1/1 00:02: c] [변경 1/1 00:03: d]"
    assert append_change_tag("", "[변경 1/1 00:03: d]") == "[변경 1/1 00:03: d]"


# ---------------------------------------------------------------- 견적 전 행은 재견적
def test_check_needed_row_e_change_requotes():
    rig = Rig(E50).quoted()
    assert rig.row()[S] == ST_CHECK
    rig.row()[E] = E50B
    assert rig.cycle() == [ST_TYPING]
    age_all(rig.w)
    assert rig.cycle() == [ST_CHECK]
    assert "[변경" not in rig.row()[B]


# ---------------------------------------------------------------- 같은 묶음 다른 행
def test_sibling_change_keeps_auto_quoted_row():
    rig = Rig(E50, "Ø40 +0.0~+0.03 / 200 / 1개", ai=HighAi()).quoted()
    assert (rig.row(0)[S], rig.row(1)[S]) == (ST_QUOTED, ST_CHECK)
    rig.row(1)[E] = "Ø40 +0.0~+0.03 / 200 / 2개"  # 견적 전 행 수정 → 그 행만 재견적
    assert rig.cycle() == [ST_TYPING]
    assert (rig.row(0)[S], rig.row(0)[P], rig.row(1)[S]) == (ST_QUOTED, "30000", ST_TYPING)
    age_all(rig.w)
    rig.cycle()
    assert (rig.row(0)[S], rig.row(1)[S]) == (ST_QUOTED, ST_CHECK)


def test_sibling_change_keeps_human_row():
    rig = Rig(E50, "Ø40 +0.0~+0.03 / 200 / 1개").quoted()
    rig.row(0)[P] = "5000"
    rig.cycle()
    rig.row(1)[E] = "Ø40 +0.0~+0.03 / 200 / 2개"
    rig.cycle()
    assert (rig.row(0)[S], rig.row(0)[P], rig.row(1)[S]) == (ST_QUOTED_EDIT, "5000", ST_TYPING)


# ---------------------------------------------------------------- 명세표발행대기 이후
def pending(rig, filed):
    rig.row()[S] = ST_PENDING
    rig.cycle()
    assert rig.row()[S] == ST_PENDING
    if filed:
        rig.w.con.execute("INSERT INTO issue_file_blocks(block_id, file_name, sheet) VALUES(?,?,?)",
                          (rig.row()[ID], "20261127_1400.xls", "imgagong"))
        rig.w.con.commit()
        rig.cycle()
    return rig


def pending_at(rig):
    return rig.w.con.execute("SELECT pending_at FROM rows WHERE row_id=?", (rig.row()[ID],)).fetchone()[0]


def test_unfiled_pending_small_change_keeps_tags_and_restarts_grace(monkeypatch):
    chidae_ratio(monkeypatch)
    rig = pending(auto(), filed=False)
    rig.w.con.execute("UPDATE rows SET pending_at='2026-01-01T00:00:00'")
    rig.row()[H] = "-0.1"  # Ø50 대비 0.2% — 견적완료였어도 표시만
    assert rig.cycle() == []
    assert (rig.row()[S], rig.row()[P]) == (ST_PENDING, "30000")
    assert tag_re("H -0.1 추가").search(rig.row()[B])
    assert pending_at(rig) > "2026-01-01T00:00:00"  # 유예 다시 셈


def test_unfiled_pending_q_change_requotes():
    rig, ai = auto_note((36000, "high"))
    rig = pending(rig, filed=False)
    rig.row()[PRE] = "입구 찍힘"
    assert requote(rig) == [ST_QUOTED]
    assert rig.row()[P] == "36000" and "사양 변경 재견적 30,000→36,000" in rig.row()[B]
    assert ai.notes[-1].startswith("사양 변경됨(S 입구 찍힘 추가)")


def post_edit_tag(desc):
    return f"[발행 후 변경: {desc} → 경리나라 수정 여부 확인] "


def test_filed_pending_change_post_edit_then_ok():
    rig = pending(auto(), filed=True)
    rig.row()[E] = E50B
    assert rig.cycle() == [watcher.ST_POST_EDIT]  # 재견적 없음
    desc = f"E {E50[:20]}…→{E50B[:20]}…"
    assert rig.row()[B].startswith(post_edit_tag(desc) + "[가사 11/26 1/1] [→ 20261127_1400.xls] "), rig.row()[B]
    assert rig.row()[P] == "30000" and "[변경" in rig.row()[B]
    assert rig.w.con.execute("SELECT removed_at FROM issue_file_blocks").fetchone() == (None,)
    age_all(rig.w)
    assert rig.cycle() == [] and rig.row()[S] == watcher.ST_POST_EDIT  # 사람이 볼 때까지 유지
    rig.row()[S] = "확인"
    assert rig.cycle() == [ST_PENDING]
    assert rig.row()[B].startswith("[가사 11/26 1/1] [→ 20261127_1400.xls] ") and "발행 후 변경" not in rig.row()[B]
    assert rig.cycle() == [] and rig.row()[S] == ST_PENDING


def issued(rig):
    rig.row()[S], rig.row()[COLS["author"] - 1] = ST_ISSUED, "AI"
    rig.cycle()
    return rig


def test_issued_e_change_post_edit_then_ok():
    rig = issued(auto())
    rig.row()[E] = E50B
    assert rig.cycle() == [watcher.ST_POST_EDIT]
    assert rig.row()[B].startswith("[발행 후 변경: E ") and rig.row()[P] == "30000"
    rig.row()[H] = "-0.5"  # 확인 전 또 바뀜 → 설명 누적
    assert rig.cycle() == []
    assert "→Ø50 +0.0~+0.03 / 300…, H -0.5 추가 → 경리나라" in rig.row()[B], rig.row()[B]
    rig.row()[S] = "확인"
    assert rig.cycle() == [ST_ISSUED]
    assert "발행 후 변경" not in rig.row()[B]


def test_issued_q_change_post_edit_then_ok():
    rig = issued(auto())
    rig.row()[PRE] = "입구 찍힘"
    assert rig.cycle() == [ST_POST_EDIT]
    assert rig.row()[B].startswith(post_edit_tag("S 입구 찍힘 추가")) and rig.row()[P] == "30000"
    rig.row()[S] = "확인"
    assert rig.cycle() == [ST_ISSUED] and "발행 후 변경" not in rig.row()[B]


def test_filed_pending_q_change_post_edit():
    rig = pending(auto(), filed=True)
    rig.row()[PRE] = "입구 찍힘"
    assert rig.cycle() == [ST_POST_EDIT]
    assert rig.row()[B].startswith(post_edit_tag("S 입구 찍힘 추가")) and rig.row()[P] == "30000"
    assert rig.w.con.execute("SELECT requote FROM rows").fetchone() == (None,)


# ---------------------------------------------------------------- post_quote_recheck: true (기본 켜짐) — 사람 단가 행
def test_recheck_on_by_default():
    assert CHIDAE_DEFAULTS["post_quote_recheck"] is True
    assert load_config()["pricing"]["post_quote_recheck"] is True


def test_recheck_h_small_keeps_when_ratio_set(monkeypatch):
    rig = human_edit()
    chidae_ratio(monkeypatch)
    rig.row()[H] = "-0.1"  # 0.2% < 0.4%
    assert rig.cycle() == []
    assert rig.row()[S] == ST_QUOTED_EDIT and tag_re("H -0.1 추가").search(rig.row()[B])


def test_recheck_h_large_then_ok(monkeypatch):
    rig = human_edit()
    recheck_on(monkeypatch)
    rig.row()[H] = "-0.3"  # 0.6%
    assert rig.cycle() == [ST_CHECK]
    assert rig.row()[P] == "5000"
    assert rig.row()[B].startswith(
        "[가사 11/26 1/1] [연마량 -0.3 추가(구경 대비 0.6%) — 단가 재확인] 사람 단가 5,000 유지 | 사람 수정 5000")
    assert rig.cycle() == [] and rig.row()[P] == "5000"
    rig.row()[S] = "확인"
    age_all(rig.w)
    assert rig.cycle() == [ST_QUOTED_OK]
    assert rig.row()[P] == "5000" and "사람 확인 | 연마량 -0.3 추가(구경 대비 0.6%) | 사람 수정 5000" in rig.row()[B]


def test_recheck_h_on_d300_keeps_when_ratio_set(monkeypatch):
    rig = human_edit(E300)
    chidae_ratio(monkeypatch)
    rig.row()[H] = "-0.5"  # 0.17%
    assert rig.cycle() == [] and rig.row()[S] == ST_QUOTED_EDIT


def test_human_h_small_keeps_by_default(monkeypatch):
    rig = human_edit(E300)
    recheck_on(monkeypatch)
    rig.row()[H] = "-0.1"  # 0.03% < 사람 행 기준 0.4%
    assert rig.cycle() == [] and (rig.row()[S], rig.row()[P]) == (ST_QUOTED_EDIT, "5000")
    assert tag_re("H -0.1 추가").search(rig.row()[B]) and "단가 재확인" not in rig.row()[B]


def test_recheck_h_delete_rechecks_by_default(monkeypatch):
    rig = human_edit()
    recheck_on(monkeypatch)
    rig.row()[H] = "-0.3"
    rig.cycle()
    rig.row()[S] = "확인"
    age_all(rig.w)
    assert rig.cycle() == [ST_QUOTED_OK]
    rig.row()[H] = ""
    assert rig.cycle() == [ST_CHECK]
    assert "[연마량 -0.3 삭제 — 단가 재확인] 사람 단가 5,000 유지" in rig.row()[B]


def test_recheck_e_edit_rechecks(monkeypatch):
    rig = human_edit()
    recheck_on(monkeypatch)
    rig.row()[E] = E50B
    assert rig.cycle() == [ST_CHECK]
    assert "[사양 변경 — 단가 재확인] 사람 단가 5,000 유지 | 사람 수정 5000" in rig.row()[B]


@pytest.mark.parametrize("make", [human_ok, human_edit], ids=["사람확인", "사람수정"])
@pytest.mark.parametrize("col, value, desc", [(PRE, "입구 찍힘", "S 입구 찍힘 추가"), (D, "급함", "D 급함 추가")],
                         ids=["Q", "D"])
def test_human_d_q_change_keeps(make, col, value, desc):
    """사람 확정 행의 D·Q 변경 → 단가·상태 유지, 산출근거에 표시만 (AI 안 부름)."""
    rig = make()
    status, price = rig.row()[S], rig.row()[P]
    rig.row()[col] = value
    assert rig.cycle() == [] and (rig.row()[S], rig.row()[P]) == (status, price)
    assert tag_re(desc).search(rig.row()[B]) and "단가 재확인" not in rig.row()[B]
    assert rig.cycle() == [] and rig.row()[S] == status  # 다음 바퀴 그대로


@pytest.mark.parametrize("make", [human_ok, human_edit], ids=["사람확인", "사람수정"])
def test_human_f_change_rechecks_then_ok(make):
    rig = make()
    price = rig.row()[P]
    rig.row()[COLS["difficulty"] - 1] = "상"
    assert rig.cycle() == [ST_CHECK] and rig.row()[P] == price  # 단가 유지, AI 안 부름
    assert f"[사양 변경 — 단가 재확인] 사람 단가 {int(price):,} 유지 | " in rig.row()[B]
    rig.row()[S] = "확인"
    age_all(rig.w)
    assert rig.cycle() == [ST_QUOTED_OK] and rig.row()[P] == price


E159 = "Ø158.9-0.0~-0.05 / 400 / 1개"


@pytest.mark.parametrize("make", [human_ok, human_edit], ids=["43행 사람확인", "44행 사람수정"])
def test_seil_43_44_small_h_and_d_memo_keep(make):
    """2026-11-30 세일정밀 43·44행: H -0.2(Ø158.9 대비 0.1%) 추가, 이어 D 메모 추가·수정 → 예전엔 두 번 되물음.
    이제 단가·상태 유지 + '[변경 …]' 표시만 (최근 3개)."""
    rig = make()
    rig.row()[E] = E159
    rig.cycle()  # E 변경은 재확인 → 사람이 확인
    assert rig.row()[S] == ST_CHECK
    rig.row()[S] = "확인"
    age_all(rig.w)
    assert rig.cycle() == [ST_QUOTED_OK]
    price = rig.row()[P]
    rig.row()[H] = "-0.2"
    assert rig.cycle() == [] and (rig.row()[S], rig.row()[P]) == (ST_QUOTED_OK, price)
    assert tag_re("H -0.2 추가").search(rig.row()[B])
    rig.row()[D] = "지난 Ø158.1은 기장208"
    assert rig.cycle() == [] and rig.row()[S] == ST_QUOTED_OK
    rig.row()[D] = "지난 Ø158.1은 기장208은750"
    assert rig.cycle() == [] and (rig.row()[S], rig.row()[P]) == (ST_QUOTED_OK, price)
    tags = re.findall(r"\[변경 [^\[\]]*\]", rig.row()[B])
    assert len(tags) == 3 and "H -0.2 추가" in tags[0] and "단가 재확인" not in rig.row()[B]


def test_human_h_threshold_rechecks():
    """사람 행 H 기준: 변경량 ÷ 구경 ≥ 0.4% 재확인 (Ø50 에 -0.2 = 0.4%)."""
    rig = human_edit()
    rig.row()[H] = "-0.2"
    assert rig.cycle() == [ST_CHECK]
    assert "[연마량 -0.2 추가(구경 대비 0.4%) — 단가 재확인] 사람 단가 5,000 유지" in rig.row()[B]


def test_human_stock_change_rules():
    r = dict(CHIDAE_DEFAULTS)
    assert r["human_recheck_chidae_ratio"] == 0.004
    assert load_config()["pricing"]["human_recheck_chidae_ratio"] == 0.004
    assert human_stock_change("", "-0.2", "Ø158.9", r) == ("연마량 -0.2 추가(구경 대비 0.1%)", False)
    assert human_stock_change("", "-0.2", "Ø50", r) == ("연마량 -0.2 추가(구경 대비 0.4%)", True)
    assert human_stock_change("-0.2", "-0.3", "Ø50", r) == ("연마량 -0.2→-0.3(구경 대비 0.2%)", False)  # 변경량 0.1
    assert human_stock_change("-0.3", "", "Ø50", r) == ("연마량 -0.3 삭제", True)
    assert human_stock_change("-0.1", "", "Ø50", r) == ("연마량 -0.1 삭제", False)
    assert human_stock_change("", "-0.1", "피스톤", r) == ("연마량 -0.1 추가(구경 모름)", False)
    assert human_stock_change("", "-0.2", "피스톤", r) == ("연마량 -0.2 추가(구경 모름)", True)
    assert human_stock_change("", "많이", "Ø50", r) == ("연마량 많이 추가(값 해석 못함)", True)
    assert human_stock_change("", "-0.01", "Ø500", {**r, "human_recheck_chidae_ratio": 0})[1] is True


# ---------------------------------------------------------------- 자동 견적 행: 큰 변경 → 재견적
class NoteAi(StubAi):
    """재견적 메모(change_note)가 있으면 answer(None = AI 실패), 없으면 Ø50 → 30000 high. 받은 메모를 notes에."""
    def __init__(self, answer=(32000, "high")):
        super().__init__()
        self.answer, self.notes = answer, []

    def quote(self, inp, index, cutoff, hint="", tag="", max_conf=None):
        self.notes.append(inp.change_note)
        if inp.change_note:
            if self.answer is None:
                from pricer_ai import AiError
                raise AiError("API 오류")
            return Quote("AI-유사품", self.answer[0], self.answer[1], "치대 반영")
        return Quote("AI-유사품", 30000, "high", "자동")


def auto_note(answer=(32000, "high")):
    ai = NoteAi(answer)
    rig = Rig(E50, ai=ai).quoted()
    assert (rig.row()[S], rig.row()[P]) == (ST_QUOTED, "30000")
    return rig, ai


def requote(rig):
    """큰 변경 → 입력중(산출근거에 변경 표시) → 안정화 후 재견적. 재견적 바퀴의 상태 쓰기 목록."""
    assert rig.cycle() == [ST_TYPING]
    assert "[변경" in rig.row()[B]
    age_all(rig.w)
    return rig.cycle()


def test_auto_h_small_keeps_when_ratio_set(monkeypatch):
    chidae_ratio(monkeypatch)
    rig, ai = auto_note()
    rig.row()[H] = "-0.1"  # Ø50 대비 0.2% < 0.4%
    assert rig.cycle() == []
    assert (rig.row()[S], rig.row()[P]) == (ST_QUOTED, "30000") and tag_re("H -0.1 추가").search(rig.row()[B])
    assert ai.notes == [""]  # 재견적 없음


def test_auto_h_large_requotes_high():
    rig, ai = auto_note((32000, "high"))
    rig.row()[H] = "-0.5"  # 1.0%
    assert requote(rig) == [ST_QUOTED]
    assert ai.notes[-1] == "연마량 -0.5 추가됨(구경 대비 1.0%), 치대 반영 (변경 전 견적 30,000원)"
    assert rig.row()[P] == "32000"
    assert rig.row()[B].startswith("[가사 11/26 1/1] 연마량 반영 재견적 30,000→32,000 | AI-유사품"), rig.row()[B]
    assert rig.w.con.execute("SELECT requote FROM rows").fetchone() == (None,)  # 메모 지움
    assert rig.cycle() == [] and rig.row()[P] == "32000"  # 다음 바퀴 그대로


def test_auto_h_large_requotes_mid_needs_check():
    rig, _ = auto_note((28000, "mid"))
    rig.row()[H] = "-0.5"
    assert requote(rig) == [ST_CHECK]
    assert rig.row()[P] == "28000"
    assert rig.row()[B].startswith("[가사 11/26 1/1] [가견적-mid] 연마량 반영 재견적 30,000→28,000 | "), rig.row()[B]
    rig.row()[S] = "확인"  # 사람이 적힌 단가 확인 → 사람확인
    assert rig.cycle() == [ST_QUOTED_OK] and rig.row()[P] == "28000"


def test_auto_requote_ai_failure_keeps_old_price():
    rig, _ = auto_note(None)
    rig.row()[H] = "-0.5"
    assert requote(rig) == [ST_CHECK]
    assert rig.row()[P] == "30000"
    assert "[가견적-low] 연마량 반영 재견적 실패 — 이전 단가 30,000 유지 | 미결" in rig.row()[B], rig.row()[B]


def test_auto_e_change_requotes_with_spec_note():
    rig, ai = auto_note((36000, "high"))
    rig.row()[E] = E50B
    assert requote(rig) == [ST_QUOTED]
    assert ai.notes[-1].startswith("사양 변경됨(E ") and ai.notes[-1].endswith("바뀐 사양 반영 (변경 전 견적 30,000원)")
    assert "사양 변경 재견적 30,000→36,000 | " in rig.row()[B] and rig.row()[P] == "36000"


def test_auto_h_small_requotes_by_default():
    rig, ai = auto_note((31000, "high"))
    rig.row()[H] = "-0.1"  # 0.2% — 크기와 상관없이 재견적
    assert requote(rig) == [ST_QUOTED]
    assert ai.notes[-1] == "연마량 -0.1 추가됨(구경 대비 0.2%), 치대 반영 (변경 전 견적 30,000원)"
    assert rig.row()[P] == "31000" and "연마량 반영 재견적 30,000→31,000 | " in rig.row()[B]


def test_auto_h_delete_requotes_by_default():
    rig, ai = auto_note((32000, "high"))
    rig.row()[H] = "-0.5"
    assert requote(rig) == [ST_QUOTED]
    rig.row()[H] = ""
    assert requote(rig) == [ST_QUOTED]
    assert ai.notes[-1] == "연마량 -0.5 삭제됨, 치대 없이 반영 (변경 전 견적 32,000원)"


def test_auto_q_change_requotes():
    rig, ai = auto_note((36000, "high"))
    rig.row()[PRE] = "입구 찍힘"   # Q는 지문(hash_columns) 밖 — watch_vals로 잡음
    assert requote(rig) == [ST_QUOTED]
    assert ai.notes[-1] == "사양 변경됨(S 입구 찍힘 추가), 바뀐 사양 반영 (변경 전 견적 30,000원)"
    assert rig.row()[P] == "36000" and "사양 변경 재견적 30,000→36,000 | " in rig.row()[B]
    assert rig.w.con.execute("SELECT requote FROM rows").fetchone() == (None,)
    assert rig.cycle() == [] and rig.row()[P] == "36000"  # 다음 바퀴 그대로 (재호출 없음)
    assert len(ai.notes) == 2


def test_auto_q_change_waits_for_settle():
    """Q만 바뀌어도 안정화 대기 — 입력 중엔 확정·재견적 안 함."""
    rig, ai = auto_note()
    rig.row()[PRE] = "입구"
    assert rig.cycle() == [ST_TYPING]
    rig.row()[PRE] = "입구 찍힘"
    assert rig.cycle() == []          # 아직 입력중 (대기 다시 셈)
    assert rig.row()[S] == ST_TYPING and ai.notes == [""]


def test_auto_cleared_cells_restore_not_requote():
    """상태·단가·산출근거 칸을 비우면 재계산이 아니라 지난 견적 복원 (AI 호출 없음)."""
    rig, ai = auto_note()
    rig.row()[S] = rig.row()[P] = rig.row()[B] = ""
    rig.cycle()
    age_all(rig.w)
    rig.cycle()
    assert (rig.row()[S], rig.row()[P]) == (ST_QUOTED, "30000")
    assert ai.notes == [""]


def test_unfiled_pending_h_large_requotes():
    """담기 유예 중 큰 H → 견적완료 이후 변경 규칙 그대로 재견적 (견적완료였던 자동 행)."""
    rig, ai = auto_note((36000, "high"))
    rig = pending(rig, filed=False)
    rig.row()[H] = "-0.5"  # 1.0%
    assert requote(rig) == [ST_QUOTED]
    assert rig.row()[P] == "36000" and "연마량 반영 재견적 30,000→36,000" in rig.row()[B]
    assert ai.notes[-1].startswith("연마량 -0.5 추가됨")


def test_filed_pending_h_large_post_edit():
    rig = pending(auto(), filed=True)
    rig.row()[H] = "-0.5"
    assert rig.cycle() == [watcher.ST_POST_EDIT]
    assert rig.row()[B].startswith(post_edit_tag("H -0.5 추가"))
    assert rig.row()[P] == "30000" and tag_re("H -0.5 추가").search(rig.row()[B])
    assert rig.w.con.execute("SELECT requote FROM rows").fetchone() == (None,)


def test_prompt_states_change_note():
    from datetime import date

    from pricer_ai import build_user_message
    from pricer_job import JobInput, LineIndex
    inp = JobInput.from_raw({"spec_qty": E50, "pre_size": "-0.5"}, "가사", REG, date(2026, 11, 27))
    inp.change_note = "연마량 -0.5 추가됨(구경 대비 1.0%), 치대 반영 (변경 전 견적 30,000원)"
    msg = build_user_message(inp, LineIndex.build([]), date(2026, 11, 28))
    assert "※ 견적완료 후 변경: 연마량 -0.5 추가됨(구경 대비 1.0%), 치대 반영 (변경 전 견적 30,000원)" in msg


def test_stock_change_default_any_size():
    r = CHIDAE_DEFAULTS
    assert r["post_quote_chidae_ratio"] == 0 and load_config()["pricing"]["post_quote_chidae_ratio"] == 0
    assert stock_change("", "-0.1", "Ø500", r) == ("연마량 -0.1 추가(구경 대비 0.0%)", True)
    assert stock_change("-0.3", "", "Ø50", r) == ("연마량 -0.3 삭제", True)
    assert stock_change("", "-0.05", "피스톤 2개", r) == ("연마량 -0.05 추가(구경 모름)", True)


def test_stock_change_rules():
    r = {**CHIDAE_DEFAULTS, "post_quote_chidae_ratio": 0.004}
    assert stock_change("", "-0.2", "Ø50 / 2개", r) == ("연마량 -0.2 추가(구경 대비 0.4%)", True)  # 경계 0.4% 포함
    assert stock_change("-0.1", "-0.3", "Ø50", r) == ("연마량 -0.1→-0.3(구경 대비 0.6%)", True)
    assert stock_change("-0.3", "", "Ø50", r) == ("연마량 -0.3 삭제", False)
    assert stock_change("", "-1.0", "Ø500", r) == ("연마량 -1.0 추가(구경 대비 0.2%)", True)  # 1mm 이상
    assert stock_change("", "-0.1", "피스톤 2개", r) == ("연마량 -0.1 추가(구경 모름)", False)  # 구경 모름: 0.2mm
    assert stock_change("", "-0.2", "피스톤 2개", r) == ("연마량 -0.2 추가(구경 모름)", True)
    assert stock_change("", "많이", "Ø50", r) == ("연마량 많이 추가(값 해석 못함)", True)
