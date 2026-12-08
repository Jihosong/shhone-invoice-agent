"""택배 봉투 자동 출력 (envelope.py) — 프린터·시트는 가짜.

트리거 3경우(표기/확실/둘 다 아님), 표기 떼고 매칭, 괄호 이름 매칭, 봉투 상호 = 탭 A열 글, 0행·2행, 경동 접두, 전화 첫 번째,
구분 글자, 우리부담 문구, 오른쪽 위 세 줄·오른쪽 아래 두 줄 배치, 긴 줄 함께 축소(최소 12pt)→주소만 줄바꿈,
인쇄본(수동·자동)에 보조 선·글자 없음, 회전, 큐 없음·탭 없음·캐시 실패 시 명세표 정상, 상태 안내·[봉투 HH:MM] 유지.
"""
import sqlite3
from datetime import date, datetime
from pathlib import Path

import pytest

import envelope as ev
import notifier
import schema
import watcher
from gyeongri import print_flow
from gyeongri import printer as pr
from tests import test_issuer as ti
from watcher import (ST_ISSUED, ST_PRINTED, ClientMaster, SheetWriter, envelope_lead, put_envelope_mark,
                     split_status, strip_block_tag, with_block_tag)

FONTS_OK = ev.FONT_REGULAR.exists() and ev.FONT_BOLD.exists()
needs_fonts = pytest.mark.skipif(not FONTS_OK, reason="맑은 고딕 없음")

HEADER = ["거래처(시트 표기)", "배송방법", "받는곳 (주소 또는 경동 지점명)", "전화", "운임(우리부담만)", "메모", "택배확실",
          "비고"]
VALUES = [
    HEADER,
    ["위드테크 (케이브레이커)", "택배", "경기도 안산시 단원구 1-2", "031-111-2222 / 010-3333-4444", "", "", "", ""],
    ["인창기업 (코리아나까조)", "화물", "부산 사상", "051-222-3333", "우리부담", "", "확실", "인창기업(코리아나까조)"],
    ["대성정밀", "용달", "인천 남동구", "032-000-1111", "", "", "", ""],
    ["경동확인상사", "화물", "경동 대구 성서", "053-1", "", "", "", ""],
    ["중복상사", "택배", "서울 1", "02-1", "", "", "", ""],
    ["중복상사(지점)", "택배", "서울 2", "02-2", "", "", "", ""],
    ["", "택배", "빈 거래처 행", "", "", "", "", ""],
]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    from tests.test_issuer_web_mode import FakeUploader
    monkeypatch.setattr(ev, "LIVE_YAML", None)             # 진짜 sheets.yaml 다시 읽기 끔 (live_cfg 시험만 켬)
    monkeypatch.setattr(ev, "_live", {"mtime": None, "sec": None, "sig": None})
    notifier.reset()
    notifier.sent.clear()
    FakeUploader.calls = []
    ev._state.update(checked=False, queue_ok=None, warned=False)
    ev._book = None
    ev._master = None
    yield
    FakeUploader.calls = []
    notifier.reset()
    ev._state.update(checked=False, queue_ok=None, warned=False)
    ev._book = None
    ev._master = None


def rows(values=VALUES):
    return ev.parse_rows(values)


def match(text, official=None, master=None):
    return ev.find_rows(rows(), text, official, master)


# ---------------------------------------------------------------- 탭 읽기
def test_header_found_by_text_even_when_columns_move():
    moved = [[h for h in reversed(HEADER)]] + [list(reversed(r)) for r in VALUES[1:]]
    a, b = rows(), rows(moved)
    assert [(r.client, r.dest, r.phone, r.sure, r.memo) for r in a] == \
        [(r.client, r.dest, r.phone, r.sure, r.memo) for r in b]
    assert len(a) == 6   # 거래처 빈 행 뺌
    with pytest.raises(ValueError):
        ev.parse_rows([["배송방법", "전화"], ["택배", "1"]])


# ---------------------------------------------------------------- 표기·매칭
@pytest.mark.parametrize("text, clean, marked", [
    ("케이브레이커 (택배)", "케이브레이커", True), ("케이브레이커 택배", "케이브레이커", True),
    ("(택배) 케이브레이커", "케이브레이커", True), ("케이브레이커", "케이브레이커", False), ("택배", "택배", False)])
def test_strip_delivery(text, clean, marked):
    assert ev.strip_delivery(text) == (clean, marked)


def test_mark_stripped_then_paren_name_matches_row():
    ms = match("케이브레이커 (택배)")
    assert [m.row.client for m in ms] == ["위드테크 (케이브레이커)"]
    assert ms[0].print_name == "위드테크 (케이브레이커)"          # 괄호 안으로 맞아도 탭 A열 글 그대로
    assert match("위드테크")[0].print_name == "위드테크 (케이브레이커)"


def test_envelope_name_is_tab_column_a_text():
    ms = match("코리아나까조")
    assert [m.row.client for m in ms] == ["인창기업 (코리아나까조)"]
    assert ms[0].print_name == "인창기업 (코리아나까조)"
    old = [HEADER[:7] + ["봉투상호(선택)"], ["가상사", "택배", "서울", "02-1", "", "", "", "다른이름"]]
    assert ev.find_rows(rows(old), "가상사")[0].print_name == "가상사"       # 봉투상호 열이 남아 있어도 안 씀


def test_prefix_match_with_trailing_memo_and_no_short_false_hit():
    assert [m.row.client for m in match("대성정밀 4시까지")] == ["대성정밀"]
    assert match("대성") == []      # 탭 키(대성정밀)가 더 긺 → 안 맞음


def test_alias_fallback_through_master():
    m = ClientMaster([("(주)위드테크", "111-11-11111", 3, "2026-11-01", None)], aliases={"위텍": "(주)위드테크"})
    ms = ev.find_rows(rows(), "위텍 (택배)", "(주)위드테크", m)
    assert [x.row.client for x in ms] == ["위드테크 (케이브레이커)"] and ms[0].print_name == "위드테크 (케이브레이커)"


