"""발행된 묶음 옆·사이에 새 줄이 들어와도 행의 정체는 row_id 뿐 (2026-12-01 태영ENG ↔ 제이앤컴퍼니).

- 파일에 담긴 묶음의 줄 구성 = 파일에 담긴 row_id 집합. 그 자리에 들어온 파일 밖 줄은 새 일감(따로 묶음 → 견적).
- 발행된 행 자체의 변경은 여전히 발행후수정-확인.
"""
import json

from tests.test_issuer import CLIENT, Rig, r
from tests.test_watcher_settle import age_all
from watcher import ST_ISSUED, ST_POST_EDIT, ST_QUOTED, ST_TYPING

X = r("11/26", CLIENT, "60x70", "2106", "1개")   # 견적완료로 남는 묶음
Y = r("11/26", CLIENT, "80x90", "760", "1개")    # 발행되는 묶음
NO = "202611260001"


def issued_rig(tmp_path, rows):
    """rows 중 마지막 행만 작업완료 → 파일 → 작성자 AI → 명세표발행완료(AI) + 명세표번호."""
    rig = Rig(rows).quoted()
    last = len(rig.values)
    rig.finish([last])
    assert rig.cycle(bundle=True, out=tmp_path) is not None
    rig.set(last, "author", "AI")
    rig.cycle()
    assert rig.col("status", [last]) == [ST_ISSUED]
    rid = rig.values[last - 1][12]
    rig.w.con.execute("UPDATE issue_file_blocks SET statement_no=? WHERE block_id=?", (NO, rid))
    return rig, rid


def cycle(rig):
    """한 바퀴 + 가짜 시트 값을 글자로 (실제 시트는 값을 글자로 돌려줌 — pricer가 쓴 숫자 단가 그대로면 다음 바퀴가 못 읽음)."""
    rig.cycle()
    for row in rig.values:
        row[:] = ["" if v is None else str(v) for v in row]


def file_state(rig, rid):
    (row_ids, no), = rig.db("SELECT row_ids, statement_no FROM issue_file_blocks WHERE block_id=?", rid)
    return json.loads(row_ids), no


def row_of(rig, rid):
    return next(n for n in range(2, len(rig.values) + 1) if rig.values[n - 1][12] == rid)


def assert_issued_untouched(rig, rid):
    n = row_of(rig, rid)
    assert rig.col("status", [n]) == [ST_ISSUED]
    assert "발행 후 변경" not in rig.col("basis", [n])[0]
    assert file_state(rig, rid) == ([rid], NO)
    (status, pre_edit, note, block), = rig.db("SELECT status, pre_edit, post_edit_note, block_id FROM rows"
                                              " WHERE row_id=?", rid)
    assert (status, pre_edit, note, block) == (ST_ISSUED, None, None, rid)


def settle_new(rig, n):
    """새 줄: 입력중 → (안정화) → 견적완료. 발행후수정-확인은 한 번도 없어야 함."""
    assert rig.col("status", [n]) == [ST_TYPING]
    age_all(rig.w)
    cycle(rig)
    assert rig.col("status", [n]) == [ST_QUOTED]
    rid = rig.values[n - 1][12]
    (block, pre_edit, note), = rig.db("SELECT block_id, pre_edit, post_edit_note FROM rows WHERE row_id=?", rid)
    assert pre_edit is None and note is None
    return block


# ---------------------------------------------------------------- (a) 발행된 행 바로 위에 행 삽입
def test_a_insert_dateless_row_right_above_issued(tmp_path):
    """X(견적완료) / [새 줄 — 날짜 없음] / Y(발행): 새 줄은 위 묶음 X에 붙어 견적, Y는 그대로."""
    rig, rid = issued_rig(tmp_path, [X, Y])
    rig.values.insert(2, r("", "", "50x60", "500", "1개"))
    cycle(rig)
    assert_issued_untouched(rig, rid)
    settle_new(rig, 3)
    assert rig.col("status", [2]) == [ST_QUOTED]   # 위 묶음 X (파이프: 새 줄이 붙으면 묶음 재견적 → 다시 견적완료)
    assert_issued_untouched(rig, rid)


def test_a_insert_full_row_above_issued_first_row(tmp_path):
    """발행된 행이 맨 위 → 그 위에 날짜·거래처·품목 다 적은 새 줄 삽입: 행 번호가 밀려도 발행 행은 id로 그대로."""
    rig, rid = issued_rig(tmp_path, [Y])
    rig.values.insert(1, r("11/26", CLIENT, "50x60", "500", "1개"))
    cycle(rig)
    assert row_of(rig, rid) == 3
    assert_issued_untouched(rig, rid)
    assert settle_new(rig, 2) != rid
    assert rig.db("SELECT row_number FROM rows WHERE row_id=?", rid) == [(3,)]   # 자리 기록은 id 기준으로 갱신


# ---------------------------------------------------------------- (b) 발행된 행 바로 아래 빈 줄에 입력
def test_b_client_first_below_issued(tmp_path):
    rig, rid = issued_rig(tmp_path, [Y])
    rig.values.append(r("", CLIENT, "", "", ""))        # 거래처부터 (메모 줄)
    cycle(rig)
    assert_issued_untouched(rig, rid)
    rig.set(3, "size", "50x60")
    rig.set(3, "length", "500")
    cycle(rig)
    assert_issued_untouched(rig, rid)
    rig.set(3, "qty", "1개")
    cycle(rig)
    assert_issued_untouched(rig, rid)
    block = settle_new(rig, 3)
    assert block == rig.values[2][12] != rid            # 새 줄은 자기 묶음
    rig.set(3, "date", "11/26")                         # 나중에 날짜를 적어도 그대로
    cycle(rig)
    assert_issued_untouched(rig, rid)
    assert rig.col("status", [3]) == [ST_QUOTED]


