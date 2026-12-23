"""성적서 양식 10종 그리기 (A4, mm 좌표 — 왼쪽 위 기준). 확정 시안(2026-12-16) 좌표 그대로, 글꼴만 맑은 고딕.

현장용(빈칸·코너마크·QR=SHHONE-CERT|form=<종류>-<버전>)과 제출용(값 채움·QR=Report No. 메타)을 같은 코드로 그린다.
입력 칸은 그리면서 Form.field() 로 위치를 적어 두고, 그것이 layouts/<종류>.json (읽기가 씀).
양식 좌표를 바꾸면 VERSIONS 에 새 버전을 더하고 `python -m cert.forms` 로 JSON 을 다시 만든다. 옛 버전도 그릴 수 있게 두고
옛 JSON 도 남긴다 — 이미 인쇄된 종이는 QR 의 버전에 맞는 JSON 으로 읽는다. 새로 그리는 것은 늘 마지막 버전.
"""
from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path

from reportlab.lib.colors import HexColor, black, red
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets" / "cert"
STAMP = ROOT / "assets" / "stamp.jpg"
LAYOUTS = Path(__file__).resolve().parent / "layouts"
FONT_FILES = {"KR": r"C:\Windows\Fonts\malgun.ttf", "KRB": r"C:\Windows\Fonts\malgunbd.ttf"}
# 없는 종류는 v1 하나. H-v2: 그림 50→46mm, 표 4mm 위로 (6행 각도 칸이 QR 과 안 겹치게).
# T-v2: Tolerance 줄의 인쇄된 + 를 없애 작업자가 +/- 를 직접 씀.
# 마지막 버전(ONE_DATE): 입고일자 줄을 없애고 그 아래를 모두 ROW_UP 만큼 위로 (태승은 그림 띠의 QR 도). 나까조·해길은 괄호도 넓힘.
VERSIONS = {"A": ("v1", "v2"), "AC": ("v1", "v2"), "P": ("v1", "v2"), "H": ("v1", "v2", "v3"), "T": ("v1", "v2", "v3"),
            "M": ("v1", "v2"), "C": ("v1", "v2"), "S": ("v1",), "AM": ("v1",), "ACM": ("v1",)}
ONE_DATE = {"A": 2, "AC": 2, "P": 2, "H": 3, "T": 3, "M": 2, "C": 2, "S": 1, "AM": 1, "ACM": 1}   # 이 버전부터 날짜는 검사일자 하나
ROW_UP = 6.5                           # 날짜 줄 간격 (mm)
# v0 = 이미 인쇄해 쓴 확정 시안 PDF. 선·표는 v1 과 같고 글꼴 폭만 달라 괄호·Tolerance 줄(hint) 칸 자리가 다름. 읽기 전용, 새로 안 그림.
DRAFT = "v0"
DRAFT_KINDS = ("P", "H", "T")          # 나머지는 hint 칸이 없어 v1 그대로
DRAFT_EM = {"_": .5, " ": .3, "+": .6, "~": .6, "Ø": .66, "(": .3, ")": .3, "R": .618, "a": .539, "/": .52, "°": .4}  # 시안 글꼴 폭
DRAFT_PDF = ("A", "AC", "P", "H", "T", "M", "C")   # 시안 PDF 에 있는 7종 (쪽 차례)
W, H = A4
TAG_FORMS = ("T", "S", "AM", "ACM")    # 태승 모양: 품목 표 없이 Tolerance 줄 + TAG 표, QR 은 그림 띠
BASIC_TAG = ("AM", "ACM")              # 그중 기본 양식: 수신·품명이 손글씨, 그림은 A/AC 의 벡터 그림
CLOSED = ("AC", "ACM")                 # 막힌 형상 그림
SAME_LAYOUT = {("S", "v1"): ("T", "v3")}   # 칸 위치가 똑같아 JSON 을 같이 쓰는 양식 (수신 이름만 다름)
GRAY, WHITE = HexColor("#777777"), HexColor("#ffffff")
QR_PREFIX = "SHHONE-CERT|form="
MARKS = ((8, 8), (197, 8), (8, 284), (197, 284))   # 코너마크 왼쪽 위 (5×5mm)
MARK = 5

