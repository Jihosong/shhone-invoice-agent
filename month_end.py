"""호닝파이프 월말 결산 — 시트 Q1 체크 → 거래처별 거래명세표 (Apps Script processTransactionData 대체).

트리거 (agent.py run 바퀴마다, MonthEndWatch.tick):
  호닝파이프 시트의 감시 탭(당월)과 직전 달 탭('N월')의 Q1:X1 을 한 번에 읽는다 (Sheets 읽기 1회).
  Q1 이 TRUE 면 그 탭의 달로 결산을 만들고 Q1 을 FALSE 로. 다시 체크하면 다시 만듦(파일 덮어쓰기).
  W1 = 한국하이드로릭 차감액(숫자, -200000 — 양수로 적어도 빼는 금액으로 봄), X1 = 항목명(비면 pipe_rules 기본 문구).
  결산 날짜 = 그 달 말일. 탭의 달: 'N월' 탭은 N, '당월' 탭은 행 날짜에 가장 많은 달 (없으면 오늘 달).

행 처리 (build): 그 탭의 모든 품목 행 (규격·길이·갯수 중 하나라도 있는 행). 날짜·거래처 빈 칸은 위 줄 것.
  거래처: config/pipe_rules.yaml month_end 거래처(이름·별칭·정식명)와 pipe_rules.match_name — 공백 무시, 이름 뒤
  날짜·메모 무시, 1글자 차이 허용(그 줄은 표 왼쪽에 작은 '·'). 그 밖은 '이외 거래처'.
  단가 = S열(사람이 적은 값 우선), 비면 pipe_rules.quote 로 계산 + '(계산)' 표시.
  길이 숫자 아님('1본')·H.P/소관 판정 불가·갯수 불명·단가 못 정함 → '확인 필요' (합계 제외, 빨간 글자).

출력 (issue.handoff_dir\\월말\\YYYY-MM\\, 덮어쓰기):
  form 거래처(영성기공·대성특수철강·한국하이드로릭): A4 한 장 거래명세표 PDF + 같은 내용 xlsx. 줄 수에 따라 글자·줄 높이
    자동 축소(최소 6pt). 한국하이드로릭은 합계 아래 'H.P/소관 : 합계' / '<항목명> : 차감액' / 공급가액(차감 후) / VAT.
  gyeongri 거래처(삼화연마): 말일자 명세표 1장을 경리나라 엑셀일괄등록 파일로 → 기존 web 모드 업로드·인쇄 흐름
    (issuer/web_mode.handle_new_file) → 명세표번호(U)·상태(명세표발행완료(AI)/인쇄완료) 기록. 같은 달 말일자 삼화연마
    명세표가 경리나라 목록에 이미 있으면 올리지 않고 경고 (사람이 경리나라에서 정리한 뒤 Q1 다시 체크).
    확인 필요 행이 있으면 올리지 않음 (빠진 채 등록되지 않게 — 시트를 고친 뒤 다시 체크).
  이외 거래처: 확인용 목록 PDF (보통 글자 10pt, 한 장 맞춤 없이 필요한 만큼 여러 쪽). 끝나면 거래처별 줄 수·합계·확인 필요 수를 로그·_요약.txt 에 + 문자 1통.
"""
from __future__ import annotations

import calendar
import io
import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from loguru import logger

import pipe_rules

ROOT = Path(__file__).parent
FONT_REGULAR = Path(r"C:\Windows\Fonts\malgun.ttf")
FONT_BOLD = Path(r"C:\Windows\Fonts\malgunbd.ttf")
OTHERS = "이외 거래처"
DITTO = '"'
CALC_MARK = "(계산)"
FUZZY_DOT = "·"
TRIGGER_RANGE = "Q1:X1"      # Q1 체크박스 … W1 차감액, X1 항목명
RED = (0.85, 0.0, 0.0)


# ---------------------------------------------------------------- 자료 구조
@dataclass
class Item:
    rownum: int
    row_id: str
    row: list
    day: date | None
    date_text: str
    client_text: str
    client: str | None          # month_end 거래처 이름 (None = 이외)
    fuzzy: bool = False
    kind: str = ""              # 'H.P.' / '소관' / '' (판정 불가)
    size: str = ""
    length_text: str = ""
    length: Decimal | None = None
    qty_text: str = ""
    qty: int | None = None
    price_text: str = ""
    price: int | None = None
    computed: bool = False
    basis: str = ""
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    @property
    def supply(self) -> int:
        return (self.price or 0) * (self.qty or 0)

    @property
    def tax(self) -> int:
        return self.supply // 10

    @property
    def length_disp(self) -> str:
        from pricer import _num
        return _num(str(self.length)) if self.length is not None else self.length_text


@dataclass
class ClientResult:
    name: str
    spec: dict
    items: list[Item] = field(default_factory=list)
    problems: list[Item] = field(default_factory=list)
    deduction: int = 0
    deduction_label: str = ""

    @property
    def supply(self) -> int:
        return sum(i.supply for i in self.items)

    @property
    def tax(self) -> int:
        return sum(i.tax for i in self.items)

    @property
    def supply_after(self) -> int:
        return self.supply + self.deduction

    @property
    def vat(self) -> int:
        """차감이 있으면 차감 뒤 공급가액의 10%, 없으면 줄 세액 합."""
        return self.supply_after // 10 if self.deduction else self.tax

    @property
    def total(self) -> int:
        return self.supply_after + self.vat

    @property
    def title(self) -> str:
        return self.spec.get("official") or self.name


@dataclass
class Settlement:
    tab: str
    year: int
    month: int
    clients: dict[str, ClientResult]
    others: ClientResult
    fuzzy: int = 0

    @property
    def day(self) -> date:
        return date(self.year, self.month, calendar.monthrange(self.year, self.month)[1])

    @property
    def ym(self) -> str:
        return f"{self.year:04d}-{self.month:02d}"


# ---------------------------------------------------------------- 탭·트리거
def tab_month(title: str, values: list[list[str]], cols: dict, today: date) -> tuple[int, int]:
    """탭의 (연, 월). 'N월' → N (오늘보다 6개월 넘게 뒤면 작년). 그 밖(당월) → 행 날짜에 가장 많은 달, 없으면 오늘."""
    from issuer.excel_upload import LineError, block_date
    from issuer.excel_upload import tab_month as name_month

    m = name_month(title or "")
    if m:
        y = today.year - 1 if m - today.month > 6 else today.year + (1 if today.month - m > 6 else 0)
        return y, m
    seen = Counter()
    for row in values[1:]:
        cell = (row[cols["date"] - 1] if len(row) >= cols["date"] else "").strip()
        if not cell:
            continue
        try:
            d = block_date(cell, "", today)
        except LineError:
            continue
        seen[(d.year, d.month)] += 1
    return seen.most_common(1)[0][0] if seen else (today.year, today.month)


