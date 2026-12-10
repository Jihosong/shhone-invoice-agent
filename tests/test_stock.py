"""호닝파이프 재고 자동 차감 + 최소재고 경고 (stock.py).

길이 선택(이상 중 최소·초과 시 최대), 소수 반올림, 중복 차감 방지, 취소·수정 조정, 입고 더한 값 보존,
부족 상태 판정(노랑·문자 1회·M 빨간 글씨·해제·예전 빨강 정리), 행 번호 대신 규격+길이 키, 무시 탭, 재고표 없음, '1본' 보류, 켤 때 기존 완료 행 제외, CLI(status·moves·undo), 문자 큐 규칙.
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
        self.runs: dict[tuple[int, int], list] = {}   # (행, 열) → textFormatRuns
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
                if "textFormatRuns" in u["fields"].split(","):
                    ws.runs[(row, col)] = cell.get("textFormatRuns")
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

    def m_red(self, rid):
        """M 글에서 빨간 글씨인 부분들."""
        text = self.m(rid)
        runs = self.pipe.runs.get((self.row_of(rid), self.cols["note1"])) or []
        out = []
        for i, r in enumerate(runs):
            if r["format"].get("foregroundColor") == stock.RED_TEXT:
                end = runs[i + 1]["startIndex"] if i + 1 < len(runs) else len(text)
                out.append(text[r["startIndex"]:end])
        return out

    def row_bg(self, stock_row):
        """재고현황 그 줄 A~J 배경 (모두 같으면 그 색, 다르면 'mixed')."""
        got = {str(self.stock.bg.get((stock_row, c))) for c in range(1, 11)}
        return self.stock.bg.get((stock_row, 1)) if len(got) == 1 else "mixed"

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
    return [s for s in notifier.sent if "재고 부족" in s]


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


# ---------------------------------------------------------------- 경고 (현재 상태 기준)
OLD_RED = {"red": 0.96, "green": 0.45, "blue": 0.45}   # 예전 버전이 칠하던 빨강


def bg_reqs(call):
    """batchUpdate 본문의 재고현황(시트 2) 배경 칠하기 → [(행, 색)]."""
    out = []
    for req in call["requests"]:
        if "repeatCell" in req and req["repeatCell"]["range"]["sheetId"] == 2:
            r = req["repeatCell"]
            out.append((r["range"]["startRowIndex"] + 1, r["cell"]["userEnteredFormat"].get("backgroundColor")))
    return out


def test_low_state_yellow_red_text_note_and_sms_once_per_entry():
    vals = stock_rows_default()
    vals[1][2] = "11"     # 30x40 3000: 11본, 최소 10
    e = Env([prow("aaaa0001", "30x40", "3000", "2개"),
             prow("aaaa0002", "30x40", "1500", "2개", date="", note="급함")], vals)
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.c(2) == 9
    assert stock_sms() == ["재고 부족 1종: 30x40 3000 9본/최소 10"]
    assert e.row_bg(2) == stock.YELLOW and e.row_bg(3) is None
    assert e.m("aaaa0001") == "재고주문 확인 요망 (30x40)" and e.m_bg("aaaa0001") is None
    assert e.m_red("aaaa0001") == ["재고주문 확인 요망 (30x40)"]
    # 부족인 동안 또 자르면 → 문자 없음, 그 행 M 에도 (사람 글 뒤에 이어 붙임, 그 부분만 빨강)
    e.set_pipe("aaaa0002", "work_end", "TRUE")
    e.tick()
    assert e.c(2) == 8 and len(stock_sms()) == 1
    assert e.m("aaaa0002") == "급함 / 재고주문 확인 요망 (30x40)"
    assert e.m_red("aaaa0002") == ["재고주문 확인 요망 (30x40)"]
    assert stock.summary_line(e.con) == "재고 경고 1종 (30x40 3000)"
    calls = len(e.book.calls)
    e.tick()
    assert len(e.book.calls) == calls          # 상태가 그대로면 쓰기 없음
    # 입고 → 노랑 지움, M 글은 남김
    e.stock.set(2, 3, "20")
    e.tick()
    assert e.row_bg(2) is None
    assert e.m("aaaa0001") == "재고주문 확인 요망 (30x40)"
    assert stock.summary_line(e.con) is None
    # 다시 부족해지면 또 한 번
    e.add_pipe(prow("aaaa0003", "30x40", "3000", "11개", done=True))
    e.tick()
    assert e.c(2) == 9 and len(stock_sms()) == 2 and e.row_bg(2) == stock.YELLOW


def test_already_low_at_start_one_bundled_sms_and_no_resend_after_restart():
    vals = stock_rows_default()
    vals[1][2] = "5"      # 30x40 3000: 5 / 최소 10
    vals[5][2] = "2"      # 25x33 4000: 2 / 최소 5
    e = Env([prow("aaaa0001", "30x40", "1000", "1개", done=True)], vals)
    e.tick()              # 켠 첫 바퀴 (차감 기준 잡기) 에서도 판정
    assert stock_sms() == ["재고 부족 2종: 30x40 3000 5본/최소 10, 25x33 4000 2본/최소 5"]
    assert e.row_bg(2) == stock.YELLOW and e.row_bg(6) == stock.YELLOW and e.row_bg(3) is None
    assert e.c(2) == 5    # 기준 행은 안 뺌
    calls = len(e.book.calls)
    e.tick()
    assert len(stock_sms()) == 1 and len(e.book.calls) == calls
    # 재시작 (같은 DB) — 누가 배경을 지웠어도 노랑은 다시, 문자는 다시 안 보냄
    e.stock.bg.clear()
    e.sw = stock.StockWatch(e.cfg, e.con, now_fn=lambda: e.clock[0])
    e.tick()
    assert len(stock_sms()) == 1
    assert e.row_bg(2) == stock.YELLOW and e.row_bg(6) == stock.YELLOW
    calls = len(e.book.calls)
    e.tick()
    assert len(e.book.calls) == calls


def test_cancel_lifts_above_min_clears_low():
    vals = stock_rows_default()
    vals[1][2] = "11"
    e = Env([prow("aaaa0001", "30x40", "3000", "2개")], vals)
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.row_bg(2) == stock.YELLOW
    e.set_pipe("aaaa0001", "work_end", "FALSE")
    e.tick()
    assert e.c(2) == 11 and e.row_bg(2) is None
    assert not stock.alert_lines(e.con) and len(stock_sms()) == 1


def test_min_written_later_and_cleared():
    e = Env([])           # 60x70 3900: 1본, 최소 빈칸
    e.tick()
    assert not stock_sms() and e.row_bg(4) is None
    e.stock.set(4, 9, "3")
    e.tick()
    assert stock_sms() == ["재고 부족 1종: 60x70 3900 1본/최소 3"] and e.row_bg(4) == stock.YELLOW
    e.stock.set(4, 9, "")  # 최소를 비우면 판정 안 함 → 표시 지움
    e.tick()
    assert e.row_bg(4) is None and not stock.alert_lines(e.con)
    e.stock.set(4, 9, "2")
    e.tick()
    assert len(stock_sms()) == 2


def test_non_numeric_count_keeps_previous_state():
    vals = stock_rows_default()
    vals[1][2] = "5"
    e = Env([], vals)
    e.tick()
    assert len(stock_sms()) == 1
    e.stock.set(2, 3, "확인중")
    e.tick()
    assert e.row_bg(2) == stock.YELLOW and [r[0] for r in stock.alert_lines(e.con)] == ["30x40 3000"]
    e.stock.set(2, 3, "4")
    e.tick()
    assert len(stock_sms()) == 1


def test_legacy_red_backgrounds_cleared_without_resend():
    vals = stock_rows_default()
    vals[5][2] = "3"      # 25x33 4000: 아직 부족
    e = Env([prow("aaaa0001", "30x40", "1000", "1개")], vals)
    since = "2026-12-01T09:00:00"
    e.con.executemany("INSERT INTO stock_alerts(line, since, c, min) VALUES(?,?,?,?)",
                      [("30x40 6000", since, 8, 10), ("25x33 4000", since, 3, 5)])
    e.con.execute("INSERT INTO stock_alert_rows(line, row_id, at) VALUES('30x40 6000', 'aaaa0001', ?)", (since,))
    e.con.commit()
    for r in (3, 6):
        for c in range(1, 11):
            e.stock.bg[(r, c)] = OLD_RED
    e.pipe.bg[(e.row_of("aaaa0001"), e.cols["note1"])] = OLD_RED
    e.tick()
    assert e.row_bg(3) is None                    # 30x40 6000: 18본 → 정상, 빨강 지움
    assert e.row_bg(6) == stock.YELLOW            # 25x33: 부족 그대로 → 노랑
    assert e.m_bg("aaaa0001") is None
    assert not stock_sms()                        # 예전에 이미 문자 보낸 줄
    assert not e.con.execute("SELECT COUNT(*) FROM stock_alerts").fetchone()[0]
    assert not e.con.execute("SELECT COUNT(*) FROM stock_alert_rows").fetchone()[0]
    st = stock.low_states(e.con)
    assert st["25x33 4000"].low and st["25x33 4000"].sms_at == since
    assert not st["30x40 6000"].low and st["30x40 6000"].sms_at == since
    assert stock.meta(e.con, stock.LEGACY_META)


def test_order_runs_only_order_note_is_red():
    red = {"foregroundColor": stock.RED_TEXT}
    n1 = "재고주문 확인 요망 (30x40)"
    assert stock.order_runs("급함") == []
    assert stock.order_runs(n1) == [{"startIndex": 0, "format": red}]
    assert stock.order_runs("급함 / " + n1) == [{"startIndex": 0, "format": {}}, {"startIndex": 5, "format": red}]
    assert stock.order_runs(n1 + " / 재고 길이 초과") == [{"startIndex": 0, "format": red},
                                                         {"startIndex": len(n1), "format": {}}]
    n2 = "재고주문 확인 요망 (25x33(32))"
    runs = stock.order_runs("a / " + n2 + " / " + n1)
    assert runs == [{"startIndex": 0, "format": {}}, {"startIndex": 4, "format": red},
                    {"startIndex": 4 + len(n2), "format": {}}, {"startIndex": 7 + len(n2), "format": red}]


# ---------------------------------------------------------------- 행 번호가 아니라 규격+길이 키
def test_inserted_rows_and_deleted_total_row_keep_deduct_undo_and_alerts():
    e = Env([prow("aaaa0001", "30x40", "1500", "4개"), prow("aaaa0002", "30x40", "3000", "31개", date="")])
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.c(2) == 38
    # 맨 위에 줄 끼워 넣기 + 합계 줄 지우기 + 규격 아닌 줄들 (무시)
    e.stock.values.insert(1, ["50x65", "3000", "7", "", "", "", "", "", "5"])
    e.stock.values.pop()   # '재고 합계:' 줄
    e.stock.values += [["합계", "12000", "999", "", "", "", "", "", "1000"],
                       ["", "3000", "5", "", "", "", "", "", "10"],
                       ["30x40", "합계", "58", "", "", "", "", "", "100"]]
    assert e.c(3) == 38    # 30x40 3000 이 3행으로
    e.set_pipe("aaaa0001", "work_end", "FALSE")
    e.tick()
    assert e.c(3) == 40 and e.c(2) == 7 and "+2 취소" in e.j(3)
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert e.c(3) == 38
    msg = stock.undo(e.cfg, e.con, "aaaa0001", gc=FakeGc(e.book), now_fn=lambda: NOW)
    assert msg.startswith("되돌림") and e.c(3) == 40 and e.c(2) == 7
    e.set_pipe("aaaa0002", "work_end", "TRUE")   # 40 − 31 = 9 < 10 → 부족
    e.tick()
    assert e.c(3) == 9 and e.row_bg(3) == stock.YELLOW and e.row_bg(2) is None
    assert stock_sms() == ["재고 부족 1종: 30x40 3000 9본/최소 10"]   # 합계·빈 규격 줄은 판정 안 함
    # 줄을 하나 더 끼워 넣은 뒤 입고 → 지우기는 지금 자리(4행)에
    e.stock.values.insert(1, ["45x55", "6000", "3", "", "", "", "", "", ""])
    e.stock.set(4, 3, "20")
    e.tick()
    assert bg_reqs(e.book.calls[-1]) == [(4, None)]
    assert {r[0] for r in e.con.execute("SELECT DISTINCT line FROM stock_moves")} == {"30x40 3000"}
    assert not stock.alert_lines(e.con)


def test_parse_table_ignores_blank_and_non_spec_rows():
    vals = stock_rows_default() + [["합계", "12000", "999", "", "", "", "", "", "1000"],
                                   ["", "3000", "5", "", "", "", "", "", "10"]]
    t = stock.parse_table(vals)
    assert set(t.lines) == {"30x40 3000", "30x40 6000", "60x70 3900", "60x70 7000", "25x33 4000"}
    assert stock.low_set(t, set()) == set()


# ---------------------------------------------------------------- 무시 탭 (HP재고현황 등)
class Tab:
    def __init__(self, title, index):
        self.title, self.index, self.id = title, index, index


def test_hp_stock_tab_is_ignored_everywhere():
    import month_end
    cfg = watcher.load_config()
    ign = cfg["sheets"]["pipe"]["ignore_tabs"]
    assert {"재고", "HP재고현황", "재고현황"} <= set(ign)
    pat = cfg["common"]["month_tab_pattern"]
    tabs = [Tab(t, i) for i, t in enumerate(["HP재고현황", " HP재고현황 ", "재고현황", "재고", "12월", "11월"])]
    pick = watcher.pick_active_tab(tabs, pat, ign, NOW.date())
    assert pick.ws.title == "12월" and not pick.error
    only = [Tab(t, i) for i, t in enumerate(["HP재고현황", "재고현황", "재고"])]
    pick = watcher.pick_active_tab(only, pat, ign, NOW.date())
    assert pick.ws is None and not pick.error
    sw = stock.StockWatch(cfg, Env([]).con)
    assert sw.stock_ws(tabs[:3]).title == "재고현황"
    mew = month_end.MonthEndWatch(cfg, today_fn=lambda: NOW.date())
    assert [t.title for t in mew.tabs_to_check(tabs, tabs[4])] == ["12월", "11월"]


# ---------------------------------------------------------------- 상태 보기
def test_cli_status_shows_low_ok_and_last_sms():
    vals = stock_rows_default()
    vals[1][2] = "5"
    e = Env([], vals)
    e.tick()
    out = stock.cmd_status(e.con, stock.parse_table(e.stock.get_all_values()))
    assert out[0] == "재고현황 5줄 — 부족 1 · 정상 3 · 갯수 칸 비어 보류 0 · 최소재고 비어 판정 안 함 1"
    assert out[1] == "  [부족] 30x40 3000: 5본 / 최소 10, 12-10 10:00부터 — 마지막 문자 12-10 10:00"
    assert out[2] == "  [정상] 30x40 6000: 18본 / 최소 10 — 문자 없음"
    assert "  [판정 안 함] 60x70 3900: 1본" in out
    db = stock.cmd_status(e.con)
    assert db[0].startswith("부족 상태 줄 1개") and "마지막 문자 12-10 10:00" in db[1]


# ---------------------------------------------------------------- CLI
def test_cli_status_moves_undo():
    e = Env([prow("aaaa0001", "30x40", "1500", "4개")])
    e.tick()
    e.set_pipe("aaaa0001", "work_end", "TRUE")
    e.tick()
    assert "차감" in stock.cmd_moves(e.con, "aaaa0001")[0]
    assert "30x40 3000" in stock.cmd_moves(e.con, "30x40")[0]
    assert stock.cmd_status(e.con)[0].startswith("부족 상태 줄 0개")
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
