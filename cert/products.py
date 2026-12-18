"""나까조·해길 제빙기 파이프: 빈 괄호 기본 공차와 품목표(config/cert_types.yaml) 대조. 대조는 알리기만 — 값은 안 바꿈."""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import yaml

from cert import values

TYPES_YAML = Path(__file__).resolve().parent.parent / "config" / "cert_types.yaml"
NAMES = {"P": "나까조", "H": "해길상사"}        # 이 규칙을 쓰는 양식 → 문자에 쓰는 이름
DEFAULT_TOL = "45.43 +0~+0.05"                # 공차 괄호가 비었을 때


@dataclass(frozen=True)
class Product:
    type: str
    tol: values.Tol
    len: int
    angles: frozenset
    ra: tuple[Decimal, Decimal]

    @property
    def core(self) -> str:
        """글에서 찾을 이름: 'NF-C 50°(꼬부란 꼭지)' → 'NF-C'."""
        return self.type.split()[0] if self.type else ""

    @property
    def shown(self) -> str:
        name = re.sub(r"\s*\([^)]*[가-힣][^)]*\)", "", self.type).strip()
        return name or f"이름 없음 {self.len}L"


@dataclass(frozen=True)
class Written:
    """성적서에 적힌 것. 안 적힌 항목은 None/빈 값 — 대조하지 않음."""
    tol: values.Tol = values.Tol()
    angle: str = ""
    ra: tuple[Decimal | None, Decimal | None] = (None, None)
    spec: str = ""
    note: str = ""


def numbers(text) -> frozenset:
    return frozenset(Decimal(n) for n in re.findall(r"\d+(?:\.\d+)?", str(text or "")))


def load(path=None) -> list[Product]:
    rows = yaml.safe_load(Path(path or TYPES_YAML).read_text(encoding="utf-8"))["types"]
    out = []
    for r in rows:
        ra = sorted(numbers(values.point(r["ra"])))
        out.append(Product(str(r["type"] or ""), values.parse_tol(f"Ø{values.point(r['dia'])} {r['tol']}"), int(r["len"]),
                           numbers(r["angle"]), (ra[0], ra[-1])))
    return out


def _type_re(core: str) -> str:
    """'STO-401(No.2)' → 줄표·공백·괄호·점을 빼먹거나 달리 써도 맞는 식. '50K-B' 가 '150K-B' 에 걸리지 않게 앞뒤를 봄."""
    chars = re.findall(r"[0-9A-Za-z가-힣]", core)
    tail = r"(?!\d)" if chars[-1].isdigit() else "(?![A-Za-z])"
    return r"(?<![0-9A-Za-z])" + r"[\s\-_.()]*".join(chars) + tail


def find_type(products: list[Product], text: str) -> tuple[list[Product], str]:
    """글에 적힌 TYPE 의 줄들과, 그 이름을 뺀 글. 여럿 걸리면 긴 이름 (STO-401(No.2) > STO-401)."""
    for core in sorted({p.core for p in products if p.core}, key=len, reverse=True):
        if re.search(_type_re(core), text, re.I):
            return [p for p in products if p.core == core], re.sub(_type_re(core), " ", text, flags=re.I)
    return [], text


def find_length(spec: str, note: str = "") -> int | None:
    """길이: '300L'·'L300'·'×300'·'300mm', 규격 칸이면 따로 적힌 세 자리 수도. 못 정하면 None."""
    marked = r"(?:(?<![A-Za-z])L\s*=?|길이|[x×*])\s*(\d{2,4})(?![\d.]|\s*(?:개|ea|본))|(?<![\d.])(\d{2,4})\s*(?:L|mm)(?![a-z])"
    bare = r"(?<![\w.~+\-Ø/])(\d{3})(?![\w.°~]|\s*(?:개|ea|본|°|도))"
    for rx, text in ((marked, spec), (marked, note), (bare, spec)):
        hit = {int(a or b) for a, b in re.findall(rx + ("|(?!)()" if rx is bare else ""), text, re.I)}
        if hit:
            return hit.pop() if len(hit) == 1 else None
    return None


def _angle_ok(written: str, p: Product) -> bool:
    got = numbers(written)
    if "~" in written and len(got) == 2:
        return any(min(got) <= a <= max(got) for a in p.angles)
    return got <= p.angles


def mismatch(kind: str, w: Written, products: list[Product] | None = None) -> str:
    """품목표 어느 줄과도 안 맞으면 문자 글, 맞으면 ''. 한 줄이 적힌 항목 전부와 맞아야 맞는 것."""
    products = load() if products is None else products
    spec, note = values.clean(w.spec), values.clean(w.note)
    named, rest = find_type(products, spec + " \n " + note)
    spec, _, note = rest.partition("\n")
    length = find_length(spec, note)
    angle = values.clean(w.angle)
    angle = angle if numbers(angle) else ""

    def dev_ok(p):
        return w.tol.lo is None or (w.tol.lo, w.tol.hi) == (p.tol.lo, p.tol.hi)

    def checks(p):      # 앞일수록 '가까움' 에 중요 (지름 > 각도 > Ra > 길이 > 편차)
        return (w.tol.base is None or w.tol.base == p.tol.base,
                not angle or _angle_ok(angle, p),
                all(v is None or v == t for v, t in zip(w.ra, p.ra)),
                length is None or length == p.len,
                dev_ok(p))
    rows = named or products
    if any(all(checks(p)) for p in rows):
        return ""
    near = max(rows, key=lambda p: sum(k for k, ok in zip((8, 6, 4, 2, 1), checks(p)) if ok))    # 동점이면 앞 줄
    parts = [named[0].shown] if named else []
    if w.tol.base is not None:
        dev = "" if dev_ok(near) else " " + values.tol_show(w.tol.lo, w.tol.hi)
        parts.append(f"Ø{values.plain(w.tol.base)}{dev}")
    if angle:
        parts.append("각도 " + (angle if "°" in angle else angle + "°"))
    if w.ra != (None, None):
        parts.append("Ra " + "~".join("" if v is None else values.plain(v) for v in values.ra_pair(*w.ra)))
    if length:
        parts.append(f"길이 {length}")
    return f"{NAMES[kind]} 성적서 — 품목표와 불일치 ({' / '.join(parts)}, 가장 가까운 TYPE: {near.shown})"
