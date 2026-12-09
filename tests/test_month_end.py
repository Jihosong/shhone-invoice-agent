"""호닝파이프 월말 결산 (month_end.py) + 단가 규칙 (pipe_rules.py).

표 선택·할인·5m 가산 / 이어진 줄 / 꼬리·공백·1글자 매칭과 '·' / 1본 / 차감 / 한 장 축소 / 삼화연마 중복 방지 /
Q1 리셋 / 월말 거래처 개별 발행 제외.
"""
import json
import sqlite3
from datetime import date
from decimal import Decimal

import pytest

import month_end
import pipe_rules
from pricer import PriceEntry, QuoteError


def E(k, per_m, sog=None, factor=1):
    return PriceEntry(k, Decimal(per_m), Decimal(factor), None if sog is None else Decimal(sog))


TABLES = {
    "삼화호닝": {"80x90": E("80x90", 51700), "60x70": E("60x70", 38500), "50x60": E("50x60", 29700),
                "40x50": E("40x50", 28600), "100x110": E("100x110", 63800)},
    "대성연마/삼화연마": {"60x70": E("60x70", 31410)},
    "한국유압/영성기공": {"60x70": E("60x70", 34720, 24560), "40x50": E("40x50", 23890)},   # 40x50 소관(H) 빈칸
}
RULES = pipe_rules.load()


def tables(tab):
    return TABLES.get(tab, {})


def q(client, size, length, kind="H.P"):
    return pipe_rules.quote(RULES, tables, client, size, str(length), "1", kind)


# ---------------------------------------------------------------- 표 선택·할인·5m
def test_default_client_hp_and_sogwan():
    assert q("선기산업", "80x90", 760).price == 39_290                      # 51,700 × 0.76
    r = q("선기산업", "50x60", 1000, "소관")
    assert r.price == 26_730 and r.basis.endswith("× 0.9(소관)")             # 기존 견적과 같은 계산·문구
    with pytest.raises(QuoteError, match="단가표에 규격 없음"):
        q("선기산업", "81x90", 760)


def test_daesung_table_then_default_082_and_sogwan_075():
    assert q("대성연마", "60x70", 1000).price == 31_410                     # 대성 탭에 있음
    r = q("삼화연마", "80x90", 1000)
    assert r.price == round(51700 * 0.82, -1) and "0.82" in r.basis        # 탭에 없음 → 기본 × 0.82 = 42,394 → 42,390
    assert q("대성연마", "60x70", 1000, "소관").price == 28_880              # 소관은 기본 38,500 × 0.75 = 28,875 → 28,880
    assert q("대성특수철강", "60x70", 1000).price == 31_410                 # 정식명도 같은 그룹


def test_hankuk_hp_g_col_default_085_and_5m():
    assert q("한국하이드로릭", "60x70", 1000).price == 34_720
    assert q("한국유압", "80x90", 1000).price == 43_950                      # 기본 51,700 × 0.85 = 43,945 → 43,950
    assert q("영성기공", "60x70", 5000).price == 173_600                    # 5000은 초과 아님
    r = q("영성기공", "60x70", 6000)
    assert r.price == round(34720 * 6 * 1.15, -1) and "5m 초과" in r.basis   # 239,568 → 239,570


def test_hankuk_sogwan_h_col_default_078_and_5m():
    assert q("한국하이드로릭", "60x70", 1000, "소관").price == 24_560         # H열
    assert q("한국하이드로릭", "40x50", 1000, "소관").price == 22_310         # H 빈칸 → 기본 28,600 × 0.78 = 22,308
    assert q("한국하이드로릭", "100x110", 6000, "소관").price == round(63800 * 6 * 0.78 * 1.05, -1)


def test_factor_applies():
    t = dict(TABLES, 삼화호닝={"80x90": E("80x90", 51700, factor="1.1")})
    assert pipe_rules.quote(RULES, t.get, "x", "80x90", "1000", "1", "H.P").price == 56_870


# ---------------------------------------------------------------- 이름 맞추기
NAMES = month_end.client_names(RULES)