def is_true(v) -> bool:
    return v is True or str(v).strip().upper() == "TRUE"


def parse_deduction(v) -> int:
    """W1 차감액 → 음수 원 (비었거나 숫자가 아니면 0). 양수로 적어도 빼는 금액."""
    if v is None or isinstance(v, bool):
        return 0
    s = re.sub(r"[,\s원₩]", "", str(v))
    try:
        d = Decimal(s)
    except Exception:  # noqa: BLE001
        return 0
    return -abs(int(d))


# ---------------------------------------------------------------- 행 처리
def client_names(rules: dict) -> dict[str, str]:
    out = {}
    for c in (rules.get("month_end") or {}).get("clients") or []:
        for n in [c.get("name"), c.get("official"), *(c.get("aliases") or [])]:
            if n:
                out[str(n)] = str(c["name"])
    return out


def client_specs(rules: dict) -> dict[str, dict]:
    return {str(c["name"]): c for c in (rules.get("month_end") or {}).get("clients") or []}


def _parse_price(text: str) -> int | None:
    s = re.sub(r"[,\s원₩]", "", text or "")
    return int(s) if re.fullmatch(r"\d+", s) and int(s) > 0 else None


def build(values: list[list[str]], tab: str, cols: dict, rules: dict, tables, today: date | None = None,
          trigger_row: list | None = None, data_start_row: int = 2) -> Settlement:
    """탭 값(get_all_values) → Settlement. tables(탭) → {규격: PriceEntry}. trigger_row = Q1:X1 값 (W1·X1 차감)."""
    from issuer.excel_upload import LineError, block_date
    from pricer import SOGWAN, QuoteError, parse_length, parse_pipe_type, parse_qty

    today = today or date.today()
    year, month = tab_month(tab, values, cols, today)
    names = client_names(rules)
    specs = client_specs(rules)
    res = {n: ClientResult(n, s) for n, s in specs.items()}
    others = ClientResult(OTHERS, {})
    width = max(cols.values())
    item_cols = ("size", "length", "qty")
    last_date, last_client = "", ""
    fuzzy = 0

    def cell(row, name):
        return str(row[cols[name] - 1]).strip() if name in cols and len(row) >= cols[name] else ""

    for idx in range(data_start_row - 1, len(values)):
        row = list(values[idx]) + [""] * (width - len(values[idx]))
        dtext, ctext = cell(row, "date"), cell(row, "client")
        if dtext:
            last_date = dtext
        if ctext:
            last_client = ctext
        if not any(cell(row, c) for c in item_cols):
            continue   # 메모 행
        dtext, ctext = dtext or last_date, ctext or last_client
        key, fz = pipe_rules.match_name(ctext, names)
        try:
            day = block_date(dtext, "", today) if dtext else None
        except LineError:
            day = None
        it = Item(idx + 1, cell(row, "row_id"), row, day, dtext, ctext, key, fz)
        fuzzy += fz
        try:
            it.kind = "소관" if parse_pipe_type(cell(row, "pipe_type")) == SOGWAN else "H.P."
        except QuoteError:
            it.problems.append(f"H.P./소관 판정 불가({cell(row, 'pipe_type') or '빈칸'})")
        it.size = cell(row, "size")
        it.length_text = cell(row, "length")
        try:
            it.length = parse_length(it.length_text)
        except QuoteError:
            it.problems.append(f"길이 숫자 아님({it.length_text or '빈칸'})")
        it.qty_text = cell(row, "qty")
        try:
            it.qty = parse_qty(it.qty_text)
        except QuoteError:
            it.problems.append(f"갯수 확인({it.qty_text or '빈칸'})")
        it.price_text = cell(row, "unit_price")
        if it.price_text:
            it.price = _parse_price(it.price_text)
            if it.price is None:
                it.problems.append(f"단가 칸 형식({it.price_text})")
        elif it.kind and it.length is not None:
            try:
                q = pipe_rules.quote(rules, tables, key or ctext, it.size, it.length_text, None, it.kind)
                it.price, it.computed, it.basis = q.price, True, q.basis
            except QuoteError as e:
                it.problems.append(f"단가 못 정함: {e}")
        else:
            it.problems.append("단가 못 정함")
        target = res[key] if key else others
        (target.items if it.ok else target.problems).append(it)

    me = rules.get("month_end") or {}
    trig = list(trigger_row or []) + [None] * 8
    w1, x1 = trig[6], trig[7]   # Q1:X1 → Q=0 R S T U V, W=6(차감액), X=7(항목명)
    for r in res.values():
        if r.spec.get("deduction"):
            r.deduction = parse_deduction(w1)
            r.deduction_label = str(x1 or "").strip() or me.get("deduction_label") or "차감"
    return Settlement(tab, year, month, res, others, fuzzy)


# ---------------------------------------------------------------- PDF
class Fonts:
    def __init__(self, regular: Path = FONT_REGULAR, bold: Path = FONT_BOLD):
        import pymupdf
        self.paths = {False: regular, True: bold}
        self.font = {b: pymupdf.Font(fontfile=str(p)) for b, p in self.paths.items()}

    def width(self, text: str, size: float, bold: bool = False) -> float:
        return self.font[bold].text_length(text or "", fontsize=size)

    def fit(self, text: str, size: float, maxw: float, bold: bool = False, floor: float = 4.5) -> float:
        """maxw 안에 들도록 줄인 글자 크기."""
        while size > floor and self.width(text, size, bold) > maxw:
            size -= 0.25
        return size


def _won(n: int) -> str:
    return f"{n:,}" if n >= 0 else f"-{-n:,}"


def _md(d: date | None, text: str) -> str:
    return f"{d.month}/{d.day}" if d else text


def stamp_png(path: Path) -> bytes | None:
    """흰 바탕을 투명으로 (글자 위에 겹쳐 찍도록)."""
    try:
        from PIL import Image, ImageChops
        im = Image.open(path).convert("RGB")
        r, g, b = im.split()
        alpha = ImageChops.invert(ImageChops.darker(ImageChops.darker(r, g), b))
        alpha = alpha.point(lambda v: 0 if v < 40 else min(255, int(v * 1.6)))
        im.putalpha(alpha)
        buf = io.BytesIO()
        im.save(buf, "PNG")
        return buf.getvalue()
    except Exception as e:  # noqa: BLE001
        logger.warning("도장 이미지 읽기 실패 {}: {}", path, e)
        return None


