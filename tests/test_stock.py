"""호닝파이프 재고 자동 차감 + 최소재고 경고 (stock.py).

길이 선택(이상 중 최소·초과 시 최대), 소수 반올림, 중복 차감 방지, 취소·수정 조정, 입고 더한 값 보존,
경고 1회·해제, 재고표 없음, '1본' 보류, 켤 때 기존 완료 행 제외, CLI(status·moves·undo), 문자 큐 규칙.
"""
import copy
import sqlite3
from datetime import datetime
from decimal import Decimal

import pytest

import notifier
import schema
import stock
import watcher

NOW = datetime(2026, 12, 10, 10, 0)
PIPE_HEAD = ["날짜", "회사", "H.P/소관", "규격 (I.D/O.D)", "길이 (mm)", "갯수", "작업 완료", "출고 완료", "거래명세표",
             "", "", "", "비고1", "비고2", "", "", "", "상태", "단가", "산출근거", "명세표번호", "행ID"]
STOCK_HEAD = ["규격 (Spec)", "길이 (mm)", "파이프 갯수", "미터당 무게 (kg)", "Kg당 단가", "미터당 가격", "1본당 가격",
              "총합", "최소재고수량"]


# ---------------------------------------------------------------- 가짜 시트
class FakeWs:
    def __init__(self, title, sid, values):
        self.title, self.id, self.values = title, sid, values
        self.bg: dict[tuple[int, int], dict | None] = {}
        self.reads = 0
        self.on_read = None   # 읽을 때마다 부름 (읽기 순번) — 읽기 사이 사람 수정 흉내

    def get_all_values(self):
        self.reads += 1
        if self.on_read:
            self.on_read(self.reads)
        return [[str(c) for c in r] for r in self.values]

    def set(self, row, col, v):   # 1 기준
        while len(self.values) < row:
            self.values.append([])
        r = self.values[row - 1]
        while len(r) < col:
            r.append("")
        r[col - 1] = v

    def get(self, row, col):
        r = self.values[row - 1] if row <= len(self.values) else []
        return r[col - 1] if col <= len(r) else ""


class FakeBook:
    def __init__(self, *wss):
        self.wss = {ws.id: ws for ws in wss}
        self.calls = []
        self.fail = False

    def worksheet(self, title):
        return next(ws for ws in self.wss.values() if ws.title == title)

    def batch_update(self, body):
        if self.fail:
            raise RuntimeError("쓰기 실패")
        self.calls.append(body)
        for req in body["requests"]:
            if "updateCells" in req:
                u = req["updateCells"]
                ws = self.wss[u["start"]["sheetId"]]
                row, col = u["start"]["rowIndex"] + 1, u["start"]["columnIndex"] + 1
                cell = u["rows"][0]["values"][0]
                if "userEnteredValue" in u["fields"].split(","):
                    v = cell.get("userEnteredValue", {})
                    ws.set(row, col, next(iter(v.values())) if v else "")
                if "userEnteredFormat.backgroundColor" in u["fields"]:
                    ws.bg[(row, col)] = (cell.get("userEnteredFormat") or {}).get("backgroundColor")
            elif "repeatCell" in req:
                r = req["repeatCell"]["range"]
                ws = self.wss[r["sheetId"]]
                color = req["repeatCell"]["cell"]["userEnteredFormat"].get("backgroundColor")
                for c in range(r["startColumnIndex"] + 1, r["endColumnIndex"] + 1):
                    ws.bg[(r["startRowIndex"] + 1, c)] = color


class FakeGc:
    def __init__(self, book):
        self.book = book

    def open_by_key(self, _key):
        return self.book


class FakeWatcher:
    def __init__(self, pipe_ws, stock_ws, book):
        self.pipe_ws = pipe_ws
        self.snapshots = {}
        self._books = {"pipe": book}
        self._tabs = {"pipe": [pipe_ws, stock_ws]}
        self.refresh()

    def refresh(self):   # 감시 바퀴 = 당월 탭을 새로 읽음
        self.snapshots["pipe"] = {"ws": self.pipe_ws, "values": copy.deepcopy(self.pipe_ws.values), "rows": [],
                                  "quote": False, "label": "호닝파이프"}


def stock_rows_default():
    return [
        STOCK_HEAD,
        ["30x40", "3000", "40", "4.32", "2060", "", "", "", "10"],
        ["30x40", "6000", "18", "4.32", "2060", "", "", "", "10"],
        ["60x70", "3900", "1", "8.02", "2060", "", "", "", ""],
        ["60x70", "7000", "5", "8.02", "2060", "", "", "", "2"],
        ["25x33(32)", "4000", "10", "2.86", "2060", "", "", "", "5"],
        ["", "", "", "", "", "", "재고 합계:", "63,170,210", ""],
    ]