def test_resolve_full_ignores_leading_delivery_mark_keeps_trailing_behaviour():
    m = ClientMaster([("케이브레이커", "111-11-11111", 3, "2026-11-01", None)])
    lead = m.resolve_full("(택배) 케이브레이커")
    assert (lead.name, lead.reg_no, lead.note) == ("케이브레이커", "111-11-11111", "(택배)")
    tail = m.resolve_full("케이브레이커(택배)")
    assert (tail.name, tail.note) == ("케이브레이커", "(택배)")    # 지금과 동일


# ---------------------------------------------------------------- 트리거
def test_trigger_three_cases():
    assert ev.decide(match("위드테크 택배"), ev.strip_delivery("위드테크 택배")[1]).kind == "print"   # 표기
    assert ev.decide(match("코리아나까조"), False).kind == "print"                                     # 택배확실
    d = ev.decide(match("위드테크"), False)                                                            # 둘 다 아님
    assert d.kind == "none" and len(d.matches) == 1                                                    # 탭에 있어도 안 뽑음


def test_zero_and_two_rows():
    d0 = ev.decide(match("없는상사 (택배)"), True)
    assert d0.kind == "missing" and d0.note == "택배 주소 없음 — 택배주소 탭 확인"
    d2 = ev.decide(match("중복상사 택배"), True)
    assert d2.kind == "multi" and d2.note == "택배 주소 2곳 — 택배주소 탭 확인"
    assert ev.decide(match("없는상사"), False).kind == "none"


# ---------------------------------------------------------------- 내용
def test_kyungdong_prefix_phone_category_fare():
    assert ev.destination("화물", "부산 사상") == "경동 부산 사상"
    assert ev.destination("화물", "경동 대구 성서") == "경동 대구 성서"
    assert ev.destination("택배", "부산 사상") == "부산 사상"
    assert ev.first_phone("031-111-2222 / 010-3333-4444") == "031-111-2222"
    assert ev.first_phone("010 1234 5678, 02-123-4567") == "010 1234 5678"
    assert ev.first_phone("내선 12") == "내선 12"
    assert [ev.category(m) for m in ("용달", "택배", "화물", "직접수거", "")] == ["용달", "화물/택배", "화물/택배", "직접수거", ""]
    assert ev.fare_ours("우리 부담") and not ev.fare_ours("착불")
    c = ev.content_for(match("코리아나까조")[0])
    assert (c.name, c.phone, c.dest, c.category, c.fare_ours) == (
        "인창기업 (코리아나까조)", "051-222-3333", "경동 부산 사상", "화물/택배", True)


def _bottom_right():
    return (220 - 7) * ev.MM


@needs_fonts
def test_layout_top_right_three_lines_right_aligned():
    fonts = ev.Fonts()
    items = ev.layout(ev.Content("케이브레이커", "031-1", "안산", "화물/택배", True), {}, fonts)
    t = {i.text: i for i in items}
    W, R = 220 * ev.MM, _bottom_right()
    title, cat, fare = t["거래명세표 재중"], t["화물/택배"], t["운임 삼화호닝 부담"]
    assert (title.size, title.bold) == (12, True)
    assert (cat.size, cat.bold) == (9, False) and (fare.size, fare.bold) == (9, False)
    assert title.y < cat.y < fare.y                                                   # 세 줄, 위에서 아래로
    assert all(abs(i.x + fonts.width(i.text, i.size, i.bold) - R) < 0.01 for i in items)   # 모두 오른쪽 정렬
    assert all(i.x >= W * 0.25 for i in items)                                        # 왼쪽 위(인쇄돼 있음) 비움
    no_fare = {i.text for i in ev.layout(ev.Content("가", "1", "주소", "용달", False), {}, fonts)}
    assert "운임 삼화호닝 부담" not in no_fare and "용달" in no_fare
    no_cat = ev.layout(ev.Content("가", "1", "주소", "", False), {}, fonts)
    assert [i.text for i in no_cat if i.size != 18] == ["거래명세표 재중"]


@needs_fonts
def test_layout_bottom_right_name_phone_then_dest_same_18pt_bold():
    items = ev.layout(ev.Content("케이브레이커", "031-111-2222", "경동 부산 사상", "화물/택배", True), {})
    t = {i.text: i for i in items}
    name, dest = t["케이브레이커 (031-111-2222)"], t["경동 부산 사상"]
    assert (name.size, name.bold) == (dest.size, dest.bold) == (18, True)
    assert name.y < dest.y and name.y > t["운임 삼화호닝 부담"].y                     # 상호줄 위, 받는곳 아래
    assert "031-111-2222" not in t and "케이브레이커" not in t                          # 전화 따로 줄 없음
    assert ev.name_line(ev.Content("가", "")) == "가"                                    # 전화 없으면 상호만


@needs_fonts
def test_long_line_shrinks_both_lines_equally_min_12_then_wraps_address_only():
    fonts = ev.Fonts()
    maxw = (220 - 10 - 7) * ev.MM                                                       # 봉투 폭 - 좌우 여백
    mid = "경기도 안산시 단원구 성곡동 반월국가산업단지 123블록 45롯트 678-9 위드테크 2층"
    assert fonts.width(mid, 18, True) > maxw >= fonts.width(mid, 12, True)
    items = ev.layout(ev.Content("가나", "1", mid), {}, fonts)
    assert len(items) == 3 and len({i.size for i in items if i.text != ev.TITLE}) == 1   # 두 줄 같은 크기
    size = items[-1].size
    assert 12 <= size < 18 and fonts.width(mid, size, True) <= maxw < fonts.width(mid, size + ev.STEP_PT, True)
    huge = mid + " 공장동 뒤편 경비실 옆 출입구 들어가서 왼쪽 세 번째 건물"
    items = ev.layout(ev.Content("가나", "1", huge), {}, fonts)
    bottom = [i for i in items if i.text != ev.TITLE]
    assert {i.size for i in bottom} == {12} and bottom[-1].text == "가나 (1)"            # 상호줄 그대로 한 줄
    assert len(bottom) == 3 and " ".join(i.text for i in reversed(bottom[:-1])) == huge   # 주소만 두 줄
    R = _bottom_right()
    assert all(i.x + fonts.width(i.text, i.size, i.bold) <= R + 0.01 and i.x >= 10 * ev.MM - 0.01 for i in items)