class Canvas:
    """pymupdf 쪽 하나에 글자·선 (좌표 pt, 위가 0)."""

    def __init__(self, page, fonts: Fonts):
        self.page, self.fonts = page, fonts
        page.insert_font(fontname="mer", fontfile=str(fonts.paths[False]))
        page.insert_font(fontname="meb", fontfile=str(fonts.paths[True]))

    def text(self, x, y, s, size, bold=False, color=(0, 0, 0), align="left", maxw=None):
        s = str(s or "")
        if not s:
            return
        if maxw:
            size = self.fonts.fit(s, size, maxw, bold)
        w = self.fonts.width(s, size, bold)
        if align == "right":
            x -= w
        elif align == "center":
            x -= w / 2
        self.page.insert_text((x, y), s, fontname="meb" if bold else "mer", fontsize=size, color=color)

    def line(self, x0, y0, x1, y1, w=0.5, color=(0, 0, 0)):
        self.page.draw_line((x0, y0), (x1, y1), color=color, width=w)

    def rect(self, x0, y0, x1, y1, w=0.6, fill=None):
        import pymupdf
        self.page.draw_rect(pymupdf.Rect(x0, y0, x1, y1), color=(0, 0, 0), width=w, fill=fill)


A4 = (595.28, 841.89)
MARGIN = 28.0
BLUE = (0.2, 0.33, 0.68)
GRID = (0.72, 0.72, 0.72)
# 샘플 거래명세표(data/samples/*_거래명세표_202611.pdf)와 같은 열·머리글·정렬
TABLE_HEAD = ["날짜", "회사", "H.P/소관", "규격 (I.D/O.D)", "길이 (mm)", "갯수", "단가", "공급가액", "세액"]
TABLE_W = [56, 66, 54, 56, 54, 56, 54, 52, 52]
TABLE_ALIGN = ["right", "left", "left", "left", "right", "left", "right", "right", "right"]
MIN_PT, MAX_PT = 6.0, 9.0
FOOT_PT = 13.0       # 아래 '공급가액: …  VAT : …'


def _mdy(d: date | None, text: str) -> str:
    """샘플 표기 '11/1/2026'."""
    return f"{d.month}/{d.day}/{d.year}" if d else text


def table_rows(res: ClientResult) -> list[dict]:
    """표 줄 (같은 날짜는 ")."""
    out, prev = [], None
    for it in res.items:
        d = _mdy(it.day, it.date_text)
        out.append({"cells": [DITTO if d == prev else d, res.name, it.kind, it.size, it.length_disp,
                              f"{it.qty:,}개", _won(it.price), _won(it.supply), _won(it.tax)],
                    "dot": it.fuzzy, "calc": it.computed, "ditto": d == prev})
        prev = d
    return out


def problem_lines(res: ClientResult) -> list[str]:
    return [f"{it.rownum}행  {_md(it.day, it.date_text)}  {it.client_text}  {it.kind or '?'}  {it.size}  "
            f"{it.length_text}  {it.qty_text}  {it.price_text or '-'}  — {', '.join(it.problems)}"
            for it in res.problems]


def _extra_lines(res: ClientResult) -> list[tuple[str, int]]:
    """합계 아래 줄들 (차감 있는 거래처)."""
    if not res.deduction:
        return []
    return [("H.P/소관", res.supply), (res.deduction_label, res.deduction),
            ("공급가액", res.supply_after), ("VAT", res.vat)]


def footer_height(res: ClientResult) -> float:
    """표 아래 칸 높이: 차감 없으면 '공급가액 · VAT' 한 줄, 있으면 H.P/소관·차감·공급가액/VAT·합계 상자."""
    return FOOT_PT * 2.0 if not res.deduction else FOOT_PT * 1.6 * 4 + 6


def layout_size(n_rows: int, n_extra: int, n_problem: int, avail: float) -> tuple[float, float]:
    """(글자 pt, 줄 높이) — 큰 것부터 줄여 avail 안에. 최소 6pt에서도 넘치면 줄 높이를 더 줄여 한 장에.
    줄 수 = 머리 1 + 품목 + 빈 줄 1 + 합계 1 (+ 확인 필요 제목·줄). n_extra 는 예전 호출 호환(안 씀)."""
    fixed = n_rows + 3
    pt = MAX_PT
    while True:
        for k in (1.95, 1.75, 1.6, 1.45, 1.3):
            rh = pt * k
            need = rh * fixed + (rh * (n_problem + 1.5) if n_problem else 0)
            if need <= avail:
                return pt, rh
        if pt <= MIN_PT:
            break
        pt = max(MIN_PT, pt - 0.5)
    n = fixed + (n_problem + 1.5 if n_problem else 0)
    return MIN_PT, avail / n


