"""인쇄용 PDF 오른쪽 위 거래처명 스탬프 (gyeongri/stamp.py).

DB 정식명에서 법인 표기를 뗀 이름을 맑은 고딕 굵게 약 22pt로 오른쪽 위 흰 여백에. 기존 글자·선·채움과 겹치면 줄이고,
그래도 안 되면 StampError → 원본 인쇄 + WARNING. 원본은 그대로, 사본 <원본명>_인쇄.pdf.
"""
from pathlib import Path

import pymupdf
import pytest

from gyeongri import stamp
from gyeongri.stamp import (MM, StampError, find_font, stamp_for_print, stamp_name, stamp_pdf, stamped_path)

HAVE_FONT = any(p.exists() for p in stamp.FONT_CANDIDATES)
needs_font = pytest.mark.skipif(not HAVE_FONT, reason="맑은 고딕 없음 (윈도우 전용)")
W, H = 595, 842


def make_pdf(path, draw=None, pages=1):
    """A4 명세표 흉내: 가운데 위 제목·'[공급자 보관용]', 오른쪽 등록번호 상자(빨간 테두리, y 88~)."""
    doc = pymupdf.open()
    for _ in range(pages):
        p = doc.new_page(width=W, height=H)
        p.insert_text((230, 55), "TITLE", fontsize=20)
        p.insert_text((270, 78), "[supplier copy]", fontsize=8)
        p.draw_rect(pymupdf.Rect(299, 88, 576, 200), color=(1, 0, 0), width=1.5)
        p.draw_rect(pymupdf.Rect(465, 75, 575, 87), color=None, fill=(1, 1, 1))   # 흰 채움 = 장애물 아님
        if draw:
            draw(p)
    doc.save(str(path))
    doc.close()
    return Path(path)


def stamp_spans(pdf):
    """스탬프 글자 span들 (글꼴 크기 10 이상 + 원본에 없는 글자)."""
    with pymupdf.open(str(pdf)) as doc:
        out = []
        for page in doc:
            for b in page.get_text("dict")["blocks"]:
                for line in b.get("lines", []):
                    for sp in line["spans"]:
                        if any("가" <= ch <= "힣" for ch in sp["text"]):
                            out.append((page.number, sp["text"], round(sp["size"], 1), pymupdf.Rect(sp["bbox"])))
        return out


def test_stamp_name_drops_corporate_marks():
    assert stamp_name("㈜케이엠제이") == "케이엠제이"
    assert stamp_name("(주)선기산업") == "선기산업"
    assert stamp_name("주식회사 정화프레스") == "정화프레스"
    assert stamp_name("정화프레스 주식회사") == "정화프레스"
    assert stamp_name("엠디에스(MDS)") == "엠디에스(MDS)"
    assert stamp_name("대양상사 (유)") == "대양상사"
    assert stamp_name("유한회사 한빛") == "한빛"
    assert stamp_name("") == ""


def test_stamped_path_same_folder():
    assert stamped_path(Path("data/printed/202611/123_가_100.pdf")) == Path("data/printed/202611/123_가_100_인쇄.pdf")


@needs_font
def test_stamp_top_right_22pt_original_untouched(tmp_path):
    src = make_pdf(tmp_path / "123_케이엠제이_100.pdf", pages=2)
    before = src.read_bytes()
    out = stamp_pdf(src, "㈜케이엠제이", {"font_pt": 22, "right_mm": 7, "top_mm": 10})
    assert out == tmp_path / "123_케이엠제이_100_인쇄.pdf" and src.read_bytes() == before
    spans = stamp_spans(out)
    assert [(p, t, s) for p, t, s, _ in spans] == [(0, "케이엠제이", 22.0), (1, "케이엠제이", 22.0)]
    r = spans[0][3]
    assert abs(r.x1 - (W - 7 * MM)) < 3 and abs(r.y0 - 10 * MM) < 4      # 오른쪽 7mm, 위 10mm
    assert r.y1 < 88 and r.x0 > 300                                          # 등록번호 상자 위, 제목 오른쪽
    assert stamp_spans(src) == []


@needs_font
def test_shrinks_to_avoid_existing_text(tmp_path):
    # 오른쪽 위에 기존 글자가 있어 22pt면 겹침 → 글자를 줄여 그 위 여백에
    src = make_pdf(tmp_path / "a.pdf", draw=lambda p: p.insert_text((480, 60), "EXISTING", fontsize=9))
    out = stamp_pdf(src, "케이엠제이", {"font_pt": 22, "right_mm": 7, "top_mm": 10})
    (_, text, size, r), = stamp_spans(out)
    assert size < 22
    with pymupdf.open(str(src)) as d:
        words = [pymupdf.Rect(w[:4]) for w in d[0].get_text("words")]
        drawings = [pymupdf.Rect(x["rect"]) for x in d[0].get_drawings() if x.get("color")]
    assert not any(r.intersects(o) for o in words + drawings)


