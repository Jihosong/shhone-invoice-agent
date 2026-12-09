"""경리나라 명세표번호 변경 추적 (gyeongri/renumber.py) — 수정 저장하면 번호가 새로 발급됨."""
import json
import sqlite3
from datetime import date, datetime

import pytest

import notifier
import schema
from gyeongri import print_flow, record, renumber
from gyeongri import web as gweb
from issuer import web_mode
from watcher import ST_ISSUED

OLD, NEW = "202612091559510310004765", "202612091609140310002809"
REG = "123-45-67890"
NOW = datetime(2026, 12, 9, 16, 12)
COLS = {"status": 1, "unit_price": 2, "basis": 3, "statement_no": 4, "row_id": 5}
CFG = {"sheets": {"t": {"columns": COLS, "data_start_row": 2, "hash_columns": ["unit_price"],
                        "spreadsheet_id": "S"}}}


ALERTS: list[str] = []


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    notifier.reset()
    notifier.sent.clear()
    renumber._renamed.clear()
    ALERTS.clear()

    def fake_daily(text, cfg=None):   # 하루 1회 — 실제 문자·운영 DB 없이
        if text in ALERTS:
            return False
        ALERTS.append(text)
        return True
    monkeypatch.setattr(notifier, "daily_alert", fake_daily)
    yield
    notifier.reset()


def db(printed=None):
    con = sqlite3.connect(":memory:")
    schema.migrate(con)
    con.execute("INSERT INTO issue_files(file_name, created_at, path, n_blocks, n_lines, total, uploaded_at,"
                " statement_nos) VALUES('f.xls','2026-12-09T15:59:00','p',2,2,0,'2026-12-09T15:59:51',?)",
                (json.dumps([OLD, "N2"]),))
    for bid, no, rid, client, reg, sup in (("b1", OLD, "aaaa1111", "STM", REG, 350000),
                                           ("b2", "N2", "bbbb2222", "가사", "999-99-99999", 10000)):
        con.execute("INSERT INTO issue_file_blocks(block_id, file_name, sheet, tab, client, reg_no, block_date, supply,"
                    " tax, row_ids, statement_no, issued_at, printed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (bid, "f.xls", "t", "당월", client, reg, "2026-12-09", sup, sup // 10, f'["{rid}"]', no,
                     "2026-12-09T15:59:51", printed if bid == "b1" else None))
        con.execute("INSERT INTO rows(row_id, status, row_number) VALUES(?, ?, ?)",
                    (rid, ST_ISSUED, 2 if bid == "b1" else 3))
    con.commit()
    return con


def row(no, total=440000, reg=REG, day="2026-12-09", client="STM", color="yellow"):
    return {"no": no, "date": day, "client": client, "reg_no": reg, "total": total, "color": color}


class Ws:
    title = "당월"
    id = 0

    def __init__(self):
        self.values = [["상태", "단가", "산출근거", "명세표번호", "행ID"],
                       [ST_ISSUED, "350000", "[봉투 15:59] 단가표 …", OLD, "aaaa1111"],
                       [ST_ISSUED, "10000", "동일품", "N2", "bbbb2222"]]
        self.updates = []

    def get_all_values(self):
        return [list(r) for r in self.values]

    def batch_update(self, updates, value_input_option=None):
        self.updates += updates


class Web:
    """목록: listed 줄. find_statements 호출 수를 센다."""

    def __init__(self, listed, print_fail=()):
        self.listed = listed
        self.finds = []
        self.printed = []
        self.colored = []
        self.print_fail = set(print_fail)
        self.print_progress = None

    def find_statements(self, day, client=None, total=None, end=None):
        self.finds.append((day, end))
        end = end or day
        return [r for r in self.listed if day <= r["date"] <= end]

    def locate(self, nos, dates=None):
        return {r["no"]: r for r in self.listed if r["no"] in nos}

    def print_statements(self, nos, dates=None, queue=None, sender=None, clients=None):
        have = {r["no"] for r in self.listed}
        out = []
        for n in nos:
            if n not in have:
                out.append({"no": n, "ok": False, "reason": renumber.NOT_FOUND, "seconds": 0.0})
            else:
                self.printed.append(n)
                out.append({"no": n, "ok": True, "reason": "", "seconds": 1.0})
        return out

    def set_color(self, nos, color, dates=None):
        have = {r["no"] for r in self.listed}
        self.colored.append(list(nos))
        return [{"no": n, "ok": n in have, "note": "" if n in have else renumber.NOT_FOUND} for n in nos]

    def close_viewers(self):
        pass


def test_one_candidate_renumbers_db_sheet_and_basis():
    con, ws = db(), Ws()
    web = Web([row(NEW), row("N2", 11000, reg="999-99-99999", client="가사")])
    m = renumber.recover(con, CFG, web, [OLD], now=NOW, wss={"t": ws})
    assert m == {OLD: NEW}
    assert con.execute("SELECT statement_no, gy_total, gy_status FROM issue_file_blocks WHERE block_id='b1'"
                       ).fetchone() == (NEW, 440000, "있음")
    assert json.loads(con.execute("SELECT statement_nos FROM issue_files").fetchone()[0]) == [NEW, "N2"]
    got = {u["range"]: u["values"][0][0] for u in ws.updates}
    assert got["D2"] == NEW
    assert got["C2"] == "[봉투 15:59] [번호 갱신 16:12 합계 385,000→440,000] 단가표 …"
    assert web.finds == [("2026-12-09", None)]
    assert ALERTS == []


def test_same_total_tag_without_amount_and_tag_replaced():
    assert renumber.renum_tag(NOW, 385000, 385000) == "[번호 갱신 16:12]"
    assert renumber.put_tag("[번호 갱신 10:00] 동일품", "[번호 갱신 16:12]") == "[번호 갱신 16:12] 동일품"