def _lines(page):
    out = {}
    for blk in page.get_text("dict")["blocks"]:
        for ln in blk.get("lines", []):
            t = "".join(sp["text"] for sp in ln["spans"])
            out.setdefault(t, (ln["dir"], ln["bbox"]))
    return out


@pytest.mark.parametrize("rot", [0, 180])
def test_placement_maps_envelope_corners_into_a4_rect(rot):
    cfg = {**ev.DEFAULTS, "origin_mm": {"x": 52.5, "y": 0}, "rotate": rot}
    pl = ev.Placement.of(cfg)
    W, H = 220 * ev.MM, 105 * ev.MM
    pts = [pl.pt(u, v) for u, v in ((0, 0), (W, 0), (0, H), (W, H))]
    x0, y0, x1, y1 = pl.rect
    assert (round(x0 / ev.MM, 3), round(y0 / ev.MM, 3), round(x1 / ev.MM, 3), round(y1 / ev.MM, 3)) == (52.5, 0, 157.5, 220)
    assert {(round(x, 3), round(y, 3)) for x, y in pts} == {(round(a, 3), round(b, 3)) for a in (x0, x1) for b in (y0, y1)}
    # rotate 0: 봉투 오른쪽 위(받는 곳 쪽 위) → 지면 위쪽, 글은 아래→위 / 180: 반대
    tr = pl.pt(W, 0)
    assert (tr == (x0, y0)) if rot == 0 else (tr == (x1, y1))
    assert pl.text_angle == (90 if rot == 0 else 270)


@needs_fonts
@pytest.mark.parametrize("rot", [0, 180])
def test_render_a4_portrait_content_rotated_inside_envelope_rect(tmp_path, rot):
    import pymupdf
    cfg = {"rotate": rot, "origin_mm": {"x": 40, "y": 5}}
    p = ev.render(ev.Content("케이브레이커", "031-1", "안산", "화물/택배"), tmp_path / "e.pdf", cfg)
    with pymupdf.open(str(p)) as doc:
        page = doc[0]
        assert page.rotation == 0
        assert round(page.mediabox.width / ev.MM) == 210 and round(page.mediabox.height / ev.MM) == 297
        lines = _lines(page)
        assert "케이브레이커 (031-1)" in lines
        x0, y0, x1, y1 = 40 * ev.MM, 5 * ev.MM, 145 * ev.MM, 225 * ev.MM
        for d, (bx0, by0, bx1, by1) in lines.values():
            assert d == ((0.0, -1.0) if rot == 0 else (0.0, 1.0))           # 봉투 긴 변 방향으로 읽힘
            assert x0 - 1 <= bx0 and bx1 <= x1 + 1 and y0 - 1 <= by0 and by1 <= y1 + 1
        # rotate 0: 받는 곳(봉투 오른쪽 아래) → 지면 사각형 오른쪽(봉투 아래쪽)·위쪽(봉투 오른쪽)
        bx = lines["케이브레이커 (031-1)"][1]
        cx, cy = (bx[0] + bx[2]) / 2, (bx[1] + bx[3]) / 2
        mid_x, mid_y = (x0 + x1) / 2, (y0 + y1) / 2
        assert (cx > mid_x and cy < mid_y) if rot == 0 else (cx < mid_x and cy > mid_y)


def _only_content(pdf, expected):
    """봉투 인쇄본: 선·도형 하나 없고, 글은 봉투 내용 줄뿐 (눈금·좌표·설명·점선 없음)."""
    import pymupdf
    with pymupdf.open(str(pdf)) as doc:
        assert len(doc) == 1
        page = doc[0]
        assert page.get_drawings() == [] and page.get_images() == []
        assert set(_lines(page)) == set(expected)


EXPECT_WITH = ["거래명세표 재중", "화물/택배", "위드테크 (케이브레이커) (031-111-2222)", "경기도 안산시 단원구 1-2"]


@needs_fonts
def test_print_pdf_has_no_guides(tmp_path):
    c = ev.content_for(match("코리아나까조")[0])
    p = ev.render(c, tmp_path / "e.pdf", {"origin_mm": {"x": 52.5, "y": 10}})
    _only_content(p, ["거래명세표 재중", "화물/택배", "운임 삼화호닝 부담", "인창기업 (코리아나까조) (051-222-3333)",
                      "경동 부산 사상"])


@needs_fonts
def test_auto_print_envelope_has_no_guides(monkeypatch, tmp_path):
    sent = []
    ev._state.update(checked=True, queue_ok=True)
    monkeypatch.setattr(ev, "pdf_path", lambda cfg, no, name, now=None: tmp_path / f"{no}.pdf")
    monkeypatch.setattr(ev, "send", lambda pdf, q, cfg=None, queue=None, sender=None:
                        sent.append(Path(pdf)) or ev.PrintResult(True, "", "요약"))
    out = ev.after_print(_db(), CFG, [_block()], book=Book(), master=None, now=datetime(2026, 12, 8, 14, 5),
                         write=lambda *a: None)
    assert out[0]["ok"] and len(sent) == 1
    _only_content(sent[0], EXPECT_WITH)


@needs_fonts
def test_manual_envelope_print_has_no_guides(monkeypatch, tmp_path):
    monkeypatch.setattr(ev, "sheet_loader", lambda cfg_all, gc=None: lambda: VALUES)
    monkeypatch.setattr(ev, "client_master", lambda con: None)
    monkeypatch.setattr(ev, "pdf_path", lambda cfg, no, name, now=None: tmp_path / f"{no}.pdf")
    assert ev.cmd_print(CFG, None, "위드테크", pdf_only=True) == 0
    _only_content(tmp_path / "manual.pdf", EXPECT_WITH)