def render_form(res: ClientResult, st: Settlement, supplier: dict, path: Path, fonts: Fonts | None = None,
                stamp: Path | None = None) -> dict:
    """거래명세표 A4 한 장 (샘플 양식). → {'pt': 표 글자 크기, 'rows': 표 줄 수, 'pages': 1, 'bottom': 마지막 y}."""
    import pymupdf
    fonts = fonts or Fonts()
    doc = pymupdf.open()
    page = doc.new_page(width=A4[0], height=A4[1])
    cv = Canvas(page, fonts)
    W = A4[0] - 2 * MARGIN
    x0 = MARGIN
    sp = res.spec
    cv.text(A4[0] / 2, 42, "거래명세표", 20, align="center")
    if res.problems:
        cv.text(x0, 24, f"확인 필요 {len(res.problems)}건", 12, bold=True, color=RED)
    # ---- 좌측: 거래처 (샘플: 일자·등록번호 / 거래처 / 주소 / 전화·팩스 / 합계금액 상자)
    lx, lw = x0 + 4, 258.0
    lab, val = 7.5, 9.0

    def kv(x, y, k, v, w):
        cv.text(x, y, k, lab, color=BLUE)
        cv.text(x + 44, y, ":", lab, color=BLUE)
        cv.text(x + 50, y, v, val, maxw=w - 52)
    kv(lx, 64, "일      자", st.day.isoformat(), 110)
    kv(lx + 118, 64, "등록번호", sp.get("reg_no", ""), lw - 118)
    kv(lx, 80, "거  래  처", sp.get("official") or res.name, 150)
    if sp.get("ceo"):
        kv(lx + 158, 80, "성      명", sp["ceo"], lw - 158)
    kv(lx, 96, "주      소", sp.get("address", ""), lw)
    kv(lx, 112, "전화번호", sp.get("tel", ""), 118)
    kv(lx + 118, 112, "팩스번호", sp.get("fax", ""), lw - 118)
    page.draw_rect(pymupdf.Rect(lx - 3, 118, lx + lw, 140), color=BLUE, width=1.3)
    cv.text(lx + 2, 134, "합 계 금 액", 10.5, bold=True, color=BLUE)
    cv.text(lx + 78, 135, _won(res.total), 15, bold=True)
    # ---- 우측: 공급자 칸 (파란 테두리 표, 성명 옆 도장)
    rx, rw, top, rh_box = x0 + 270, W - 270, 47.0, 18.6
    c1, c2, c3 = rx + 44, rx + 160, rx + 204       # 값1 시작 / 둘째 이름 칸 / 값2 시작
    page.draw_rect(pymupdf.Rect(rx, top, rx + rw, top + rh_box * 5), color=BLUE, width=1.3)
    rows_r = [("등록번호", supplier.get("reg_no", ""), None, None),
              ("상    호", supplier.get("name", ""), "성    명", supplier.get("ceo", "")),
              ("주    소", supplier.get("address", ""), None, None),
              ("업    태", supplier.get("biz_type", ""), "종    목", supplier.get("biz_item", "")),
              ("전화번호", supplier.get("tel", ""), "팩스번호", supplier.get("fax", ""))]
    ceo_y = None
    for i, (k1, v1, k2, v2) in enumerate(rows_r):
        y = top + rh_box * i
        if i:
            cv.line(rx, y, rx + rw, y, w=0.6, color=BLUE)
        base = y + rh_box * 0.68
        cv.text(rx + 3, base, k1, lab, color=BLUE, maxw=c1 - rx - 4)
        cv.line(c1, y, c1, y + rh_box, w=0.6, color=BLUE)
        cv.text(c1 + 3, base, v1, val, maxw=(c2 if k2 else rx + rw) - c1 - 6)
        if k2:
            cv.line(c2, y, c2, y + rh_box, w=0.6, color=BLUE)
            cv.line(c3, y, c3, y + rh_box, w=0.6, color=BLUE)
            cv.text(c2 + 3, base, k2, lab, color=BLUE, maxw=c3 - c2 - 4)
            cv.text(c3 + 3, base, v2, val, maxw=rx + rw - c3 - 6)
            if k2.replace(" ", "") == "성명":
                ceo_y = y + rh_box / 2
    if stamp is not None and ceo_y is not None:
        png = stamp_png(stamp)
        if png:
            sx = c3 + 3 + fonts.width(supplier.get("ceo", ""), val) - 6
            s = 34
            page.insert_image(pymupdf.Rect(sx, ceo_y - s / 2, sx + s, ceo_y + s / 2), stream=png, overlay=True)
    # ---- 표
    rows = table_rows(res)
    extra = _extra_lines(res)
    probs = problem_lines(res)
    tab_top = 158.0
    foot = footer_height(res)
    avail = A4[1] - MARGIN - tab_top - foot
    pt, rh = layout_size(len(rows), len(extra), len(probs), avail)
    widths = [w * W / sum(TABLE_W) for w in TABLE_W]
    y = draw_table(cv, x0, tab_top, widths, rows + [{"cells": [""] * 9}], pt, rh, style="form")
    xs = _xs(x0, widths)
    base = y + rh * 0.7
    cv.text(xs[6] + 3, base, "합계:", pt)
    cv.text(xs[7] + widths[7] - 3, base, _won(res.supply), pt, align="right")
    cv.text(xs[8] + widths[8] - 3, base, _won(res.tax), pt, align="right")
    for x in xs + [x0 + W]:
        cv.line(x, y, x, y + rh, w=0.4, color=GRID)
    cv.line(x0, y + rh, x0 + W, y + rh, w=0.4, color=GRID)
    y += rh
    if probs:
        y += rh * 0.5
        cv.text(x0, y + rh * 0.7, f"확인 필요 {len(probs)}건 (합계 제외 — 시트를 고친 뒤 Q1 다시 체크)", pt, bold=True,
                color=RED)
        y += rh
        for s in probs:
            cv.text(x0 + 4, y + rh * 0.7, s, pt, color=RED, maxw=W - 8)
            y += rh
    # ---- 아래: 공급가액·VAT (차감 거래처는 H.P/소관·차감 줄 + 합계 상자 — 샘플 한국하이드로릭)
    if not extra:
        fy = max(y + FOOT_PT * 1.6, A4[1] - MARGIN - FOOT_PT * 0.4)
        cv.text(x0 + W - 8, fy, f"공급가액:  {_won(res.supply_after)}      VAT  :  {_won(res.vat)}", FOOT_PT,
                align="right", maxw=W)
        y = fy
    else:
        lh = FOOT_PT * 1.6
        fy = y + lh
        cv.text(x0 + 4, fy, f"H.P/소관 : {_won(res.supply)}", FOOT_PT, maxw=W)
        cv.text(x0 + 4, fy + lh, f"{res.deduction_label} : {_won(res.deduction)}", FOOT_PT, maxw=W)
        cv.text(x0 + 4, fy + lh * 2, f"공급가액 :  {_won(res.supply_after)}", FOOT_PT)
        cv.text(x0 + 200, fy + lh * 2, f"VAT : {_won(res.vat)}", FOOT_PT)
        tw = fonts.width(_won(res.total), FOOT_PT, True)
        page.draw_rect(pymupdf.Rect(x0 + 1, fy + lh * 2.55, x0 + tw + 14, fy + lh * 3.45), color=RED, width=1)
        cv.text(x0 + 7, fy + lh * 3.2, _won(res.total), FOOT_PT, bold=True)
        y = fy + lh * 3.45
    doc.save(str(path), garbage=3, deflate=True)
    pages = doc.page_count
    doc.close()
    return {"pt": pt, "rh": rh, "rows": len(rows), "pages": pages, "bottom": y}


def _xs(x0, widths):
    xs, x = [], x0
    for w in widths:
        xs.append(x)
        x += w
    return xs