def test_b_items_only_below_issued_borrows_client(tmp_path):
    """거래처 칸 없이 품목만: 자리 묶음 거래처로 견적하되 별개 묶음."""
    rig, rid = issued_rig(tmp_path, [Y])
    rig.values.append(r("", "", "50x60", "500", "1개"))
    cycle(rig)
    assert_issued_untouched(rig, rid)
    assert settle_new(rig, 3) != rid
    assert rig.col("basis", [3])[0].startswith(f"[{CLIENT} 11/26 1/1]")


def test_b_date_first_below_issued(tmp_path):
    rig, rid = issued_rig(tmp_path, [Y])
    rig.values.append(r("11/26", "", "", "", ""))       # 날짜부터
    cycle(rig)
    assert_issued_untouched(rig, rid)
    rig.set(3, "client", CLIENT)
    cycle(rig)
    for name, v in (("size", "50x60"), ("length", "500"), ("qty", "1개")):
        rig.set(3, name, v)
    cycle(rig)
    assert_issued_untouched(rig, rid)
    assert settle_new(rig, 3) != rid


def test_b_two_new_rows_below_issued_one_new_block(tmp_path):
    """발행 묶음 아래 새 줄 둘: 둘 다 같은 새 묶음 (1/2, 2/2), 발행 묶음은 1/1 그대로."""
    rig, rid = issued_rig(tmp_path, [Y])
    rig.values.append(r("", "", "50x60", "500", "1개"))
    rig.values.append(r("", "", "40x50", "500", "2개"))
    cycle(rig)
    age_all(rig.w)
    cycle(rig)
    assert_issued_untouched(rig, rid)
    assert rig.col("status", [3, 4]) == [ST_QUOTED, ST_QUOTED]
    new = rig.values[2][12]
    assert rig.db("SELECT block_id FROM rows WHERE row_id=?", rig.values[3][12]) == [(new,)]
    assert rig.col("basis", [2])[0].startswith(f"[{CLIENT} 11/26 1/1]")


def test_file_row_returns_to_its_block_across_new_dated_row(tmp_path):
    """2줄 발행 묶음 사이에 날짜 있는 새 줄이 끼어도, 아래 파일 줄은 자기 파일 묶음 (row_id 집합)."""
    rows = [r("11/26", CLIENT, "40x50", "500", "5개"), r("", "", "50x60", "500", "2개")]
    rig = Rig(rows).quoted().finish()
    rig.cycle(bundle=True, out=tmp_path)
    rig.set(2, "author", "AI")
    rig.set(3, "author", "AI")
    cycle(rig)
    assert rig.col("status") == [ST_ISSUED, ST_ISSUED]
    a, b = rig.values[1][12], rig.values[2][12]
    rig.values.insert(2, r("11/26", CLIENT, "70x80", "500", "1개"))
    cycle(rig)
    assert rig.col("status", [2, 4]) == [ST_ISSUED, ST_ISSUED]
    assert rig.db("SELECT block_id FROM rows WHERE row_id=?", b) == [(a,)]
    assert rig.col("basis", [4])[0].startswith(f"[{CLIENT} 11/26 2/2]")
    assert settle_new(rig, 3) not in (a, b)


# ---------------------------------------------------------------- (c) 발행된 행 자체 수정
def test_c_issued_row_own_edit_still_post_edit(tmp_path):
    rig, rid = issued_rig(tmp_path, [Y])
    rig.values.append(r("", "", "50x60", "500", "1개"))   # 옆에 새 줄이 있어도
    cycle(rig)
    rig.set(2, "size", "70x80")
    cycle(rig)
    assert rig.col("status", [2]) == [ST_POST_EDIT]
    assert rig.col("basis", [2])[0].startswith("[발행 후 변경: ")
    assert rig.col("status", [3]) != [ST_POST_EDIT]
    assert file_state(rig, rid) == ([rid], NO)


# ---------------------------------------------------------------- 복구: 예전 버그로 표시가 옮겨붙은 새 줄
def test_recover_new_row_with_borrowed_post_edit(tmp_path):
    rig, rid = issued_rig(tmp_path, [Y])
    rig.values.append(r("11/26", CLIENT, "50x60", "500", "1개"))
    cycle(rig)
    new = rig.values[2][12]
    # 2026-12-01 이전 코드가 남긴 모양: 상태 칸·산출근거·DB 원래 상태가 위 발행 묶음 것
    rig.set(3, "status", ST_POST_EDIT)
    rig.set(3, "basis", f"[발행 후 변경: 줄 추가(파일에 없음) → 경리나라 수정 여부 확인] [{CLIENT} 11/26 2/2]")
    rig.w.con.execute("UPDATE rows SET status=?, pre_edit=?, post_edit_note=? WHERE row_id=?",
                      (ST_POST_EDIT, ST_ISSUED, "줄 추가(파일에 없음)", new))
    cycle(rig)
    assert_issued_untouched(rig, rid)
    assert rig.col("status", [3]) != [ST_POST_EDIT]
    assert "발행 후 변경" not in rig.col("basis", [3])[0]
    age_all(rig.w)
    cycle(rig)
    assert rig.col("status", [3]) == [ST_QUOTED]
    assert rig.db("SELECT pre_edit, post_edit_note FROM rows WHERE row_id=?", new) == [(None, None)]