KINDS = {
    "A": dict(title="기본 뚫린", client="", item=""),
    "AC": dict(title="기본 막힌", client="", item=""),
    "P": dict(title="코리아나까조", client="코리아나까조", item="PIPE", image="drawing_nakajo.jpg"),
    "H": dict(title="해길상사", client="해길상사", item="PIPE", image="drawing_haegil.png"),
    "T": dict(title="태승기계", client="태승기계", item="", image="drawing_taeseung.png"),
    "M": dict(title="모베이스다이캐스팅", client="모베이스다이캐스팅", item="구스넥 호닝", image="drawing_mobase.png"),
    "C": dict(title="씨에스엠", client="씨에스엠", item="중통 임호닝", image="drawing_csm.png"),
    "S": dict(title="신명하이텍", client="신명하이텍", item="", image="drawing_taeseung.png"),
    "AM": dict(title="기본 뚫린 개별치수", client="", item=""),
    "ACM": dict(title="기본 막힌 개별치수", client="", item=""),
}
ROWS = {"P": 3, "H": 6, "T": 10, "S": 10, "AM": 10, "ACM": 10}      # 한 장의 측정 줄 수 (번호 이어가는 양식)


def versions(kind: str) -> tuple[str, ...]:
    return VERSIONS.get(kind, ("v1",))


def readable(kind: str) -> tuple[str, ...]:
    """칸 위치 JSON 이 있는 버전 — 그릴 수 있는 버전 + 시안 인쇄본."""
    return ((DRAFT,) if kind in DRAFT_KINDS else ()) + versions(kind)


def plus_printed(kind: str, version: str) -> bool:
    """Tolerance 줄에 + 가 인쇄된 양식인가 (태승 v0·v1 만)."""
    return kind == "T" and version in (DRAFT, "v1")


def _fonts() -> None:
    for name, path in FONT_FILES.items():
        if name not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(name, path))


def y(mm_from_top: float) -> float:
    return H - mm_from_top * mm


def _width(s: str, size: float, font: str = "KRB") -> float:
    return pdfmetrics.stringWidth(s, font, size) / mm


