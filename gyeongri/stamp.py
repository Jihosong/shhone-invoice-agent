"""인쇄용 PDF 오른쪽 위 거래처명 스탬프 (PyMuPDF).

경리나라 명세표 PDF는 상호가 작아 사람이 오른쪽 위에 회사명을 손으로 크게 적던 것을 대신한다.
- 글자: 우리 DB 정식명에서 법인 표기((주)·㈜·주식회사·(유)·유한회사 …)를 뗀 이름 (예 '케이엠제이').
- 글꼴: C:\\Windows\\Fonts\\malgunbd.ttf (없으면 malgun.ttf). 크기·위치: sheets.yaml gyeongri.stamp
  {enabled, font_pt(22), right_mm(오른쪽 끝 = 쪽 오른쪽에서 mm), top_mm(글자 상자 위 = 쪽 위에서 mm)}.
- 기존 내용을 가리지 않게: 쪽의 글자·선·채운 도형(흰색 제외)·그림 상자를 장애물로 모아, 글자 상자가 하나라도
  겹치면(여백 PAD_PT) 글자를 MIN_PT까지 줄여 본다 — 명세표는 '[공급자 보관용]' 머리 글자와 등록번호 상자 위의
  흰 여백에 들어간다. 그래도 안 맞으면 StampError (인쇄는 원본으로 — 호출 쪽 WARNING).
- 원본은 그대로, 사본 <원본명>_인쇄.pdf 를 같은 폴더에.
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path

MM = 72 / 25.4
FONT_CANDIDATES = (Path(r"C:\Windows\Fonts\malgunbd.ttf"), Path(r"C:\Windows\Fonts\malgun.ttf"))
DEFAULTS = {"enabled": True, "font_pt": 22, "right_mm": 7, "top_mm": 10}
MIN_PT = 9.0
STEP_PT = 0.5
PAD_PT = 2.0
SUFFIX = "_인쇄"

_CORP_RE = re.compile(r"\(\s*(?:주|유|합|사|재)\s*\)|주식회사|유한책임회사|유한회사|합자회사|합명회사|사단법인|재단법인"
                      r"|^\s*주\)|\s주\)\s*$")


class StampError(RuntimeError):
    """스탬프를 못 얹음 (글꼴 없음·자리 없음·PDF 오류) → 원본 인쇄."""


def stamp_name(name: str) -> str:
    """DB 정식명 → 스탬프 글자: NFKC(㈜→(주)) 후 법인 표기 제거, 공백 정리. '㈜케이엠제이' → '케이엠제이'."""
    s = unicodedata.normalize("NFKC", name or "")
    s = _CORP_RE.sub(" ", s)
    return " ".join(s.split())


def find_font(candidates=FONT_CANDIDATES) -> Path:
    for p in candidates:
        if Path(p).exists():
            return Path(p)
    raise StampError("글꼴 없음: " + ", ".join(str(p) for p in candidates))


def stamped_path(pdf) -> Path:
    src = Path(pdf)
    return src.with_name(f"{src.stem}{SUFFIX}{src.suffix}")


def _is_white(c) -> bool:
    return c is not None and all(v >= 0.98 for v in c)


def obstacles(page) -> list:
    """쪽에서 가리면 안 되는 상자들: 글자(단어)·선/테두리·흰색 아닌 채움·그림. 쪽 전체 크기 도형(배경)은 뺌."""
    import pymupdf
    full = page.rect
    out = [pymupdf.Rect(w[:4]) for w in page.get_text("words")]
    for d in page.get_drawings():
        r = pymupdf.Rect(d["rect"])
        if r.width >= full.width * 0.95 and r.height >= full.height * 0.95:
            continue
        stroke = d.get("color") if d.get("type") in ("s", "fs") else None
        fill = d.get("fill") if d.get("type") in ("f", "fs") else None
        if (stroke is not None and not _is_white(stroke)) or (fill is not None and not _is_white(fill)):
            out.append(r)
    for im in page.get_image_info():
        r = pymupdf.Rect(im["bbox"])
        if not (r.width >= full.width * 0.95 and r.height >= full.height * 0.95):
            out.append(r)
    return out


def place(page, text: str, font, cfg: dict) -> tuple[object, float]:
    """(글자 상자 Rect, 글자 크기 pt). 오른쪽 끝 right_mm·위 top_mm 고정, 겹치면 줄임. 못 놓으면 StampError."""
    import pymupdf
    right = page.rect.width - float(cfg["right_mm"]) * MM
    top = float(cfg["top_mm"]) * MM
    obs = obstacles(page)
    size = float(cfg["font_pt"])
    while size >= MIN_PT - 1e-9:
        w = font.text_length(text, fontsize=size)
        h = (font.ascender - font.descender) * size
        box = pymupdf.Rect(right - w, top, right, top + h)
        if box.x0 >= 0 and box.y1 <= page.rect.height:
            grown = pymupdf.Rect(box.x0 - PAD_PT, box.y0 - PAD_PT, box.x1 + PAD_PT, box.y1 + PAD_PT)
            if not any(grown.intersects(o) for o in obs):
                return box, size
        size -= STEP_PT
    raise StampError(f"오른쪽 위 여백 부족 ({cfg['font_pt']}pt→{MIN_PT}pt 줄여도 기존 내용과 겹침)")


def stamp_pdf(src, name: str, cfg: dict | None = None, dst=None, font_path=None) -> Path:
    """src PDF 각 쪽 오른쪽 위에 거래처명 → dst(기본 <원본명>_인쇄.pdf). 원본은 그대로. 실패면 StampError."""
    try:
        import pymupdf
    except ImportError as e:   # 설치 안 됨
        raise StampError("PyMuPDF(pymupdf) 없음") from e
    cfg = {**DEFAULTS, **(cfg or {})}
    text = stamp_name(name)
    if not text:
        raise StampError("거래처명 없음")
    fp = Path(font_path) if font_path else find_font()
    if not fp.exists():
        raise StampError(f"글꼴 없음: {fp}")
    font = pymupdf.Font(fontfile=str(fp))
    dst = Path(dst) if dst else stamped_path(src)
    try:
        doc = pymupdf.open(str(src))
    except Exception as e:  # noqa: BLE001
        raise StampError(f"PDF 열기 실패: {e}") from e
    try:
        if doc.page_count == 0:
            raise StampError("빈 PDF")
        for page in doc:
            box, size = place(page, text, font, cfg)
            page.insert_font(fontname="stampk", fontfile=str(fp))
            page.insert_text(pymupdf.Point(box.x0, box.y0 + font.ascender * size), text, fontname="stampk",
                             fontsize=size, color=(0, 0, 0))
        try:
            doc.subset_fonts()   # 맑은 고딕 전체(수 MB) 대신 쓴 글자만
        except Exception:  # noqa: BLE001
            pass
        dst.parent.mkdir(parents=True, exist_ok=True)
        doc.save(str(dst), garbage=3, deflate=True)
    finally:
        doc.close()
    return dst


def stamp_for_print(pdf, name: str, cfg: dict | None, log=None) -> Path:
    """인쇄 직전: enabled면 스탬프 사본 경로, 꺼져 있거나 실패면 원본 경로 (실패는 log(WARNING 글자))."""
    cfg = {**DEFAULTS, **(cfg or {})}
    if not cfg.get("enabled"):
        return Path(pdf)
    try:
        return stamp_pdf(pdf, name, cfg)
    except Exception as e:  # noqa: BLE001 — 스탬프 때문에 인쇄가 막히면 안 됨
        if log is None:
            from loguru import logger
            log = logger.warning
        log(f"거래처명 스탬프 실패 — 원본 인쇄: {Path(pdf).name} {name!r}: {e}")
        return Path(pdf)


def render_png(pdf, png, dpi: int = 110, page: int = 0) -> Path:
    """확인용: PDF 한 쪽 → PNG (인쇄 안 함)."""
    import pymupdf
    png = Path(png)
    png.parent.mkdir(parents=True, exist_ok=True)
    with pymupdf.open(str(pdf)) as doc:
        doc[page].get_pixmap(dpi=dpi).save(str(png))
    return png