def prow(rid, size, length, qty, done=False, date="12/10", client="영성기공", note=""):
    r = [""] * 22
    r[0], r[1], r[2], r[3], r[4], r[5] = date, client, "H.P.", size, length, qty
    r[6] = "TRUE" if done else "FALSE"
    r[12] = note
    r[21] = rid
    return r


class Env:
    def __init__(self, pipe_rows, stock_values=None):
        self.cfg = watcher.load_config()
        self.cols = self.cfg["sheets"]["pipe"]["columns"]
        self.pipe = FakeWs("당월", 1, [list(PIPE_HEAD)] + [list(r) for r in pipe_rows])
        self.stock = FakeWs("재고현황", 2, stock_values or stock_rows_default())
        self.book = FakeBook(self.pipe, self.stock)
        self.w = FakeWatcher(self.pipe, self.stock, self.book)
        self.con = sqlite3.connect(":memory:")
        schema.migrate(self.con)
        self.clock = [NOW]
        self.sw = stock.StockWatch(self.cfg, self.con, now_fn=lambda: self.clock[0])

    def tick(self):
        self.w.refresh()
        return self.sw.tick(self.w)

    def row_of(self, rid):
        return next(i + 1 for i, r in enumerate(self.pipe.values) if len(r) > 21 and r[21] == rid)

    def set_pipe(self, rid, name, value):
        self.pipe.set(self.row_of(rid), self.cols[name], value)

    def add_pipe(self, row):
        self.pipe.values.append(list(row))

    def c(self, stock_row):
        return Decimal(str(self.stock.get(stock_row, 3)))

    def j(self, stock_row):
        return self.stock.get(stock_row, 10)

    def m(self, rid):
        return self.pipe.get(self.row_of(rid), self.cols["note1"])

    def m_bg(self, rid):
        return self.pipe.bg.get((self.row_of(rid), self.cols["note1"]))

    def started(self, *rows):
        """켠 첫 바퀴(기준) 뒤 새 행을 더함."""
        self.tick()
        for r in rows:
            self.add_pipe(r)
        return self.tick()


@pytest.fixture(autouse=True)
def _notifier_sent():
    notifier.reset()
    notifier.sent.clear()
    yield
    notifier.sent.clear()


def stock_sms():
    return [s for s in notifier.sent if "재고 경고" in s]


# ---------------------------------------------------------------- 순수 함수
def test_choose_line_shortest_that_fits_else_longest():
    t = stock.parse_table(stock_rows_default())
    lines = t.candidates("30x40")
    assert [x.key for x in lines] == ["30x40 3000", "30x40 6000"]
    pick = lambda n: (lambda r: (r[0].key, r[1]))(stock.choose_line(lines, Decimal(n)))  # noqa: E731
    assert pick(1995) == ("30x40 3000", False)
    assert pick(3000) == ("30x40 3000", False)
    assert pick(3001) == ("30x40 6000", False)
    assert pick(6500) == ("30x40 6000", True)


def test_parse_table_reads_headers_and_skips_total_row():
    t = stock.parse_table(stock_rows_default())
    assert not t.error and t.note_ok and t.note_header_blank
    assert set(t.lines) == {"30x40 3000", "30x40 6000", "60x70 3900", "60x70 7000", "25x33 4000"}
    assert t.lines["60x70 3900"].min is None and t.lines["30x40 3000"].min == 10
    bad = stock.parse_table([["규격", "길이"], ["30x40", "3000"]])
    assert "파이프 갯수" in bad.error


def test_note_header_other_text_disables_memo():
    vals = stock_rows_default()
    vals[0] = vals[0] + ["담당자"]
    t = stock.parse_table(vals)
    assert not t.note_ok and t.warnings


def test_format_helpers():
    assert stock.fmt_delta(Decimal("-0.665")) == "−0.7"
    assert stock.fmt_delta(Decimal("0.665")) == "+0.7"
    assert stock.fmt_delta(Decimal("-0.014")) == "−0.01"
    assert stock.round1(Decimal("0.335")) == Decimal("0.3")
    assert stock.round1(Decimal("0.35")) == Decimal("0.4")
    assert stock.add_note("", "A") == "A"
    assert stock.add_note("메모", "A") == "메모 / A"
    assert stock.add_note("메모 / A", "A") is None


# ---------------------------------------------------------------- 차감
def test_existing_done_rows_at_start_are_not_deducted():
    e = Env([prow("aaaa0001", "30x40", "1000", "3개", done=True)])
    e.tick()   # 기준
    e.tick()
    assert e.c(2) == 40 and not e.book.calls
    assert e.con.execute("SELECT state FROM stock_rows WHERE row_id='aaaa0001'").fetchone()[0] == "baseline"
    assert e.con.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0] == 0


