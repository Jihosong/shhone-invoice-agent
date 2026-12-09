"""호닝파이프 단가 규칙 (config/pipe_rules.yaml) — 평소 견적(pricer)과 월말 결산(month_end)이 같이 쓴다.

단가 = 표 값(1M당 × 가격인상 상수) × 길이/1000 × 비율 [× 긴 파이프 가산] → 10원 반올림.
  그룹 거래처: 그룹 탭(table)에 규격이 있으면 그 값(비율 1), 없으면 기본표 × missing_rate. long_mm 초과면 × long_rate.
  그 외 거래처: 기본표 × default 비율 (H.P. 1.0, 소관 0.9). 기본표에도 규격이 없으면 QuoteError.
거래처 이름 맞추기(match_name): 공백 무시, 이름 뒤 날짜·메모('대성연마 12/10') 무시, 4글자 이상 이름은 1글자 차이까지
  ('연성기공' → 영성기공, fuzzy=True). 이름 바로 뒤가 글자면('한국유압기계') 다른 거래처로 본다.
파일은 고친 시각이 바뀌면 다시 읽는다 (재시작 없이 반영).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import yaml

ROOT = Path(__file__).parent
RULES_YAML = ROOT / "config" / "pipe_rules.yaml"

_cache: dict[Path, tuple[float, dict]] = {}


def load(path: Path | None = None) -> dict:
    """규칙 yaml (고친 시각이 같으면 캐시)."""
    p = Path(path or RULES_YAML)
    mt = p.stat().st_mtime
    hit = _cache.get(p)
    if hit and hit[0] == mt:
        return hit[1]
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    _cache[p] = (mt, data)
    return data


# ---------------------------------------------------------------- 거래처 이름
def compact(text) -> str:
    """비교용: NFKC·소문자·공백 제거."""
    return "".join(c for c in unicodedata.normalize("NFKC", str(text or "")).lower() if not c.isspace())


def within_one(a: str, b: str) -> bool:
    """편집 거리 ≤ 1 (바꿈·넣음·뺌 한 글자)."""
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        return sum(x != y for x, y in zip(a, b)) == 1
    if la > lb:
        a, b, la, lb = b, a, lb, la
    i = 0
    while i < la and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:]


FUZZY_MIN = 4   # 이 글자 수 이상인 이름만 1글자 차이 허용 ('삼화'·'대성' 같은 짧은 말이 엉뚱하게 걸리지 않게)
_HEAD_STOP = re.compile(r"[\d(\[{/,.:;~\-]")


def _exact_prefix(text: str, name: str) -> bool:
    """text가 name으로 시작(글자 사이 공백 허용)하고 바로 뒤가 끝·공백·숫자·기호인가."""
    pat = r"\s*".join(re.escape(c) for c in name)
    m = re.match(r"\s*" + pat, text, re.I)
    if not m:
        return False
    rest = text[m.end():]
    return not rest or not (rest[0].isalpha())


def match_name(text, names: dict[str, str]) -> tuple[str | None, bool]:
    """거래처 칸 → (정식 키, 1글자 차이로 잡았나). names = {비교할 이름: 정식 키}. 못 찾으면 (None, False).
    긴 이름부터 정확히 → 그다음 1글자 차이 (이름 앞부분 낱말들을 이어 붙인 것과 비교)."""
    raw = unicodedata.normalize("NFKC", str(text or "")).strip()
    if not raw:
        return None, False
    order = sorted(names, key=lambda n: -len(compact(n)))
    for n in order:
        if _exact_prefix(raw, unicodedata.normalize("NFKC", n)):
            return names[n], False
    head = _HEAD_STOP.split(raw, 1)[0]
    words = head.split()
    cands = {compact("".join(words[:k])) for k in range(1, len(words) + 1)}
    for n in order:
        key = compact(n)
        if len(key) < FUZZY_MIN:
            continue
        if any(within_one(c, key) for c in cands if c):
            return names[n], True
    return None, False


# ---------------------------------------------------------------- 그룹·단가
def group_names(rules: dict) -> dict[str, str]:
    """{거래처 이름: 그룹 이름}."""
    out = {}
    for g, spec in (rules.get("groups") or {}).items():
        for c in spec.get("clients") or []:
            out[str(c)] = g
    return out


def group_of(rules: dict, client) -> str | None:
    g, _ = match_name(client, group_names(rules))
    return g


@dataclass(frozen=True)
class Quote:
    price: int
    basis: str
    table: str          # 실제로 값을 가져온 탭
    computed: bool = True


def _fmt(d: Decimal) -> str:
    d = Decimal(d)
    return f"{d:,.0f}" if d == d.to_integral() else f"{d.normalize():,}"


def _rate_txt(r: Decimal) -> str:
    return format(Decimal(r).normalize(), "f")


def quote(rules: dict, tables, client, size, length, qty, pipe_type) -> Quote:
    """단가 계산. tables(탭 이름) → {규격키: PriceEntry}. 실패하면 pricer.QuoteError(사유)."""
    from pricer import SOGWAN, QuoteError, _num, parse_length, parse_pipe_type, parse_qty, round10, size_key

    kind = parse_pipe_type(pipe_type)
    key = size_key(size)
    if key is None:
        raise QuoteError(f"규격 파싱 실패({size!r})")
    length_mm = parse_length(length)
    if qty is not None:
        parse_qty(qty)
    kname = "sogwan" if kind == SOGWAN else "hp"
    default_tab = rules.get("default_table") or "삼화호닝"
    gname = group_of(rules, client)
    spec = ((rules.get("groups") or {}).get(gname) or {}).get(kname) if gname else None
    if spec is None:   # 그 외 거래처
        spec = (rules.get("default") or {}).get(kname) or {}
        gname = None
    rate = Decimal(str(spec.get("rate", 1)))
    src_tab, entry, base = None, None, None
    if gname and spec.get("table"):
        e = (tables(spec["table"]) or {}).get(key)
        col = spec.get("column", "hp")
        val = (e.per_m_sogwan if col == "sogwan" else e.per_m) if e is not None else None
        if val is not None:
            src_tab, entry, base, rate = spec["table"], e, val, Decimal(1)
    if entry is None:
        e = (tables(default_tab) or {}).get(key)
        if e is None:
            raise QuoteError(f"단가표에 규격 없음({key})")
        src_tab, entry, base = default_tab, e, e.per_m
        if gname:
            rate = Decimal(str(spec.get("missing_rate", 1)))
    value = base * entry.factor * length_mm / 1000 * rate
    long_mm, long_rate = spec.get("long_mm"), spec.get("long_rate")
    is_long = long_mm is not None and long_rate is not None and length_mm > Decimal(str(long_mm))
    if is_long:
        value *= Decimal(str(long_rate))
    price = round10(value)

    label = "단가표" if src_tab == default_tab else src_tab
    col_note = "(소관)" if src_tab != default_tab and spec.get("column") == "sogwan" else ""
    basis = f"{label} {key} {_fmt(base)}/m{col_note} × {_num(str(length_mm))}mm"
    if entry.factor != 1:
        basis += f" × 상수 {_num(str(entry.factor))}"
    if rate != 1:
        why = "소관" if not gname else (f"{gname} {'소관' if kname == 'sogwan' else '표에 없음'}")
        basis += f" × {_rate_txt(rate)}({why})"
    if is_long:
        basis += f" × {_rate_txt(Decimal(str(long_rate)))}({int(Decimal(str(long_mm))) // 1000}m 초과)"
    return Quote(price, basis, src_tab)


def tables_from(price_tables) -> callable:
    """price_sheet.PriceTables → tables(탭) 함수 (없는 탭은 빈 표)."""
    def get(tab: str) -> dict:
        try:
            return price_tables.get(tab)
        except KeyError:
            return {}
    return get
