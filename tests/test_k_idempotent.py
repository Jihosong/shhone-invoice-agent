"""K 트리거 버그 재현 (2026-11-30 한영산업): 거래처 이름에 괄호('주]한영산업')가 든 묶음.

- 산출근거 맨 앞 묶음 표시를 못 떼서 매 바퀴 하나씩 쌓이던 것 → 몇 바퀴를 돌아도 표시 1개.
- 사람이 '확인'을 써도 pricer가 (표시가 꼬인 산출근거 때문에) 가견적으로 못 알아보고 '지난 견적 복원' →
  견적확인필요로 되돌리던 것 → 다음 바퀴 견적완료(사람확인) 유지, 그 다음 바퀴 명세표발행대기.
- 검수완료 안내·확인 문자는 한 번만. 같은 바퀴 앞선 견적완료 계열을 뒤 쓰기가 견적확인필요로 못 내림.
"""
import sqlite3
from datetime import datetime

import pytest

import notifier
import watcher
from tests.test_inspection_trigger import B, E60, P, S, Rig
from watcher import (INSPECTION_NOTE, ST_CHECK, ST_PENDING, ST_QUOTED_EDIT, ST_QUOTED_OK, SheetWriter,
                     dedupe_marks, split_status, strip_block_tag, with_block_tag)

NOTED = f"{ST_CHECK} [{INSPECTION_NOTE}]"


def tag_count(basis: str, client: str) -> int:
    return basis.count(f"{client} 11/30 1/1]")


@pytest.mark.parametrize("client", ["주]한영산업", "[주]한영산업", "한영산업[주]", "가사"])
def test_k_unpriced_ten_cycles_one_mark_then_human_ok_issues(monkeypatch, client):
    rig = Rig(E60, client=client).quoted()
    assert rig.col(S) == [ST_CHECK]
    sms = []
    monkeypatch.setattr(notifier, "status_written", lambda rid, st, *a, **k: sms.append(st))
    rig.check()
    for _ in range(10):
        rig.cycle()
        assert rig.col(S) == [NOTED]
        assert tag_count(rig.row()[B], client) == 1, rig.row()[B]
        assert rig.row()[B].count(INSPECTION_NOTE) == 0   # 안내는 상태 칸에만
    assert sms == [NOTED]                                  # 안내 쓰기·문자 1회
    rig.row()[S] = "확인"
    rig.cycle()
    assert rig.col(S) == [ST_QUOTED_OK]                     # 되돌아가지 않음
    assert tag_count(rig.row()[B], client) == 1 and rig.row()[B].count("사람 확인") == 1
    rig.cycle()
    assert rig.col(S) == [ST_PENDING]


def test_human_ok_even_if_basis_head_is_garbled():
    """산출근거 앞이 어떻게 꼬였든(가견적 표시를 못 찾아도) 견적확인필요 줄의 '확인'은 사람확인."""
    rig = Rig(E60).quoted().check()
    rig.cycle()
    rig.row()[B] = "엉뚱한 메모 " + strip_block_tag(rig.row()[B]).replace("[가견적-low] ", "")
    rig.row()[S] = "확인"
    rig.cycle()
    assert rig.col(S) == [ST_QUOTED_OK]


def test_human_price_edit_on_bracket_client():
    rig = Rig(E60, client="주]한영산업").quoted().check()
    for _ in range(3):
        rig.cycle()
    rig.row()[P] = "87000"
    rig.cycle()
    assert rig.col(S) == [ST_QUOTED_EDIT]
    b = rig.row()[B]
    assert tag_count(b, "주]한영산업") == 1 and b.count("사람 수정 87000") == 1
    rig.cycle()
    assert rig.col(S) == [ST_PENDING]


def test_accumulated_tags_collapse_and_startup_cleanup(monkeypatch):
    t = "[주]한영산업 11/30 1/1]"
    piled = " ".join([t] * 30) + " 사람 수정 87000 (에이전트 88000) | AI-동일품"
    assert strip_block_tag(piled) == "사람 수정 87000 (에이전트 88000) | AI-동일품"
    assert with_block_tag(t, piled) == f"{t} 사람 수정 87000 (에이전트 88000) | AI-동일품"
    assert dedupe_marks(piled) == f"{t} 사람 수정 87000 (에이전트 88000) | AI-동일품"
    assert dedupe_marks("[가견적-low] AI 3/4] x") == "[가견적-low] AI 3/4] x"   # 사람·pricer 글은 그대로
    tail = "x [자동업로드 실패: 로그인] [자동업로드 실패: 로그인]"
    assert dedupe_marks(tail) == "x [자동업로드 실패: 로그인]"
    assert split_status(f"{NOTED} [{INSPECTION_NOTE}]", {ST_CHECK}) == (ST_CHECK, INSPECTION_NOTE)

    cols = {"client": 2, "status": 3, "basis": 4, "row_id": 5}
    scfg = {"columns": cols, "data_start_row": 2, "hash_columns": ["client"]}
    values = [["h"] * 5,
              ["", "가", NOTED + f" [{INSPECTION_NOTE}]", piled, "aaaaaaaa"],
              ["", "나", ST_CHECK, f"{t} 깨끗", "bbbbbbbb"]]
    w = SheetWriter(cols, 2, ["client"])
    assert watcher.Watcher.cleanup_marks(w, values, scfg, "t") == (1, 1)
    ups, dropped = w.resolve(values)
    got = {u["range"]: u["values"][0][0] for u in ups}
    assert got == {"C2": NOTED, "D2": f"{t} 사람 수정 87000 (에이전트 88000) | AI-동일품"} and dropped == 0


def test_writer_earlier_quoted_wins_over_later_check():
    cols = {"client": 1, "status": 2, "row_id": 3}
    w = SheetWriter(cols, 2, ["client"])
    row = ["가", "", "aaaaaaaa"]
    w.add(2, "status", ST_QUOTED_OK, row, row_id="aaaaaaaa")
    w.add(2, "status", NOTED, row, row_id="aaaaaaaa")
    ups, dropped = w.resolve([["h"] * 3, row])
    assert [u["values"][0][0] for u in ups] == [ST_QUOTED_OK] and dropped == 1


def test_notifier_flip_flop_sends_once():
    con = sqlite3.connect(":memory:")
    notifier.ensure_tables(con)
    sent = []
    n = notifier.Notifier({"notify": {"quiet_start": "23:59", "quiet_end": "00:00"}}, con,
                          creds={k: "x" for k in notifier.CRED_KEYS}, now=lambda: datetime(2026, 11, 30, 10, 0),
                          post=lambda *a, **k: sent.append(a) or type("R", (), {"status_code": 202, "text": ""})())
    for st in (NOTED, ST_CHECK, NOTED, ST_CHECK, NOTED):
        n.status_written("r1", st, "가사", "Ø60")
        n.tick(summary=False)
    assert len(sent) == 1
    n.status_written("r1", ST_QUOTED_OK)   # 사람 확인 → 기록 지움
    n.status_written("r1", NOTED)
    n.tick(summary=False)
    assert len(sent) == 2