@pytest.mark.parametrize("text, want, fuzzy", [
    ("대성연마", "대성연마", False),
    ("대성연마 12/10", "대성연마", False),
    ("대성 연마", "대성연마", False),
    (" 한국유압 ", "한국하이드로릭", False),
    ("한국유압(주)", "한국하이드로릭", False),
    ("연성기공", "영성기공", True),
    ("연성기공 11/3", "영성기공", True),
    ("영신 기계", None, False),               # 2글자 차이
    ("영성 기공소", "영성기공", True),         # 1글자 더 붙음
    ("한국유압기계", None, False),             # 이름 바로 뒤가 글자 → 다른 거래처
    ("선기산업", None, False),
    ("", None, False),
])
def test_match_name(text, want, fuzzy):
    assert pipe_rules.match_name(text, NAMES) == (want, fuzzy)


def test_within_one():
    assert pipe_rules.within_one("영성기공", "연성기공")
    assert pipe_rules.within_one("영성기공", "영성기")
    assert not pipe_rules.within_one("영성기공", "연성기고")


# ---------------------------------------------------------------- 행 처리
COLS = {"date": 1, "client": 2, "pipe_type": 3, "size": 4, "length": 5, "qty": 6, "status": 18, "unit_price": 19,
        "basis": 20, "statement_no": 21, "row_id": 22}
HEAD = ["날짜", "회사", "H.P/소관", "규격", "길이", "갯수"] + [""] * 16


def row(d, client, kind, size, length, qty, price="", rid=""):
    r = [d, client, kind, size, str(length), qty] + [""] * 16
    r[18], r[21] = price, rid
    return r


def build(rows, tab="11월", trig=None):
    return month_end.build([HEAD] + rows, tab, COLS, RULES, tables, date(2026, 12, 9), trig)


def test_continuation_rows_carry_date_and_client():
    st = build([row("11/3", "대성연마", "H.P.", "60x70", 1000, "2개"),
                row("", "", "H.P.", "60x70", 500, "1개"),
                ["", "", "", "", "", "", "메모만"] + [""] * 15,      # 메모 행
                row("11/5", "", "소관", "60x70", 1000, "1")])
    r = st.clients["대성연마"]
    assert [i.rownum for i in r.items] == [2, 3, 5]
    assert [i.date_text for i in r.items] == ["11/3", "11/3", "11/5"]
    cells = month_end.table_rows(r)
    assert [c["cells"][0] for c in cells] == ["11/3/2026", '"', "11/5/2026"]   # 샘플 표기, 같은 날짜는 "
    assert cells[0]["cells"][5] == "2개"


def test_sheet_price_wins_and_calc_mark():
    st = build([row("11/3", "영성기공", "H.P.", "60x70", 1000, "2", price="30,000"),
                row("11/3", "영성기공", "H.P.", "60x70", 1000, "1")])
    a, b = st.clients["영성기공"].items
    assert (a.price, a.computed) == (30_000, False)
    assert (b.price, b.computed) == (34_720, True)
    assert st.clients["영성기공"].supply == 94_720


def test_problems_excluded_from_totals():
    st = build([row("11/3", "영성기공", "H.P.", "60x70", "1본", "1"),
                row("11/3", "영성기공", "", "60x70", 1000, "1"),
                row("11/3", "영성기공", "H.P.", "99x99", 1000, "1"),
                row("11/3", "영성기공", "H.P.", "60x70", 1000, "1")])
    r = st.clients["영성기공"]
    assert len(r.items) == 1 and r.supply == 34_720
    reasons = [p.problems[0] for p in r.problems]
    assert reasons[0].startswith("길이 숫자 아님(1본)")
    assert reasons[1].startswith("H.P./소관 판정 불가")
    assert reasons[2].startswith("단가 못 정함")


def test_fuzzy_rows_marked_and_counted():
    st = build([row("11/3", "연성기공 11/3", "H.P.", "60x70", 1000, "1"),
                row("11/3", "영성 기공", "H.P.", "60x70", 1000, "1")])
    items = st.clients["영성기공"].items
    assert [i.fuzzy for i in items] == [True, False] and st.fuzzy == 1
    assert [c["dot"] for c in month_end.table_rows(st.clients["영성기공"])] == [True, False]


def test_others_and_tab_month():
    st = build([row("11/3", "선기산업", "H.P.", "80x90", 760, "1", price="39290")], tab="당월")
    assert len(st.others.items) == 1 and (st.year, st.month) == (2026, 11)   # 당월 탭 → 행 날짜의 달
    assert st.day == date(2026, 11, 30)
    assert month_end.build([HEAD], "12월", COLS, RULES, tables, date(2027, 1, 5)).day == date(2026, 12, 31)


