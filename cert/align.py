"""스캔 → A4 mm 격자: 300dpi 래스터, 코너마크 4개 검출, 원근 보정, QR 판독."""
from __future__ import annotations

import re
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from itertools import product
from pathlib import Path

import cv2
import numpy as np

from cert import CertError, forms

DPI = 300
PX = DPI / 25.4                       # 보정한 쪽의 1mm = 11.81 픽셀
PAGE_W, PAGE_H = round(210 * PX), round(297 * PX)
IMAGE_EXT = {".jpg", ".jpeg", ".png"}
SCAN_EXT = IMAGE_EXT | {".pdf"}
_C = [(x + forms.MARK / 2, t + forms.MARK / 2) for x, t in forms.MARKS]      # 코너마크 중심 (TL TR BL BR)
DST = np.float32([_C[0], _C[1], _C[3], _C[2]]) * PX                          # TL TR BR BL
MARK_W, MARK_H = _C[1][0] - _C[0][0], _C[2][1] - _C[0][1]                    # 중심 사이 189 × 276 mm
QR_RE = re.compile(re.escape(forms.QR_PREFIX) + r"([A-Z]+)-(v\d+)")
QR_SPOTS = ((181, 270), (181, 95), (181, 95 - forms.ROW_UP))
# 확정 시안 PDF(v1 7종)는 QR 그림 파일 이름이 같아 7쪽 모두 A-v1 로 찍혔다. 그걸 인쇄한 종이가 있으므로 A-v1 은 그림·표 선으로 확인.
UNSURE_QR = ("A", "v1")
FORM_MARGIN = 0.4                     # 그 양식에만 있는 선이 보이는 비율 − 상대 양식에만 있는 선이 보이는 비율
_CMP = (840, 1188)                    # 비교용 크기 (1mm = 4픽셀)


@dataclass
class Aligned:
    img: np.ndarray      # BGR, PAGE_W × PAGE_H
    kind: str
    version: str
    note: str = ""       # QR 과 종이가 달라 종이대로 읽은 경우


def load_pages(path) -> list[np.ndarray]:
    """PDF(모든 쪽)·JPG·PNG → BGR 그림들. PDF 는 300dpi."""
    path = Path(path)
    if path.suffix.lower() == ".pdf":
        import pymupdf
        out = []
        try:
            with pymupdf.open(path) as doc:
                for page in doc:
                    p = page.get_pixmap(dpi=DPI, alpha=False, colorspace=pymupdf.csRGB)
                    a = np.frombuffer(p.samples, np.uint8).reshape(p.height, p.stride)[:, :p.width * 3]
                    out.append(cv2.cvtColor(a.reshape(p.height, p.width, 3), cv2.COLOR_RGB2BGR))
        except (RuntimeError, ValueError) as e:
            raise CertError(f"[파일 열기 실패] {e}") from e
        return out
    from PIL import Image, ImageOps
    try:
        with Image.open(path) as im:
            return [cv2.cvtColor(np.asarray(ImageOps.exif_transpose(im).convert("RGB")), cv2.COLOR_RGB2BGR)]
    except (OSError, ValueError) as e:
        raise CertError(f"[파일 열기 실패] {e}") from e