def test_known_numbers_and_other_client_or_day_not_candidates():
    con = db()
    web = Web([row("N2", reg="999-99-99999", client="가사"), row("X", day="2026-12-08"),
               row("Y", reg="111-11-11111", client="다른곳")])
    assert renumber.recover(con, CFG, web, [OLD], now=NOW, wss={"t": Ws()}) == {}
    assert con.execute("SELECT statement_no FROM issue_file_blocks WHERE block_id='b1'").fetchone()[0] == OLD


def test_two_candidates_fail_and_message_once_a_day():
    con, ws = db(), Ws()
    web = Web([row("C1", 440000), row("C2", 385000)])
    assert renumber.recover(con, CFG, web, [OLD], now=NOW, notify=True, wss={"t": ws}) == {}
    assert ws.updates == []
    assert con.execute("SELECT statement_no FROM issue_file_blocks WHERE block_id='b1'").fetchone()[0] == OLD
    assert ALERTS == ["[삼화AI] 명세표번호 못 찾음(후보 2건) — 경리나라 확인: STM 2026-12-09 385,000"]
    renumber.recover(con, CFG, web, [OLD], now=NOW, notify=True, wss={"t": ws})
    assert len(ALERTS) == 1   # 같은 글은 하루 1회
    assert renumber.recover(con, CFG, Web([]), [OLD], now=NOW, wss={"t": ws}) == {}   # 0건도 실패


def test_print_not_found_reprints_with_new_number(monkeypatch):
    con, ws = db(), Ws()
    monkeypatch.setattr(record, "write_sheets", lambda *a, **kw: {})
    web = Web([row(NEW), row("N2", 11000, reg="999-99-99999", client="가사")])
    blocks = record.blocks_by_numbers(con, [OLD, "N2"])
    res = web.print_statements([OLD, "N2"])
    res, blocks = print_flow.renumbered(con, CFG, web, res, blocks, wss={"t": ws})
    assert [(r["no"], r["ok"]) for r in res] == [(NEW, True), ("N2", True)]
    assert web.printed == ["N2", NEW] and NEW in blocks
    out = print_flow.finish(con, CFG, web, res, blocks)
    assert out["ok"] == [NEW, "N2"] and not out["fail"]
    assert con.execute("SELECT printed_at IS NOT NULL FROM issue_file_blocks WHERE block_id='b1'").fetchone()[0] == 1


def test_already_printed_is_not_reprinted(monkeypatch):
    con = db(printed="2026-12-09T16:00:00")
    web = Web([row(NEW)])
    blocks = record.blocks_by_numbers(con, [OLD])
    res, blocks = print_flow.renumbered(con, CFG, web, web.print_statements([OLD]), blocks, wss={"t": Ws()})
    assert res == [] and web.printed == []
    assert con.execute("SELECT statement_no FROM issue_file_blocks WHERE block_id='b1'").fetchone()[0] == NEW


def test_color_not_found_retries_with_new_number(monkeypatch):
    con = db()
    web = Web([row(NEW), row("N2", reg="999-99-99999", client="가사")])
    monkeypatch.setattr(renumber, "write_sheet", lambda *a, **kw: 0)
    good, bad = print_flow.apply_color(con, {}, web, [OLD, "N2"], {})
    assert set(good) == {NEW, "N2"} and bad == []
    assert web.colored == [[OLD, "N2"], [NEW]]


def test_check_today_reads_list_once_and_renumbers(monkeypatch):
    con = db()
    monkeypatch.setattr(renumber, "write_sheet", lambda *a, **kw: 0)
    web = Web([row(NEW), row("N2", 11000, reg="999-99-99999", client="가사")])
    out = renumber.check_today(con, CFG, web, today=date(2026, 12, 9), now=NOW)
    assert out == {"checked": 2, "missing": [OLD], "renumbered": {OLD: NEW}}
    assert web.finds == [("2026-12-09", "2026-12-09")]   # 하루치 목록 한 번
    assert renumber.check_today(con, CFG, web, today=date(2026, 12, 10), now=NOW)["checked"] == 0


def test_renumber_check_every_10_min_and_no_browser_without_today(monkeypatch):
    monkeypatch.setattr(renumber, "write_sheet", lambda *a, **kw: 0)
    opened = []

    class W(Web):
        def __init__(self):
            super().__init__([row(NEW), row("N2", reg="999-99-99999", client="가사")])
            opened.append(self)

        def limit(self, sec):
            from contextlib import nullcontext
            return nullcontext()

        def begin_step(self, s):
            pass

        def open(self):
            return gweb.StepResult(True, "")

        def ensure_logged_in(self):
            return gweb.StepResult(True, "")

        def detach(self):
            pass

    class Iss:
        con = db()
        cfg = CFG

    iss = Iss()
    out = web_mode.renumber_check(iss, W, headless=lambda: False, now=NOW)
    assert out["renumbered"] == {OLD: NEW} and len(opened) == 1
    assert web_mode.renumber_check(iss, W, headless=lambda: False, now=NOW) is None   # 10분 안
    iss._renumber_at -= renumber.CHECK_GAP_SEC + 1
    out = web_mode.renumber_check(iss, W, headless=lambda: False, now=NOW)
    assert out == {"checked": 2, "missing": [], "renumbered": {}} and len(opened) == 2
    iss2 = Iss()
    iss2.con = sqlite3.connect(":memory:")
    schema.migrate(iss2.con)
    assert web_mode.renumber_check(iss2, W, headless=lambda: False, now=NOW) is None and len(opened) == 2