def draw_table(cv: Canvas, x0: float, y: float, widths: list[float], rows: list[dict], pt: float, rh: float,
               head: list[str] = TABLE_HEAD, align: list[str] = TABLE_ALIGN, style: str = "list") -> float:
    """머리 + 줄들. 줄 dict: cells, dot(1글자 차이 '·'), calc(단가 '(계산)'), ditto(날짜 " 왼쪽), bold, color.
    style 'form' = 샘플 거래명세표처럼 옅은 격자·머리 왼쪽 정렬, 'list' = 회색 머리. → 표 아래 y."""
    xs = _xs(x0, widths)
    right = xs[-1] + widths[-1]
    form = style == "form"
    if form:
        for i, h in enumerate(head):
            cv.text(xs[i] + 2, y + rh * 0.7, h, pt, maxw=widths[i] - 3)
    else:
        cv.rect(x0, y, right, y + rh, w=0.6, fill=(0.88, 0.88, 0.88))
        for i, h in enumerate(head):
            cv.text(xs[i] + widths[i] / 2, y + rh * 0.7, h, pt, bold=True, align="center", maxw=widths[i] - 2)
    top = y
    y += rh
    for r in rows:
        color = r.get("color", (0, 0, 0))
        base = y + rh * 0.7
        if r.get("span"):     # 날짜 칸 뒤부터 오른쪽 끝까지 한 칸
            cv.text(xs[1] + 3, base, r["span"], pt, color=color, maxw=right - xs[1] - 6)
            y += rh
            continue
        if r.get("dot"):
            cv.text(x0 - 5, base, FUZZY_DOT, pt * 0.8, color=(0.3, 0.3, 0.3))
        for i, c in enumerate(r["cells"]):
            a = align[i] if i < len(align) else "left"
            if i == 0 and r.get("ditto"):
                a = "left"   # 샘플: 같은 날짜 " 는 칸 왼쪽
            tx = xs[i] + 3 if a == "left" else (xs[i] + widths[i] - 3 if a == "right" else xs[i] + widths[i] / 2)
            cv.text(tx, base, c, pt, bold=r.get("bold", False), color=color, align=a, maxw=widths[i] - 4)
        if r.get("calc") and len(r["cells"]) > 6:
            cv.text(xs[6] + 2, base, CALC_MARK, pt * 0.65, color=(0.5, 0.5, 0.5))
        y += rh
    if form:
        for k in range(len(rows) + 2):
            cv.line(x0, top + rh * k, right, top + rh * k, w=0.4, color=GRID)
        for x in xs + [right]:
            cv.line(x, top, x, y, w=0.4, color=GRID)
        return y
    for k in range(1, len(rows) + 1):
        cv.line(x0, top + rh * (k + 1), right, top + rh * (k + 1), w=0.3, color=(0.6, 0.6, 0.6))
    cv.rect(x0, top, right, y, w=0.6)
    for x in xs[1:]:   # 세로줄 — 사유 줄(span)은 건너뜀
        yy = top
        for r in [None] + rows:
            if r is None or not r.get("span"):
                cv.line(x, yy, x, yy + rh, w=0.3, color=(0.6, 0.6, 0.6))
            yy += rh
    return y


LIST_HEAD = ["날짜", "회사", "H.P/소관", "규격", "길이", "갯수", "단가", "공급가액", "세액", "비고"]
LIST_W = [34, 92, 40, 56, 38, 30, 56, 62, 50, 82]
LIST_ALIGN = ["center", "left", "center", "center", "right", "right", "right", "right", "right", "left"]
LIST_PT, LIST_RH = 10.0, 17.0   # 이외 거래처 목록: 보통 글자 고정 — 한 장 맞춤 없이 넘치면 다음 쪽


def render_list(st: Settlement, path: Path, fonts: Fonts | None = None, groups: list[ClientResult] | None = None,
                title: str | None = None) -> dict:
    """확인용 목록 (이외 거래처 — 거래처별 소계, 확인 필요 빨강). 글자는 LIST_PT 고정, 필요한 만큼 여러 쪽
    (거래명세표처럼 한 장에 줄여 넣지 않음). 칸보다 긴 글자만 그 칸에서 줄어듦."""
    import pymupdf
    fonts = fonts or Fonts()
    groups = groups if groups is not None else _others_by_client(st.others)
    rows = []
    for g in groups:
        prev = None
        for it in sorted(g.items + g.problems, key=lambda i: i.rownum):
            d = _md(it.day, it.date_text)
            rows.append({"cells": [DITTO if d == prev else d, it.client_text, it.kind, it.size, it.length_disp,
                                   f"{it.qty:,}" if it.qty else it.qty_text,
                                   _won(it.price) if it.price else (it.price_text or "-"),
                                   _won(it.supply) if it.ok else "", _won(it.tax) if it.ok else "",
                                   "확인 필요" if it.problems else ""],
                         "calc": it.computed, "dot": it.fuzzy, "color": RED if it.problems else (0, 0, 0)})
            if it.problems:   # 사유는 긴 편 — 비고 칸에 줄여 넣지 않고 바로 아래 줄에 표 폭으로
                rows.append({"span": "└ 확인 필요: " + ", ".join(it.problems), "color": RED})
            prev = d
        rows.append({"cells": ["", f"{g.name} 소계", "", "", "", f"{len(g.items)}줄", "", _won(g.supply),
                               _won(g.tax), f"확인 필요 {len(g.problems)}" if g.problems else ""], "bold": True})
    doc = pymupdf.open()
    W = A4[0] - 2 * MARGIN
    widths = [w * W / sum(LIST_W) for w in LIST_W]
    pt, rh = LIST_PT, LIST_RH
    per_page = int((A4[1] - MARGIN - 66) / rh) - 1   # 66 = 표 시작 y, -1 = 머리 줄
    chunks, i = [], 0
    while i < len(rows):   # 사유 줄(span)이 품목과 다른 쪽으로 떨어지지 않게
        j = min(i + per_page, len(rows))
        if j < len(rows) and rows[j].get("span") and j - 1 > i:
            j -= 1
        chunks.append(rows[i:j])
        i = j
    chunks = chunks or [[]]
    total_s = sum(g.supply for g in groups)
    n_prob = sum(len(g.problems) for g in groups)
    for n, chunk in enumerate(chunks, 1):
        page = doc.new_page(width=A4[0], height=A4[1])
        cv = Canvas(page, fonts)
        cv.text(MARGIN, 40, title or f"{st.ym} 호닝파이프 {OTHERS} 목록 (확인용)", 13, bold=True)
        cv.text(A4[0] - MARGIN, 40, f"{n}/{len(chunks)}", 8, align="right")
        cv.text(MARGIN, 56, f"탭 '{st.tab}' · 줄 {sum(len(g.items) for g in groups)} · 공급가액 {_won(total_s)}"
                            f" · 확인 필요 {n_prob}", 8.5, color=RED if n_prob else (0, 0, 0))
        draw_table(cv, MARGIN, 66, widths, chunk, pt, rh, LIST_HEAD, LIST_ALIGN)
    doc.save(str(path), garbage=3, deflate=True)
    pages = doc.page_count
    doc.close()
    return {"pages": pages, "rows": len(rows), "pt": pt}