@needs_font
def test_long_name_shrinks_not_into_title(tmp_path):
    src = make_pdf(tmp_path / "a.pdf")
    out = stamp_pdf(src, "아주아주긴거래처이름정밀기계공업사", {"font_pt": 22, "right_mm": 7, "top_mm": 10})
    (_, _, size, r), = stamp_spans(out)
    with pymupdf.open(str(src)) as d:
        title = next(pymupdf.Rect(w[:4]) for w in d[0].get_text("words") if w[4] == "TITLE")
    assert size < 22 and r.x0 > title.x1 and not r.intersects(title)   # 제목과 안 겹치게 줄어듦


@needs_font
def test_no_room_raises_and_print_falls_back_to_original(tmp_path):
    src = make_pdf(tmp_path / "a.pdf", draw=lambda p: p.draw_rect(pymupdf.Rect(300, 0, W, 88), color=(0, 0, 0)))
    with pytest.raises(StampError, match="여백 부족"):
        stamp_pdf(src, "케이엠제이")
    logs = []
    assert stamp_for_print(src, "케이엠제이", {"enabled": True}, log=logs.append) == src
    assert logs and "스탬프 실패" in logs[0] and not stamped_path(src).exists()


def test_missing_font_falls_back(tmp_path, monkeypatch):
    src = make_pdf(tmp_path / "a.pdf")
    monkeypatch.setattr(stamp, "FONT_CANDIDATES", (tmp_path / "없음bd.ttf", tmp_path / "없음.ttf"))
    with pytest.raises(StampError, match="글꼴 없음"):
        find_font(stamp.FONT_CANDIDATES)
    monkeypatch.setattr(stamp, "find_font", lambda candidates=None: find_font(stamp.FONT_CANDIDATES))
    logs = []
    assert stamp_for_print(src, "케이엠제이", {}, log=logs.append) == src
    assert "글꼴 없음" in logs[0]


def test_disabled_returns_original(tmp_path):
    src = make_pdf(tmp_path / "a.pdf")
    assert stamp_for_print(src, "케이엠제이", {"enabled": False}) == src
    assert not stamped_path(src).exists()


def test_bold_font_preferred_then_regular(tmp_path):
    bd, rg = tmp_path / "malgunbd.ttf", tmp_path / "malgun.ttf"
    rg.write_bytes(b"x")
    assert find_font((bd, rg)) == rg
    bd.write_bytes(b"x")
    assert find_font((bd, rg)) == bd


def test_config_default_enabled():
    from gyeongri import web as gw
    cfg = gw.load_config()["stamp"]
    assert cfg["enabled"] is True and cfg["font_pt"] == 22 and {"right_mm", "top_mm"} <= set(cfg)


# ---------------------------------------------------------------- 인쇄 흐름: 사본을 인쇄
@needs_font
def test_print_one_prints_stamped_copy(tmp_path, monkeypatch):
    from gyeongri import web as gw
    from gyeongri.printer import WatchResult

    src = make_pdf(tmp_path / "N1_가사_100.pdf")
    bot = object.__new__(gw.GyeongriWeb)
    bot.cfg = gw.load_config()
    bot.cfg["print_margin_mm"] = {}
    bot.page = None
    bot.download_pdf = lambda no, row, dates=None: (src, "")
    bot.close_viewers = lambda: None
    bot._main_page = lambda: None
    bot._list_frame = lambda: None

    class Q:
        def job_ids(self):
            return set()

        def watch(self, before, timeout=60, appear_timeout=30):
            return WatchResult(True, seen=True, job="x", pages=1)

    class Sender:
        sent = []

        def start(self, pdf):
            self.sent.append(Path(pdf))

        def finish(self, proc):
            return 0, ""

    out = bot._print_one("N1", {"client": "경리나라표기"}, Q(), Sender(), 5, None, "(주)가사정밀")
    assert out["ok"] and Sender.sent == [stamped_path(src)] and out["stamped"] == str(stamped_path(src))
    assert out["pdf"] == str(src)                         # 보관 기록은 원본
    assert [t for _, t, _, _ in stamp_spans(stamped_path(src))] == ["가사정밀"]