@needs_fonts
def test_render_test_sheet_a4_grid_coordinates_and_envelope_outline(tmp_path):
    import pymupdf
    p = ev.render_test(tmp_path / "t.pdf", {"origin_mm": {"x": 50, "y": 3}})
    with pymupdf.open(str(p)) as doc:
        page = doc[0]
        assert round(page.rect.width / ev.MM) == 210 and round(page.rect.height / ev.MM) == 297
        text = page.get_text()
        lines = _lines(page)
        rects = [d["rect"] for d in page.get_drawings() if d.get("dashes") and "[]" not in d["dashes"]]
    assert all(f"{x},{y}" in lines for x in (0, 100, 200) for y in (0, 140, 280))       # 교차점 좌표
    assert all(lines[t][0] == (1.0, 0.0) for t in ("0,0", "200,280", "100", "290"))     # 지면 똑바로
    assert ev.SAMPLE_NAME in text and "거래명세표 재중" in text and "x 50, y 3" in text
    assert any(abs(r.x0 - 50 * ev.MM) < 0.5 and abs(r.y0 - 3 * ev.MM) < 0.5 and abs(r.x1 - 155 * ev.MM) < 0.5
               and abs(r.y1 - 223 * ev.MM) < 0.5 for r in rects)                        # 지금 origin 봉투 자리


def test_live_cfg_rereads_yaml_without_restart(tmp_path, monkeypatch):
    y = tmp_path / "sheets.yaml"
    y.write_text("envelope:\n  origin_mm: {x: 50, y: 2}\n  rotate: 0\n", encoding="utf-8")
    monkeypatch.setattr(ev, "LIVE_YAML", y)
    start = {"envelope": {"origin_mm": {"x": 52.5, "y": 0}}}
    assert ev.live_cfg(start)["origin_mm"] == {"x": 50, "y": 2}
    import os
    y.write_text("envelope:\n  origin_mm: {x: 47.5}\n  rotate: 180\n", encoding="utf-8")
    os.utime(y, ns=(y.stat().st_atime_ns, y.stat().st_mtime_ns + 10**9))
    ec = ev.live_cfg(start)
    assert ec["origin_mm"] == {"x": 47.5, "y": 0} and ec["rotate"] == 180 and ec["paper_mm"] == [210, 297]
    y.write_text("envelope: [깨진", encoding="utf-8")                         # 깨진 파일 → 지난 값
    os.utime(y, ns=(y.stat().st_atime_ns, y.stat().st_mtime_ns + 2 * 10**9))
    assert ev.live_cfg(start)["origin_mm"] == {"x": 47.5, "y": 0}


def test_after_print_uses_live_origin(monkeypatch, tmp_path):
    y = tmp_path / "sheets.yaml"
    y.write_text("envelope:\n  origin_mm: {x: 44, y: 1}\n", encoding="utf-8")
    monkeypatch.setattr(ev, "LIVE_YAML", y)
    cfgs = []
    out, _, _ = _run(_db(), monkeypatch, tmp_path, cfgs=cfgs)
    assert out[0]["ok"] and [c["origin_mm"] for c in cfgs] == [{"x": 44, "y": 1}]   # 시작 때 CFG 엔 origin 없음


# ---------------------------------------------------------------- 캐시
def test_cache_ttl_stale_and_missing():
    clock = [0.0]
    calls = []

    def loader():
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("429")
        return VALUES

    book = ev.AddressBook(loader, ttl=300, clock=lambda: clock[0])
    assert book.get()[1] == "ok"
    clock[0] = 100
    assert book.get()[1] == "ok" and len(calls) == 1               # 5분 캐시
    clock[0] = 400
    rs, st = book.get()
    assert st == "stale" and len(rs) == 6                          # 읽기 실패 → 지난 캐시
    fail = ev.AddressBook(lambda: (_ for _ in ()).throw(RuntimeError("x")), clock=lambda: 0)
    assert fail.get() == (None, "fail")                            # 캐시도 없음 → 봉투만 건너뜀

    def missing():
        raise ev.TabMissing("택배주소")
    assert ev.AddressBook(missing, clock=lambda: 0).get() == (None, "missing")


def test_sumatra_print_to_named_queue(tmp_path):
    s = pr.SumatraSender(exe=tmp_path / "S.exe", popen=lambda *a, **k: None, printer="SHHONE-봉투", settings="noscale")
    assert s.args("a.pdf")[1:5] == ["-print-to", "SHHONE-봉투", "-print-settings", "noscale"]
    assert pr.SumatraSender(exe=tmp_path / "S.exe", popen=lambda *a, **k: None).args("a.pdf")[1] == "-print-to-default"


# ---------------------------------------------------------------- 명세표 인쇄 뒤 (after_print)
CFG = {"envelope": {"enabled": True}, "sheets": {}, "common": {}}


def _db(client_text="위드테크 (택배)"):
    con = sqlite3.connect(":memory:")
    schema.migrate(con)
    con.execute("INSERT INTO issue_file_blocks(block_id, file_name, sheet, tab, client, statement_no, row_ids,"
                " client_text) VALUES('b1','f.xls','t','당월','(주)위드테크','N1','[\"r1\"]',?)", (client_text,))
    con.commit()
    return con


def _block():
    return {"no": "N1", "block_id": "b1", "sheet": "t", "tab": "당월", "client": "(주)위드테크", "total": 110000,
            "row_ids": ["r1"]}


class Book:
    def __init__(self, values=VALUES, state="ok"):
        self.values, self.state = values, state

    def get(self):
        return (rows(self.values) if self.state in ("ok", "stale") else None), self.state


def _run(con, monkeypatch, tmp_path, ok=True, book=None, queue_ok=True, cfg=CFG, cfgs=None):
    sent, writes = [], []
    ev._state.update(checked=True, queue_ok=queue_ok)
    monkeypatch.setattr(ev, "render", lambda c, path, cfg=None, fonts=None:
                        (cfgs if cfgs is not None else []).append(cfg) or sent.append(("render", c)) or Path(path))
    monkeypatch.setattr(ev, "pdf_path", lambda cfg, no, name, now=None: tmp_path / f"{no}.pdf")
    monkeypatch.setattr(ev, "send", lambda pdf, q, cfg=None, queue=None, sender=None:
                        sent.append(("send", q)) or ev.PrintResult(ok, "" if ok else "용지 없음", "요약"))
    out = ev.after_print(con, cfg, [_block()], book=book or Book(), master=None,
                         now=datetime(2026, 12, 8, 14, 5), write=lambda con, cfg, marks, wss: writes.extend(marks))
    return out, sent, writes


