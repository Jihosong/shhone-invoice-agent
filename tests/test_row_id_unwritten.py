"""시트에 row_id 쓰기가 실패하면(보호 범위 등) 그 바퀴에 새로 매긴 ID가 DB에만 남아, 다음 바퀴에 같은 행이 또 새 ID를
받고 앞 ID는 '삭제됨'으로 쌓이던 문제 (2026-11-29 12:55~13:03 임가공 238행: 바퀴마다 새 ID).
→ 못 쓴 ID는 rows.id_unwritten=1 로 표시, 다음 바퀴에 같은 내용의 ID 없는 행에 그 ID를 다시 씀.
   내용이 바뀌었거나 행이 사라져 끝내 못 쓰면 '삭제됨'이 아니라 DB에서 지움."""
import pytest

import notifier
import watcher
from tests.test_sheet_protected import protected_error
from tests.test_watcher_legacy import COLS, make_watcher, row

RID = COLS["row_id"] - 1


class FlakyWS:
    """batch_update가 fail번 보호 범위 오류."""

    def __init__(self, ws, fail):
        self.ws, self.fail = ws, fail
        self.orig = ws.batch_update
        ws.batch_update = self.batch_update

    def batch_update(self, updates, value_input_option=None):
        if self.fail:
            self.fail -= 1
            raise protected_error()
        return self.orig(updates, value_input_option)


@pytest.fixture(autouse=True)
def _clean():
    notifier.reset()
    notifier.sent.clear()
    watcher._protect_alerted.clear()
    yield
    watcher._protect_alerted.clear()


def make(rows, fail=0):
    w = make_watcher([list(r) for r in rows])
    w.defer_flush = True   # agent.py run 과 같음: run_once → (pricer) → flush_writes
    FlakyWS(w.ws, fail)
    return w


def rnd(w):
    w.run_once()
    w.flush_writes()


def ids_in_db(w):
    return w.con.execute("SELECT row_id, status, id_unwritten FROM rows ORDER BY first_seen, row_id").fetchall()


def sheet_id(w, n=2):
    return w.ws.values[n - 1][RID]


def test_failed_id_write_reused_next_round_not_new_row():
    w = make([row("가")], fail=3)
    rnd(w)
    assert sheet_id(w) == ""
    (rid, _, unw), = ids_in_db(w)
    assert unw == 1
    rnd(w)
    rnd(w)   # 보호 오류가 계속돼도 같은 ID 하나 (예전: 바퀴마다 새 ID + 삭제됨)
    assert [r[0] for r in ids_in_db(w)] == [rid]
    rnd(w)   # 권한 고쳐짐 → 같은 ID를 시트에 씀, 표시 지움
    assert sheet_id(w) == rid
    assert ids_in_db(w) == [(rid, ids_in_db(w)[0][1], None)]
    assert all(st != watcher.ST_DELETED for _, st, _ in ids_in_db(w))
    assert notifier.sent == [watcher.PROTECTED_ALERT]   # 문자는 한 번


def test_content_changed_before_write_drops_old_id_from_db():
    w = make([row("가")], fail=1)
    rnd(w)
    (old, _, _), = ids_in_db(w)
    w.ws.values[1][COLS["client"] - 1] = "나"   # 사람이 고침 → 지문이 달라 다른 행
    rnd(w)
    (new, st, unw), = ids_in_db(w)   # 앞 ID는 '삭제됨'이 아니라 DB에서 지워짐
    assert new != old and sheet_id(w) == new and unw is None and st != watcher.ST_DELETED


def test_row_removed_before_write_drops_id_from_db():
    w = make([row("가"), row("나", row_id="aaaa1111")], fail=1)
    rnd(w)
    assert len(ids_in_db(w)) == 2
    del w.ws.values[1]   # ID를 못 받은 '가' 행이 지워짐
    rnd(w)
    assert [r[0] for r in ids_in_db(w)] == ["aaaa1111"]


def test_reuse_survives_restart():
    w = make([row("가")], fail=1)
    rnd(w)
    (rid, _, _), = ids_in_db(w)
    w2 = make_watcher([])            # 재시작: 새 Watcher, 같은 DB·시트
    w2.con, w2.ws, w2.gc = w.con, w.ws, w.gc
    w2.defer_flush = True
    rnd(w2)
    assert sheet_id(w2) == rid and [r[0] for r in ids_in_db(w2)] == [rid]


def test_two_identical_new_rows_get_distinct_ids():
    w = make([row("가"), row("가")], fail=1)
    rnd(w)
    first = sorted(r[0] for r in ids_in_db(w))
    assert len(first) == 2
    rnd(w)
    assert sorted([sheet_id(w, 2), sheet_id(w, 3)]) == first and len(ids_in_db(w)) == 2


def test_write_dropped_by_resolve_also_marked():
    """다시 읽은 시트에서 그 행이 바뀌어 row_id 쓰기가 보류된 경우도 못 쓴 것으로 표시."""
    w = make([row("가")])
    w.run_once()
    w.ws.values[1][COLS["client"] - 1] = "가나"   # 읽은 뒤 쓰기 전에 사람이 고침
    w.flush_writes()
    (rid, _, unw), = ids_in_db(w)
    assert sheet_id(w) == "" and unw == 1


def test_successful_first_write_leaves_no_mark():
    w = make([row("가")])
    rnd(w)
    (rid, _, unw), = ids_in_db(w)
    assert sheet_id(w) == rid and unw is None
