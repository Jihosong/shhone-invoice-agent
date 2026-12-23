"""읽은 글자 → 제출용 값. 값 정규화(공차·조도·각도·날짜)와 범위 검사. 전부 순수 함수, 숫자는 Decimal."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

NA = "N/A"
D0 = Decimal(0)
NUM = r"(?:(?:0|[1-9]\d*)(?:\.\d+)?|\.\d+)"
_NA_RE = re.compile(r"^n\s*[/.\\]?\s*a\.?$", re.I)
_NONE_RE = re.compile(r"^(?:(?:해당)?없음|-+|[x×✕])$", re.I)
_NUM_RE = re.compile(rf"^{NUM}$")
_SIGNED_RE = re.compile(rf"^([+-]?)({NUM})$")
_FULL_RE = re.compile(rf"^Ø?({NUM})([+-]|\|)({NUM})$")  # 57.15+0.025 (부호를 빠뜨린 '57.15 0.025' 는 +)
_RANGE_RE = re.compile(rf"^({NUM})~({NUM})$")
NEAR = Decimal(2)                                        # 치수 − 기준값이 이보다 크면 같은 치수로 안 봄


def clean(text) -> str:
    """모양만 정리: 전각→반각, 지름 기호 → Ø, 긴 빼기표 → -, 물결 → ~, N/A 통일."""
    s = unicodedata.normalize("NFKC", str(text or "")).strip()
    s = re.sub("[φΦϕ⌀ø∅]", "Ø", s)
    s = re.sub("[−–—‐‑]", "-", s)
    s = re.sub("[〜～∼˜]", "~", s)
    s = s.replace("º", "°").replace("˚", "°")
    s = re.sub(r"[ \t]+", " ", s)
    return NA if _NA_RE.match(s) else s


def is_none(text) -> bool:
    """'해당 없음' 표시만 쓴 글자인가: N/A·NA·없음·-·X (빈칸은 아님)."""
    s = clean(text)
    return s == NA or bool(_NONE_RE.match(re.sub(r"\s", "", s)))


def tight(text) -> str:
    """공백 없앤 글자. 숫자와 숫자 사이 공백은 '|' 로 남김 ('45.43 0' 이 45.430 이 되지 않게)."""
    s = re.sub(r"(?<=\d)\s+(?=\d)", "|", clean(text))
    s = re.sub(r"\s+", "", s)
    return re.sub(r"(?<=\d),(?=\d)", ".", s)             # 소수점을 쉼표로 쓴 것


def dec(s) -> Decimal:
    return Decimal(str(s))


def plain(d: Decimal) -> str:
    return format(d, "f")


def signed(d: Decimal) -> str:
    """편차 표기: +0.025 / -0.01 / 0."""
    return "0" if d == 0 else ("+" if d > 0 else "-") + plain(abs(d))


# ---------------------------------------------------------------- 공차·범위
@dataclass(frozen=True)
class Tol:
    base: Decimal | None = None
    lo: Decimal | None = None
    hi: Decimal | None = None
    base_text: str = ""


def _sgn(sign: str, num: str) -> Decimal:
    return -dec(num) if sign == "-" else dec(num)


NUMC = r"(?:(?:0|[1-9]\d*)(?:[.,]\d+)?|\.\d+)"           # 쉼표 소수점(0,025)까지 받는 숫자
UNSIGNED = "부호 없음 (+ 로 읽음)"


def point(text) -> str:
    """숫자 안의 쉼표는 소수점 (인도네시아식 0,025 → 0.025). 천 단위 구분은 성적서 숫자에 없음."""
    return re.sub(r"(?<=\d),(?=\d)", ".", str(text or ""))


@dataclass(frozen=True)
class Pair:
    """공차 범위 하나. lo ≤ hi (범위 검사용), texts = 제출용 앞·뒤 글자 (0 이 있으면 0 이 앞, 0 에도 부호),
    own = 쓴 칸 차례대로의 글자, unsigned = 쓴 칸 차례대로 '부호를 안 써 + 로 읽음'."""
    lo: Decimal
    hi: Decimal
    texts: tuple[str, str]
    own: tuple[str, str]
    unsigned: tuple[bool, bool]

    @property
    def text(self) -> str:
        return "~".join(self.texts)


def pair(sa: str, na: str, sb: str, nb: str, plus: bool = False) -> Pair:
    """(부호, 숫자) 둘 → 공차 범위. 모든 공차 표기(규격·Tolerance 줄·P/H 괄호·품목표)가 이것을 씀.
    · 한쪽이 0: 0 이 앞, 둘 다 0 아닌 쪽의 부호 (그쪽에 부호가 없으면 0 에 쓴 부호, 그것도 없으면 +)
      '0.00~0.025'·'0~+0.025'·'+0.025~0'·'+0~0.025' → '+0~+0.025', '-0.025~0'·'0~-0.025'·'-0~0.025' → '-0~-0.025'
    · 둘 다 0 아님: 작은 값이 앞, 각 값에 부호. 부호를 안 쓴 값은 + 로 보되 unsigned (plus = + 가 인쇄된 양식)."""
    sa, sb = (sa or "+", sb or "+") if plus else (sa, sb)
    na, nb = point(na), point(nb)
    va, vb = dec(na), dec(nb)
    if va == 0 or vb == 0:
        s_other, n_other, s_zero = (sb, nb, sa) if va == 0 else (sa, na, sb)
        s = s_other if dec(n_other) else ""
        s = s or s_zero or s_other or "+"
        other = dec(n_other)
        z, o = s + "0", s + ("0" if other == 0 else plain(abs(other)))
        lo, hi = sorted((D0, -abs(other) if s == "-" else abs(other)))
        return Pair(lo, hi, (z, o), (z, o) if va == 0 else (o, z), (False, False))
    x, y = _sgn(sa or "+", na), _sgn(sb or "+", nb)
    lo, hi = sorted((x, y))
    return Pair(lo, hi, (signed(lo), signed(hi)), (signed(x), signed(y)), (not sa, not sb))


def pair_of(a, b, plus: bool = False) -> Pair | None:
    """칸 둘(태승 Tolerance 줄 하한·상한)의 글자 → Pair. 하나라도 숫자가 아니면 None."""
    ma, mb = (re.match(rf"^([+-]?)({NUM})$", tight(t)) for t in (a, b))
    return pair(*ma.groups(), *mb.groups(), plus) if ma and mb else None


# 글 속 공차 범위: 부호 있는 값은 치수 바로 뒤에 붙어도(25.4-0.0~-0.025) 되고, 부호 없는 값은 앞이 숫자·Ø·글자가 아니어야 함
# (Ø45.5~45.53 · Ra0.8~1.0 · 각도 25~35 는 공차가 아님).
_TOL_IN = re.compile(rf"(?:(?<![\w.,Ø+-])|(?<=[\d)])(?=[+-]))(?<![Rr][Aa]\s)(?<![Rr][Aa][:=])"
                     rf"([+-]?)\s*({NUMC})\s*~\s*([+-]?)\s*({NUMC})(?![\d.,])")
_RA_IN = re.compile(rf"(Ra\s*[:=]?\s*)({NUMC})(\s*~\s*)({NUMC})(?![\d.,])", re.I)


def norm_tol(text, known: bool = False) -> tuple[str, bool]:
    """글 속 공차 범위를 pair 표기로 → (글, 부호를 짐작했나). known = 공차만 쓰는 칸 (P/H 괄호):
    부호 없는 두 값(0.01~0.03)도 공차로 보고 + 로 읽음. 아니면(규격·비고) 부호도 0 도 없는 범위는 공차인지 몰라 그대로."""
    guessed = False

    def fix(m):
        nonlocal guessed
        sa, na, sb, nb = m.groups()
        a, b = dec(point(na)), dec(point(nb))
        if max(a, b) >= NEAR or (not known and not (sa or sb) and a and b):
            return m.group(0)
        p = pair(sa, na, sb, nb)
        guessed = guessed or any(p.unsigned)
        return p.text
    return _TOL_IN.sub(fix, clean(text)), guessed


def norm_ra(text) -> str:
    """글 속 'Ra 0.3~0.2' → 'Ra 0.2~0.3' (작은 값이 앞). 값 하나·한쪽만 적힌 것은 그대로."""
    def fix(m):
        a, b = point(m.group(2)), point(m.group(4))
        if dec(a) > dec(b):
            a, b = b, a
        return f"{m.group(1)}{a}{m.group(3)}{b}"
    return _RA_IN.sub(fix, clean(text))


def norm_spec(text) -> str:
    """규격 칸: 쉼표 소수점 → 공차 범위 표기 → Ra 차례."""
    s = clean(text)
    return norm_ra(norm_tol(point(s))[0]) if s != NA else s


def ra_pair(lo, hi) -> tuple[Decimal | None, Decimal | None]:
    """조도 하한·상한 (둘 다 있으면 작은 값이 앞)."""
    return tuple(sorted((lo, hi))) if lo is not None and hi is not None else (lo, hi)


def tol_show(lo: Decimal, hi: Decimal) -> str:
    """숫자 하한·상한 → 제출 표기 ('+0~+0.05', '-0~-0.025', '-0.01~+0.02')."""
    return pair("-" if lo < 0 else "+", plain(abs(lo)), "-" if hi < 0 else "+", plain(abs(hi))).text


def parse_tol(text) -> Tol:
    """'Ø45.43 +0~+0.05' · '45.5~45.53' · 'Ø25.4-0.0~-0.025' · 'Ø30 ±0.02' · 'Ø185+0.03' → 기준값·하한·상한.
    기준값이 둘 이상이라 하나로 못 정하면 base=None (추측하지 않음)."""
    s = tight(text)
    if not s or s == NA:
        return Tol()
    found = re.findall(rf"Ø({NUM})(?=([+±-]?))", s)
    bases = [b for b, _ in found]
    if not bases:   # Ø 를 안 쓴 것: 맨 앞 숫자만 (Ra·각도·길이 숫자를 기준값으로 잘못 잡지 않게)
        m = re.match(rf"({NUM})(?!\d)", s)
        bases = [m.group(1)] if m and dec(m.group(1)) >= 3 else []
    uniq = list(dict.fromkeys(bases))
    if len(uniq) == 2 and re.search(rf"Ø{re.escape(uniq[0])}~Ø?{re.escape(uniq[1])}", s):
        uniq = uniq[:1]                                  # Ø45.5~Ø45.53
    if len(uniq) > 1:
        with_tol = list(dict.fromkeys(b for b, sg in found if sg))
        uniq = with_tol if len(with_tol) == 1 else []
    base = uniq[0] if uniq else None
    rest = s.split(base, 1)[1] if base else ("" if bases else s)
    if base is None and bases:
        return Tol()
    rest = rest.removeprefix("|")
    lo = hi = None
    if base and (m := re.match(rf"~Ø?({NUM})", rest)) and D0 < dec(m.group(1)) - dec(base) < 1:
        lo, hi = D0, dec(m.group(1)) - dec(base)
    elif m := re.match(rf"\(?±({NUM})", rest):
        lo, hi = -dec(m.group(1)), dec(m.group(1))
    elif m := re.match(rf"\(?([+-]?)({NUM})(?:~([+-]?)|/([+-]))({NUM})", rest):
        p = pair(m.group(1), m.group(2), m.group(3) or m.group(4) or "", m.group(5))
        lo, hi = p.lo, p.hi
    elif m := re.match(rf"\(?([+-])({NUM})", rest):
        lo, hi = sorted((D0, _sgn(m.group(1), m.group(2))))
    if lo is not None and max(abs(lo), abs(hi)) > NEAR:
        lo = hi = None
    return Tol(dec(base) if base else None, lo, hi, base or "")


def parse_limit(text) -> Decimal | None:
    s = re.sub(r"^(Ra)", "", tight(text), flags=re.I)
    return dec(s) if _NUM_RE.match(s) else None


def parse_ra_range(text) -> tuple[Decimal | None, Decimal | None]:
    """규격 글 속 'Ra0.8~1.0' → (0.8, 1.0). 범위가 아니면 (None, None)."""
    m = re.search(rf"Ra({NUM})~({NUM})", tight(text), re.I)
    return ra_pair(dec(m.group(1)), dec(m.group(2))) if m else (None, None)


def parse_angle(text, spread=5) -> tuple[Decimal | None, Decimal | None]:
    """각도 힌트: '25~35' 그대로, '30±3', 값 하나 '30' 이면 ±spread."""
    spread = dec(spread)
    s = re.sub(r"[°도]", "", tight(text))
    if m := _RANGE_RE.match(s):
        return dec(m.group(1)), dec(m.group(2))
    if m := re.match(rf"^({NUM})±({NUM})$", s):
        return dec(m.group(1)) - dec(m.group(2)), dec(m.group(1)) + dec(m.group(2))
    return (dec(s) - spread, dec(s) + spread) if _NUM_RE.match(s) else (None, None)


def outside(v: Decimal | None, lo, hi) -> bool:
    return v is not None and ((lo is not None and v < lo) or (hi is not None and v > hi))


# ---------------------------------------------------------------- 측정값
@dataclass
class Val:
    text: str                          # 제출용에 쓸 글자
    nums: tuple[Decimal, ...] = ()     # 범위 검사할 숫자 (편차·Ra·각도)
    problem: str = ""                  # 사람이 볼 이유 ('' = 문제 없음)
    base: str = ""                     # 칸에 적힌 기준값


def split_dev(text, base: Decimal | None) -> tuple[Decimal | None, str, str]:
    """측정 칸 글자 → (편차, 칸에 적힌 기준값, 문제). '57.15+0.025'·'57.175'·'+0.025'·'0.025' 모두 0.025."""
    s = tight(text).replace("±0", "0")
    if m := _FULL_RE.match(s):
        why = f"기준값 {m.group(1)} ≠ {plain(base)}" if base is not None and dec(m.group(1)) != base else ""
        return _sgn(m.group(2), m.group(3)), m.group(1), why
    if not (m := _SIGNED_RE.match(s.removeprefix("Ø"))):
        return None, "", "숫자 아님"
    v = _sgn(m.group(1), m.group(2))
    if m.group(1) or (abs(v) < 1 and not s.startswith("Ø")):
        return (v, "", "") if abs(v) <= NEAR else (None, "", "편차가 너무 큼")
    if base is None:
        return None, "", "기준값을 몰라 편차로 못 바꿈"
    if abs(v - base) <= NEAR:
        return v - base, "", ""
    return None, "", f"기준값 {plain(base)} 과 안 맞음"


_DEV_RANGE_RE = re.compile(rf"^(?:Ø?({NUM})(?=[+|-]))?\|?([+-]?{NUM})~([+-]?{NUM})$")


def dev_range(text, base: Decimal | None) -> tuple[Pair, str, str] | None:
    """측정 칸의 범위 '+0.01~+0.03' (여러 개를 한 장으로 보고할 때) → (Pair, 칸에 적힌 기준값, 문제).
    양 끝은 단일 값과 같은 규칙(split_dev)으로 편차가 됨. 범위 모양이 아니면 None."""
    m = _DEV_RANGE_RE.match(tight(text).replace("±0", "0"))
    if not m:
        return None
    own, a, b = m.groups()
    if own and base is not None and dec(own) != base:
        return None, own, f"기준값 {own} ≠ {plain(base)}"
    (da, _, wa), (db, _, wb) = split_dev(a, base), split_dev(b, base)
    if da is None or db is None:
        return None, own or "", wa or wb
    return pair("-" if da < 0 else "+", plain(abs(da)), "-" if db < 0 else "+", plain(abs(db))), own or "", ""


def dev_value(text, base: Decimal | None, base_text: str, first: bool) -> Val:
    """태승·모베이스·씨에스엠: A열 X축 첫 칸만 'Ø기준값 편차', 나머지는 편차만. 범위도 같음 ('Ø57.15 +0.01~+0.03')."""
    s = clean(text)
    if s in ("", NA):
        return Val(s)
    if rng := dev_range(s, base):
        p, own, why = rng
        if p is None:
            return Val(s, problem=why, base=own)
        shown = p.text
        if first:
            b = base_text or own
            shown, why = (f"Ø{b} {shown}", "") if b else (shown, "기준값 없음")
        return Val(shown, (p.lo, p.hi), why, own)
    d, own, why = split_dev(s, base)
    if d is None or why:
        return Val(s, problem=why, base=own)             # 값은 쓴 그대로
    shown = signed(d)
    if first:
        b = base_text or own
        if b:
            shown = f"Ø{b} {shown}"
        else:
            why = "기준값 없음"
    return Val(shown, (d,), why, own)


def num_value(text, base: Decimal | None = None) -> Val:
    """기본·나까조·해길 공차 칸: 쓴 모양 그대로 (공백만 정리), 범위 검사용 편차만 계산."""
    s = clean(text)
    if s in ("", NA):
        return Val(s)
    t = tight(s)
    if m := _FULL_RE.match(t):
        return Val(f"{'Ø' if t.startswith('Ø') else ''}{m.group(1)} {m.group(2).replace('|', '+')}{m.group(3)}",
                   (_sgn(m.group(2), m.group(3)),) if base is None or dec(m.group(1)) == base else (),
                   "" if base is None or dec(m.group(1)) == base else f"기준값 {m.group(1)} ≠ {plain(base)}")
    if "~" in t and (tol := parse_tol(t)).lo is not None:           # '+0~+0.05' 처럼 편차를 범위로 쓴 것
        bad = base is not None and tol.base is not None and tol.base != base
        shown, guessed = norm_tol(point(s), True)
        if tol.base_text and not bad:                               # '57.15+0.01~+0.03' → '57.15 +0.01~+0.03'
            shown = f"{'Ø' if t.startswith('Ø') else ''}{tol.base_text} {tol_show(tol.lo, tol.hi)}"
        why = f"기준값 {tol.base_text} ≠ {plain(base)}" if bad else (UNSIGNED if guessed else "")
        return Val(shown, () if bad else (tol.lo, tol.hi), why)
    if not _SIGNED_RE.match(t.removeprefix("Ø")):
        return Val(s, problem="숫자 아님")
    d, _, why = split_dev(t, base)
    return Val(t, (d,) if d is not None else (), why if base is not None else "")


def ra_value(text) -> Val:
    s = clean(text)
    if s in ("", NA):
        return Val(s)
    t = re.sub(r"(?i)^ra[:=]?|[μµu]m$", "", tight(s))
    if _NUM_RE.match(t):
        return Val("Ra " + plain(dec(t)), (dec(t),))
    if m := _RANGE_RE.match(t):
        a, b = sorted((dec(m.group(1)), dec(m.group(2))))
        return Val(f"Ra {plain(a)}~{plain(b)}", (a, b))
    return Val(s, problem="숫자 아님")


def angle_value(text) -> Val:
    s = clean(text)
    if s in ("", NA):
        return Val(s)
    t = re.sub(r"^각도|[°도]", "", tight(s))
    if _NUM_RE.match(t):
        return Val(t + "°", (dec(t),))
    if m := _RANGE_RE.match(t):
        return Val(f"{m.group(1)}~{m.group(2)}°", (dec(m.group(1)), dec(m.group(2))))
    return Val(s, problem="숫자 아님")


def shape_ok(typ: str, text) -> bool:
    """그 칸에 나올 만한 모양인가 (아니면 더 좋은 모델로 다시 읽음). 빈 칸·N/A 는 늘 통과."""
    s = clean(text)
    if s in ("", NA):
        return True
    t = tight(s)
    if typ == "num" and "~" in t:
        return parse_tol(t).lo is not None
    if typ in ("num", "dev"):
        return bool(_FULL_RE.match(t) or _SIGNED_RE.match(t.removeprefix("Ø").replace("±", "")))
    if typ == "ra":
        return not ra_value(s).problem
    if typ == "angle":
        return not angle_value(s).problem or parse_angle(s) != (None, None)
    if typ == "limit":
        return parse_limit(s) is not None
    if typ == "signed":
        return bool(_SIGNED_RE.match(t))
    if typ == "base":
        return bool(_NUM_RE.match(t.removeprefix("Ø")))
    if typ == "tol":
        return parse_tol(s) != Tol()
    if typ == "date":
        return t.isdigit()
    if typ in ("qty", "spec"):
        return bool(re.search(r"\d", t))
    return True


# ---------------------------------------------------------------- 날짜
def inspection_date(y, m, d, scan: date) -> tuple[date, bool]:
    """검사일자 칸 → (쓸 날짜, 손글씨 날짜를 썼나). 기본은 스캔한 날.
    손글씨가 스캔 날짜와 같거나 년도만 두 자리(26)면 스캔 날짜, 스캔 날짜 ±1년 안의 다른 실제 날짜면 그 날짜,
    못 읽음·빈칸·말이 안 되는 날짜도 스캔 날짜. [확인] 은 붙이지 않는다."""
    yy, mm, dd = (re.sub(r"\D", "", clean(v)) for v in (y, m, d))
    if not (mm and dd):
        return scan, False
    years = [int(yy) + (2000 if int(yy) < 100 else 0)] if yy else [scan.year, scan.year - 1, scan.year + 1]
    for year in years:
        try:
            got = date(year, int(mm), int(dd))
        except ValueError:
            continue
        if got != scan and abs((got - scan).days) <= 366:
            return got, True
        if got == scan:
            break
    return scan, False
