"""임가공 작성자(L) 'AI' 사람 오입력 (author_ai_guard): 발행 기록이 없으면 빈칸 + 배경 원래대로 + 산출근거 표시,
그 뒤는 평소 흐름. 기록(명세표번호·발행 파일·DB)이 있으면 안 건드림."""
import pytest

import notifier
from tests import test_inspection_trigger as tit
from tests.test_inspection_trigger import AUTHOR, B, COLS, E50, E60, ID, K, S
from watcher import (AI_FILL, AI_STRIP_MARK, INSPECTION_NOTE, ST_CHECK, ST_ISSUED, ST_PENDING, ST_QUOTED, SheetWriter,
                     author_blank_fill, load_config, strip_block_tag)

W_NO = COLS["statement_no"] - 1
L = AUTHOR + 1


@pytest.fixture(autouse=True)
def guard_on(monkeypatch):
    monkeypatch.setitem(tit.SCFG, "author_ai_guard", True)


def put_ai(rig, n=0):
    """사람이 드롭다운에서 AI 선택 — Apps Script가 파랗게 칠함."""
    rig.row(n)[AUTHOR] = "AI"
    rig.w.ws.fills[(3 + n, L)] = dict(AI_FILL)


def test_config_on_for_imgagong_only():
    sheets = load_config()["sheets"]
    assert sheets["imgagong"]["author_ai_guard"] is True and not sheets["pipe"].get("author_ai_guard")


def test_strip_resets_cell_color_and_marks_once():
    rig = tit.Rig(E50, E50).quoted()
    put_ai(rig, 0), put_ai(rig, 1)
    rig.cycle()
    assert rig.col(AUTHOR) == ["", ""]
    assert rig.w.ws.fills == {(3, L): author_blank_fill(3, False), (4, L): author_blank_fill(4, False)}
    assert rig.col(S) == [ST_QUOTED] * 2          # K 미체크 → 평소 상태 그대로
    rig.cycle()
    assert all(b.count(AI_STRIP_MARK) == 1 for b in rig.col(B))
    assert AI_STRIP_MARK not in strip_block_tag(rig.row()[B])
    rig.cycle()
    assert rig.w.ws.batches == []                 # 되풀이 쓰기 없음


def test_blank_fill_matches_apps_script():
    hexes = [round(author_blank_fill(r, s)["red"] * 255) for r, s in ((4, False), (3, False), (4, True))]
    assert hexes == [0xF3, 0xD9, 0x66]


def test_k_and_priced_goes_on_to_issue_file(tmp_path):
    rig = tit.Rig(E50).quoted().check()
    put_ai(rig)
    rig.cycle()
    assert rig.col(AUTHOR) == [""] and rig.col(S) == [ST_PENDING]
    rig.grace_over()
    path = rig.cycle(out=tmp_path)
    assert path is not None and AI_STRIP_MARK in rig.row()[B]
    put_ai(rig)                                   # 파일에 담긴 뒤 AI = 사람이 올리고 마감 → 그대로 마감
    rig.cycle()
    assert rig.col(AUTHOR) == ["AI"] and rig.col(S) == [ST_ISSUED]


def test_unpriced_keeps_usual_note_and_sends_nothing_extra(monkeypatch):
    rig = tit.Rig(E60).quoted().check()
    rig.cycle()
    sent = []
    for name in ("status_written", "error", "notify"):
        monkeypatch.setattr(notifier, name, lambda *a, **k: sent.append(a))
    put_ai(rig)
    rig.cycle()
    assert rig.col(AUTHOR) == [""] and rig.col(S) == [f"{ST_CHECK} [{INSPECTION_NOTE}]"]
    assert AI_STRIP_MARK in rig.row()[B] and sent == []


@pytest.mark.parametrize("sql", [None, "UPDATE rows SET issued_at='2026-12-01T10:00:00'"])
def test_recorded_row_untouched(sql):
    rig = tit.Rig(E50).quoted()
    if sql:
        rig.w.con.execute(sql)
    else:
        rig.row()[W_NO] = "20261201-3"
    put_ai(rig)
    rig.cycle()
    assert rig.col(AUTHOR) == ["AI"] and rig.w.ws.fills == {(3, L): AI_FILL} and AI_STRIP_MARK not in rig.row()[B]


def test_new_row_typed_with_ai_gets_id_and_quote():
    rig = tit.Rig(E50).quoted()
    row = [""] * tit.W
    row[0], row[1], row[tit.E], row[K], row[AUTHOR] = "11/30", "가사", E50, "FALSE", "AI"
    rig.w.ws.values.append(row)
    rig.cycle()
    assert rig.row(1)[AUTHOR] == "" and rig.row(1)[ID] and AI_STRIP_MARK in rig.row(1)[B]
    tit.age_all(rig.w)
    rig.cycle()
    assert rig.row(1)[S] == ST_QUOTED


def test_mixed_with_human_author_stays_human():
    rig = tit.Rig(E50, E50).quoted()
    rig.row(0)[AUTHOR] = "고문"
    put_ai(rig, 1)
    rig.cycle()
    assert rig.col(AUTHOR) == ["고문", ""] and rig.col(S) == ["", ""]
    assert rig.row(1)[B].count(AI_STRIP_MARK) == 1 and AI_STRIP_MARK not in rig.row(0)[B]


@pytest.mark.parametrize("col, value", [(AUTHOR, "고문"), (W_NO, "20261201-3")])
def test_changed_before_flush_is_left_alone(col, value):
    rig = tit.Rig(E50).quoted()
    put_ai(rig)
    w = SheetWriter(COLS, 3, tit.SCFG["hash_columns"])
    w.clear_ai(3, rig.row(), rig.row()[ID])
    rig.row()[col] = value
    before = rig.row()[AUTHOR]
    assert w.flush(rig.w.ws) == 0 and rig.row()[AUTHOR] == before


def test_shipped_row_back_to_gray():
    rig = tit.Rig(E50).quoted()
    rig.row()[COLS["shipped"] - 1] = "TRUE"
    put_ai(rig)
    rig.cycle()
    assert rig.col(AUTHOR) == [""] and rig.w.ws.fills == {(3, L): author_blank_fill(3, True)}
