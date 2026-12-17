"""결과물: 제출용 PDF + 검토 JPG (왼쪽 손글씨 조각 | 오른쪽 읽은 값, [확인] 칸은 빨간 테두리)."""
from __future__ import annotations

from pathlib import Path

import cv2
from PIL import Image, ImageDraw, ImageFont

from cert import forms
from cert.reader import Report, Tile

COLS, TILE_W, TILE_H, CROP_W = 3, 760, 120, 420
RED, GRAY = (215, 0, 0), (170, 170, 170)


def _font(size: int, bold: bool = False):
    return ImageFont.truetype(forms.FONT_FILES["KRB" if bold else "KR"], size)


def _fit(draw, text: str, size: int, room: int):
    while size > 11 and draw.textlength(text, font=_font(size, True)) > room:
        size -= 1
    return _font(size, True)


def _tile(t: Tile) -> Image.Image:
    im = Image.new("RGB", (TILE_W, TILE_H), "white")
    d = ImageDraw.Draw(im)
    if t.crop is not None:
        a = Image.fromarray(cv2.cvtColor(t.crop, cv2.COLOR_BGR2RGB))
        a.thumbnail((CROP_W - 12, TILE_H - 12))
        im.paste(a, (6, (TILE_H - a.height) // 2))
    x, room = CROP_W + 8, TILE_W - CROP_W - 18
    d.text((x, 8), t.label, font=_fit(d, t.label, 18, room), fill=(110, 110, 110))
    value = " ".join(t.value.split()) or "(빈칸)"
    d.text((x, 30 if t.note else 36), value, font=_fit(d, value, 34, room), fill="black" if t.value else GRAY)
    if t.note:
        d.text((x, 74), t.note, font=_fit(d, t.note, 15, room), fill=(90, 90, 90))
    if t.reason:
        why = "[확인] " + t.reason
        d.text((x, 93 if t.note else 88), why, font=_fit(d, why, 18, room), fill=RED)
    d.rectangle((1, 1, TILE_W - 2, TILE_H - 2), outline=RED if t.reason else GRAY, width=5 if t.reason else 1)
    return im


def _title(d, r: Report) -> None:
    d.text((14, 10), f"{r.client or '(수신 미상)'}   {r.report_no}   검사 {r.day.isoformat()}", font=_font(32, True), fill="black")


def retitle(jpg, r: Report, to) -> None:
    """이미 만든 검토 그림의 첫 줄(보고서 번호)만 새로."""
    with Image.open(jpg) as src:
        im = src.convert("RGB")
    d = ImageDraw.Draw(im)
    d.rectangle((0, 0, im.width, 54), fill="white")
    _title(d, r)
    im.save(to, quality=88)


def review_image(r: Report) -> Image.Image:
    n = (len(r.tiles) + COLS - 1) // COLS
    top = 96
    im = Image.new("RGB", (COLS * (TILE_W + 10) + 10, top + n * (TILE_H + 10) + 10), "white")
    d = ImageDraw.Draw(im)
    _title(d, r)
    k = len(r.checks)
    d.text((14, 56), "왼쪽 손글씨 · 오른쪽 읽은 값 — " + (f"확인 {k}칸 (빨간 테두리)" if k else "확인할 칸 없음"),
           font=_font(22), fill=RED if k else (90, 90, 90))
    for i, t in enumerate(r.tiles):
        im.paste(_tile(t), (10 + (i % COLS) * (TILE_W + 10), top + (i // COLS) * (TILE_H + 10)))
    return im


def write(r: Report, folder) -> tuple[Path, Path]:
    """folder 에 <이름>.pdf 와 <이름>_검토.jpg → (pdf, jpg)."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    pdf = forms.filled_pdf(folder / f"{r.base_name}.pdf", r.kind, r.pages, r.report_no, r.meta)
    jpg = folder / f"{r.base_name}_검토.jpg"
    review_image(r).save(jpg, quality=88)
    return pdf, jpg