def _others_by_client(others: ClientResult) -> list[ClientResult]:
    by: dict[str, ClientResult] = {}
    for it in others.items + others.problems:
        key = pipe_rules.compact(it.client_text) or "(거래처 빈칸)"
        g = by.setdefault(key, ClientResult(it.client_text or "(거래처 빈칸)", {}))
        (g.items if it.ok else g.problems).append(it)
    return list(by.values())


# ---------------------------------------------------------------- xlsx
def write_xlsx(res: ClientResult, st: Settlement, supplier: dict, path: Path) -> None:
    import openpyxl
    from openpyxl.styles import Font

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "거래명세표"
    bold, red = Font(bold=True), Font(color="CC0000", bold=True)
    sp = res.spec
    ws.append(["거래명세표", "", "", "", f"{st.day.year}년 {st.day.month}월 {st.day.day}일"])
    ws["A1"].font = Font(bold=True, size=16)
    if res.problems:
        ws.append([f"확인 필요 {len(res.problems)}건"])
        ws.cell(ws.max_row, 1).font = red
    ws.append([])
    ws.append(["공급받는자", sp.get("official") or res.name, sp.get("reg_no", ""), sp.get("ceo", ""),
               sp.get("address", ""), f"T {sp.get('tel', '')} F {sp.get('fax', '')}"])
    ws.append(["공급자", supplier.get("name", ""), supplier.get("reg_no", ""), supplier.get("ceo", ""),
               supplier.get("address", ""), f"T {supplier.get('tel', '')} F {supplier.get('fax', '')}",
               f"{supplier.get('biz_type', '')} / {supplier.get('biz_item', '')}"])
    ws.append(["합계금액(VAT 포함)", res.total])
    ws.cell(ws.max_row, 1).font = bold
    ws.append([])
    ws.append(TABLE_HEAD + ["", "비고"])
    for c in ws[ws.max_row]:
        c.font = bold
    for r, it in zip(table_rows(res), res.items):
        cells = r["cells"]
        ws.append([cells[0], cells[1], cells[2], cells[3], float(it.length) if it.length is not None else it.length_text,
                   it.qty, it.price, it.supply, it.tax, FUZZY_DOT if it.fuzzy else "", CALC_MARK if it.computed else ""])
    ws.append(["", "", "", "", "", "", "합계", res.supply, res.tax])
    for c in ws[ws.max_row]:
        c.font = bold
    for label, amount in _extra_lines(res):
        ws.append(["", "", "", "", "", "", f"{label} :", amount])
    if res.problems:
        ws.append([])
        ws.append(["확인 필요 (합계 제외)"])
        ws.cell(ws.max_row, 1).font = red
        for s in problem_lines(res):
            ws.append([s])
            ws.cell(ws.max_row, 1).font = Font(color="CC0000")
    for col, w in zip("ABCDEFGHIJK", [9, 16, 9, 12, 9, 7, 11, 13, 11, 3, 8]):
        ws.column_dimensions[col].width = w
    wb.save(str(path))


# ---------------------------------------------------------------- 저장
def out_dir(cfg: dict, st: Settlement) -> Path:
    from issuer import handoff
    rules_folder = (pipe_rules.load().get("month_end") or {}).get("folder") or "월말"
    base = handoff.handoff_dir(cfg) or (ROOT / "data")
    return Path(base) / rules_folder / st.ym


def _safe_path(path: Path) -> Path:
    """열려 있어 못 덮어쓰면(PermissionError) '_새로' 붙인 이름."""
    try:
        if path.exists():
            with open(path, "ab"):
                pass
        return path
    except PermissionError:
        alt = path.with_name(path.stem + "_새로" + path.suffix)
        logger.warning("월말 결산: {} 이(가) 열려 있어 {} 로 저장", path.name, alt.name)
        return alt


@dataclass
class Report:
    st: Settlement
    folder: Path
    files: list[Path] = field(default_factory=list)
    gyeongri: dict[str, str] = field(default_factory=dict)   # 거래처 → 결과 문구
    layout: dict[str, dict] = field(default_factory=dict)

    def lines(self) -> list[str]:
        out = []
        for name, r in self.st.clients.items():
            if not (r.items or r.problems):
                out.append(f"{name}: 행 없음")
                continue
            tail = f" (차감 {_won(r.deduction)})" if r.deduction else ""
            g = f" — {self.gyeongri[name]}" if name in self.gyeongri else ""
            out.append(f"{name}: {len(r.items)}줄 합계 {_won(r.total)}{tail} 확인 필요 {len(r.problems)}{g}")
        o = self.st.others
        out.append(f"{OTHERS}: {len(o.items)}줄 공급가액 {_won(o.supply)} 확인 필요 {len(o.problems)}")
        if self.st.fuzzy:
            out.append(f"1글자 차이로 맞춘 줄 {self.st.fuzzy}개 (표 왼쪽 '·')")
        return out

    def sms(self) -> str:
        from notifier import PREFIX
        parts = []
        for name, r in self.st.clients.items():
            if r.items or r.problems:
                p = f" 확인{len(r.problems)}" if r.problems else ""
                g = f"({self.gyeongri[name]})" if name in self.gyeongri else ""
                parts.append(f"{name} {len(r.items)}줄 {_won(r.total)}{p}{g}")
        o = self.st.others
        parts.append(f"이외 {len(o.items)}줄" + (f" 확인{len(o.problems)}" if o.problems else ""))
        return f"{PREFIX} {self.st.month}월 호닝파이프 월말 결산: " + ", ".join(parts)


def write_outputs(cfg: dict, st: Settlement, rules: dict, folder: Path | None = None,
                  fonts: Fonts | None = None) -> Report:
    folder = Path(folder or out_dir(cfg, st))
    folder.mkdir(parents=True, exist_ok=True)
    rep = Report(st, folder)
    supplier = rules.get("supplier") or {}
    stamp = supplier.get("stamp")
    stamp_path = (ROOT / stamp) if stamp and not Path(stamp).is_absolute() else (Path(stamp) if stamp else None)
    if stamp_path is not None and not stamp_path.exists():
        logger.warning("월말 결산: 도장 파일 없음 {}", stamp_path)
        stamp_path = None
    fonts = fonts or Fonts()
    for name, r in st.clients.items():
        if not r.spec.get("form") or not (r.items or r.problems):
            continue
        base = f"{st.ym}_{r.title}_거래명세표"
        pdf = _safe_path(folder / f"{base}.pdf")
        rep.layout[name] = render_form(r, st, supplier, pdf, fonts, stamp_path)
        xlsx = _safe_path(folder / f"{base}.xlsx")
        write_xlsx(r, st, supplier, xlsx)
        rep.files += [pdf, xlsx]
    others = _others_by_client(st.others)
    lst = _safe_path(folder / f"{st.ym}_{OTHERS.replace(' ', '')}_목록.pdf")
    render_list(st, lst, fonts, others)
    rep.files.append(lst)
    return rep