def test_new_completion_deducts_once_with_rounding_and_note():
    e = Env([prow("aaaa0001", "60x70", "1995", "1개", client="영성기공12/1")])
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.c(4) == Decimal("0.5")              # 1 − 1995/3900 = 0.488 → 0.5
    e.tick()
    e.tick()
    moves = e.con.execute("SELECT row_id, line, bon, kind FROM stock_moves").fetchall()
    assert len(moves) == 1 and moves[0][1] == "60x70 3900" and moves[0][3] == "차감"
    assert e.j(4).startswith("12/10 −0.5 영성기공 60x70 1995×1")
    assert e.stock.get(1, 10) == "최근 변동"


def test_rounding_example_from_spec():
    vals = stock_rows_default()
    vals[1][2] = "1"   # 30x40 3000 본 1개
    e = Env([prow("aaaa0001", "30x40", "1995", "1개")], vals)
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.c(2) == Decimal("0.3")
    assert e.j(2) == "12/10 −0.7 영성기공 30x40 1995×1"


def test_length_choice_and_over_length_note():
    e = Env([prow("aaaa0001", "30x40", "4000", "3개"), prow("aaaa0002", "30x40", "6500", "1개", date="")])
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.set_pipe("aaaa0002", "work_end", "TRUE")
    e.tick()
    # 4000×3 = 12000 → 6000 줄 2본, 6500 → 6000 줄 1.083본 → 18 − 2 − 1.083 = 14.9
    assert e.c(3) == Decimal("14.9") and e.c(2) == 40
    assert e.m("aaaa0002") == "재고 길이 초과" and e.m("aaaa0001") == ""
    e.tick()
    assert e.m("aaaa0002") == "재고 길이 초과"   # 한 번만


def test_uncheck_reverts_and_recheck_deducts_again():
    e = Env([prow("aaaa0001", "30x40", "1500", "4개")])
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.c(2) == 38
    e.set_pipe("aaaa0001", "work_end", "FALSE")
    e.tick()
    assert e.c(2) == 40
    assert "+2 취소" in e.j(2)
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.c(2) == 38
    kinds = [k for (k,) in e.con.execute("SELECT kind FROM stock_moves ORDER BY id")]
    assert kinds == ["차감", "취소", "차감"]


def test_edit_after_done_adjusts_difference_and_line_change():
    e = Env([prow("aaaa0001", "30x40", "1500", "4개")])
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.c(2) == 38
    e.set_pipe("aaaa0001", "qty", "6개")        # 같은 줄: 2본 → 3본, 1본 더 뺌
    e.tick()
    assert e.c(2) == 37
    e.set_pipe("aaaa0001", "length", "4000")    # 6000 줄로 옮김: 3000 줄 +3, 6000 줄 −4
    e.tick()
    assert e.c(2) == 40 and e.c(3) == 14
    e.set_pipe("aaaa0001", "size", "60x70")     # 다른 규격: 30x40 6000 되돌리고 60x70 7000 에서
    e.tick()
    assert e.c(3) == 18 and e.c(5) == Decimal("1.6")
    assert e.con.execute("SELECT COUNT(*) FROM stock_moves WHERE kind='조정'").fetchone()[0] == 5


def test_restock_added_between_read_and_write_is_kept():
    e = Env([prow("aaaa0001", "30x40", "1500", "4개")])
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    base = e.stock.reads

    def worker_adds(n):   # 바퀴 처음 읽기 뒤, 쓰기 직전 다시 읽기 전에 작업자가 입고 10본
        if n == base + 1:
            e.stock.set(2, 3, "50")
    e.stock.on_read = worker_adds
    e.tick()
    assert e.c(2) == 48   # 40 − 2 가 아니라 50 − 2


def test_never_double_deducts_after_write_failure():
    e = Env([prow("aaaa0001", "30x40", "1500", "4개")])
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.book.fail = True
    e.tick()
    e.tick()
    assert e.c(2) == 40 and e.con.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0] == 0
    e.book.fail = False
    e.tick()
    e.tick()
    assert e.c(2) == 38 and e.con.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0] == 1


def test_missing_spec_note_once_no_background_and_no_later_deduction():
    e = Env([prow("aaaa0001", "99x110", "1000", "2개", note="급함")])
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    e.tick()
    assert e.m("aaaa0001") == "급함 / 재고표 없음 (99x110)"
    assert e.m_bg("aaaa0001") is None
    e.stock.values.insert(6, ["99x110", "6000", "3", "", "", "", "", "", ""])   # 나중에 규격을 넣어도
    e.tick()
    assert e.c(7) == 3 and e.con.execute("SELECT COUNT(*) FROM stock_moves").fetchone()[0] == 0


def test_non_numeric_length_held_until_number():
    e = Env([prow("aaaa0001", "30x40", "1본", "1개")])
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.c(2) == 40 and e.m("aaaa0001") == ""
    assert e.con.execute("SELECT state FROM stock_rows").fetchone()[0] == "hold"
    e.set_pipe("aaaa0001", "length", "3000")
    e.tick()
    assert e.c(2) == 39