class Form:
    """한 장 그리기. data=None 이면 현장용(빈칸), dict(칸ID → 글자)면 제출용. fields 에 칸 위치가 쌓인다."""

    def __init__(self, c, kind: str, data: dict | None = None, report_no: str = "", meta: str = "",
                 version: str | None = None):
        self.c, self.kind, self.data = c, kind, data
        self.version = version or versions(kind)[-1]
        self.one_date = int(self.version[1:]) >= ONE_DATE[kind]
        self.up = ROW_UP if self.one_date else 0
        self.report_no, self.meta = report_no, meta
        self.fields: dict[str, dict] = {}
        self.qr: list[float] = []

    @property
    def filled(self) -> bool:
        return self.data is not None

    def width(self, s: str, size: float, font: str = "KRB") -> float:
        if self.version == DRAFT:
            return sum(DRAFT_EM.get(ch, 1.0) for ch in s) * size / mm      # 표에 없는 글자는 한글(폭 1)
        return _width(s, size, font)

    def val(self, fid: str) -> str:
        return str((self.data or {}).get(fid) or "").replace("[확인]", "").strip()

    # ---------------------------------------------------------------- 기본 도형
    def text(self, x, top, s, size=10, bold=False, color=black, align="l"):
        c = self.c
        c.setFont("KRB" if bold else "KR", size)
        c.setFillColor(color)
        {"l": c.drawString, "c": c.drawCentredString, "r": c.drawRightString}[align](x * mm, y(top), s)
        c.setFillColor(black)

    def rect(self, x, top, w, h, lw=0.6):
        self.c.setLineWidth(lw)
        self.c.rect(x * mm, y(top + h), w * mm, h * mm)

    def hline(self, x0, x1, top, lw):
        self.c.setLineWidth(lw)
        self.c.line(x0 * mm, y(top), x1 * mm, y(top))

    def field(self, fid, rect, label, typ, group="table", *, border=True, fixed="", size=10.0, align="c",
              color=black, base=None, pad=1.0, lines=1, lead=0.0):
        """입력 칸 하나: 위치를 적고, 제출용이면 값을 그린다 (넘치면 글자를 줄임, lines>1 이면 줄바꿈).
        lead = 값은 칸보다 이만큼 왼쪽부터 쓸 수 있음 (앞의 '+' 자리)."""
        x, top, w, h = rect
        f = {"rect": [round(v, 2) for v in rect], "label": label, "type": typ, "group": group, "border": border}
        if fixed:
            f["fixed"] = fixed
        self.fields[fid] = f
        s = self.val(fid)
        if not s or fixed:
            return
        rows = [s]
        x, w = x - lead, w + lead
        room = w - 2 * pad
        if lines > 1:
            rows = wrap(s, size, room)
            while (len(rows) > lines or (len(rows) > 2 and size > 8)) and size > 5:
                size -= 0.5
                rows = wrap(s, size, room)
        while max(_width(r, size) for r in rows) > room and size > 4:
            size -= 0.25
        step = size * 0.45
        first = (top + h / 2 + 1.3 if base is None else base) - step * (len(rows) - 1) / 2
        at = {"l": x + pad, "c": x + w / 2, "r": x + w}[align]
        for i, r in enumerate(rows):
            self.text(at, first + i * step, r, size, True, color, align)

    # ---------------------------------------------------------------- 도식
    def _hatch(self, x0, y0, x1, y1, step):
        s = x0 - (y1 - y0)
        while s < x1:
            self.c.line(s, y0, s + (y1 - y0), y1)
            s += step

    def _note(self, top, first, second):
        self.text(195, top, first, 7, True, align="r")
        self.text(195, top + 3.5, second, 6.5, align="r")

    def _basic_note(self, top):
        self._note(top, "* 기본 양식 — 측정 위치 참고용 그림이며 실제 형상·비율과 다름",
                   "*Basic format — reference diagram for measurement positions, not actual shape or scale")

    def diagram(self, top, closed=False):
        self._shape(top, closed)
        self._basic_note(top + 70)

    def small_diagram(self, top, box_h, note, closed=False):
        """diagram 을 태승 그림 자리(높이 box_h)에 맞게 줄여 가운데에. 글자는 줄어도 읽히게 크게 그림."""
        x0, x1, t0, t1 = 18, 180, 1.5, 65.5              # _shape(0) 이 차지하는 자리 (mm, 글자·중심선 포함)
        sc = min(140 / (x1 - x0), box_h / (t1 - t0))
        left = 105 - (x0 + x1) / 2 * sc
        c = self.c
        c.saveState()
        c.translate(left * mm, H * (1 - sc) - (top - t0 * sc) * mm)
        c.scale(sc, sc)
        self._shape(0, closed, 12.5)
        c.restoreState()
        self._basic_note(top + note)

    def _shape(self, top, closed, font=9):
        """끝면 원 + 몸통 단면, 측정 위치 A·B·C (A·AC)."""
        c = self.c
        cx, cy, R, r = 45 * mm, y(top + 33), 19 * mm, 12.5 * mm
        c.saveState()
        p = c.beginPath()
        p.circle(cx, cy, R)
        c.clipPath(p, stroke=0)
        c.setLineWidth(0.3)
        s = cx - 3 * R
        while s < cx + R:
            c.line(s, cy - R, s + 2 * R, cy + R)
            s += 1.8 * mm
        c.restoreState()
        c.setFillColor(WHITE)
        c.circle(cx, cy, r, stroke=0, fill=1)
        c.setFillColor(black)
        c.setLineWidth(0.7)
        c.circle(cx, cy, R)
        c.circle(cx, cy, r)
        c.setLineWidth(0.3)
        c.setDash(3, 2)
        c.line(cx - R - 8 * mm, cy, cx + R + 8 * mm, cy)
        c.line(cx, cy - R - 8 * mm, cx, cy + R + 8 * mm)
        c.setDash()
        c.setFont("KRB", font)
        c.drawString(cx + R + 9 * mm, cy - 3, "X")
        c.drawCentredString(cx, cy + R + 9 * mm, "Y")
        # 몸통 단면: 바깥 사각형 전체 해칭 → 보어를 흰색으로 지움
        lx, lw, wall, bore = 90 * mm, 85 * mm, 7 * mm, 24 * mm
        ty, height = y(top + 14), 2 * wall + bore
        blen = lw - (wall if closed else 0)
        c.saveState()
        p = c.beginPath()
        p.rect(lx, ty - height, lw, height)
        c.clipPath(p, stroke=0)
        c.setLineWidth(0.3)
        self._hatch(lx, ty - height, lx + lw, ty, 1.8 * mm)
        c.restoreState()
        c.setFillColor(WHITE)
        c.rect(lx, ty - wall - bore, blen, bore, stroke=0, fill=1)
        c.setFillColor(black)
        c.setLineWidth(0.7)
        c.rect(lx, ty - height, lw, height)
        c.line(lx, ty - wall, lx + blen, ty - wall)
        c.line(lx, ty - wall - bore, lx + blen, ty - wall - bore)
        if closed:
            c.line(lx + blen, ty - wall, lx + blen, ty - wall - bore)
        c.setLineWidth(0.3)
        c.setDash(3, 2)
        c.line(lx - 5 * mm, ty - wall - bore / 2, lx + lw + 5 * mm, ty - wall - bore / 2)
        c.setDash()
        base = ty - height
        a, e = lx + 0.08 * lw, lx + blen - 0.08 * lw
        for lab, xx in (("A", a), ("B", (a + e) / 2), ("C", e)):
            c.setLineWidth(0.6)
            c.line(xx, base - 1 * mm, xx, base - 9 * mm)
            c.setFont("KRB", font)
            c.drawCentredString(xx, base - 13 * mm, lab)

    def image(self, top, name, box_w=150, box_h=62, note=70):
        img = ImageReader(str(ASSETS / name))
        iw, ih = img.getSize()
        sc = min(box_w / iw, box_h / ih)
        w, h = iw * sc, ih * sc
        x0, t0 = 15 + (180 - w) / 2, top + (box_h - h) / 2
        self.c.drawImage(str(ASSETS / name), x0 * mm, y(t0 + h), width=w * mm, height=h * mm)
        self._note(top + note, "* 측정 위치 참고용 그림이며 실제 형상·비율과 다름",
                   "*Reference diagram for measurement positions, not actual shape or scale")
        return x0, t0, w, h

    def axis_circle(self, cx_mm, cy_mm, r_out, r_in):
        """연한 선의 파이프 끝면 단면 (태승)."""
        c, g = self.c, HexColor("#9a9a9a")
        cx, cy, Ro, Ri = cx_mm * mm, y(cy_mm), r_out * mm, r_in * mm
        c.saveState()
        c.setStrokeColor(g)
        c.saveState()
        p = c.beginPath()
        p.circle(cx, cy, Ro)
        c.clipPath(p, stroke=0)
        c.setLineWidth(0.25)
        s = cx - 3 * Ro
        while s < cx + Ro:
            c.line(s, cy - Ro, s + 2 * Ro, cy + Ro)
            s += 1.2 * mm
        c.restoreState()
        c.setFillColor(WHITE)
        c.circle(cx, cy, Ri, stroke=0, fill=1)
        c.setFillColor(g)
        c.setLineWidth(0.35)
        c.circle(cx, cy, Ro)
        c.circle(cx, cy, Ri)
        c.setDash(2, 1.5)
        c.line((cx_mm - r_out - 3) * mm, cy, (cx_mm + r_out + 3) * mm, cy)
        c.line(cx, y(cy_mm + r_out + 3), cx, y(cy_mm - r_out - 3))
        c.setDash()
        c.setFont("KR", 7)
        c.drawString((cx_mm + r_out + 3.5) * mm, cy - 2, "X")
        c.drawCentredString(cx, y(cy_mm - r_out - 3) + 1.5, "Y")
        c.restoreState()

    # ---------------------------------------------------------------- 머리글
    def header(self):
        c, client = self.c, KINDS[self.kind]["client"]
        c.drawImage(str(ASSETS / "logo.png"), 15 * mm, y(26.5), width=62 * mm, height=62 * mm * 583 / 2560)
        for i, s in enumerate(("경기도 시흥시 공단2대로 139번길 28", "Tel: 031-497-0898", "Fax: 031-497-0897",
                               "Mobile: 010-7226-0898", "Email: hello@shhone.com")):
            self.text(125, 13 + i * 4.2, s, 8.5)
        self.text(125, 40, "대표 송세정", 9)
        c.drawImage(str(STAMP), 150 * mm, y(52), width=17 * mm, height=18 * mm)
        self.text(15, 60, "호닝 검사 보고서", 20, True)
        self.text(15, 71, "수신 :", 10, True)
        self.hline(27, 85, 72, 0.5)
        if client:
            self.text(30, 71, client, 11, True)
        self.field("client", (28, 64.6, 57, 7), "수신", "client", "head", border=False, fixed=client, size=11,
                   align="l", base=71, pad=2)
        for i, (lab, pre) in enumerate((("입고일자", "in"), ("검사일자", "insp"))[self.one_date:]):
            t = 84 + i * 6.5
            self.text(15, t, lab + " :", 10, True)
            for part, unit, ux, x0, x1, fx, fr in (("y", "년", 47, 36, 45, 35.5, 46), ("m", "월", 59, 52, 57, 51, 58),
                                                   ("d", "일", 71, 64, 69, 63, 70)):
                self.text(ux, t, unit, 10, True)
                fid = f"{pre}_{part}"
                if not self.val(fid):
                    self.hline(x0, x1, t + 1, 0.4)
                self.field(fid, (fx, t - 4.6, fr - fx, 5.4), f"{lab} {unit}", "date", "head", border=False,
                           align="r", base=t, pad=0)

    def item_line(self):
        """품명 밑줄 칸 — 수신과 같은 줄 오른쪽 (품목 표가 없는 AM·ACM)."""
        self.text(95, 71, "품명 :", 10, True)
        self.hline(107, 195, 72, 0.5)
        self.field("item", (108, 64.6, 87, 7), "품명", "text", "head", border=False, size=11, align="l", base=71,
                   pad=2)

    def item_table(self, top):
        item = KINDS[self.kind]["item"]
        self.text(15, top - 6, "귀사 제품의 호닝 작업 결과에 대해 아래와 같이 보고 합니다.", 10, True)
        for x0, w, lab, fid in ((15, 45, "품명", "item"), (60, 45, "규격", "spec"), (105, 15, "수량", "qty"),
                                (120, 75, "비고", "note")):
            self.rect(x0, top, w, 10)
            self.rect(x0, top + 10, w, 14)
            self.text(x0 + 3, top + 6.5, lab, 10, True)
            fixed = item if fid == "item" else ""
            self.field(fid, (x0, top + 10, w, 14), lab, {"qty": "qty", "spec": "spec"}.get(fid, "text"), "head",
                       fixed=fixed, align="c" if fid == "qty" else "l", base=top + 18,
                       color=red if fid == "spec" else black, pad=1 if fid == "qty" else 3,
                       lines=1 if fid == "qty" else 3)
        if item:
            self.text(18, top + 18, item, 10, True)

    # ---------------------------------------------------------------- 측정표
    def segments(self, x, base, size, parts, color=red):
        """글자 조각을 이어 그림. parts = (글자, 칸 정보 또는 None). 칸 = (id, 이름, 종류) — 그 글자 폭이 입력 자리.
        제출용에서 값이 있는 칸 바로 앞 '+' 는 안 그림 (값에 부호가 들어 있음)."""
        for i, (s, f) in enumerate(parts):
            w = self.width(s, size)
            nxt = parts[i + 1][1] if i + 1 < len(parts) else None
            signed = s == "+" and nxt and self.val(nxt[0])
            if s.strip() and not signed:
                self.text(x, base, s, size, True, color)
            if f:
                lead = self.width("+", size) if i and parts[i - 1][0] == "+" else 0.0
                self.field(f[0], (x, base - 4.4, w, 5.2), f[1], f[2], "hint", border=False, size=size, base=base,
                           color=color, pad=0, lead=lead)
            x += w

    def cell_hint(self, x0, w, top, rh, lab, parts):
        hint = "".join(s for s, _ in parts)
        lw, hw, base = self.width(lab, 10), self.width(hint, 9), top + rh / 2 + 1.3
        sx = x0 + (w - lw - hw - 2) / 2
        self.text(sx, base, lab, 10, True)
        self.segments(sx + lw + 2, base, 9, parts)

    def label(self, x, top, w, h, s, size=10, dy=1.3):
        self.rect(x, top, w, h)
        self.text(x + w / 2, top + h / 2 + dy, s, size, True, align="c")

    def cell(self, fid, x, top, w, h, label, typ, **kw):
        self.rect(x, top, w, h)
        self.field(fid, (x, top, w, h), label, typ, **kw)

    def table_A(self, top, rh=10):
        cols = ((50, 45, "A"), (95, 45, "B"), (140, 55, "C"))
        self.label(15, top, 35, rh, "측정부위")
        for x0, w, lab in cols:
            self.label(x0, top, w, rh, lab)
        for ri, ax in enumerate("XY"):
            t = top + rh * (ri + 1)
            self.label(15, t, 35, rh, ax)
            for x0, w, lab in cols:
                self.cell(f"{ax}_{lab}", x0, t, w, rh, f"{lab}-{ax}", "num")
        t = top + rh * 3 + 7
        self.label(15, t, 35, rh, "조도")
        self.cell("ra", 50, t, 40, rh, "조도", "ra", align="l", pad=3)
        self.label(100, t, 40, rh, "해칭 각도")
        self.cell("ang", 140, t, 55, rh, "해칭 각도", "angle", align="l", pad=3)

    def hints(self, deg_gap):
        """괄호 안 빈칸 (공차, 조도 앞·뒤, 각도)."""
        wide, gap = " " * 16, " " * 8
        if self.one_date:
            wide, gap, deg_gap = " " * 22, " " * 11, 12
        return ([("(Ø", None), (wide, ("tol_hint", "공차 힌트", "tol")), (")", None)],
                [("(Ra", None), (gap, ("ra_lo", "조도 힌트 하한", "limit")), ("~", None),
                 (gap, ("ra_hi", "조도 힌트 상한", "limit")), (")", None)],
                [("(", None), (" " * deg_gap, ("ang_hint", "각도 힌트", "angle")), ("°)", None)])

    def row_no(self, i):
        return self.val(f"no{i}") or str(i)

    def table_P(self, top, rh=10):
        cols = ((30, 60, "공차", "tol", "num"), (90, 60, "조도", "ra", "ra"), (150, 45, "각도", "ang", "angle"))
        self.label(15, top, 15, rh, "No.")
        for (x0, w, lab, _, _), parts in zip(cols, self.hints(8)):
            self.rect(x0, top, w, rh)
            self.cell_hint(x0, w, top, rh, lab, parts)
        for i in range(1, ROWS["P"] + 1):
            t = top + rh * i
            self.label(15, t, 15, rh, self.row_no(i))
            for x0, w, lab, key, typ in cols:
                self.cell(f"r{i}_{key}", x0, t, w, rh, f"{lab} {i}행", typ)

    def table_H(self, top, rh=9):
        hh = 8
        tol, ra, ang = self.hints(7)
        self.label(15, top, 14, hh * 2, "No.")
        self.rect(29, top, 58, hh * 2)
        self.cell_hint(29, 58, top, hh * 2, "공차", tol)
        self.rect(159, top, 36, hh * 2)
        self.cell_hint(159, 36, top, hh * 2, "각도", ang)
        self.rect(87, top, 72, hh * 2)
        self.rect(87, top, 72, hh)
        self.cell_hint(87, 72, top, hh, "조도", ra)
        for k in range(3):
            self.label(87 + 24 * k, top + hh, 24, hh, str(k + 1), 9)
        t = top + hh * 2
        for i in range(1, ROWS["H"] + 1):
            self.label(15, t, 14, rh, self.row_no(i))
            self.cell(f"r{i}_tol", 29, t, 58, rh, f"공차 {i}행", "num")
            for k in range(3):
                self.cell(f"r{i}_ra{k + 1}", 87 + 24 * k, t, 24, rh, f"조도 {i}-{k + 1}", "ra")
            self.cell(f"r{i}_ang", 159, t, 36, rh, f"각도 {i}행", "angle")
            t += rh
        self.text(15, t + 5, "* 조도는 측정 구간 안에서 3곳 (1·2·3) 측정값", 7.5, color=GRAY)

    def table_MC(self, top, rh=10):
        cols = tuple((55 + 35 * i, 35, lab) for i, lab in enumerate("ABCD"))
        self.rect(15, top, 40, rh)
        for x0, w, lab in cols:
            self.label(x0, top, w, rh, lab)
        self.c.setLineWidth(0.4)
        self.c.line(15 * mm, y(top), 55 * mm, y(top + rh))
        self.text(53, top + 3.8, "측정부위", 8, True, align="r")
        self.text(17, top + rh - 1.5, "Axis", 8, True)
        for ri, ax in enumerate("XY"):
            t = top + rh * (ri + 1)
            self.rect(15, t, 40, rh)
            self.text(18, t + rh / 2 + 1.3, ax + "축", 10, True)
            for x0, w, lab in cols:
                self.cell(f"{ax}_{lab}", x0, t, w, rh, f"{lab}-{ax}", "dev")
        self.text(15, top + rh * 3 + 7, "(측정결과는 요구 치수 기준의 ± 공차를 mm로 나타냄)", 9, True)

    def tolerance_T(self, base):
        self.text(15, base, "Tolerance :", 10, True)
        b6 = "_" * 6
        if plus_printed(self.kind, self.version):
            lo_hi = [("+", None), (b6, ("tol_lo", "공차 하한", "signed")), (" ~ ", None),
                     ("+", None), (b6, ("tol_hi", "공차 상한", "signed"))]
        else:                                # 부호까지 손으로 — 그만큼 넓게
            lo_hi = [("_" * 8, ("tol_lo", "공차 하한", "signed")), (" ~ ", None),
                     ("_" * 8, ("tol_hi", "공차 상한", "signed"))]
        self.segments(38, base, 9.5, [
            ("Ø ", None), ("_" * 8, ("tol_base", "공차 기준값", "base")), ("  ", None),
            *lo_hi, ("   /   Ra ", None),
            (b6, ("ra_lo", "조도 하한", "limit")), (" ~ ", None), (b6, ("ra_hi", "조도 상한", "limit")),
            ("   /   각도 ", None), (b6, ("ang_hint", "각도 힌트", "angle"))])

    def table_T(self, top, rh=6.2):
        hh = 8
        cols = ((41, 42, "A"), (83, 42, "B"), (125, 42, "C"))
        self.rect(15, top, 14, hh)
        self.rect(29, top, 12, hh)
        for x0, w, lab in (*cols, (167, 28, "Ra")):
            self.label(x0, top, w, hh, lab)
        self.c.setLineWidth(0.4)
        self.c.line(15 * mm, y(top), 41 * mm, y(top + hh))
        self.text(40, top + 3.2, "Position", 6.5, True, align="r")
        self.text(16, top + hh - 1.2, "TAG#  AXIS", 6, True)
        t = top + hh
        for i in range(1, ROWS["T"] + 1):
            self.cell(f"r{i}_tag", 15, t, 14, rh * 2, f"TAG {i}째", "tag")
            for j, ax in enumerate("XY"):
                ty = t + rh * j
                self.label(29, ty, 12, rh, ax, 8.5, 1.1)
                for x0, w, lab in cols:
                    self.cell(f"r{i}_{ax}_{lab}", x0, ty, w, rh, f"#{i} {lab}-{ax}", "dev", size=9)
            self.cell(f"r{i}_ra", 167, t, 28, rh * 2, f"Ra #{i}", "ra")
            t += rh * 2
        self.text(15, t + 4, "* Y축은 임의 선정된 X축의 상대적 위치", 7, color=GRAY)

    # ---------------------------------------------------------------- 바닥글
    def footer(self):
        import qrcode

        fid, left = f"{self.kind}-{self.version}", self.kind in TAG_FORMS
        q = qrcode.QRCode(box_size=4, border=0)
        q.add_data(self.meta if self.filled else QR_PREFIX + fid)
        q.make()
        top = 95 - self.up if left else 270          # 태승: 그림 띠 오른쪽
        self.qr = [181, top, 14, 14]
        self.c.drawImage(ImageReader(q.make_image().convert("RGB")), 181 * mm, y(top + 14), width=14 * mm,
                         height=14 * mm)
        if self.filled and left:
            self.text(15, 292, f"Report No. {self.report_no}  ·  QR: 보고서 식별·조회용", 7, color=GRAY)
        elif self.filled:
            self.text(178, 277, "Report No.", 6.5, color=GRAY, align="r")
            self.text(178, 281, self.report_no, 8, True, align="r")
            self.text(178, 284.5, "QR: 보고서 식별·조회용", 6, color=GRAY, align="r")
        elif left:
            self.text(15, 292, f"양식 {fid} · 현장 기록용 — 숫자는 칸 안에 또박또박, 해당 없음은 N/A", 7, color=GRAY)
        else:
            self.text(178, 279, f"양식 {fid} · 현장 기록용", 7.5, True, align="r")
            self.text(178, 283.5, "숫자는 칸 안에 또박또박, 해당 없음은 N/A", 6.5, color=GRAY, align="r")
        if not self.filled:
            for x0, t0 in MARKS:
                self.c.rect(x0 * mm, y(t0 + MARK), MARK * mm, MARK * mm, stroke=0, fill=1)

    def draw(self) -> "Form":
        kind, image, up = self.kind, KINDS[self.kind].get("image"), self.up
        self.header()
        if kind in TAG_FORMS:
            if kind in BASIC_TAG:
                self.item_line()
                self.small_diagram(95 - up, 37, 42, closed=kind in CLOSED)
            else:
                x0, t0, w, h = self.image(95 - up, image, 140, 40, 42)
                # 도면 픽셀 측정값(647px 높이 기준): 외경 134~445, 내경 146~432, 중심선 289
                r_out, r_in = h * (445 - 134) / 647 / 2, h * (432 - 146) / 647 / 2
                self.axis_circle(x0 + w + 4 + r_out + 3, t0 + h * 289 / 647, r_out, r_in)
            self.tolerance_T(147 - up)
            self.table_T(152 - up)
        else:
            self.item_table(111 - up)
            if image is None:
                self.diagram(140 - up, closed=kind in CLOSED)
            elif kind == "H":
                cut = 0 if self.version in (DRAFT, "v1") else 4
                self.image(140 - up, image, 150, 50 - cut, 55 - cut)
                self.table_H(204 - cut - up)
            else:
                self.image(140 - up, image)
            if kind != "H":
                {"A": self.table_A, "AC": self.table_A, "P": self.table_P, "M": self.table_MC,
                 "C": self.table_MC}[kind](222 - up)
        self.footer()
        self.c.showPage()
        return self