def write_summary(rep: Report) -> Path:
    p = _safe_path(rep.folder / "_요약.txt")
    lines = [f"{rep.st.ym} 호닝파이프 월말 결산 (탭 '{rep.st.tab}', 결산일 {rep.st.day.isoformat()}, "
             f"만든 때 {datetime.now():%Y-%m-%d %H:%M})", ""] + rep.lines() + ["", "파일:"] + \
        [f"  {f.name}" for f in rep.files]
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


# ---------------------------------------------------------------- 삼화연마 → 경리나라
def gyeongri_lines(res: ClientResult):
    from issuer.excel_upload import PIPE_NAME, Line
    from pricer import _num, size_key
    out = []
    for it in res.items:
        name = f"{PIPE_NAME} 소관" if it.kind == "소관" else PIPE_NAME
        key = size_key(it.size) or it.size
        out.append(Line(name, f"{key} L{_num(str(it.length))}", it.qty, it.price))
    return out


def list_finder(day: date, reg_no: str):
    """경리나라 목록에서 그 날짜·사업자번호 명세표 → [줄 요약] 또는 None(조회 실패)."""
    from gyeongri.web import STEP_SEC, GyeongriWeb, StepResult
    web = GyeongriWeb()
    try:
        with web.limit(STEP_SEC):
            web.begin_step("month_end")
            res = web.open()
            if res.ok:
                res = web.ensure_logged_in()
            if not res.ok:
                logger.warning("월말 결산: 경리나라 열기 실패 {}", res.note)
                return None
            rows = web.find_statements(day.isoformat(), client=reg_no)
        return None if isinstance(rows, StepResult) else rows
    except Exception as e:  # noqa: BLE001
        logger.warning("월말 결산: 경리나라 목록 조회 예외 {}", e)
        return None
    finally:
        try:
            web.detach()
        except Exception:  # noqa: BLE001
            pass


def issue_gyeongri(issuer, res: ClientResult, st: Settlement, ws, cfg: dict, key: str = "pipe",
                   finder=list_finder, folder: Path | None = None, now: datetime | None = None) -> str:
    """삼화연마 같은 gyeongri 거래처: 말일자 명세표 1장 → outbox 파일 → web 모드 업로드·인쇄 → 결과 문구."""
    import shutil

    from gyeongri.record import MONTH_END_PREFIX
    from gyeongri.statements import norm_reg
    from issuer import web_mode
    from issuer.excel_upload import Statement, write_xls
    from issuer.outbox import Candidate
    from watcher import SheetWriter, now_iso

    if res.problems:
        return f"올리지 않음 — 확인 필요 {len(res.problems)}건 (고친 뒤 Q1 다시 체크)"
    if not res.items:
        return "행 없음"
    if web_mode.mode(cfg) != "web":
        return "올리지 않음 — issue.mode 가 web 아님"
    con: sqlite3.Connection = issuer.con
    sp = res.spec
    day = st.day
    found = finder(day, sp["reg_no"])
    if found is None:
        return "실패 — 경리나라 목록 확인 못 함 (Q1 다시 체크)"
    mine = [r for r in found if norm_reg(r.get("reg_no", "")) == norm_reg(sp["reg_no"]) or not r.get("reg_no")]
    if mine:
        nos = ", ".join(f"{r.get('no', '?')} {_won(int(r.get('total') or 0))}" for r in mine[:3])
        logger.warning("월말 결산: {} {} 말일자 명세표가 경리나라에 이미 있음 ({}) → 다시 올리지 않음", res.name, day, nos)
        return f"이미 등록됨({nos}) — 다시 올리지 않음, 경리나라에서 정리 후 Q1 다시 체크"
    prefix = f"{MONTH_END_PREFIX}{res.name}-{st.ym}"
    ts = (now or datetime.now()).isoformat(timespec="seconds")
    # 예전 월말 묶음(사람이 경리나라에서 지웠음) → 뺌 표시
    con.execute("UPDATE issue_file_blocks SET removed_at=? WHERE block_id LIKE ? AND removed_at IS NULL",
                (ts, prefix + "%"))
    n = con.execute("SELECT COUNT(*) FROM issue_file_blocks WHERE block_id LIKE ?", (prefix + "%",)).fetchone()[0]
    block_id = prefix if n == 0 else f"{prefix}-{n + 1}"
    scfg = cfg["sheets"][key]
    cols = scfg["columns"]
    fpw = SheetWriter(cols, scfg["data_start_row"], scfg["hash_columns"])
    gid = str(getattr(ws, "id", "") or "")
    rows = []
    for it in res.items:
        if not it.row_id:
            continue
        rows.append({"rownum": it.rownum, "row": it.row, "row_id": it.row_id, "fp": fpw.fp(it.row), "block_tag": "",
                     "status": "", "author": ""})
        con.execute("UPDATE rows SET row_number=?, tab=?, tab_gid=COALESCE(?, tab_gid) WHERE row_id=?",
                    (it.rownum, ws.title, gid or None, it.row_id))
    missing = len(res.items) - len(rows)
    stmt = Statement(block_id, sp.get("official") or res.name, sp["reg_no"], day, gyeongri_lines(res), sheet=key,
                     intake=day)
    out = issuer.outbox_dir()
    out.mkdir(parents=True, exist_ok=True)
    name = issuer._file_name(out)
    path = out / name
    try:
        con.execute("INSERT INTO issue_files(file_name, created_at, path, n_blocks, n_lines, total, issue_date,"
                    " intake_dates) VALUES(?,?,?,?,?,?,?,?)",
                    (name, now_iso(), str(path), 1, len(stmt.lines), stmt.supply + stmt.tax, day.isoformat(),
                     day.isoformat()))
        con.execute("INSERT INTO issue_file_blocks(block_id, file_name, sheet, tab, client, reg_no, block_date, n_lines,"
                    " supply, tax, row_ids, intake_date, client_text) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (block_id, name, key, ws.title, stmt.client, stmt.reg_no, day.isoformat(), len(stmt.lines),
                     stmt.supply, stmt.tax, json.dumps([r["row_id"] for r in rows]), day.isoformat(), res.name))
        write_xls([stmt], path, issuer.memo_text)
        con.commit()
    except Exception:
        con.rollback()
        path.unlink(missing_ok=True)
        logger.exception("월말 결산: {} 경리나라 파일 만들기 실패", res.name)
        return "실패 — 파일 만들기"
    if folder is not None:
        try:
            shutil.copy2(path, _safe_path(Path(folder) / f"{st.ym}_{res.title}_경리나라.xls"))
        except OSError as e:
            logger.warning("월말 결산: 경리나라 파일 사본 실패 {}", e)
    logger.info("월말 결산: {} 말일자({}) 명세표 {}줄 공급가 {:,} 세액 {:,} → {} 자동 업로드", res.name, day,
                len(stmt.lines), stmt.supply, stmt.tax, name)
    cand = Candidate(key, ws.title, rows, stmt)
    snap = {key: {"ws": ws, "rows": rows, "label": scfg.get("label", key)}}
    status = web_mode.handle_new_file(issuer, path, [cand], snap, issuer.web_uploader_factory, issuer.web_headless)
    note = f" (행ID 없는 줄 {missing}개는 번호 기록 안 됨)" if missing else ""
    return f"경리나라 {status} {name}{note}"