def is_blank(img: np.ndarray) -> bool:
    """빈 쪽(양면 스캔 뒷면 등): 가장자리 5%를 뺀 안쪽에 어두운 점이 거의 없음."""
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    h, w = g.shape
    g = g[h // 20:h - h // 20, w // 20:w - w // 20]
    return float((g < int(np.median(g)) - 70).mean()) < 0.0005


def _candidates(gray: np.ndarray, thr: int, side: float) -> list[tuple[float, float]]:
    """검은 정사각형(약 5mm)들의 중심."""
    _, bw = cv2.threshold(gray, thr, 255, cv2.THRESH_BINARY_INV)
    n, lab, st, cen = cv2.connectedComponentsWithStats(bw, connectivity=8)
    out = []
    for i in range(1, n):
        x, t, w, h, area = st[i]
        if not (0.65 * side < w < 1.6 * side and 0.65 * side < h < 1.6 * side):
            continue
        pts = cv2.findNonZero((lab[t:t + h, x:x + w] == i).astype(np.uint8))
        (_, (rw, rh), _) = cv2.minAreaRect(pts)
        rw, rh = rw + 1, rh + 1
        if min(rw, rh) / max(rw, rh) > 0.8 and area / (rw * rh) > 0.85:
            out.append((float(cen[i][0]), float(cen[i][1])))
    return out


def _score(q: np.ndarray) -> float | None:
    """네 점(TL TR BR BL)이 코너마크 사각형 모양인가 — 어긋난 정도(작을수록 좋음), 아니면 None."""
    top, right, bottom, left = (float(np.linalg.norm(q[(i + 1) % 4] - q[i])) for i in range(4))
    d1, d2 = float(np.linalg.norm(q[2] - q[0])), float(np.linalg.norm(q[3] - q[1]))
    if min(top, right, bottom, left) < 1:
        return None
    ratio = (right + left) / (top + bottom)
    want = MARK_H / MARK_W
    err = [abs(top / bottom - 1), abs(left / right - 1), abs(d1 / d2 - 1), min(abs(ratio / want - 1), abs(ratio * want - 1))]
    return sum(err) if max(err) < 0.05 else None


def find_marks(img: np.ndarray) -> np.ndarray | None:
    """코너마크 4개 중심 (그림에서 왼쪽위·오른쪽위·오른쪽아래·왼쪽아래). 못 찾으면 None."""
    gray = cv2.GaussianBlur(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), (3, 3), 0)
    h, w = gray.shape
    side = forms.MARK * max(h, w) / 297
    otsu, _ = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    for thr in dict.fromkeys((int(otsu), 110, 80, 150)):
        cand = _candidates(gray, thr, side)
        near = []
        for cx, cy in ((0, 0), (w, 0), (w, h), (0, h)):
            zone = [p for p in cand if abs(p[0] - cx) < 0.25 * w and abs(p[1] - cy) < 0.25 * h]
            near.append(sorted(zone, key=lambda p: (p[0] - cx) ** 2 + (p[1] - cy) ** 2)[:4])
        best = None
        for combo in product(*near):
            q = np.float32(combo)
            s = _score(q)
            if s is not None and (best is None or s < best[0]):
                best = (s, q)
        if best:
            return best[1]
    return None


def warp(img: np.ndarray, quad: np.ndarray) -> np.ndarray:
    m = cv2.getPerspectiveTransform(np.float32(quad), DST)
    return cv2.warpPerspective(img, m, (PAGE_W, PAGE_H), flags=cv2.INTER_AREA if img.shape[0] > PAGE_H * 1.3
                               else cv2.INTER_CUBIC, borderValue=(255, 255, 255))


