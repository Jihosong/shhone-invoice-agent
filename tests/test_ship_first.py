"""출고 먼저 된 묶음 (임가공 ship_first_check): 출고완료(O) TRUE 줄 + 작성자 없음 + 우리 기록에 명세표 없음
→ 자동 발행 안 하고 묶음 '출고후-명세표확인 [경리나라에서 명세표 발행 여부 확인]' + 확인 문자(즉시). K가 켜져 있어도.
'확인' → 그 전 상태로 정상 발행(다시 표시 안 함). 제외-월말일괄·작성자 선택·이미 발행된 묶음은 영향 없음."""
import notifier
from tests.test_inspection_trigger import COLS, E50, E60, Rig, S
from watcher import SHIP_NOTE, ST_ISSUED, ST_LEGACY, ST_PENDING, ST_QUOTED, ST_QUOTED_OK, ST_SHIP, ST_SKIP

O, AUTHOR, NO = COLS["shipped"] - 1, COLS["author"] - 1, COLS["statement_no"] - 1
FLAG = f"{ST_SHIP} [{SHIP_NOTE}]"


def ship(rig, n=0):
    rig.row(n)[O] = "TRUE"
    return rig


def test_shipped_quoted_block_flags_even_with_k_then_ok_issues(monkeypatch):
    rig = Rig(E50, E50).quoted()
    assert rig.col(S) == [ST_QUOTED, ST_QUOTED]
    queued = []
    monkeypatch.setattr(notifier, "status_written", lambda rid, st, *a, **k: queued.append(st))
    ship(rig).check().cycle()
    assert rig.col(S) == [FLAG, FLAG]   # 묶음 전체, 자동 발행 안 함
    assert queued == [FLAG, FLAG]
    rig.cycle()
    assert rig.col(S) == [FLAG, FLAG] and len(queued) == 2
    rig.row(1)[S] = "확인"
    rig.cycle()
    assert rig.col(S) == [ST_QUOTED, ST_QUOTED]   # 그 전 상태로
    rig.cycle()
    assert rig.col(S) == [ST_PENDING, ST_PENDING]   # 정상 발행 (다시 표시 안 함)


def test_shipped_before_quote_flags_then_ok_quotes():
    rig = Rig(E50)
    ship(rig).cycle()        # 처음 봤을 때 출고 TRUE (K 아님 → 기존건 아님)
    rig.cycle()
    assert rig.col(S) == [FLAG]
    rig.row()[S] = ""         # 비워도 확인
    rig.cycle()
    from tests.test_watcher_settle import age_all
    age_all(rig.w)
    rig.cycle()
    assert rig.col(S) == [ST_QUOTED]


def test_skip_client_and_human_author_unaffected():
    rig = Rig(E50)
    rig.row()[1] = "대성연마"
    rig.w.common["skip_clients"] = ["대성연마"]
    ship(rig).cycle()
    rig.cycle()
    assert rig.col(S) == [ST_SKIP]
    rig = Rig(E50).quoted()
    rig.row()[AUTHOR] = "고문"
    ship(rig).cycle()
    assert rig.col(S) == [""]


def test_statement_number_or_issued_unaffected():
    rig = Rig(E50).quoted()
    rig.row()[NO] = "202611300001"
    ship(rig).cycle()
    assert rig.col(S) == [ST_QUOTED]
    rig = Rig(E50).quoted()
    rig.row()[S] = ST_ISSUED
    rig.row()[AUTHOR] = "AI"
    rig.cycle()
    ship(rig).cycle()
    assert rig.col(S) == [ST_ISSUED]


def test_legacy_k_true_first_seen_stays_legacy():
    rig = Rig(E50, k="TRUE")
    ship(rig).quoted()
    assert rig.col(S) == [ST_LEGACY]


def test_unpriced_row_human_ok_after_ship():
    rig = Rig(E50, E60).quoted()
    ship(rig).cycle()
    assert rig.col(S) == [FLAG, FLAG]
    rig.row(0)[S] = "확인"
    rig.cycle()
    assert rig.col(S) == [ST_QUOTED, "견적확인필요"]   # 그 전 상태로 (견적확인필요는 사람이 따로 확인)
    rig.row(1)[S] = "확인"
    rig.cycle()
    assert rig.col(S) == [ST_QUOTED, ST_QUOTED_OK]