@pytest.mark.parametrize("w1, x1, want_amt, want_label", [
    (-200000, "", -200_000, "호닝 툴 및 기타 가공 도움"),
    ("200,000", "공구 대여", -200_000, "공구 대여"),
    ("", "", 0, "호닝 툴 및 기타 가공 도움"),
])
def test_deduction(w1, x1, want_amt, want_label):
    trig = [True, "상태", "단가", "산출근거", "명세표번호", "행ID", w1, x1]   # 실제 Q1:X1 (R1~V1은 머리글)
    st = build([row("11/3", "한국유압", "H.P.", "60x70", 1000, "10")], trig=trig)
    r = st.clients["한국하이드로릭"]
    assert r.deduction == want_amt and r.deduction_label == want_label
    assert r.supply == 347_200
    assert r.supply_after == 347_200 + want_amt
    assert r.vat == (r.supply_after // 10)
    assert r.total == r.supply_after + r.vat
    assert st.clients["영성기공"].deduction == 0           # 차감은 한국하이드로릭만


# ---------------------------------------------------------------- PDF·xlsx
def page_text(path):
    import pymupdf
    d = pymupdf.open(str(path))
    try:
        return d.page_count, "".join(p.get_text() for p in d)
    finally:
        d.close()


def test_form_one_page_shrinks_with_many_rows(tmp_path):
    rows = [row(f"11/{1 + i % 28}", "영성기공", "H.P.", "60x70", 1000 + i, "1") for i in range(120)]
    st = build(rows)
    out = month_end.render_form(st.clients["영성기공"], st, RULES["supplier"], tmp_path / "a.pdf")
    n, text = page_text(tmp_path / "a.pdf")
    assert n == 1 and out["pt"] == month_end.MIN_PT and out["bottom"] <= month_end.A4[1]
    few = build(rows[:10])
    assert month_end.render_form(few.clients["영성기공"], few, RULES["supplier"], tmp_path / "b.pdf")["pt"] > 8


def test_others_list_normal_font_many_pages(tmp_path):
    rows = [row(f"11/{1 + i % 28}", "선기산업", "H.P.", "80x90", 700 + i, "1") for i in range(120)]
    st = build(rows)
    out = month_end.render_list(st, tmp_path / "l.pdf")
    n, text = page_text(tmp_path / "l.pdf")
    per_page = int((month_end.A4[1] - month_end.MARGIN - 66) / month_end.LIST_RH) - 1
    assert out["pt"] == month_end.LIST_PT == 10 and n == out["pages"] == -(-121 // per_page) > 1   # 120줄 + 소계
    assert f"1/{n}" in text and f"{n}/{n}" in text and "선기산업 소계" in text
    import pymupdf
    with pymupdf.open(tmp_path / "l.pdf") as d:                          # 줄이지 않은 보통 글자
        sizes = {round(sp["size"], 1) for p in d for b in p.get_text("dict")["blocks"] for ln in b.get("lines", [])
                 for sp in ln["spans"] if sp["text"].strip() == "80x90"}
    assert sizes == {10.0}
    one = month_end.render_list(build(rows[:5]), tmp_path / "s.pdf")
    assert one["pages"] == 1 and one["pt"] == 10
    bad = build(rows[:3] + [row("11/9", "선기산업", "", "80x90", 900, "1")])   # 확인 필요 사유는 아래 줄에 따로
    month_end.render_list(bad, tmp_path / "p.pdf")
    text = page_text(tmp_path / "p.pdf")[1]
    assert "└ 확인 필요: H.P./소관 판정 불가" in text and "확인 필요 1" in text


def test_others_list_problem_reason_stays_with_its_row(tmp_path):
    import pymupdf
    per = int((month_end.A4[1] - month_end.MARGIN - 66) / month_end.LIST_RH) - 1
    rows = [row("11/1", "선기산업", "H.P.", "80x90", 700 + i, "1") for i in range(per - 1)]
    rows.append(row("11/2", "선기산업", "", "80x90", 9999, "1"))        # 1쪽 마지막 칸 → 사유 줄은 2쪽 첫 칸이 될 자리
    month_end.render_list(build(rows), tmp_path / "x.pdf")
    with pymupdf.open(tmp_path / "x.pdf") as d:
        p1, p2 = d[0].get_text(), d[1].get_text()
    assert "9999" not in p1 and "9999" in p2 and "└ 확인 필요" in p2       # 품목째 2쪽으로


def test_form_deduction_lines_and_check_needed(tmp_path):
    trig = [True, "상태", "단가", "산출근거", "명세표번호", "행ID", -200000]
    st = build([row("11/3", "한국유압", "H.P.", "60x70", 1000, "10"),
                row("11/3", "한국유압", "H.P.", "60x70", "1본", "1")], trig=trig)
    r = st.clients["한국하이드로릭"]
    month_end.render_form(r, st, RULES["supplier"], tmp_path / "h.pdf", stamp=month_end.ROOT / "assets" / "stamp.jpg")
    n, text = page_text(tmp_path / "h.pdf")
    assert n == 1
    for s in ("거래명세표", "확인 필요 1건", "H.P/소관 :", "호닝 툴 및 기타 가공 도움 :", "-200,000",
              "공급가액 :", "VAT :", f"{r.total:,}", "714-37-01332", "247-81-03793", "송세정", "규격 (I.D/O.D)"):
        assert s in text, s
    assert r.total == (347_200 - 200_000) * 11 // 10


def test_write_outputs_files(tmp_path):
    st = build([row("11/3", "대성연마", "H.P.", "60x70", 1000, "1"),
                row("11/3", "삼화연마", "H.P.", "60x70", 1000, "1"),
                row("11/3", "선기산업", "", "80x90", 760, "1")])
    rep = month_end.write_outputs({"issue": {"handoff_dir": str(tmp_path)}}, st, RULES, tmp_path / "out")
    names = sorted(p.name for p in rep.files)
    assert names == ["2026-11_대성특수철강_거래명세표.pdf", "2026-11_대성특수철강_거래명세표.xlsx",
                     "2026-11_이외거래처_목록.pdf"]
    assert "확인 필요 1" in page_text(tmp_path / "out" / "2026-11_이외거래처_목록.pdf")[1]
    assert any(s.startswith("이외 거래처: 0줄") and s.endswith("확인 필요 1") for s in rep.lines())
    assert "대성연마 1줄" in rep.sms()


# ---------------------------------------------------------------- 삼화연마 → 경리나라
class FakeWs:
    def __init__(self, title="11월", id=7):
        self.title, self.id = title, id
        self.updates = []
        self.spreadsheet = self

    def values_update(self, rng, params=None, body=None):
        self.updates.append((rng, body["values"]))


@pytest.fixture
def issuer(tmp_path):
    import schema
    from issuer.outbox import Issuer
    con = sqlite3.connect(":memory:")
    schema.migrate(con)
    import watcher
    cfg = watcher.load_config()
    cfg["issue"] = dict(cfg["issue"], outbox_dir=str(tmp_path / "outbox"), mode="web", handoff_dir=str(tmp_path))
    iss = Issuer(cfg, con)
    for rid in ("aaaa0001", "aaaa0002"):
        con.execute("INSERT INTO rows(row_id, sheet, tab, row_number, status) VALUES(?,?,?,?,?)",
                    (rid, "pipe", "11월", 2, "제외-월말일괄"))
    con.commit()
    return iss


def samhwa(st_rows=None):
    return build(st_rows or [row("11/3", "삼화연마", "H.P.", "60x70", 1000, "2", rid="aaaa0001"),
                             row("11/9", "삼화 연마", "소관", "80x90", 500, "1", rid="aaaa0002")])


def test_samhwa_upload_then_duplicate_then_reupload(issuer, monkeypatch, tmp_path):
    from issuer import web_mode
    calls = []
    monkeypatch.setattr(web_mode, "handle_new_file", lambda iss, path, cands, snaps, *a, **k: calls.append(
        (path, cands, snaps)) or "성공")
    st = samhwa()
    r = st.clients["삼화연마"]
    ws = FakeWs()
    msg = month_end.issue_gyeongri(issuer, r, st, ws, issuer.cfg, finder=lambda d, reg: [], folder=tmp_path)
    assert msg.startswith("경리나라 성공") and len(calls) == 1
    path, cands, snaps = calls[0]
    s = cands[0].statement
    assert s.day == date(2026, 11, 30) and s.reg_no == "134-18-95334" and s.block_id == "월말-삼화연마-2026-11"
    assert [(ln.name, ln.spec, ln.qty, ln.unit_price) for ln in s.lines] == [
        ("호닝파이프", "60x70 L1000", 2, 31_410), ("호닝파이프 소관", "80x90 L500", 1, 19_390)]
    assert [x["row_id"] for x in cands[0].rows] == ["aaaa0001", "aaaa0002"] and snaps["pipe"]["ws"] is ws
    assert (tmp_path / "2026-11_삼화연마_경리나라.xls").exists() and path.exists()
    # 이미 경리나라에 있으면 다시 올리지 않음
    found = [{"no": "202611300001", "reg_no": "134-18-95334", "total": 54_880, "date": "2026-11-30"}]
    msg = month_end.issue_gyeongri(issuer, r, st, ws, issuer.cfg, finder=lambda d, reg: found)
    assert "이미 등록됨" in msg and len(calls) == 1
    # 사람이 경리나라에서 지운 뒤 다시 → 예전 묶음은 뺌 표시, 새 묶음 id
    msg = month_end.issue_gyeongri(issuer, r, st, ws, issuer.cfg, finder=lambda d, reg: [])
    assert len(calls) == 2 and calls[1][1][0].statement.block_id == "월말-삼화연마-2026-11-2"
    (removed,) = issuer.con.execute("SELECT removed_at FROM issue_file_blocks WHERE block_id=?",
                                    ("월말-삼화연마-2026-11",)).fetchone()
    assert removed
    # 목록 조회 실패 → 올리지 않음
    assert month_end.issue_gyeongri(issuer, r, st, ws, issuer.cfg, finder=lambda d, reg: None).startswith("실패")
    assert len(calls) == 2


def test_samhwa_not_uploaded_with_check_needed(issuer, monkeypatch):
    from issuer import web_mode
    monkeypatch.setattr(web_mode, "handle_new_file", lambda *a, **k: pytest.fail("올리면 안 됨"))
    st = samhwa([row("11/3", "삼화연마", "H.P.", "60x70", "1본", "2", rid="aaaa0001")])
    msg = month_end.issue_gyeongri(issuer, st.clients["삼화연마"], st, FakeWs(), issuer.cfg, finder=lambda d, r: [])
    assert "확인 필요 1건" in msg


def test_record_upload_marks_month_end_rows_issued(issuer):
    from gyeongri import record
    issuer.con.execute("INSERT INTO issue_files(file_name, created_at) VALUES('f.xls', 'x')")
    blocks = [{"block_id": "월말-삼화연마-2026-11", "row_ids": ["aaaa0001", "aaaa0002"], "no": "N1"},
              {"block_id": "b-other", "row_ids": [], "no": "N2"}]
    record.record_upload_db(issuer.con, "f.xls", blocks)
    st = dict(issuer.con.execute("SELECT row_id, status FROM rows"))
    assert st == {"aaaa0001": "명세표발행완료(AI)", "aaaa0002": "명세표발행완료(AI)"}


# ---------------------------------------------------------------- Q1 트리거·리셋
class FakeBook:
    def __init__(self, trig_by_tab):
        self.trig = trig_by_tab
        self.asked = []

    def values_batch_get(self, ranges, params=None):
        self.asked.append(ranges)
        out = []
        for rg in ranges:
            tab = rg.split("!")[0].strip("'")
            out.append({"values": [self.trig[tab]]} if tab in self.trig else {})
        return {"valueRanges": out}


class FakeWatcher:
    def __init__(self, book, tabs, active, values):
        self.snapshots = {"pipe": {"ws": active, "values": values, "rows": []}}
        self._books = {"pipe": book}
        self._tabs = {"pipe": tabs}


def _watch(tmp_path, monkeypatch, sent):
    import notifier
    import watcher
    cfg = watcher.load_config()
    cfg["issue"] = dict(cfg["issue"], handoff_dir=str(tmp_path), outbox_dir=str(tmp_path / "outbox"))
    monkeypatch.setattr(notifier, "uploaded", sent.append)
    mw = month_end.MonthEndWatch(cfg, today_fn=lambda: date(2026, 12, 9), finder=lambda d, r: [])
    mw._tables = lambda issuer, scfg: tables
    return mw


def test_q1_true_on_prev_tab_builds_and_resets(tmp_path, monkeypatch):
    sent = []
    mw = _watch(tmp_path, monkeypatch, sent)
    cur, prev, old = FakeWs("당월", 1), FakeWs("11월", 2), FakeWs("10월", 3)
    prev.get_all_values = lambda: [HEAD, row("11/3", "영성기공", "H.P.", "60x70", 1000, "1")]
    book = FakeBook({"당월": [False], "11월": [True, "", "", "", "", "", "", ""]})
    reps = mw.tick(FakeWatcher(book, [cur, prev, old], cur, [HEAD]), issuer=None)
    assert book.asked == [["'당월'!Q1:X1", "'11월'!Q1:X1"]]          # 읽기 한 번, 10월 탭은 안 봄
    assert len(reps) == 1 and reps[0].st.ym == "2026-11"
    assert prev.updates == [("'11월'!Q1", [[False]])] and cur.updates == []
    assert (tmp_path / "월말" / "2026-11" / "2026-11_영성기공_거래명세표.pdf").exists()
    assert len(sent) == 1 and "11월 호닝파이프 월말 결산" in sent[0]
    # 체크 안 됐으면 아무것도 안 함
    book.trig["11월"] = [False]
    assert mw.tick(FakeWatcher(book, [cur, prev], cur, [HEAD]), issuer=None) == [] and len(prev.updates) == 1


def test_q1_kept_when_gyeongri_busy(tmp_path, monkeypatch):
    from gyeongri import lock
    from tests.test_gyeongri_lock import hold_other
    sent = []
    mw = _watch(tmp_path, monkeypatch, sent)
    cur = FakeWs("당월", 1)
    vals = [HEAD, row("12/3", "삼화연마", "H.P.", "60x70", 1000, "1", rid="aaaa0001")]
    hold_other()                                                  # 다른 프로세스(CLI)가 경리나라 사용 중
    monkeypatch.setattr(lock.ops, "pid_alive", lambda pid, created=None, probe=None: True)
    reps = mw.tick(FakeWatcher(FakeBook({"당월": [True]}), [cur], cur, vals), issuer=object())
    assert reps == [] and cur.updates == [] and sent == []      # Q1 그대로 → 다음 바퀴


def test_failure_resets_q1_and_alerts(tmp_path, monkeypatch):
    import notifier
    errors = []
    monkeypatch.setattr(notifier, "error", lambda m, plain=False: errors.append(m))
    mw = _watch(tmp_path, monkeypatch, [])
    monkeypatch.setattr(month_end, "write_outputs", lambda *a, **k: 1 / 0)
    cur = FakeWs("당월", 1)
    assert mw.tick(FakeWatcher(FakeBook({"당월": [True]}), [cur], cur, [HEAD]), issuer=None) == []
    assert cur.updates == [("'당월'!Q1", [[False]])] and "월말 결산 '당월' 실패" in errors[0]


def test_dry_run_does_nothing(tmp_path, monkeypatch):
    mw = _watch(tmp_path, monkeypatch, [])
    cur = FakeWs("당월", 1)
    assert mw.tick(FakeWatcher(FakeBook({"당월": [True]}), [cur], cur, [HEAD]), None, dry_run=True) == []
    assert cur.updates == []


# ---------------------------------------------------------------- 개별 발행 제외
@pytest.mark.parametrize("client, pipe, want", [
    ("대성연마 12/10", False, True), ("대성 연마", False, True), ("대성특수철강", False, True),
    ("연성기공", True, True), ("연성기공", False, False), ("한국 하이드로릭", True, True), ("선기산업", True, False),
])
def test_skip_clients_match(client, pipe, want):
    import watcher
    common = watcher.load_config()["common"]
    assert watcher.SkipClients(common["skip_clients"], pipe=pipe)(client) is want


def test_all_month_end_clients_are_skipped():
    import watcher
    sk = watcher.SkipClients(watcher.load_config()["common"]["skip_clients"], pipe=True)
    for c in RULES["month_end"]["clients"]:
        for n in [c["name"], c.get("official"), *(c.get("aliases") or [])]:
            assert sk(n), n


def test_decide_status_keeps_month_end_issued():
    import watcher
    w = watcher.Watcher.__new__(watcher.Watcher)
    w.post_quote = set()
    sk = watcher.SkipClients(["삼화연마"], pipe=True)
    args = dict(label="t", rownum=2, client="삼화연마", author="AI", changed=False, age=0, settle=0, ai="AI",
                skip_clients=sk)
    assert w.decide_status(status=watcher.ST_ISSUED, **args) == watcher.ST_ISSUED
    assert w.decide_status(status=watcher.ST_PRINTED, **args) == watcher.ST_PRINTED
    assert w.decide_status(status="", **args) == watcher.ST_SKIP
    assert w.decide_status(status=watcher.ST_PENDING, **args) == watcher.ST_SKIP