def wrap(s: str, size: float, room: float) -> list[str]:
    out: list[str] = []
    for para in s.split("\n"):
        cur = ""
        for word in para.split(" "):
            t = f"{cur} {word}".strip()
            if cur and _width(t, size) > room:
                out.append(cur)
                cur = word
            else:
                cur = t
        out.append(cur)
    return out


# ---------------------------------------------------------------- 파일로
def blank_pdf(path, kinds, copies: int = 1, version: str | None = None) -> Path:
    """현장용 빈 양식. kinds = 종류 하나 또는 목록. version 을 안 주면 종류마다 마지막 버전.
    invariant: 만든 시각·ID 를 안 넣어 같은 양식이면 파일 내용도 같음 (blanks.save 가 비교)."""
    _fonts()
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(path), pagesize=A4, invariant=1)
    c.setTitle("호닝 검사 보고서 (현장용)")
    for kind in [kinds] if isinstance(kinds, str) else kinds:
        for _ in range(copies):
            Form(c, kind, version=version).draw()
    c.save()
    return path


def filled_pdf(path, kind: str, pages: list[dict], report_no: str, meta: str) -> Path:
    """제출용. pages = 장마다 {칸ID: 글자}."""
    _fonts()
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(path), pagesize=A4)
    c.setTitle(f"호닝 검사 보고서 {report_no}")
    for data in pages:
        Form(c, kind, data, report_no, meta).draw()
    c.save()
    return path