def test_after_print_success_records_and_marks(monkeypatch, tmp_path):
    con = _db()
    out, sent, writes = _run(con, monkeypatch, tmp_path)
    assert [o["kind"] for o in out] == ["print"] and out[0]["ok"] and out[0]["mark"] == "[봉투 14:05]"
    assert sent[0][1].name == "위드테크 (케이브레이커)" and sent[1] == ("send", "SHHONE-봉투")
    assert writes == [{"block": _block(), "row_id": "r1", "basis": "[봉투 14:05]"}]
    assert con.execute("SELECT envelope_status, envelope_at FROM issue_file_blocks").fetchone() == ("ok", "2026-12-08T14:05:00")
    assert ev.count_today(con, date(2026, 12, 8)) == 1
    assert notifier.sent == []
    again, sent2, _ = _run(con, monkeypatch, tmp_path)               # 같은 명세표 다시 인쇄 → 봉투는 다시 안 뽑음
    assert again == [] and sent2 == []


def test_after_print_not_triggered_prints_nothing(monkeypatch, tmp_path):
    con = _db("위드테크")
    out, sent, writes = _run(con, monkeypatch, tmp_path)
    assert out == [] and sent == [] and writes == []


def test_after_print_missing_and_multi_send_sms_and_status_note(monkeypatch, tmp_path):
    con = _db("없는상사 (택배)")
    out, sent, writes = _run(con, monkeypatch, tmp_path)
    assert out[0]["kind"] == "missing" and sent == []
    assert writes[0]["note"] == "택배 주소 없음 — 택배주소 탭 확인"
    assert notifier.sent == ["[삼화AI] 택배 주소 없음 — 택배주소 탭 확인: (주)위드테크 110,000"]
    con2 = _db("중복상사 택배")
    notifier.sent.clear()
    out, _, writes = _run(con2, monkeypatch, tmp_path)
    assert out[0]["kind"] == "multi" and writes[0]["note"] == "택배 주소 2곳 — 택배주소 탭 확인"
    assert notifier.sent[0].startswith("[삼화AI] 택배 주소 2곳")


def test_after_print_failure_note_and_sms(monkeypatch, tmp_path):
    con = _db()
    out, _, writes = _run(con, monkeypatch, tmp_path, ok=False)
    assert not out[0]["ok"] and writes[0]["note"] == "봉투 인쇄 실패"
    assert notifier.sent == ["[삼화AI] 봉투 인쇄 실패(용지 없음) — 직접 출력: 위드테크 (케이브레이커) ((주)위드테크 110,000)"]
    assert con.execute("SELECT envelope_status, envelope_at FROM issue_file_blocks").fetchone() == ("fail", None)


@pytest.mark.parametrize("kw", [{"queue_ok": False}, {"book": Book(state="missing")}, {"book": Book(state="fail")},
                                {"cfg": {"sheets": {}, "common": {}}}])
def test_no_queue_no_tab_cache_fail_or_no_config_skip_envelope_only(monkeypatch, tmp_path, kw):
    con = _db()
    out, sent, writes = _run(con, monkeypatch, tmp_path, **kw)
    assert out == [] and sent == [] and writes == [] and notifier.sent == []


def test_after_print_never_raises(monkeypatch, tmp_path):
    con = _db()

    class Boom:
        def get(self):
            raise RuntimeError("boom")
    ev._state.update(checked=True, queue_ok=True)
    assert ev.after_print(con, CFG, [_block()], book=Boom()) == []