def _decode(img: np.ndarray) -> str:
    try:
        text, *_ = cv2.QRCodeDetector().detectAndDecode(img)
    except cv2.error:
        text = ""
    if text:
        return text
    try:
        from pyzbar import pyzbar   # zbar DLL 이 없으면 ImportError/OSError
        got = pyzbar.decode(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
        return got[0].data.decode("utf-8", "replace") if got else ""
    except (ImportError, OSError):
        return ""


def read_qr(page: np.ndarray) -> str:
    """보정한 쪽의 QR 자리(아래 오른쪽, 태승 그림 띠 — v3 부터 조금 위) → 글자. 없으면 ''."""
    for x, t in QR_SPOTS:
        a = _spot(page, x, t)
        if a.size and (text := _decode(a) or _decode(cv2.resize(a, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC))):
            return text
    return ""


def _dark(page: np.ndarray, thr: int) -> np.ndarray:
    g = cv2.cvtColor(cv2.resize(page, _CMP, interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
    return (g < thr).astype(np.uint8)


@lru_cache(maxsize=1)
def _own_lines() -> dict[tuple[str, str], np.ndarray]:
    """(가, 나) → v1 빈 양식 '가' 에는 있고 '나' 에는 없는 인쇄 자리."""
    with tempfile.TemporaryDirectory() as d:
        pages = load_pages(forms.blank_pdf(Path(d) / "v1.pdf", list(forms.DRAFT_PDF), version="v1"))
    ink = {k: _dark(p, 170) for k, p in zip(forms.DRAFT_PDF, pages)}
    wide = {k: cv2.dilate(v, np.ones((7, 7), np.uint8)) for k, v in ink.items()}
    return {(a, b): (ink[a] > 0) & (wide[b] == 0) for a in ink for b in ink if a != b}


def printed_kind(page: np.ndarray) -> str:
    """보정한 쪽에 실제로 인쇄된 v1 양식의 종류 (QR 을 안 봄). 확실하지 않으면 ''."""
    ink = cv2.dilate(_dark(page, 190), np.ones((5, 5), np.uint8))
    own = _own_lines()
    seen = {ab: float(ink[m].mean()) for ab, m in own.items()}
    margin = {a: min(seen[a, b] - seen[b, a] for b in forms.DRAFT_PDF if b != a) for a in forms.DRAFT_PDF}
    best = max(margin, key=margin.get)
    return best if margin[best] >= FORM_MARGIN else ""


def _checked(page: np.ndarray, kind: str, version: str) -> Aligned:
    if (kind, version) != UNSURE_QR:
        return Aligned(page, kind, version)
    real = printed_kind(page)
    if not real:
        raise CertError(f"[양식 QR 다름] QR 은 {kind}-{version} 인데 인쇄된 그림·표가 안 맞음")
    if real == kind:
        return Aligned(page, kind, version)
    return Aligned(page, real, forms.DRAFT if real in forms.DRAFT_KINDS else "v1",
                   f"QR 은 {kind}-{version} 인데 종이는 {real} 양식 · 종이대로 읽음 (QR 이 잘못 찍힌 시안 인쇄본)")


def _spot(page: np.ndarray, x: float, t: float) -> np.ndarray:
    return page[int((t - 3) * PX):int((t + 17) * PX), int((x - 3) * PX):int((x + 17) * PX)]


def qr_finders(page: np.ndarray) -> int:
    """보정한 쪽의 QR 정위치(일반 양식 오른쪽 아래, 태승·신명 그림 띠 오른쪽 위)에 보이는 QR 찾기 무늬(겹친 정사각형
    3겹) 수 — 자리마다 센 것 중 큰 값 (0~3). 글자를 읽지 않으므로 흐려도 위치는 앎."""
    best = 0
    for x, t in QR_SPOTS:
        a = _spot(page, x, t)
        if not a.size:
            continue
        g = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY)
        _, bw = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
        cs, hier = cv2.findContours(bw, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
        if hier is None:
            continue
        hier = hier[0]
        found = []
        for i, c in enumerate(cs):
            kid = hier[i][2]
            grand = hier[kid][2] if kid >= 0 else -1
            if grand < 0:
                continue
            x0, y0, w, h = cv2.boundingRect(c)
            outer, inner = cv2.contourArea(c), cv2.contourArea(cs[grand])
            if not (1.5 * PX < w < 8 * PX and 0.8 < w / h < 1.25 and inner > 0 and 3 < outer / inner < 12):
                continue
            cx, cy = x0 + w / 2, y0 + h / 2
            if all(abs(cx - fx) > w / 2 or abs(cy - fy) > h / 2 for fx, fy in found):
                found.append((cx, cy))
        best = max(best, min(3, len(found)))
    return best


def orient(img: np.ndarray, quad: np.ndarray) -> list[np.ndarray]:
    """코너마크로 보정한 쪽들을 방향 후보 순으로. 코너마크는 네 모서리가 똑같아 방향을 모르므로, 0·90·180·270° 중
    QR 이 양식의 정위치에 오는 쪽이 앞 (반대편에 있으면 180°, 가로 스캔이면 90°/270° 돌린 것). 세로·가로는 마크
    사각형 모양으로 먼저 고르고, 그 둘에 QR 이 안 보이면 나머지 둘도 봄."""
    sides = [np.linalg.norm(quad[(i + 1) % 4] - quad[i]) for i in range(4)]
    turns = (0, 2, 1, 3) if sides[1] > sides[0] else (1, 3, 0, 2)      # 세로로 섰으면 0·180° 먼저, 누웠으면 90·270°
    seen: list[tuple[int, int, np.ndarray]] = []
    for i, k in enumerate(turns):
        page = warp(img, np.roll(quad, -k, axis=0))
        seen.append((qr_finders(page), -i, page))
        if i == 1 and max(n for n, _, _ in seen) >= 2:
            break
    seen.sort(key=lambda s: (s[0], s[1]), reverse=True)
    return [page for _, _, page in seen]


def align(img: np.ndarray) -> Aligned:
    """한 쪽 정렬 + 방향 바로 세우기 + 양식 판별 (QR 위치로 방향 → QR 글자로 종류)."""
    quad = find_marks(img)
    if quad is None:
        raise CertError("[정렬 실패] 코너마크 4개를 못 찾음")
    other = ""
    for page in orient(img, quad):
        text = read_qr(page)
        m = QR_RE.search(text)
        if m and m.group(1) in forms.KINDS:
            return _checked(page, m.group(1), m.group(2))
        other = other or text
    raise CertError("[양식 QR 다름] " + other[:40] if other else "[양식 QR 못 읽음]")


def draw_fields(al: Aligned) -> np.ndarray:
    """정렬된 쪽 위에 그 양식의 모든 칸을 이름과 함께 빨간 사각형으로 (cert read --debug)."""
    out = al.img.copy()
    for fid, f in forms.load_layout(al.kind, al.version)["fields"].items():
        x, t, w, h = f["rect"]
        a, b = (round(x * PX), round(t * PX)), (round((x + w) * PX), round((t + h) * PX))
        cv2.rectangle(out, a, b, (0, 0, 255), 2)
        cv2.putText(out, fid, (a[0] + 4, a[1] + 18), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 255), 1, cv2.LINE_AA)
    cv2.putText(out, f"{al.kind}-{al.version}", (round(90 * PX), round(12 * PX)), cv2.FONT_HERSHEY_SIMPLEX, 1.5,
                (0, 0, 255), 3, cv2.LINE_AA)
    return out


def crop(page: np.ndarray, rect, margin: float = 2.0, hide=None) -> np.ndarray:
    """칸(mm)을 여유 margin 두고 잘라냄. 여유 부분은 옅게 (이웃 칸 글씨와 구분). hide(QR) 자리는 흰색."""
    x, t, w, h = rect
    x0, y0 = max(0, int((x - margin) * PX)), max(0, int((t - margin) * PX))
    x1, y1 = min(PAGE_W, int((x + w + margin) * PX)), min(PAGE_H, int((t + h + margin) * PX))
    out = page[y0:y1, x0:x1].copy()
    if hide:
        hx, ht, hw, hh = (int(v * PX) for v in hide)
        out[max(0, ht - 6 - y0):max(0, ht + hh + 6 - y0), max(0, hx - 6 - x0):max(0, hx + hw + 6 - x0)] = 255
    ix0, iy0 = int(x * PX) - x0, int(t * PX) - y0
    ix1, iy1 = int((x + w) * PX) - x0, int((t + h) * PX) - y0
    pale = (out * 0.45 + 255 * 0.55).astype(np.uint8)
    pale[iy0:iy1, ix0:ix1] = out[iy0:iy1, ix0:ix1]
    return pale


def ink_mm2(page: np.ndarray, rect, border: bool, hide=None) -> float:
    """칸 안쪽에 쓰인 획 넓이(mm²) — 테두리·이웃 글자에 안 걸리게 안쪽만 봄."""
    x, t, w, h = rect
    d = 1.2 if border else 0.5
    a = cv2.cvtColor(crop(page, (x + d, t + d, w - 2 * d, h - 2 * d), 0, hide), cv2.COLOR_BGR2GRAY)
    if not a.size:
        return 0.0
    return float((a < min(int(np.median(a)) - 50, 185)).sum()) / PX ** 2