# ---------------------------------------------------------------- 바퀴마다 트리거
def _a1(tab: str, rng: str) -> str:
    return "'" + tab.replace("'", "''") + "'!" + rng


class MonthEndWatch:
    """agent.py run 바퀴마다 tick(): 당월·직전 달 탭 Q1 → 결산."""

    def __init__(self, cfg: dict, key: str = "pipe", today_fn=date.today, finder=list_finder):
        self.cfg = cfg
        self.key = key
        self.today_fn = today_fn
        self.finder = finder
        self.last_error: str | None = None

    def tabs_to_check(self, tabs, active) -> list:
        from watcher import prev_month
        scfg = self.cfg["sheets"][self.key]
        ignore = scfg.get("ignore_tabs") or []
        pm = prev_month(self.today_fn().month)
        out = [active] if active is not None else []
        for ws in tabs or []:
            t = ws.title.strip()
            if t in ignore or any(getattr(ws, "id", None) == getattr(o, "id", object()) for o in out):
                continue
            if re.fullmatch(rf"0?{pm}\s*월", t):
                out.append(ws)
        return out

    def tick(self, watcher_obj, issuer, dry_run: bool = False) -> list[Report]:
        snap = (watcher_obj.snapshots or {}).get(self.key)
        if not snap or self.key not in self.cfg["sheets"]:
            return []
        sh = getattr(watcher_obj, "__dict__", {}).get("_books", {}).get(self.key)
        tabs = getattr(watcher_obj, "__dict__", {}).get("_tabs", {}).get(self.key) or []
        wss = self.tabs_to_check(tabs, snap.get("ws"))
        if sh is None or not wss:
            return []
        try:
            res = sh.values_batch_get([_a1(ws.title, TRIGGER_RANGE) for ws in wss],
                                      params={"valueRenderOption": "UNFORMATTED_VALUE"})
        except Exception as e:  # noqa: BLE001 — 다음 바퀴에 다시
            logger.warning("월말 결산 Q1 읽기 실패: {}", e)
            return []
        out = []
        for ws, vr in zip(wss, res.get("valueRanges", [])):
            trig = (vr.get("values") or [[]])[0]
            if not trig or not is_true(trig[0]):
                continue
            if dry_run:
                logger.info("월말 결산: '{}' Q1 체크됨 — dry-run 이라 만들지 않음", ws.title)
                continue
            rep = self.run_tab(ws, trig, issuer, values=snap["values"] if ws is snap.get("ws") else None)
            if rep is not None:
                out.append(rep)
        return out

    def run_tab(self, ws, trig: list, issuer, values=None, folder: Path | None = None, upload: bool = True,
                reset: bool = True) -> Report | None:
        """탭 하나 결산. 삼화연마 업로드가 필요한데 경리나라를 다른 작업이 쓰고 있으면 None (Q1 그대로 — 다음 바퀴)."""
        import hangwatch
        import notifier
        from gyeongri.lock import GyeongriLock

        rules = pipe_rules.load()
        scfg = self.cfg["sheets"][self.key]
        lock = None
        deferred = False
        try:
            values = values if values is not None else ws.get_all_values()
            hangwatch.progress("월말 결산")
            st = build(values, ws.title, scfg["columns"], rules, self._tables(issuer, scfg), self.today_fn(), trig,
                       scfg["data_start_row"])
            need_upload = upload and any(r.spec.get("gyeongri") and r.items and not r.problems
                                         for r in st.clients.values())
            if need_upload:
                lock = GyeongriLock("agent")
                if not lock.try_acquire():
                    logger.info("월말 결산 '{}': 경리나라 사용 중 — 다음 바퀴에", ws.title)
                    lock, deferred = None, True
                    return None
            logger.info("월말 결산 시작: 탭 '{}' → {} (말일 {})", ws.title, st.ym, st.day)
            rep = write_outputs(self.cfg, st, rules, folder)
            for name, r in st.clients.items():
                if r.spec.get("gyeongri") and (r.items or r.problems):
                    if not upload:
                        rep.gyeongri[name] = "올리지 않음(--no-upload)"
                        continue
                    hangwatch.progress("월말 결산 경리나라")
                    rep.gyeongri[name] = issue_gyeongri(issuer, r, st, ws, self.cfg, self.key, self.finder, rep.folder)
            rep.files.append(write_summary(rep))
            for s in rep.lines():
                logger.info("월말 결산 {}: {}", st.ym, s)
            logger.info("월말 결산 파일: {}", rep.folder)
            if reset:
                notifier.uploaded(rep.sms())
            return rep
        except Exception as e:  # noqa: BLE001
            logger.exception("월말 결산 '{}' 실패", ws.title)
            if reset:
                notifier.error(f"월말 결산 '{ws.title}' 실패: {type(e).__name__}: {str(e)[:80]} — 고친 뒤 Q1 다시 체크")
            return None
        finally:
            if lock is not None:
                lock.release()
            if reset and not deferred:   # 끝났거나 실패(문자로 알림) → Q1 FALSE. 경리나라 사용 중이면 그대로 두고 다음 바퀴
                self.reset(ws)

    @staticmethod
    def reset(ws) -> None:
        try:
            ws.spreadsheet.values_update(_a1(ws.title, "Q1"), params={"valueInputOption": "USER_ENTERED"},
                                         body={"values": [[False]]})
        except Exception as e:  # noqa: BLE001
            logger.warning("월말 결산 Q1 되돌리기 실패 '{}': {}", ws.title, e)

    def _tables(self, issuer, scfg):
        import price_sheet
        pt = getattr(self, "_pt", None)
        if pt is None:
            reader = price_sheet.sheet_reader(self.cfg) if scfg.get("price_sheet_id") else None
            pt = self._pt = price_sheet.PriceTables(scfg, reader)
        return pipe_rules.tables_from(pt)