def test_finish_statement_flow_unaffected_when_envelope_explodes(monkeypatch):
    from tests.test_gyeongri_print import FakeWeb, _db_with_blocks
    from gyeongri import record
    con = _db_with_blocks()
    monkeypatch.setattr(record, "write_sheets", lambda *a, **k: {})
    monkeypatch.setattr(ev, "_after_print", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    web = FakeWeb()
    out = print_flow.finish(con, CFG, web, web.print_statements(["N1", "N2"]), record.blocks_by_numbers(con, ["N1", "N2"]))
    assert out["ok"] == ["N1", "N2"] and out["envelopes"] == [] and web.colored
    assert con.execute("SELECT COUNT(*) FROM rows WHERE status=?", (ST_PRINTED,)).fetchone()[0] == 2


def test_startup_check_missing_queue_disables(monkeypatch):
    class Api:
        def GetDefaultPrinter(self):
            return "Samsung M203x Series"

        def EnumPrinters(self, flags):
            return [(0, "", "Samsung M203x Series", "")]
    assert ev.startup_check(CFG, api=Api()) is False
    assert ev.queue_ready(CFG) is False


# ---------------------------------------------------------------- 시트 표시 (watcher 와 맞물림)
def test_basis_envelope_mark_stays_in_front_of_block_tag():
    b = put_envelope_mark("[거래처 11/26 1/2] 단가표 60x70", "[봉투 14:05]")
    assert b == "[봉투 14:05] [거래처 11/26 1/2] 단가표 60x70"
    assert envelope_lead(b) == "[봉투 14:05]" and strip_block_tag(b) == "단가표 60x70"
    assert with_block_tag("[거래처 11/26 1/2]", strip_block_tag(b), lead=envelope_lead(b)) == b   # 멱등
    assert put_envelope_mark(b, "[봉투 15:00]").startswith("[봉투 15:00] [거래처")


def test_sheetwriter_callable_value_uses_fresh_cell():
    cols = {"client": 1, "status": 2, "basis": 3, "row_id": 4}
    w = SheetWriter(cols, 2, ["client"], label="t")
    w.add(5, "basis", lambda cur: put_envelope_mark(cur, "[봉투 09:01]"), [], row_id="abcdef01")
    w.add(5, "status", lambda cur: None, [], row_id="abcdef01")      # None = 안 씀
    fresh = [["h", "h", "h", "h"], ["x", ST_PRINTED, "[t 1/1] 본문", "abcdef01"]]   # 행이 2행으로 옮겨 감
    ups, dropped = w.resolve(fresh)
    assert ups == [{"range": "C2", "values": [["[봉투 09:01] [t 1/1] 본문"]]}] and dropped == 0


def test_auto_print_envelope_marks_survive_next_watcher_cycle(tmp_path, monkeypatch):
    """web 모드 자동 인쇄 → 봉투 → 상태·산출근거 표시 → 다음 바퀴에도 watcher가 지우지 않음."""
    from tests.test_gyeongri_print import FakeWeb, PrintingUploader
    from tests.test_issuer_web_mode import WebRig
    rows_ = [ti.r("11/26", ti.CLIENT + " 택배", "60x70", "2106", "1개")]
    holder = []
    web = FakeWeb()
    up = PrintingUploader(holder, web)
    rig = WebRig(rows_, tmp_path, uploader=up)
    rig.iss.cfg["issue"]["auto_print"] = True
    rig.iss.cfg["envelope"] = {"enabled": True}
    holder.append(rig)
    ev._state.update(checked=True, queue_ok=True)
    ev._book = Book([HEADER, ["테스트거래처 (삼화)", "화물", "부산 사상", "051-1", "", "", "", ""]])
    printed = []
    monkeypatch.setattr(ev, "pdf_path", lambda cfg, no, name, now=None: tmp_path / f"{no}.pdf")
    monkeypatch.setattr(ev, "send", lambda pdf, q, cfg=None, queue=None, sender=None:
                        printed.append(Path(pdf)) or ev.PrintResult(True, "", "요약"))
    rig.quoted().finish()
    rig.cycle(bundle=True, out=tmp_path)
    assert len(printed) == 1 and printed[0].exists()
    basis = rig.col("basis")[0]
    assert rig.col("status") == [ST_PRINTED] and basis.startswith("[봉투 ")
    rig.cycle(bundle=True, out=tmp_path)
    assert rig.col("status") == [ST_PRINTED] and rig.col("basis")[0] == basis
    # 봉투 실패 안내도 다음 바퀴에 유지, 사람이 지우면 그대로 없어짐
    rig.set(2, "status", f"{ST_PRINTED} [봉투 인쇄 실패]")
    rig.cycle(bundle=True, out=tmp_path)
    assert rig.col("status") == [f"{ST_PRINTED} [봉투 인쇄 실패]"]
    assert split_status(rig.col("status")[0], {ST_PRINTED})[0] == ST_PRINTED
    rig.set(2, "status", ST_PRINTED)
    rig.cycle(bundle=True, out=tmp_path)
    assert rig.col("status") == [ST_PRINTED]
    assert rig.db("SELECT envelope_status FROM issue_file_blocks")[0][0] == "ok"
    assert rig.db("SELECT client_text FROM issue_file_blocks")[0][0] == ti.CLIENT + " 택배"


def test_issued_state_note_unknown_is_dropped():
    assert watcher.ENVELOPE_NOTE_RE.match("택배 주소 3곳 — 택배주소 탭 확인")
    assert not watcher.ENVELOPE_NOTE_RE.match("아무 글")
    assert ST_ISSUED in watcher.ISSUED_STATES


# ---------------------------------------------------------------- 택배주소 탭에 없을 때 (재읽기 → 사업자 주소)
class LiveBook(ev.AddressBook):
    """진짜 AddressBook (캐시·refresh) 위에 읽을 때마다 바뀌는 값."""

    def __init__(self, seq):
        self.seq = list(seq)
        self.reads = 0
        super().__init__(self._load, ttl=300)

    def _load(self):
        self.reads += 1
        return self.seq[min(self.reads, len(self.seq)) - 1]


class FakeTab:
    def __init__(self, values=VALUES, fail=False):
        self.vals = [list(r) for r in values]
        self.fail = fail
        self.appended = []

    def values(self):
        return [list(r) for r in self.vals]

    def append(self, row):
        if self.fail:
            raise RuntimeError("권한 없음")
        self.vals.append(row)
        self.appended.append(row)


def _with_client(con, address="경기도 시흥시 공단1대로 244 (정왕동)", phone="031-499-1234 / 010-1111-2222"):
    con.execute("UPDATE issue_file_blocks SET reg_no='123-45-67890'")
    con.execute("INSERT INTO clients(name, reg_no, n_statements, source, address, phone)"
                " VALUES('(주)신규상사','123-45-67890',1,'import',?,?)", (address, phone))
    con.commit()
    return con


def _run_biz(con, monkeypatch, tmp_path, book, tab, ok=True):
    sent, writes = [], []
    ev._state.update(checked=True, queue_ok=True)
    monkeypatch.setattr(ev, "render", lambda c, path, cfg=None, fonts=None: sent.append(("render", c)) or Path(path))
    monkeypatch.setattr(ev, "pdf_path", lambda cfg, no, name, now=None: tmp_path / f"{no}.pdf")
    monkeypatch.setattr(ev, "send", lambda pdf, q, cfg=None, queue=None, sender=None:
                        sent.append(("send", q)) or ev.PrintResult(ok, "" if ok else "용지 없음", "요약"))
    out = ev.after_print(con, CFG, [_block()], book=book, master=None, now=datetime(2026, 12, 8, 14, 5),
                         write=lambda con, cfg, marks, wss: writes.extend(marks), tab_writer=tab)
    return out, sent, writes


def test_zero_rows_then_immediate_reread_finds_new_row(monkeypatch, tmp_path):
    con = _with_client(_db("신규상사 (택배)"))
    later = VALUES + [["신규상사", "택배", "부산 강서구 1", "051-9", "", "", "", ""]]
    book = LiveBook([VALUES, later])
    book.get()                                                   # 캐시에는 아직 그 줄 없음 (5분 안)
    tab = FakeTab(later)
    out, sent, writes = _run_biz(con, monkeypatch, tmp_path, book, tab)
    assert book.reads == 2 and out[0]["kind"] == "print" and out[0]["mark"] == "[봉투 14:05]"
    assert sent[0][1].dest == "부산 강서구 1" and tab.appended == [] and notifier.sent == []


def test_reread_still_zero_uses_business_address_adds_tab_row_and_sms(monkeypatch, tmp_path):
    con = _with_client(_db("신규상사 (택배)"))
    book = LiveBook([VALUES])
    tab = FakeTab()
    out, sent, writes = _run_biz(con, monkeypatch, tmp_path, book, tab)
    assert book.reads == 2                                       # 처음 + 즉시 다시 읽기
    assert out[0]["kind"] == "biz" and out[0]["ok"] and out[0]["mark"] == "[봉투 14:05 사업자주소]"
    c = sent[0][1]
    assert (c.name, c.dest, c.phone, c.category, c.fare_ours) == (
        "신규상사", "경기도 시흥시 공단1대로 244 (정왕동)", "031-499-1234", "화물/택배", False)
    assert writes == [{"block": _block(), "row_id": "r1", "basis": "[봉투 14:05 사업자주소]"}]
    assert notifier.sent == ["[삼화AI] 신규상사 택배주소 탭에 없어 사업자 주소로 봉투 출력 — 탭 확인"]
    assert tab.appended == [["신규상사", "택배", "경기도 시흥시 공단1대로 244 (정왕동)", "031-499-1234 / 010-1111-2222",
                             "", "자동추가 2026-12-08 — 확인 필요", "", ""]]
    assert out[0]["tab"] == "added" and book.at is None          # 다음 봉투는 새 줄까지 읽음
    assert con.execute("SELECT envelope_status FROM issue_file_blocks").fetchone() == ("ok",)
    # 산출근거 표시는 다음 바퀴에도 묶음 표시 앞에 유지
    b = put_envelope_mark("[거래처 11/26 1/1] 단가표", out[0]["mark"])
    assert envelope_lead(b) == "[봉투 14:05 사업자주소]" and strip_block_tag(b) == "단가표"


def test_no_tab_row_and_no_business_address_keeps_old_behaviour(monkeypatch, tmp_path):
    con = _db("없는상사 (택배)")
    con.execute("INSERT INTO clients(name, reg_no, n_statements, source) VALUES('(주)다른상사','999-99-99999',1,'import')")   # 주소 없음
    con.commit()
    book, tab = LiveBook([VALUES]), FakeTab()
    out, sent, writes = _run_biz(con, monkeypatch, tmp_path, book, tab)
    assert out[0]["kind"] == "missing" and sent == [] and tab.appended == []
    assert writes[0]["note"] == "택배 주소 없음 — 택배주소 탭 확인"
    assert notifier.sent == ["[삼화AI] 택배 주소 없음 — 택배주소 탭 확인: (주)위드테크 110,000"]


def test_tab_row_not_added_when_same_client_already_there(monkeypatch, tmp_path):
    con = _with_client(_db("신규상사 (택배)"))
    book = LiveBook([VALUES])                                    # 우리 캐시·재읽기 모두 없음
    tab = FakeTab(VALUES + [["위드 (신규상사)", "택배", "누가 방금 넣음", "", "", "", "", ""]])   # 쓰기 직전 읽기엔 있음(괄호)
    out, sent, _ = _run_biz(con, monkeypatch, tmp_path, book, tab)
    assert out[0]["kind"] == "biz" and out[0]["tab"] == "dup" and tab.appended == []
    assert ev.add_tab_row(FakeTab(VALUES + [["신규상사", "택배", "x", "", "", "", "", ""]]), "신규상사 (택배)", None, None,
                          "신규상사", "a", "p", datetime(2026, 12, 8)) == "dup"


def test_tab_write_failure_still_prints_envelope(monkeypatch, tmp_path):
    con = _with_client(_db("신규상사 (택배)"))
    out, sent, writes = _run_biz(con, monkeypatch, tmp_path, LiveBook([VALUES]), FakeTab(fail=True))
    assert out[0]["ok"] and out[0]["tab"] == "fail" and [k for k, _ in sent] == ["render", "send"]
    assert writes[0]["basis"] == "[봉투 14:05 사업자주소]"
    assert notifier.sent == ["[삼화AI] 신규상사 택배주소 탭에 없어 사업자 주소로 봉투 출력 — 탭 확인"]


def test_two_rows_still_stop(monkeypatch, tmp_path):
    con = _with_client(_db("중복상사 택배"))
    tab = FakeTab()
    out, sent, writes = _run_biz(con, monkeypatch, tmp_path, LiveBook([VALUES]), tab)
    assert out[0]["kind"] == "multi" and sent == [] and tab.appended == []
    assert writes[0]["note"] == "택배 주소 2곳 — 택배주소 탭 확인"


def test_business_address_lookup_rules():
    con = _db()
    assert ev.business_address(con, "123-45-67890", "(주)신규상사") is None
    _with_client(con)
    assert ev.business_address(con, "123-45-67890", None)[0].startswith("경기도 시흥시")
    assert ev.business_address(con, "", "(주)신규상사")[0].startswith("경기도 시흥시")   # 번호 없으면 정식명
    con.execute("INSERT INTO clients(name, reg_no, n_statements, address) VALUES('(주)신규상사 2','123-45-67890',0,'서울')")
    assert ev.business_address(con, "123-45-67890", None) is None                        # 주소 둘 → 안 정함
    old = sqlite3.connect(":memory:")
    old.execute("CREATE TABLE clients(name TEXT, reg_no TEXT)")
    assert ev.business_address(old, "1", "x") is None                                     # 옛 DB


def test_tab_row_follows_header_order():
    header = ["메모", "거래처", "받는곳", "전화", "배송방법", "택배확실"]
    assert ev.tab_row(header, "가", "주소", "031", datetime(2026, 1, 2)) == [
        "자동추가 2026-01-02 — 확인 필요", "가", "주소", "031", "택배", ""]


# ---------------------------------------------------------------- 조건 열 (같은 거래처 받는 곳 가르기) · 받는곳 빈칸
COND_HEADER = HEADER + ["조건"]
COND_VALUES = [
    COND_HEADER,
    ["인창기업 (코리아나까조)", "화물", "부산 사상", "051-222-3333", "", "다음 공정 — 조건 없음", "", "", ""],
    ["코리아나까조", "용달", "경남 김해 본사로 1", "055-111-2222", "우리부담", "본사 직송 조건: 재생품, 본사", "", "", ""],
    ["둘다상사", "택배", "서울 1", "02-1", "", "조건：급함", "", "", ""],
    ["둘다상사 (지점)", "택배", "서울 2", "02-2", "", "", "", "", "재생품"],
    ["빈주소상사", "택배", "", "", "", "", "", "", ""],
    ["다음공정 (빈주소상사2)", "택배", "", "", "", "", "", "", ""],
]


def sel(text, extra="", values=COND_VALUES):
    return [m.row.rownum for m in ev.select_rows(rows(values), text, extra=extra)]


def test_condition_word_in_D_selects_that_row():
    assert sel("코리아나까조 (택배)", extra="재생품 Ø50 / 3개") == [3]
    assert sel("코리아나까조", extra="재 생 품") == [3]                       # 공백 무시


def test_paren_tail_bonsa_matched_and_used_as_condition():
    assert sel("코리아나까조(본사)") == [3]
    assert sel("코리아나까조 (본사) (택배)") == [3]
    assert ev.strip_tails("코리아나까조(본사)", ["본사"]) == ("코리아나까조", ["본사"])
    assert ev.strip_tails("위드테크 (케이브레이커)", ["본사"]) == ("위드테크 (케이브레이커)", [])   # 이름 괄호는 그대로


def test_no_condition_hit_picks_row_without_condition():
    assert sel("코리아나까조", extra="일반 Ø60 / 2개") == [2]


def test_both_rows_have_conditions_and_none_hit_stays_two():
    assert sel("둘다상사") == [4, 5]
    d = ev.decide(ev.select_rows(rows(COND_VALUES), "둘다상사 택배"), True)
    assert d.kind == "multi" and d.note == "택배 주소 2곳 — 택배주소 탭 확인"
    assert sel("둘다상사", extra="재생품") == [5]


def test_memo_condition_parsing():
    r = ev.AddrRow(2, "x", memo="본사 직송 조건: 재생품, 본사")
    assert r.cond_words == ["재생품", "본사"]
    assert ev.AddrRow(2, "x", memo="조건 없음 메모").cond_words == []                 # '조건:' 없으면 무시
    assert ev.AddrRow(2, "x", memo="조건：급함\n다른 줄").cond_words == ["급함"]       # 전각 콜론, 그 줄까지
    assert ev.AddrRow(2, "x", memo="조건: 본사", cond="재생품, 본사").cond_words == ["본사", "재생품"]   # 열도 같이
    assert rows(COND_VALUES)[1].cond_words == ["재생품", "본사"]


def test_tab_without_condition_column_unchanged():
    assert [m.row.rownum for m in ev.select_rows(rows(), "중복상사 택배")] == [6, 7]
    assert [m.row.rownum for m in ev.select_rows(rows(), "위드테크 (택배)")] == [2]
    assert ev.header_map(HEADER).get("cond") is None and rows()[0].cond_words == []


def _cond_db(client_text, d_text="", reg="123-45-67890"):
    con = _db(client_text)
    con.execute("UPDATE issue_file_blocks SET reg_no=?", (reg,))
    con.execute("INSERT INTO rows(row_id, sheet, tab, row_number, watch_vals, item_text_seen) VALUES('r1','t','당월',5,?,?)",
                ('{"main_msg": "%s", "spec_qty": "Ø50 / 1개", "pre_note": ""}' % d_text, "호닝"))
    con.commit()
    return con


def test_after_print_uses_D_text_from_db_for_condition(monkeypatch, tmp_path):
    con = _cond_db("코리아나까조 (택배)", "재생품")
    out, sent, _ = _run_biz(con, monkeypatch, tmp_path, Book(COND_VALUES), FakeTab(COND_VALUES))
    assert out[0]["kind"] == "print" and sent[0][1].dest == "경남 김해 본사로 1" and sent[0][1].fare_ours
    con2 = _cond_db("코리아나까조 (택배)", "일반")
    out, sent, _ = _run_biz(con2, monkeypatch, tmp_path, Book(COND_VALUES), FakeTab(COND_VALUES))
    assert sent[0][1].dest == "경동 부산 사상" and sent[0][1].name == "인창기업 (코리아나까조)"
    assert "재생품" in ev.row_texts(_cond_db("x", "재생품"), ["r1"])


def test_blank_dest_and_phone_filled_from_clients(monkeypatch, tmp_path):
    con = _cond_db("빈주소상사 (택배)")
    con.execute("INSERT INTO clients(name, reg_no, n_statements, address, phone) VALUES('(주)빈주소상사','123-45-67890',1,"
                "'인천 남동구 논현로 5','032-555-6666')")
    con.commit()
    out, sent, writes = _run_biz(con, monkeypatch, tmp_path, Book(COND_VALUES), FakeTab(COND_VALUES))
    c = sent[0][1]
    assert out[0]["kind"] == "print" and (c.dest, c.phone, c.name) == ("인천 남동구 논현로 5", "032-555-6666", "빈주소상사")
    assert out[0]["mark"] == "[봉투 14:05]" and notifier.sent == []


def test_blank_dest_next_process_row_uses_that_company_not_ours():
    con = _cond_db("빈주소상사2 (택배)")
    con.execute("INSERT INTO clients(name, reg_no, n_statements, address) VALUES('(주)빈주소상사2','123-45-67890',1,'우리 주소')")
    con.execute("INSERT INTO clients(name, reg_no, n_statements, address) VALUES('다음공정','555-55-55555',1,'다음공정 주소')")
    m = ev.find_rows(rows(COND_VALUES), "빈주소상사2 (택배)")[0]
    assert ev.row_business(con, m, "123-45-67890", "(주)빈주소상사2")[0] == "다음공정 주소"
    body = ev.find_rows(rows(COND_VALUES), "빈주소상사 (택배)")[0]
    assert ev.row_business(con, body, "123-45-67890", "(주)빈주소상사2")[0] == "우리 주소"


def test_blank_dest_and_no_client_address_is_missing(monkeypatch, tmp_path):
    con = _cond_db("빈주소상사 (택배)", reg="777-77-77777")
    out, sent, writes = _run_biz(con, monkeypatch, tmp_path, Book(COND_VALUES), FakeTab(COND_VALUES))
    assert out[0]["kind"] == "missing" and sent == []
    assert writes[0]["note"] == "택배 주소 없음 — 택배주소 탭 확인"
    assert notifier.sent == ["[삼화AI] 택배 주소 없음 — 택배주소 탭 확인: (주)위드테크 110,000"]
