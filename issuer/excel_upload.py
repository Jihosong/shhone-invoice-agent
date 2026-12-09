"""경리나라 '엑셀일괄등록' 파일(.xls) 생성.

기준 샘플: tests/fixtures/gyeongri/{A_1줄, B_1장3줄, C_2장}.xls — 실제 업로드에 성공한 파일.
- xlwt BIFF .xls, 시트 'Sheet1', 1행 헤더 20열 고정.
- 명세표(Statement) 하나 = 첫 줄에 거래일자~창고 + 품목, 2번째 줄부터는 품목월일~세액만.
- 문자 칸은 텍스트 서식('@'), 수량·단가·공급가액·세액은 숫자. 빈 칸은 셀을 아예 쓰지 않음.
- 공급가액 = 단가 × 수량, 세액 = 공급가액의 10% 내림.
- 품목비고는 비움(명세표에 인쇄되어 고객에게 보임). 공통메모는 config issue.memo_text 그대로
  (명세표마다 첫 줄에만, 이어지는 품목 줄은 비움). '(AI)'로 끝나서 월간 import가 AI 발행을 알아본다.

줄 만들기는 시트 종류별 builder: builder(get, ctx) → [Line, …] (블록의 한 행 → 줄 하나 이상).
- 호닝파이프(pipe): 한 행 = 한 줄 (pipe_line).
- 임가공(job): 한 행에 품목(구경)이 여럿이면 여러 줄 (job_lines). 같은 거래처 동일품 이력이 있으면 그 명세표의
  품목명·규격 표기를 따르고, 없으면 '막힘 시린더호닝' / 'Ø50+0.0~+0.05 / 300' 식으로 만든다.

업로드 자동화(화면 조작)는 2단계 — 지금은 사람이 data/outbox/의 파일을 올린다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

HEADERS = ["거래일자", "구분", "거래처명", "사업자번호", "부가세구분", "프로젝트/현장", "창고", "품목월일", "품목코드",
           "품목명", "규격", "수량", "단위", "단가", "공급가액", "세액", "품목비고", "입금액", "인수자", "공통메모"]
COL = {name: i for i, name in enumerate(HEADERS)}
SHEET_NAME = "Sheet1"
BIZ_TYPE = "사업자"
VAT_TYPE = "별도"
PIPE_NAME = "호닝파이프"
DEFAULT_MEMO_TEXT = "(주)삼화호닝 기업 451-079229-04-018, 감사합니다. (AI)"


class LineError(ValueError):
    """줄을 만들 수 없음 (발행 보류 사유)."""


@dataclass(frozen=True)
class Line:
    name: str           # 품목명
    spec: str           # 규격
    qty: int            # 수량
    unit_price: int     # 단가
    note: str = ""      # 적요로 보낼 특이사항 (품목명·규격 길이 넘친 몫)

    @property
    def supply(self) -> int:
        return self.unit_price * self.qty

    @property
    def tax(self) -> int:
        return self.supply // 10  # 10% 내림 (정수 금액이라 int(supply*0.1)과 같고 부동소수 오차 없음)


@dataclass
class Statement:
    """명세표 한 장 = 시트 묶음(block) 하나."""
    block_id: str
    client: str         # 마스터 정식명
    reg_no: str         # 000-00-00000
    day: date           # 거래일자 = 품목월일 = 명세표 일자 (issue.statement_date: issue → 발행일(파일 만든 날), intake → 입고일)
    lines: list[Line] = field(default_factory=list)
    sheet: str = ""
    intake: date | None = None   # 입고일 (블록 첫 행 A열) — 기록용, 명세표에는 안 씀(issue 모드)
    item_texts: dict = field(default_factory=dict)   # row_id → 발행에 쓴 Y열 글 (issue_file_blocks.item_texts)

    @property
    def memo_note(self) -> str:
        """적요 앞 특이사항 — 줄들의 note (없으면 '')."""
        from item_text import memo_note
        return memo_note([ln.note for ln in self.lines if ln.note])

    @property
    def supply(self) -> int:
        return sum(ln.supply for ln in self.lines)

    @property
    def tax(self) -> int:
        return sum(ln.tax for ln in self.lines)


# ---------------------------------------------------------------- 값 파싱
def parse_price(text) -> int:
    """단가 칸 '39290' / '39,290' / '39,290원' → 39290. 양의 정수가 아니면 LineError."""
    s = re.sub(r"[,\s원]", "", str(text or ""))
    if not re.fullmatch(r"\d+", s) or int(s) <= 0:
        raise LineError(f"단가 없음/형식 아님({text!r})")
    return int(s)


_DATE_YMD = re.compile(r"^(\d{4})\s*[-./]\s*(\d{1,2})\s*[-./]\s*(\d{1,2})\.?$")
_DATE_MD = [re.compile(r"^(\d{1,2})\s*[/.\-]\s*(\d{1,2})\.?$"), re.compile(r"^(\d{1,2})\s*월\s*(\d{1,2})\s*일?$")]


def tab_month(title: str) -> int | None:
    m = re.match(r"^\s*(\d{1,2})\s*월", title or "")
    return int(m.group(1)) if m and 1 <= int(m.group(1)) <= 12 else None


def block_date(text: str, tab_title: str, today: date | None = None) -> date:
    """블록 날짜 칸('11/26', '11.26', '11월 26일', '2026-11-26') → date.

    연도는 탭 이름이 아니라 오늘 기준: 올해로 보되 날짜 월이 오늘 월보다 6개월 넘게 뒤면 작년
    (1월에 보는 12/30), 6개월 넘게 앞이면 내년(12/31에 적힌 1/2). tab_title은 예전 호출 호환용(안 씀)."""
    today = today or date.today()
    s = str(text or "").strip()
    try:
        m = _DATE_YMD.match(s)
        if m:
            return date(*(int(g) for g in m.groups()))
        for rx in _DATE_MD:
            m = rx.match(s)
            if m:
                mo, d = (int(g) for g in m.groups())
                y = today.year
                if mo - today.month > 6:
                    y -= 1
                elif today.month - mo > 6:
                    y += 1
                return date(y, mo, d)
    except ValueError:
        pass
    raise LineError(f"날짜 해석 불가({text!r})")


# ---------------------------------------------------------------- 줄 builder (행 → Line)
def pipe_line(get) -> Line:
    """호닝파이프 한 행 → Line. get(열이름) = 셀 문자열.
    품목명 '호닝파이프'(소관이면 '호닝파이프 소관'), 규격 '80x90 L760', 수량 '5개' → 5."""
    from pricer import SOGWAN, QuoteError, _num, parse_length, parse_pipe_type, parse_qty, size_key

    try:
        kind = parse_pipe_type(get("pipe_type"))
        key = size_key(get("size"))
        if key is None:
            raise LineError(f"규격 파싱 실패({get('size')!r})")
        length = _num(str(parse_length(get("length"))))
        qty = parse_qty(get("qty"))
    except QuoteError as e:
        raise LineError(str(e)) from None
    name = f"{PIPE_NAME} {SOGWAN}" if kind == SOGWAN else PIPE_NAME
    return Line(name, f"{key} L{length}", qty, parse_price(get("unit_price")))


# ---------------------------------------------------------------- 임가공
@dataclass
class LineCtx:
    """builder에 넘기는 묶음 정보 (임가공 이력 표기용)."""
    client: str = ""
    reg_no: str = ""
    day: date | None = None
    index: object = None   # cases.LineIndex — 임가공일 때만
    use_item_text: bool = False   # Y열 '명세표 품목'이 있는 탭 — 품목명은 Y 칸 글


JOB_BASE = "시린더호닝"
JOB_FACE = "면작업"
# 품목명 앞에 붙이는 말 (순서대로): (job_parse 라벨, 품목명 표기)
JOB_NAME_PREFIX = [("수리/재작업", "수리품"), ("SUS", "SUS"), ("AL", "알미늄"), ("막힘", "막힘"), ("사각", "사각"),
                   ("용접", "용접"), ("열처리", "열처리"), ("도금", "도금"), ("딥홀", "딥홀"), ("다공", "다공")]
_QTY_TAIL_RE = re.compile(r"\s*[/×xX*]?\s*\d+\s*(?:개|ea|pcs|본|set|조(?!도))(?![a-z]).*$", re.I | re.S)
_QTY_ANY_RE = re.compile(r"\s*[/×xX*]?\s*\d+\s*(?:개|ea|pcs|본|set|조(?!도))(?![a-z])", re.I)
_RA_RE = re.compile(r"Ra\s*\d+(?:\.\d+)?(?:\s*~\s*\d+(?:\.\d+)?)?", re.I)


def job_name(text: str) -> str:
    """D·E 글의 품목 성질·재질 키워드 → '수리품 SUS 막힘 시린더호닝'. 면작업이면 '시린더호닝' 대신 '면작업'."""
    from job_parse import parse_materials, parse_specials

    labels = set(parse_specials(text)) | set(parse_materials(text))
    words = [w for lbl, w in JOB_NAME_PREFIX if lbl in labels]
    return " ".join(words + [JOB_FACE if "면작업" in labels else JOB_BASE])


HOLE_NAME_RE = re.compile(r"\d+\s*(?:HOLE|홀|구멍)", re.I)


def hole_name(name: str, holes: int) -> str:
    """다홀품 품목명: 구멍 수 표기가 없으면 앞에 'NHOLE ' ('2HOLE 시린더호닝'). '다공' 낱말은 구멍 수로 대신."""
    if holes <= 1 or HOLE_NAME_RE.search(name or ""):
        return name
    rest = " ".join(w for w in (name or "").split() if w != "다공")
    return f"{holes}HOLE {rest}".strip()


def job_segments(text: str) -> list[str]:
    """E(구경 없으면 D) 글 → 품목 구간들 (job_parse.item_segments: 수량 뒤 '+'·구경마다, 공통 머리 상속)."""
    from job_parse import item_segments

    return [seg for _, seg in item_segments(text)]


def job_spec(seg: str, prefix: str = "") -> str:
    """품목 구간 → 규격 (수량 부분과 그 뒤를 뺀 Ø·공차·기장). prefix의 Ra 표기는 앞에 붙임."""
    spec = _QTY_TAIL_RE.sub("", seg).strip(" /+,")
    ra = _RA_RE.search(prefix or "")
    return f"{ra.group(0)} {spec}" if ra and ra.group(0) not in spec else spec


def _history_label(seg_text: str, d: str, ctx: LineCtx) -> tuple[str, str] | None:
    """같은 거래처 동일품 최근 명세표의 (품목명, 규격). 규격은 구경·기장이 똑같을 때만 그대로."""
    from datetime import timedelta

    from pricer_job import JobInput, same_item_lines

    if ctx.index is None or not (ctx.client or ctx.reg_no):
        return None
    inp = JobInput.from_raw({"main_msg": d, "spec_qty": seg_text}, ctx.client, ctx.reg_no, ctx.day)
    cands = same_item_lines(inp, ctx.index, (ctx.day or date.today()) + timedelta(days=1))
    if not cands or not cands[0].item:
        return None
    ln = cands[0]
    exact = (ln.dia is not None and inp.dia is not None and abs(ln.dia - inp.dia) < 1e-6
             and (ln.length or None) == (inp.length or None))
    return ln.item, (ln.spec if exact and ln.spec else "")


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text or "").upper()


def strip_qty(text: str) -> str:
    """원문에서 수량 표기('/ 10개', '× 2EA')만 뺀 글."""
    return re.sub(r"\s{2,}", " ", _QTY_ANY_RE.sub(" ", text or "")).strip(" /+,×*")


def _history_by_text(text: str, ctx: LineCtx) -> tuple[str, str] | None:
    """구경 없는 행: 같은 거래처 최근 명세표 중 품목명(+규격)이 이 글과 같거나 서로 포함(공백 무시, 4자 이상)."""
    from datetime import timedelta

    key = _compact(text)
    if ctx.index is None or len(key) < 4 or not (ctx.client or ctx.reg_no):
        return None
    cutoff = (ctx.day or date.today()) + timedelta(days=1)
    for ln in sorted(ctx.index.client_lines(ctx.reg_no, ctx.client), key=lambda x: (x.date, x.id), reverse=True):
        item = _compact(ln.item)
        if ln.date < cutoff and len(item) >= 4 and (item == key or item in key or key in item):
            return ln.item, ln.spec or ""
    return None


@dataclass
class ItemPart:
    """임가공 행의 명세표 품목 하나 (job_items) — 품목명 작성기(item_text)와 발행 줄(job_lines)이 같이 씀."""
    prefix: str            # 머리말 (재질·조도 등)
    seg: str               # 구간 원문 (Ø부터, 구경 없으면 행 글)
    name_text: str         # 기본 품목명 키워드를 읽을 글
    spec: str              # 규격 (항상 시트 E, 없으면 D에서 — 이력이 덮지 않음)
    plain: str             # 수량 뺀 품목 글 (명세표 제외 규칙 적용)
    dia: float | None = None
    tol_lo: float | None = None
    tol_hi: float | None = None
    length: float | None = None
    tokens: list = field(default_factory=list)     # 반드시 남길 품번·모델명 (E·D)
    keywords: list = field(default_factory=list)   # 반드시 남길 행 키워드 (막힘·수리품 …)
    merged: bool = False   # 한 부품에 구경 여럿 (갯수 불명 + 단가 하나, 또는 다홀품) — 한 줄
    holes: int = 1         # 다홀품 구멍 수 (pricer_job.multi_hole) — 기본 품목명 앞 '2HOLE'

    @property
    def default_name(self) -> str:
        """지금 방식 품목명: 구경 있으면 공정명 + 재질·형태 키워드, 없으면 수량 뺀 글."""
        from item_text import clean_name
        if self.dia is None and not self.merged:
            return clean_name(self.plain) or clean_name(self.seg) or JOB_BASE
        name = job_name(self.name_text)
        return hole_name(name, self.holes)


def job_items(get) -> list[ItemPart]:
    """행 → 명세표 품목들 (job_lines 줄 순서·개수와 같음). E에 구경이 있으면 E로, 없으면 D로 나눔.
    '명세표에 쓰지 말 것'·'//' 뒤 글은 품목명·규격에 안 씀 (견적은 원문). 다품목인데 갯수 불명 + 단가 하나면 한 품목."""
    from item_text import model_tokens, row_keywords, strip_indonesian, strip_private
    from job_parse import RAW_FIELDS, item_segments, norm, parse_dias
    from pricer_job import JobInput, merged_qty, multi_hole

    d_raw, e_raw = norm(get("main_msg")), norm(get("spec_qty"))
    src = e_raw if parse_dias(e_raw) else d_raw
    d, e, q = strip_private(d_raw), strip_private(e_raw), strip_private(norm(get("pre_note")))
    items = item_segments(src)
    other = d if src is e_raw else ""   # 품목을 나누지 않은 칸 (D 메시지 — 모든 품목에 해당)

    def parsed(text):
        p = JobInput.from_raw({"main_msg": d, "spec_qty": text})
        return dict(dia=p.dia, tol_lo=p.tol_lo, tol_hi=p.tol_hi, length=p.length)

    def spec_of(seg, prefix=""):
        return strip_indonesian(job_spec(strip_private(seg), prefix))

    row_kw = row_keywords(f"{d} {q}")
    if not items:   # 구경 없음 — 모델명·품번만 적는 거래처
        text = strip_qty(e or d)
        return [ItemPart("", e or d, f"{d} {e}", "", text, tokens=model_tokens(f"{e} {d}"),
                         keywords=row_keywords(f"{d} {e} {q}"))]
    if len(items) == 1 and not multi_hole({"main_msg": get("main_msg"), "spec_qty": get("spec_qty")}):
        prefix, seg = items[0]
        return [ItemPart(prefix, src, f"{d} {e}", spec_of(seg, prefix), strip_qty(strip_private(src)),
                         tokens=model_tokens(f"{e} {d}"), keywords=row_keywords(f"{d} {e} {q}"), **parsed(src))]
    raw = {f: get(f) if f in ("main_msg", "spec_qty") else "" for f in RAW_FIELDS}
    if mh := multi_hole(raw):   # 다홀품: 한 품목, 규격은 구멍별 치수 ' + ' 병기 (기장은 마지막 조각 — 공통)
        spec = " + ".join(spec_of(seg, prefix) for prefix, seg in mh.specs)
        return [ItemPart("", src, f"{d} {e}", spec, strip_qty(strip_private(src)), tokens=model_tokens(f"{e} {d}"),
                         keywords=row_keywords(f"{d} {e} {q}"), merged=True, holes=mh.n, **parsed(src))]
    if merged_qty(raw, get("unit_price")):   # 갯수 불명 + 사람 단가 하나 → 한 품목 (구경 여럿)
        spec = " + ".join(spec_of(seg, prefix) for prefix, seg in items)
        return [ItemPart("", src, f"{d} {e}", spec, strip_qty(strip_private(src)), tokens=model_tokens(f"{e} {d}"),
                         keywords=row_keywords(f"{d} {e} {q}"), merged=True, **parsed(src))]
    out = []
    d_tokens = model_tokens(other) if other else []
    for i, (prefix, seg) in enumerate(items):
        own = strip_private(f"{prefix} {seg}")
        toks = model_tokens(own) + [t for t in (d_tokens if i == 0 else []) if t not in model_tokens(own)]
        kws = row_keywords(f"{own} {other}") + [k for k in row_kw if k not in row_keywords(f"{own} {other}")]
        out.append(ItemPart(prefix, seg, f"{other} {prefix} {seg}", spec_of(seg, prefix), strip_qty(own),
                            tokens=toks, keywords=kws, **parsed(seg)))
    return out


class ItemCountError(LineError):
    """Y열 품목명 조각 수 ≠ 품목 수 — 발행 안 함, 상태 '[품목 수 불일치 — Y열 확인]'."""


def job_line_count(get) -> int:
    """행의 명세표 줄 수 (Y와 비교용)."""
    return len(job_items(get)) or 1


def job_lines(get, ctx: LineCtx) -> list[Line]:
    """임가공 한 행 → 줄들. '+' 다품목은 품목마다 한 줄 (규격은 상속 포함 — 'Ø63.5 +0~+0.02 / 534L').
    단가 '40000/25000'은 품목별, 단가 하나면 모든 줄 같은 단가. 수량은 품목별
    (pricer_job.item_qtys — D에서 나눈 행은 E 수량 보충). 구경(Ø)이 없으면 한 줄, 규격 비움.
    한 품목 행의 수량이 없으면 1 (경고 로그).
    품목명: ctx.use_item_text(Y열 있는 탭)면 Y 칸(get('item_text'))의 ' + ' 조각을 품목 순서대로 — 조각 수가 품목 수와
    다르면 ItemCountError. 아니면 지금 방식 (같은 거래처 동일품 이력 품목명, 없으면 '막힘 시린더호닝' 식).
    규격은 항상 시트 E(없으면 D)에서 — 이력 규격이 덮지 않는다. 품목명 80자·규격 58자 넘는 몫은 Line.note(적요 특이사항).
    보류(LineError): 단가 개수가 1도 품목 수도 아님 / 다품목 4개 이상·품목 수량 모름 (pricer_job.multi_problem).
    단, 품목 수량 모름 + 단가 숫자 하나 = 한 부품에 구경 여럿인 한 품목 (pricer_job.merged_qty) → 한 줄:
    규격은 품목 조각 규격을 ' + '로 이어 붙인 전체, 수량은 줄에 적힌 그 하나."""
    from loguru import logger

    from item_text import clean_name, fit_name, fit_spec, memo_note, split_y
    from job_parse import RAW_FIELDS, norm, parse_qty
    from pricer_job import item_qtys, merged_qty, multi_hole, multi_problem

    d, e = norm(get("main_msg")), norm(get("spec_qty"))
    parts = job_items(get)
    n_items = len(parts) or 1
    tokens = [t for t in re.sub(r"\s+", "", str(get("unit_price") or "")).split("/") if t]
    prices = [parse_price(t) for t in tokens] or [parse_price("")]
    if len(prices) == 1:
        prices = prices * n_items
    elif len(prices) != n_items:
        raise LineError(f"단가 {len(prices)}개 ≠ 품목 {n_items}개 ({get('unit_price')!r})")
    if len(parts) <= 1:
        if parts and parts[0].merged:
            raw = {f: get(f) if f in ("main_msg", "spec_qty") else "" for f in RAW_FIELDS}
            mh = multi_hole(raw)
            qtys = [mh.qty if mh else merged_qty(raw, get("unit_price"))]
        else:
            qtys = [parse_qty(e) or parse_qty(d)]
    else:
        raw = {f: get(f) if f in ("main_msg", "spec_qty") else "" for f in RAW_FIELDS}
        if problem := multi_problem(raw):
            raise LineError(problem)
        qtys = item_qtys(raw)
    if any(not q for q in qtys):
        logger.warning("임가공 줄 수량 없음 → 1로 ({!r})", (e or d)[:60])
        qtys = [q or 1 for q in qtys]
    if getattr(ctx, "use_item_text", False):
        names = split_y(get("item_text"))
        if len(names) != len(parts):
            raise ItemCountError(f"[{ITEM_MISMATCH}] Y {len(names)}조각 ≠ 품목 {len(parts)}개")
    else:
        names = [_legacy_name(p, d, ctx, len(parts)) for p in parts]
    out = []
    for p, name, qty, price in zip(parts, names, qtys, prices):
        name, n1 = fit_name(clean_name(name) or p.default_name)
        spec, n2 = fit_spec(p.spec)
        out.append(Line(name, spec, qty, price, note=memo_note(n1 + n2)))
    return out


ITEM_MISMATCH = "품목 수 불일치 — Y열 확인"   # item_text.MISMATCH_NOTE와 같음


def _legacy_name(part: ItemPart, d: str, ctx: LineCtx, n: int) -> str:
    """Y열 없는 탭(지금 방식): 같은 거래처 동일품 최근 명세표 품목명, 없으면 기본 품목명. 규격은 이력을 안 씀."""
    if part.dia is None and not part.merged:
        hit = _history_by_text(part.plain, ctx)
        return hit[0] if hit else part.default_name
    hist = _history_label(part.seg, d, ctx)
    return hist[0] if hist else part.default_name


# 시트 kind → builder(get, ctx) → [Line, …]
LINE_BUILDERS = {"pipe": lambda get, ctx=None: [pipe_line(get)], "job": job_lines}


# ---------------------------------------------------------------- .xls 쓰기
def build_workbook(statements: list[Statement], memo_text: str = DEFAULT_MEMO_TEXT):
    import xlwt

    text = xlwt.easyxf(num_format_str="@")
    wb = xlwt.Workbook(encoding="utf-8")
    ws = wb.add_sheet(SHEET_NAME)
    for c, h in enumerate(HEADERS):
        ws.write(0, c, h)

    def put(r, name, value):
        if value is None or value == "":
            return  # 빈 칸은 셀을 쓰지 않음 (샘플과 같게)
        if isinstance(value, str):
            ws.write(r, COL[name], value, text)
        else:
            ws.write(r, COL[name], value)

    r = 1
    for st in statements:
        if not st.lines:
            raise LineError(f"묶음 {st.block_id}: 줄 없음")
        for i, ln in enumerate(st.lines):
            if i == 0:  # 명세표 머리 — 2번째 줄부터는 비움 (B 샘플)
                put(r, "거래일자", st.day.isoformat())
                put(r, "구분", BIZ_TYPE)
                put(r, "거래처명", st.client)
                put(r, "사업자번호", st.reg_no)
                put(r, "부가세구분", VAT_TYPE)
                note = st.memo_note   # 적요 '<특이사항> / <계좌 문구>' (특이사항 없으면 계좌 문구 그대로)
                put(r, "공통메모", f"{note} / {memo_text}" if note and memo_text else (note or memo_text))
            put(r, "품목월일", st.day.strftime("%m%d"))
            put(r, "품목명", ln.name)
            put(r, "규격", ln.spec)
            put(r, "수량", ln.qty)
            put(r, "단가", ln.unit_price)
            put(r, "공급가액", ln.supply)
            put(r, "세액", ln.tax)
            r += 1
    return wb


def write_xls(statements: list[Statement], path: str | Path, memo_text: str = DEFAULT_MEMO_TEXT) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    build_workbook(statements, memo_text).save(str(path))
    return path