def test_size_with_paren_matches_stock_spec():
    e = Env([prow("aaaa0001", "25x33(32)", "2000", "2개")])
    e.started()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.c(6) == 9


# ---------------------------------------------------------------- 경고
def test_alert_once_paint_and_clear_when_restocked():
    vals = stock_rows_default()
    vals[1][2] = "11"     # 30x40 3000: 11본, 최소 10
    e = Env([prow("aaaa0001", "30x40", "3000", "2개"), prow("aaaa0002", "30x40", "1500", "2개", date="")], vals)
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.c(2) == 9
    assert stock_sms() == ["재고 경고 30x40 3000: 9본 (최소 10)"]
    assert all(e.stock.bg.get((2, c)) == stock.RED for c in range(1, 11))
    assert e.m("aaaa0001") == "재고주문 확인 요망 (30x40)" and e.m_bg("aaaa0001") == stock.RED
    # 이미 경고 중인 줄에서 또 뺌 → 문자 없음, 그 행 M 은 표시
    e.set_pipe("aaaa0002", "work_end", "TRUE")
    e.tick()
    assert e.c(2) == 8 and len(stock_sms()) == 1
    assert e.m("aaaa0002") == "재고주문 확인 요망 (30x40)" and e.m_bg("aaaa0002") == stock.RED
    assert stock.summary_line(e.con) == "재고 경고 1종 (30x40 3000)"
    # 작업자가 입고분을 더함 → 빨강 지움, M 글은 남김
    e.stock.set(2, 3, "20")
    e.tick()
    assert all(e.stock.bg.get((2, c)) is None for c in range(1, 11))
    assert e.m_bg("aaaa0001") is None and e.m_bg("aaaa0002") is None
    assert e.m("aaaa0001") == "재고주문 확인 요망 (30x40)"
    assert stock.summary_line(e.con) is None
    # 다시 내려가면 또 한 번
    e.add_pipe(prow("aaaa0003", "30x40", "3000", "11개", done=True))
    e.tick()
    assert e.c(2) == 9 and len(stock_sms()) == 2


def test_no_alert_without_min():
    e = Env([prow("aaaa0001", "60x70", "3900", "1개")])
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.c(4) == 0 and not stock_sms()


def test_cancel_lifts_above_min_clears_alert():
    vals = stock_rows_default()
    vals[1][2] = "11"
    e = Env([prow("aaaa0001", "30x40", "3000", "2개")], vals)
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.stock.bg.get((2, 1)) == stock.RED
    e.set_pipe("aaaa0001", "work_end", "FALSE")
    e.tick()
    assert e.c(2) == 11 and e.stock.bg.get((2, 1)) is None
    assert not stock.alert_lines(e.con)


# ---------------------------------------------------------------- CLI
def test_cli_status_moves_undo():
    e = Env([prow("aaaa0001", "30x40", "1500", "4개")])
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert "차감" in stock.cmd_moves(e.con, "aaaa0001")[0]
    assert "30x40 3000" in stock.cmd_moves(e.con, "30x40")[0]
    assert stock.cmd_status(e.con)[0] == "경고 중인 재고 줄 0개"
    e.stock.set(2, 3, "45")   # 입고 뒤 되돌려도 그 순간 값 기준
    msg = stock.undo(e.cfg, e.con, "aaaa0001", gc=FakeGc(e.book), now_fn=lambda: NOW)
    assert msg.startswith("되돌림") and e.c(2) == 47
    e.tick()
    assert e.c(2) == 47   # G 그대로여도 다시 안 뺌
    assert "되돌릴 차감 없음" in stock.undo(e.cfg, e.con, "aaaa0001", gc=FakeGc(e.book))
    e.set_pipe("aaaa0001", "work_end", "FALSE")
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.c(2) == 45


# ---------------------------------------------------------------- 문자 규칙
def test_stock_alert_sms_follows_quiet_hours_and_daily_limit(tmp_path):
    from tests.test_notifier import Clock, make
    n, con, clock, post = make(tmp_path, now=datetime(2026, 12, 10, 20, 0))   # 조용 시간
    n.stock_alert("재고 경고 30x40 3000: 9본 (최소 10)")
    assert not post.calls
    clock.t = datetime(2026, 12, 11, 7, 40)
    n.tick(summary=False)
    assert len(post.calls) == 1 and "재고 경고 30x40 3000" in post.bodies[0]
    n2, con2, _, post2 = make(tmp_path, daily_limit=1)
    n2.stock_alert("재고 경고 A")
    n2.save()
    n2.stock_alert("재고 경고 B")
    assert len(post2.calls) == 1
    assert isinstance(clock, Clock)