def build_layout(kind: str, version: str | None = None) -> dict:
    """양식을 그려 보고 칸 위치를 뽑음 (mm, 왼쪽 위 기준 [x, 위, 폭, 높이])."""
    _fonts()
    f = Form(canvas.Canvas(BytesIO(), pagesize=A4), kind, version=version).draw()
    return {"kind": kind, "version": f.version, "title": KINDS[kind]["title"], "page_mm": [210, 297],
            "marks": [[x, t, MARK, MARK] for x, t in MARKS], "qr": f.qr, "fields": f.fields}


def layout_name(kind: str, version: str) -> str:
    return f"{kind}.json" if version == "v1" else f"{kind}-{version}.json"


def load_layout(kind: str, version: str | None = None) -> dict:
    """그 버전의 칸 위치 (안 주면 마지막 버전). 모르는 버전이면 KeyError."""
    version = version or versions(kind)[-1]
    if version not in readable(kind):
        raise KeyError(f"양식 {kind}-{version} 칸 위치 없음 (아는 버전 {', '.join(versions(kind))})")
    src = SAME_LAYOUT.get((kind, version), (kind, version))
    lay = json.loads((LAYOUTS / layout_name(*src)).read_text(encoding="utf-8"))
    if src != (kind, version):
        lay.update(kind=kind, version=version, title=KINDS[kind]["title"])
        lay["fields"]["client"]["fixed"] = KINDS[kind]["client"]
    return lay


def write_layouts(folder: Path = LAYOUTS) -> dict[str, int]:
    folder.mkdir(parents=True, exist_ok=True)
    out = {}
    for kind, version in ((k, v) for k in KINDS for v in readable(k) if (k, v) not in SAME_LAYOUT):
        lay = build_layout(kind, version)
        body = ",\n".join(f"  {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)}" for k, v in lay["fields"].items())
        head = {k: v for k, v in lay.items() if k != "fields"}
        text = json.dumps(head, ensure_ascii=False)[:-1] + ',\n "fields": {\n' + body + "\n }}\n"
        (folder / layout_name(kind, version)).write_text(text, encoding="utf-8", newline="\n")
        out[f"{kind}-{version}"] = len(lay["fields"])
    return out


if __name__ == "__main__":
    print(write_layouts())
