"""임가공 명세표 품목명 — Y열 '명세표 품목' 작성기·정리 규칙 (2026-12 품목란 개선 2단계).

Y 내용 = 품목명만. 다품목은 E의 품목 순서대로 SEP(' + ')로 잇는다. 규격·수량·단가는 E·U에서 (issuer.excel_upload).

원칙 (설계서):
- 품번·치수·수량은 시트(D·E·H·Q)나 같은 거래처 과거 명세표에서 그대로 베낀다. 지어내지 않는다.
- 시트의 품번이 과거 이력보다 우선 (한화 A84400213-005 vs 이력 오타 A884400213 → 시트).
- 과거 이력의 품번은 같은 거래처 + Ø·공차·기장이 완전히 같을 때만 (exact_history). 없으면 품번 없이.
- E·D의 품번·모델명 토큰(TID-200, TG125N, QL120, A84400213-005, 8831903 …)과 행 고유 키워드(막힘·수리품·
  열처리후 2차·양품/불량품)는 반드시 품목명에 남긴다 (enforce).
- 단가 산정 이유(동결·할인·유사품 등)는 명세표에 안 씀 (strip_reasons).
- D·E·H·Q 어디든 '명세표에 쓰지 말 것' 또는 '//' 뒤의 글은 명세표(품목·규격·적요)에 안 나감 (strip_private).
- 인도네시아어 원문은 명세표에 안 나감 (strip_indonesian, 사전 config/id_glossary.yaml).
- F열(난이도)은 사내 작업자 배정용 — 작성기 입력(AI 프롬프트·이력 비교·낱말 검사·특이사항) 어디에도 안 씀.
  품목에 쓰는 출처는 D·E·H(연마량)·Q와 조도뿐. 'F 유래 표현'(난이도·중급/상급/하급)은 품목명에서 뺌 (strip_difficulty).
- Ø·공차·기장은 규격 칸에 들어가므로 품목명에 반복하지 않음 (strip_dims). 예외: 그 거래처 이력 품목명이 치수를
  품목명 안에 쓰는 양식일 때 (모베이스 'NO44 Ø74(Ø74.5+0.0~Ø75+0.0)').

작성 (compose):
  1) 품목마다 같은 거래처 완전 동일품(Ø·공차·기장 일치) 이력이 있으면 그 품목명 (시트 품번·키워드로 고침) — AI 없음.
  2) 그 밖이면 AI 1회 (claude-haiku-5-5, 짧은 출력): 같은 거래처 과거 품목명 중 비슷한 것 최근순 최대 5줄의 양식을 따름.
  3) AI 없음·실패·시간초과·빈 출력·품목 수 다름 → 지금 방식(공정명 + 재질·형태 키워드). 발행을 막지 않는다.
길이: 품목명 NAME_MAX(80)자, 규격 SPEC_MAX(58)자 (과거 실사용 최대). 넘치면 괄호 특이사항부터 빼서 적요로.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from loguru import logger

ROOT = Path(__file__).parent
GLOSSARY_PATH = ROOT / "config" / "id_glossary.yaml"
CALL_LOG = ROOT / "logs" / "ai_calls.jsonl"

RULES_VERSION = "v3"                        # 품목명 규칙 판 — item_text_src 앞머리. 다르면 에이전트 글 Y를 새 규칙으로 다시 씀
SEP = " + "
NAME_MAX = 80
SPEC_MAX = 58
MEMO_NOTE_MAX = 60
KEEP_MARK = "[품목 사람글 유지]"            # 산출근거 묶음 표시 뒤 — 재견적 때 사람이 쓴 Y를 그대로 둠
MISMATCH_NOTE = "품목 수 불일치 — Y열 확인"   # 상태 칸 안내 — Y의 ' + ' 조각 수 ≠ 품목 수 → 발행 안 함
POST_EDIT_DESC = "Y 품목 변경"              # 발행후수정-확인 설명

MODEL = "claude-haiku-5-5"
MAX_TOKENS = 200
API_TIMEOUT = 15.0
API_RETRIES = 1
DAILY_LIMIT = 500                          # 하루 호출 상한 (source=item_text — 견적 상한과 따로)
PRICE = {"input": 0.10, "output": 0.50}    # USD / 1M tokens (claude-haiku-5-5, 프롬프트 100K 이하)
HISTORY_REFS = 5


# ---------------------------------------------------------------- 명세표에 안 나가는 글
_PRIVATE_RE = re.compile(r"(?:(?<!:)//|명세표\s*에?\s*(?:쓰지|적지|넣지|기재하지)\s*말\s*것).*$", re.S)


def strip_private(text) -> str:
    """'//' 또는 '명세표에 쓰지 말 것' 부터 끝까지 뺀 글 (견적에는 원문 그대로 씀)."""
    s = str(text or "")
    return _PRIVATE_RE.sub("", s).strip(" /,|")


_REASON_WORDS = r"동결|할인|유사품|인상|단가|견적|네고|\d[\d,]*\s*원(?![가-힣])"
_REASON_PAREN_RE = re.compile(r"\s*[(\[][^()\[\]]*(?:" + _REASON_WORDS + r")[^()\[\]]*[)\]]")
_REASON_RE = re.compile(r"(?:" + _REASON_WORDS + r")")


def strip_reasons(text: str) -> str:
    """단가 산정 이유(동결·할인·유사품·인상·금액) — 괄호째 또는 낱말을 뺌."""
    s = _REASON_PAREN_RE.sub("", text or "")
    return _REASON_RE.sub("", s)


# ---------------------------------------------------------------- 인도네시아어 사전
@dataclass(frozen=True)
class Term:
    id: str
    ko: str
    kind: str          # price | work | word | signal
    rx: re.Pattern


@dataclass(frozen=True)
class IdHit:
    start: int
    end: int
    orig: str
    ko: str
    kind: str


_NUM_PAT = r"([+-]?\d+(?:\.\d+)?)\s*(?:mm)?"
_glossary: tuple[float, list[Term], frozenset] | None = None


def _term_rx(id_text: str) -> re.Pattern:
    parts = []
    for w in id_text.split():
        parts.append(_NUM_PAT if w == "{n}" else re.escape(w))
    return re.compile(r"(?<![A-Za-z])" + r"\s+".join(parts) + r"(?![A-Za-z])", re.I)


def load_glossary(path: Path | None = None) -> tuple[list[Term], frozenset]:
    """(표현 목록 — 긴 것 먼저, 인도네시아어 낱말 집합). 파일이 바뀌면 다시 읽음. 없으면 빈 사전."""
    global _glossary
    path = Path(path or GLOSSARY_PATH)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return [], frozenset()
    if path == GLOSSARY_PATH and _glossary is not None and _glossary[0] == mtime:
        return _glossary[1], _glossary[2]
    import yaml
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as e:  # noqa: BLE001 — 사전이 깨져도 견적·발행은 계속
        logger.warning("인도네시아어 사전 읽기 실패 {}: {}", path, e)
        return [], frozenset()
    terms = []
    words = {str(w).lower() for w in data.get("words") or []}
    for t in data.get("terms") or []:
        tid, ko, kind = str(t.get("id") or "").strip(), str(t.get("ko") or "").strip(), str(t.get("kind") or "word")
        if not tid:
            continue
        terms.append(Term(tid, ko, kind, _term_rx(tid)))
        words |= {w.lower() for w in tid.split() if w != "{n}"}
    terms.sort(key=lambda t: len(t.id), reverse=True)
    if path == GLOSSARY_PATH:
        _glossary = (mtime, terms, frozenset(words))
    return terms, frozenset(words)


def id_hits(text, path: Path | None = None) -> list[IdHit]:
    """사전 표현이 나온 곳 (겹치면 긴 표현이 이김, 위치 순)."""
    s = str(text or "")
    terms, _ = load_glossary(path)
    taken: list[IdHit] = []
    for t in terms:
        for m in t.rx.finditer(s):
            if any(m.start() < h.end and h.start < m.end() for h in taken):
                continue
            ko = t.ko.replace("{n}", m.group(1)) if "{n}" in t.id and m.groups() else t.ko
            taken.append(IdHit(m.start(), m.end(), m.group(0), ko, t.kind))
    return sorted(taken, key=lambda h: h.start)


_TOKEN_RE = re.compile(r"\S+")
_NUMTOK_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?(?:mm)?[.,]?$", re.I)


def _id_spans(s: str, path: Path | None = None) -> list[tuple[int, int]]:
    """인도네시아어로 볼 구간: 사전 표현 + 사전 낱말 + 그 사이·바로 뒤 숫자."""
    _, words = load_glossary(path)
    hits = id_hits(s, path)
    toks = [(m.start(), m.end(), m.group(0)) for m in _TOKEN_RE.finditer(s)]
    flags = []
    for a, b, t in toks:
        w = t.strip(".,!?:;()").lower()
        flags.append("id" if (w in words or any(h.start <= a and b <= h.end for h in hits))
                     else "num" if _NUMTOK_RE.match(t) else "")
    spans: list[list[int]] = []
    i = 0
    while i < len(toks):
        if flags[i] != "id":
            i += 1
            continue
        j = i
        while j + 1 < len(toks) and flags[j + 1] in ("id", "num"):
            j += 1
        while j > i and flags[j] == "num" and not (j - 1 >= i and flags[j - 1] == "id"):
            j -= 1
        spans.append([toks[i][0], toks[j][1]])
        i = j + 1
    for h in hits:
        if not any(a <= h.start and h.end <= b for a, b in spans):
            spans.append([h.start, h.end])
    return sorted((a, b) for a, b in spans)


def has_indonesian(text, path: Path | None = None) -> bool:
    return bool(_id_spans(str(text or ""), path))


def strip_indonesian(text, path: Path | None = None) -> str:
    """인도네시아어 구간을 뺀 글 (빈 괄호·남은 구분자 정리)."""
    s = str(text or "")
    for a, b in reversed(_id_spans(s, path)):
        s = s[:a] + " " + s[b:]
    s = re.sub(r"\(\s*[,/]*\s*\)", "", s)
    s = re.sub(r"\s*/\s*(?:/\s*)+", " / ", s)
    return re.sub(r"\s{2,}", " ", s).strip(" ,/")


# ---------------------------------------------------------------- 품목명 외국어 구간 차단 (Y열)
# D·E·Q 를 줄바꿈·/·,·'·'·;·괄호로 나눈 구간 단위로 판단해, 걸린 구간은 숫자·Ø치수까지 통째로 품목명에서 뺀다.
#  a) id_glossary.yaml stop_words 낱말 (대소문자 무시, di-·-nya·-kan 붙은 꼴도)
#  b) 알파벳 낱말 2개 이상 연속 + 그중 기술 화이트리스트에 없는 낱말이 있음
#     화이트리스트 = TECH_WORDS(재질·규격·단위 기호) + 영숫자 섞인 토큰(SUS304·S45C …, 낱말로 안 침) + 한 글자 +
#     거래처 영문명(행 거래처·이력 거래처 이름) + 같은 색인(이력) 명세표 품목명에 이미 쓰인 영문 낱말(CYLINDER BODY …)
TECH_WORDS = frozenset({
    "SUS", "STS", "SM", "AL", "SS", "STKM", "SCM", "SKD", "SKH", "SUJ", "SPCC", "SPHC", "SGP", "STPG", "STB", "FC", "FCD",
    "SC", "SF", "BC", "INCONEL", "HASTELLOY", "TITAN", "TI", "CU", "NI", "CR", "MO",
    "MM", "L", "ID", "OD", "RA", "RZ", "RMAX", "HOLE", "PIPE", "KEY", "TAP", "PCD", "R", "C", "DIA", "PT", "PF", "M",
    "EA", "PCS", "SET", "NO", "TYPE", "ASSY"})
_SEG_RE = re.compile(r"[^\n/,·;()\[\]（）]+")
_ALPHA_WORD_RE = re.compile(r"^[A-Za-z]+(?:-[A-Za-z]+)*$")
_ALPHA_RE = re.compile(r"(?<![A-Za-z])[A-Za-z]+(?![A-Za-z])")
_stop_cache: tuple[float, frozenset] | None = None


def stop_words(path: Path | None = None) -> frozenset:
    """id_glossary.yaml stop_words (소문자). 파일이 바뀌면 다시 읽음. 없거나 깨지면 빈 집합."""
    global _stop_cache
    path = Path(path or GLOSSARY_PATH)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return frozenset()
    if path == GLOSSARY_PATH and _stop_cache is not None and _stop_cache[0] == mtime:
        return _stop_cache[1]
    import yaml
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:  # noqa: BLE001
        return frozenset()
    out = frozenset(str(w).strip().lower() for w in data.get("stop_words") or [] if str(w).strip())
    if path == GLOSSARY_PATH:
        _stop_cache = (mtime, out)
    return out


def is_stop_word(word: str, stops: frozenset) -> bool:
    """stop 낱말 또는 di-·-nya·-kan 붙은 꼴 (dicoba, ukurannya, dimasukkan → masuk)."""
    w = word.lower()
    forms = {w}
    for base in list(forms):
        if base.startswith("di") and len(base) > 4:
            forms.add(base[2:])
    for base in list(forms):
        for suf in ("nya", "kan"):
            if base.endswith(suf) and len(base) - len(suf) >= 2:
                forms.add(base[:-len(suf)])
    return bool(forms & stops)


def english_words(texts) -> frozenset:
    """글들의 알파벳 낱말 (대문자, 2자 이상) — 화이트리스트용."""
    out = set()
    for t in texts:
        out |= {w.upper() for w in _ALPHA_RE.findall(str(t or "")) if len(w) > 1}
    return frozenset(out)


_known_cache: tuple[int, int, frozenset] | None = None


def known_words(index) -> frozenset:
    """이력 색인(LineIndex)의 명세표 품목명·거래처명에 쓰인 영문 낱말 — 이미 명세표에 나간 낱말이라 외국어 아님."""
    global _known_cache
    if index is None:
        return frozenset()
    lines = getattr(index, "lines", None) or []
    key = (id(index), len(lines))
    if _known_cache is not None and _known_cache[:2] == key:
        return _known_cache[2]
    got = english_words([ln.item for ln in lines] + [ln.client for ln in lines])
    _known_cache = (*key, got)
    return got


def _unknown_alpha(word: str, ok: frozenset) -> bool:
    w = word.upper()
    parts = w.split("-")
    return len(w) > 1 and w not in TECH_WORDS and w not in ok and not all(p in TECH_WORDS or p in ok for p in parts)


def foreign_segments(text, path: Path | None = None, ok: frozenset = frozenset()) -> list[tuple[int, int, str]]:
    """품목명에서 뺄 구간 [(시작, 끝, 글)] — 위 a)·b) 규칙."""
    s = str(text or "")
    stops = stop_words(path)
    out = []
    for m in _SEG_RE.finditer(s):
        seg = m.group(0)
        if not seg.strip() or not re.search(r"[A-Za-z]", seg):
            continue
        drop = any(is_stop_word(w, stops) for w in _ALPHA_RE.findall(seg))
        if not drop:
            run: list[str] = []
            for tok in seg.split() + [""]:
                t = tok.strip(".:!?'\"")
                if t and _ALPHA_WORD_RE.match(t):
                    run.append(t)
                    continue
                if len(run) >= 2 and any(_unknown_alpha(w, ok) for w in run):
                    drop = True
                    break
                run = []
        if drop:
            a = m.start() + (len(seg) - len(seg.lstrip()))
            out.append((a, m.end(), seg.strip()))
    return out


def strip_foreign(text, path: Path | None = None, ok: frozenset = frozenset()) -> str:
    """외국어 구간(foreign_segments)을 통째로 뺀 뒤 사전 인도네시아어(strip_indonesian)도 뺀 글."""
    s = str(text or "")
    for a, b, _ in reversed(foreign_segments(s, path, ok)):
        s = s[:a] + " " + s[b:]
    s = re.sub(r"[(\[]\s*[)\]]", "", s)
    s = re.sub(r"\s*([/,·;])\s*(?:[/,·;]\s*)+", r" \1 ", s)
    return strip_indonesian(s, path).strip(" ,/·;\n")


ID_FIELDS = (("main_msg", "D"), ("spec_qty", "E"), ("pre_size", "H"), ("stock_removal", "H"), ("pre_note", "Q"))


def id_notes(raw: dict, kinds=("price",), path: Path | None = None) -> list[IdHit]:
    """D·E·H·Q의 사전 표현 중 kinds (기본: 단가 영향 price). 같은 원문은 한 번."""
    out, seen = [], set()
    for f, _ in ID_FIELDS:
        for h in id_hits(raw.get(f, ""), path):
            if h.kind in kinds and h.orig.lower() not in seen:
                seen.add(h.orig.lower())
                out.append(h)
    return out


def id_basis_tag(raw: dict, path: Path | None = None) -> str:
    """견적에 쓰인 인도네시아어 해석 (price) → 산출근거 '[ID: 원문 → 해석]' (없으면 '')."""
    notes = id_notes(raw, ("price",), path)
    return ("[ID: " + "; ".join(f"{h.orig} → {h.ko}" for h in notes) + "]") if notes else ""


def id_prompt_lines(raw: dict, path: Path | None = None) -> list[str]:
    """견적 AI 프롬프트용 — 행의 인도네시아어 메모를 사전으로 풀이 (모든 종류, 단가 반영 여부 안내)."""
    hits = id_notes(raw, ("price", "work", "word", "signal"), path)
    if not hits:
        return []
    label = {"price": "단가 영향 — 연마량·추가 공정·수량 반영", "signal": "다품목 신호 — 참고",
             "work": "작업 지시 — 단가 반영 안 함", "word": "연결어"}
    return ["- 인도네시아어 메모 (작업자용, 사전 config/id_glossary.yaml 해석):"] + [
        f"  · {h.orig} → {h.ko} ({label.get(h.kind, h.kind)})" for h in hits]


# ---------------------------------------------------------------- 난이도(F)·치수 — 품목명에 안 씀
_DIFF_RE = re.compile(r"(?:작업\s*)?난이도\s*[:：]?\s*(?:초급|중급|상급|하급|고급|[상중하])?(?![가-힣])"
                      r"|(?<![가-힣])(?:초급|중급|상급|하급)(?![가-힣])")
_N = r"\d+(?:\.\d+)?"
_TOL = r"[+-]?\s*" + _N + r"\s*~\s*(?:[ØΦφ⌀]\s*)?[+-]?\s*" + _N
_DIA = r"[ØΦφ⌀]\s*" + _N + r"(?:\s*\(?\s*(?:" + _TOL + r"|[ØΦφ⌀]\s*" + _N + r"[^()]*)\s*\)?|\s*" + _TOL + r")?"
_LEN = r"(?:기장\s*)?(?<![A-Za-z0-9])L\s*" + _N + r"(?![\d.])|(?:기장\s*)" + _N + r"\s*(?:mm|L)?|(?<![A-Za-z0-9.])" + _N + r"\s*L(?![A-Za-z])"
_DIM_RE = re.compile(
    r"(?:" + _DIA + r")(?:\s*[/x×*]\s*(?:L\s*)?" + _N + r"\s*(?:mm|L)?(?![\d.]))*(?:\s*기준)?"
    r"|(?<![A-Za-z0-9])" + _TOL + r"(?:\s*기준)?"
    r"|(?:" + _LEN + r")(?:\s*기준)?")
_DIM_HINT_RE = re.compile(r"[ØΦφ⌀]\s*\d")


def strip_difficulty(name: str) -> str:
    """F열 유래 표현(작업 난이도 중급·상급·하급 …)을 뺌 — 난이도는 사내 작업자 배정용."""
    return _tidy(_DIFF_RE.sub(" ", name or ""))


def strip_dims(name: str) -> str:
    """품목명에서 Ø·공차·기장과 그 '기준' 꼬리를 뺌 (규격 칸에 따로 나감)."""
    return _tidy(_DIM_RE.sub(" ", name or ""))


def uses_dims(items) -> bool:
    """거래처 이력 품목명이 품목명 안에 치수(Ø…)를 쓰는 양식인지."""
    return any(_DIM_HINT_RE.search(str(t or "")) for t in items)


def _tidy(s: str) -> str:
    """빼고 남은 빈 괄호·구분자 정리."""
    for _ in range(3):
        s = re.sub(r"\(\s*[,/·\s]*\)", "", s)
        s = re.sub(r"\(\s*[,/·]\s*", "(", s)
        s = re.sub(r"\s*[,/·]\s*\)", ")", s)
        s = re.sub(r"\s*,\s*(?:,\s*)+", ", ", s)
    s = re.sub(r"\(\s+", "(", s)
    s = re.sub(r"\s+\)", ")", s)
    return re.sub(r"\s{2,}", " ", s).strip(" ,/·")


# ---------------------------------------------------------------- 품번·모델명 토큰 / 행 키워드
_MODEL_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(?:[A-Za-z]{1,6}-?\d[A-Za-z0-9]*(?:-[A-Za-z0-9]+)*|\d{6,}(?:-\d+)?)"
                             r"(?![A-Za-z0-9])")
_NOT_MODEL_RE = re.compile(r"^(?:L\d+(?:\.\d+)?|R[az]\d.*|OD\d.*|ID\d.*|[A-Za-z]\d{1,2}|M\d{1,3}|Ø.*|\d{1,5}(?:EA|PCS|L|T)?|\d+(?:EA|PCS|L|T)|20\d\d[01]\d[0-3]\d)$",
                           re.I)


def model_tokens(text) -> list[str]:
    """글 속 품번·모델명 (TID-200, TG125N, QL120, A84400213-005, NO44, 8831903). 재질(SUS304·S45C·A5052)·기장 L300·
    조도 Ra·끼워맞춤 H7·나사 M10·수량은 뺌. 순서 유지·중복 없음."""
    from job_parse import norm, parse_materials

    s = strip_private(norm(text))
    out = []
    for m in _MODEL_TOKEN_RE.finditer(s):
        t = m.group(0).strip("-")
        if len(t) < 4 or _NOT_MODEL_RE.match(t) or parse_materials(t):
            continue
        if t not in out:
            out.append(t)
    return out


ROW_KEYWORDS = [("막힘", r"막힘|막힌"), ("수리품", r"수리품"), ("열처리후 2차", r"열처리\s*후\s*2\s*차"),
                ("불량품", r"불량품"), ("양품", r"(?<![불])양품"), ("재작업", r"재작업")]


def row_keywords(text) -> list[str]:
    s = strip_private(text)
    return [k for k, pat in ROW_KEYWORDS if re.search(pat, s)]


def _has_keyword(name: str, kw: str) -> bool:
    pat = dict(ROW_KEYWORDS)[kw]
    return bool(re.search(pat, name or ""))


def _norm_tok(t: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", t).upper()


def enforce(name: str, tokens: list[str], keywords: list[str]) -> str:
    """품목명에 시트 품번·모델명·행 키워드를 남긴다.
    - 이름 속 품번이 시트에 없고 시트 품번과 비슷하면(오타 등) 시트 품번으로 바꿈 (시트 우선).
    - 그래도 없는 시트 토큰은 뒤에 붙이고, 없는 키워드는 '(막힘)'처럼 괄호로."""
    name = name or ""
    have = {_norm_tok(t) for t in model_tokens(name)}
    want = {_norm_tok(t): t for t in tokens}
    for t in model_tokens(name):
        nt = _norm_tok(t)
        if nt in want or not want:
            continue
        best = max(want.items(), key=lambda kv: difflib.SequenceMatcher(None, nt, kv[0]).ratio())
        if difflib.SequenceMatcher(None, nt, best[0]).ratio() >= 0.6 and best[0] not in have:
            name = re.sub(r"(?<![A-Za-z0-9])" + re.escape(t) + r"(?![A-Za-z0-9])", best[1], name, count=1)
            have.add(best[0])
    have = {_norm_tok(t) for t in model_tokens(name)}
    compact = _norm_tok(name)
    for nt, t in want.items():
        if nt not in have and nt not in compact:
            name = f"{name} {t}".strip()
    for kw in keywords:
        if not _has_keyword(name, kw):
            name = f"{name}({kw})" if name else kw
    return re.sub(r"\s{2,}", " ", name).strip()


# 재질 — 시트(D·E·Q)에 없는 재질을 품목명에 넣지 않음 (AI가 거래처 과거 양식 따라 'SUS'를 붙이는 것 막음)
_MATERIAL_WORDS = [r"SUS\s*\d*L?|STS\s*\d*|스텐|스테인(?:리스)?", r"(?<![A-Za-z])AL(?![A-Za-z])|알루미늄|알미늄|알루미",
                   r"S[0-9]{2}C", r"SCM\s*\d+", r"주물|FC\s*\d+", r"황동|신주", r"티타늄"]
_RA_RE = re.compile(r"(?:조도\s*)?Ra\s*\d+(?:\.\d+)?(?:\s*~\s*\d+(?:\.\d+)?)?", re.I)
_ANGLE_RE = re.compile(r"(?:호닝)?각도\s*\d+(?:\s*\(\d+\))?\s*도?|(?<![\d.])\d{1,2}\s*도(?![가-힣])")


def ground(name: str, sheet: str) -> str:
    """품목명(AI·이력)에서 시트에 없는 사실을 뺌: 시트에 없는 재질 낱말 / 시트와 다른 조도(Ra)·호닝각도 → 시트 값으로
    (시트에 없으면 뺌). 품번·모델명은 enforce가 따로 맞춤."""
    for pat in _MATERIAL_WORDS:
        if re.search(pat, name, re.I) and not re.search(pat, sheet, re.I):
            name = re.sub(pat, "", name, flags=re.I)
    for rx in (_RA_RE, _ANGLE_RE):
        have = [m.group(0) for m in rx.finditer(name)]
        if not have:
            continue
        want = [m.group(0) for m in rx.finditer(sheet)]
        norm = lambda t: re.sub(r"[^\d.~]", "", t)  # noqa: E731
        if {norm(t) for t in have} <= {norm(t) for t in want}:
            continue
        first = True
        for t in have:
            name = name.replace(t, (" ".join(want) if first and want else ""), 1)
            first = False
    name = re.sub(r"\(\s*\)", "", name)
    return re.sub(r"\s{2,}", " ", name).strip(" ,/")


# ---------------------------------------------------------------- 이력 품목명의 행별 특이사항
# 이력 품목명 = 거래처 양식의 골격(품명·공정·품번·모델명) + 그때 행의 특이사항(상태·통보·수정 메모). 완전 동일품 이력을
# 그대로 쓸 때도 특이사항 중 이번 행 시트(D·E·Q)에 근거가 없는 것은 뺀다.
# 예) '구스넥(산처리 1차호닝 열처리 2차호닝)NO41상태나빠통보후1mm' → '구스넥(산처리 1차호닝 열처리 2차호닝)NO41'
#     (품번 NO41→NO43은 enforce가 시트대로)
_NOTE_MARK_RE = re.compile(
    r"상태|통보|수정|나빠|나쁨|안\s*좋|확인|요청|연락|전화|클레임|반품|교환|기스|찍힘|녹|파손|깨짐|부식|변형|주의|긴급|급함"
    r"|재작업|재호닝|막힘|막힌|수리품|불량|양품|샘플|재생|추가|변경|보류|취소|누락|오류|미스"
    r"|(?:전|후)\s*[+-]?\d|\d\s*mm")
_HANGUL_RE = re.compile(r"[가-힣]{2,}")


def _grounded(seg: str, sheet_compact: str) -> bool:
    """조각의 한국어 낱말이 모두 이번 행 시트에 있음."""
    words = _HANGUL_RE.findall(seg)
    return bool(words) and all(w in sheet_compact for w in words)


def _history_segments(name: str) -> list[tuple[str, str]]:
    """이력 품목명 → [(종류, 글)] — space / paren(괄호) / code(품번·모델명) / word(그 밖 낱말·꼬리)."""
    out: list[tuple[str, str]] = []
    pos = 0
    for m in re.finditer(r"\([^()]*\)|\s+|" + _MODEL_TOKEN_RE.pattern, name):
        if m.start() > pos:
            out.append(("word", name[pos:m.start()]))
        t = m.group(0)
        kind = "space" if t.isspace() else "paren" if t.startswith("(") else "code"
        if kind == "code" and _NOT_MODEL_RE.match(t):
            kind = "word"
        out.append((kind, t))
        pos = m.end()
    if pos < len(name):
        out.append(("word", name[pos:]))
    return out


def history_notes(name: str, sheet: str) -> tuple[str, list[str]]:
    """이력 품목명 → (특이사항 뺀 이름, 애매한 조각들). 시트(D·E·Q)에 근거 없는 상태·통보·수정 메모 조각을 뺌.
    품명·공정 괄호·품번은 남김. 특이사항 표시는 없지만 시트에 없는 한국어+숫자 꼬리는 '애매' (AI에 넘길 수 있음)."""
    sheet_c = _compact(sheet)
    keep: list[str] = []
    unsure: list[str] = []
    for i, (kind, t) in enumerate(_history_segments(name or "")):
        inner = t[1:-1] if kind == "paren" else t
        if kind in ("space", "code") or not _HANGUL_RE.search(inner) or _grounded(inner, sheet_c):
            keep.append(t)
            continue
        if _NOTE_MARK_RE.search(inner):
            continue                              # 상태·통보·수정·치수 메모 → 뺌
        if kind == "word" and i > 0 and re.search(r"\d", inner):
            unsure.append(t)                      # 한국어+숫자 꼬리 — 판단 애매
        keep.append(t)                            # 품명·공정 괄호 '(산처리 1차호닝 …)'·'(칼라토크)'
    out = re.sub(r"\(\s*\)", "", "".join(keep))
    return re.sub(r"\s{2,}", " ", out).strip(" ,/"), unsure


def _deletion_only(short: str, long: str) -> bool:
    """short가 long에서 글자를 빼기만 해서 나올 수 있는지 (공백 무시) — AI가 지어낸 글 막기."""
    it_ = iter(_compact(long))
    return all(ch in it_ for ch in _compact(short))


def clean_history(name: str, sheet: str, ai: "NameWriter | None" = None, tag: str = "") -> str:
    """완전 동일품 이력 품목명에서 행별 특이사항을 뺀 골격. 애매한 조각이 있고 ai가 있으면 Haiku에 물음
    (빼기만 한 답일 때만 씀, 아니면 규칙 결과)."""
    cleaned, unsure = history_notes(name, sheet)
    if unsure and ai is not None:
        got = ai.strip_notes(cleaned, sheet, unsure, tag=tag)
        if got and _deletion_only(got, cleaned):
            return got
    return cleaned


# ---------------------------------------------------------------- 시트 한국어 낱말 보존
# 시트 D·E·Q의 한국어 낱말은 제외 규칙(// 뒤·명세표에 쓰지 말 것·인도네시아어·단가 사유)에 안 걸리면 품목명에서 사라지면
# 안 됨 (코리아 나까조 '재생호닝 샘플 STO-401' → '샘플' 누락 사례). AI·이력 이름 뒤에 검사해 빠진 낱말을 끝에 붙임.
_JOSA_RE = re.compile(r"(?:으로|에서|에게|까지|부터|이랑|하고|이|가|은|는|을|를|에|의|도|로|와|과|만)$")
_STOP_WORDS = frozenset({
    "개", "개씩", "수량", "기장", "구경", "내경", "외경", "공차", "규격", "치수", "길이", "총", "각", "및", "등", "약",
    "있음", "없음", "있습니다", "없습니다", "주세요", "바랍니다", "부탁", "부탁드립니다", "해주세요", "합니다", "입니다",
    "드립니다", "같이", "그대로", "참고", "이상", "이하", "정도", "기준", "에서", "으로", "까지", "부터",
    "난이도", "초급", "중급", "상급", "하급", "고급"})   # 난이도는 F열(작업자 배정용) — 품목명에 안 씀


def sheet_words(text: str, path: Path | None = None, ok: frozenset = frozenset()) -> list[str]:
    """명세표에 나가도 되는 시트 글(제외 규칙 적용 뒤)의 한국어 낱말 (조사 뗌, 순서 유지·중복 없음)."""
    s = strip_foreign(strip_reasons(strip_private(text)), path, ok)
    s = re.sub(r"\d+\s*개", " ", s)
    out: list[str] = []
    for w in re.findall(r"[가-힣]+", s):
        base = _JOSA_RE.sub("", w) if len(w) > 2 else w
        if len(base) < 2 or base in _STOP_WORDS or w in _STOP_WORDS:
            continue
        if base not in out:
            out.append(base)
    return out


def _word_present(word: str, name: str) -> bool:
    c = _compact(name)
    if word in c:
        return True
    for kw, pat in ROW_KEYWORDS:   # '막힌' ↔ '(막힘)' 같은 키워드 변형
        if re.fullmatch(pat, word) and _has_keyword(name, kw):
            return True
    return False


def keep_sheet_words(names: list[str], own: list[list[str]], common: list[str]) -> list[str]:
    """빠진 시트 낱말을 품목명 끝에 다시 붙임. own[i] = i번 품목 글의 낱말 (그 품목에), common = D·Q 등 행 전체 낱말
    (어느 품목에도 없으면 첫 품목에)."""
    names = list(names)
    for i, words in enumerate(own):
        missing = [w for w in words if not _word_present(w, names[i])]
        if missing:
            names[i] = f"{names[i]} {' '.join(missing)}".strip()
    if names:
        joined = " ".join(names)
        missing = [w for w in common if not _word_present(w, joined)]
        if missing:
            names[0] = f"{names[0]} {' '.join(missing)}".strip()
    return names


def clean_name(name: str, ok: frozenset = frozenset()) -> str:
    """명세표 품목명 하나: 사적인 글·산정 이유·외국어 구간·인도네시아어·조각 구분자 정리."""
    s = strip_foreign(strip_reasons(strip_private(name)), ok=ok)
    s = re.sub(r"\s+\+\s+", "+", s)   # 품목 하나 안에 ' + '가 있으면 조각 수가 틀어짐
    s = re.sub(r"\(\s*\)", "", s)
    return re.sub(r"\s{2,}", " ", s).strip(" ,/")


# ---------------------------------------------------------------- 길이
def fit_name(name: str, limit: int = NAME_MAX) -> tuple[str, list[str]]:
    """80자 넘으면 괄호 특이사항을 뒤에서부터 빼서 (적요로), 그래도 넘치면 잘라 나머지를 적요로."""
    notes: list[str] = []
    name = (name or "").strip()
    while len(name) > limit:
        groups = list(re.finditer(r"\(([^()]*)\)", name))
        if not groups:
            break
        g = groups[-1]
        if g.group(1).strip():
            notes.insert(0, g.group(1).strip())
        name = re.sub(r"\s{2,}", " ", name[:g.start()] + name[g.end():]).strip()
    if len(name) > limit:
        cut = name.rfind(" ", 0, limit + 1)
        cut = cut if cut > limit // 2 else limit
        notes.append(name[cut:].strip())
        name = name[:cut].strip()
    return name, notes


def fit_spec(spec: str, limit: int = SPEC_MAX) -> tuple[str, list[str]]:
    """58자 넘는 규격: ' / ' 또는 공백에서 끊고 나머지는 적요로."""
    spec = (spec or "").strip()
    if len(spec) <= limit:
        return spec, []
    cut = max(spec.rfind(" / ", 0, limit + 1), spec.rfind(" ", 0, limit + 1))
    cut = cut if cut > limit // 2 else limit
    return spec[:cut].strip(" /"), [spec[cut:].strip(" /")]


def memo_note(notes: list[str]) -> str:
    """적요 앞에 붙일 특이사항 (중복 없이, 길이 제한)."""
    out: list[str] = []
    for n in notes:
        n = clean_name(n)
        if n and n not in out:
            out.append(n)
    s = ", ".join(out)
    return s if len(s) <= MEMO_NOTE_MAX else s[:MEMO_NOTE_MAX - 1].rstrip() + "…"


def split_y(text: str) -> list[str]:
    """Y 칸 글 → 품목명 조각 (' + ' 구분, 빈 조각 제외)."""
    s = (text or "").strip()
    return [p.strip() for p in re.split(r"\s+\+\s+", s) if p.strip()] if s else []


# ---------------------------------------------------------------- 이력
def _same(a, b, eps: float = 1e-6) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) < eps


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text or "").upper()


def exact_history(index, client: str, reg_no: str, part, cutoff: date):
    """같은 거래처 + Ø·공차·기장이 완전히 같은 과거 줄 (가장 최근, 품목명 있는 것). 구경 없는 품목은 품목명 글이 같을 때.
    part: ItemPart (dia·tol·length·text). 없으면 None."""
    if index is None or not (client or reg_no):
        return None
    lines = [ln for ln in index.client_lines(reg_no, client) if ln.date < cutoff and (ln.item or "").strip()]
    if part.dia is None:
        key = _compact(part.plain)
        hits = [ln for ln in lines if len(key) >= 4 and _compact(ln.item) == key]
    else:
        hits = [ln for ln in lines if _same(ln.dia, part.dia) and _same(ln.tol_lo, part.tol_lo)
                and _same(ln.tol_hi, part.tol_hi) and _same(ln.length or None, part.length or None)]
    return max(hits, key=lambda ln: (ln.date, ln.id)) if hits else None


def history_refs(index, client: str, reg_no: str, parts: list, cutoff: date, n: int = HISTORY_REFS) -> list:
    """같은 거래처 과거 품목명 중 가장 비슷한 것 → 최근순 최대 n줄 (구경 가까운 것, 구경 없으면 글자 겹침)."""
    if index is None or not (client or reg_no):
        return []
    lines = [ln for ln in index.client_lines(reg_no, client) if ln.date < cutoff and (ln.item or "").strip()]
    dias = [p.dia for p in parts if p.dia is not None]
    words = set(re.findall(r"[A-Za-z0-9가-힣]{2,}", " ".join(p.plain for p in parts)))

    def score(ln):
        if dias and ln.dia is not None:
            return min(abs(ln.dia - d) for d in dias)
        if dias:
            return 500.0
        return 1000.0 - len(words & set(re.findall(r"[A-Za-z0-9가-힣]{2,}", f"{ln.item} {ln.spec}")))

    best = sorted(lines, key=lambda ln: (score(ln), -ln.date.toordinal(), -ln.id))
    seen, picked = set(), []
    for ln in best:
        if ln.item in seen:
            continue
        seen.add(ln.item)
        picked.append(ln)
        if len(picked) >= n:
            break
    return sorted(picked, key=lambda ln: (ln.date, ln.id), reverse=True)


# ---------------------------------------------------------------- 입력
@dataclass
class RowText:
    """작성기 입력 — 시트 원문 (제외 규칙은 작성기가 적용). F(난이도)는 일부러 없음 — 사내 작업자 배정용."""
    client: str = ""
    reg_no: str = ""
    d: str = ""
    e: str = ""
    h: str = ""
    q: str = ""
    u: str = ""

    @classmethod
    def from_get(cls, get, client: str = "", reg_no: str = "") -> "RowText":
        return cls(client or "", reg_no or "", get("main_msg"), get("spec_qty"),
                   get("stock_removal"), get("pre_note"), get("unit_price"))

    def getter(self):
        m = {"main_msg": self.d, "spec_qty": self.e, "stock_removal": self.h,
             "pre_note": self.q, "unit_price": self.u, "item_text": ""}
        return lambda name: str(m.get(name, "") or "").strip()

    @property
    def raw(self) -> dict:
        return {"main_msg": self.d, "spec_qty": self.e, "pre_size": self.h,
                "pre_note": self.q}


@dataclass
class Composed:
    text: str                 # Y에 쓸 글 (품목명 SEP로 이음)
    names: list[str]
    method: str               # 이력 / AI / 기본
    src: str                  # 지문 (D·E·Q·U + 참고 이력 id)
    refs: list = field(default_factory=list)
    error: str = ""


def src_fingerprint(row: RowText, ref_ids) -> str:
    payload = json.dumps([row.d, row.e, row.q, row.u, sorted(int(i) for i in ref_ids)], ensure_ascii=False)
    return f"{RULES_VERSION}:" + hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- AI
SYSTEM = """너는 호닝(실린더 내경 연마) 임가공 업체 거래명세표의 '품목명' 칸을 쓰는 사람이다.
규칙:
1. 답은 품목명 한 줄만. 품목이 N개면 품목 순서대로 ' + '(앞뒤 공백)로 이어 정확히 N개. 설명·이유·따옴표·번호 금지.
2. 규격(Ø구경·공차·기장)·수량·단가는 쓰지 않는다. 규격 칸이 따로 있다. '기준' 같은 치수 꼬리도 쓰지 않는다.
   예외: 같은 거래처 과거 품목명이 품목명 안에 치수를 쓰는 양식이면 그 양식대로 (예: 'NO44 Ø74(Ø74.5+0.0~Ø75+0.0)').
   난이도(초급·중급·상급·하급)는 사내용이므로 쓰지 않는다.
3. 같은 거래처 과거 품목명이 있으면 그 거래처 표기 양식(낱말 순서·띄어쓰기·괄호·품번 위치)을 따른다.
   예) '케이스 TG125 QL125', '구스넥(…)NO44', 'A84400044-003 (칼라토크)', 'RETAINER(8832126)', '시린더호닝(막힘)호닝전-0.3'.
4. 과거 품목명이 없으면 '재질·형태 키워드 + 공정명' (예: 시트에 SUS·막힘이 있으면 'SUS 막힘 시린더호닝').
   재질·조도·각도는 시트에 적힌 것만. 과거 품목명에 있어도 시트에 없으면 쓰지 않는다.
5. [반드시 포함] 품번·모델명·키워드는 글자 그대로 넣는다. 과거 품목명의 품번이 시트와 다르면 시트 것을 쓴다.
   시트·과거 품목명 어디에도 없는 품번·치수를 지어내지 않는다.
6. [고정] 품목은 주어진 품목명을 그대로 쓴다.
7. D·Q의 한국어 특이사항(상태·조건·요청)은 짧게 괄호로 품목명에 넣는다. 작업자 지시·주의와 인도네시아어는 넣지 않는다.
   [추가 공정]이 주어지면 한국어로 짧게 괄호로 넣는다.
8. 단가 산정 이유(동결·할인·인상·유사품·견적·금액)는 절대 쓰지 않는다.
9. 품목 하나는 80자 이내."""


def build_message(row: RowText, parts: list, fixed: dict, refs: list, path: Path | None = None,
                  dims_ok: bool = False, ok: frozenset = frozenset()) -> str:
    def clean(t):
        return strip_foreign(strip_private(t), path, ok)

    n = len(parts)
    lines = [f"거래처: {row.client or '(미등록)'}", f"품목 수: {n}"]
    for label, v in (("D 주요 메시지", row.d), ("E 공차x갯수", row.e), ("H 연마량", row.h),
                     ("Q 물품 세부 정보", row.q), ("U 단가", row.u)):
        v = clean(v) if label[0] != "U" else v
        if v:
            lines.append(f"{label}: {v}")
    extra = id_notes(row.raw, ("price",), path)
    if extra:
        lines.append("[추가 공정] " + ", ".join(h.ko for h in extra))
    lines.append("품목:")
    for i, p in enumerate(parts):
        must = p.tokens + p.keywords
        line = f"{i + 1}. {clean(p.plain) or '-'}"
        if i in fixed:
            line += f"  [고정: {fixed[i]}]"
        if must:
            line += f"  [반드시 포함: {', '.join(must)}]"
        lines.append(line)
    lines.append("같은 거래처 과거 품목명 (최근순):" if refs else "같은 거래처 과거 품목명: 없음")
    lines += [f"- {ln.date.isoformat()} | {ln.item} | {ln.spec}".rstrip(" |") for ln in refs]
    lines.append("치수: 이 거래처는 품목명 안에 치수를 쓰는 양식 — 과거 품목명대로" if dims_ok
                 else "치수: 품목명에 Ø·공차·기장을 쓰지 않음 (규격 칸에 따로)")
    lines.append(f"\n품목명 {n}개를 ' + '로 이은 한 줄만 답하라.")
    return "\n".join(lines)


class NameWriter:
    """품목명 AI (claude-haiku-5-5). client는 anthropic.Anthropic (테스트에서는 가짜). 실패하면 None (폴백)."""

    def __init__(self, client=None, log_path: Path = CALL_LOG, daily_limit: int | None = DAILY_LIMIT):
        self.client = client
        self.log_path = log_path
        self.daily_limit = daily_limit
        self._today = None

    def _client(self):
        if self.client is None:
            from pricer_ai import make_client
            self.client = make_client(timeout=API_TIMEOUT, max_retries=API_RETRIES)
        return self.client

    def _reserve(self) -> bool:
        if self.daily_limit is None:
            return True
        from pricer_ai import calls_today
        day = date.today()
        if self._today is None or self._today[0] != day:
            self._today = (day, calls_today("item_text", self.log_path, day))
        if self._today[1] >= self.daily_limit:
            return False
        self._today = (day, self._today[1] + 1)
        return True

    def write(self, msg: str, n: int, tag: str = "", client_name: str = "") -> tuple[list[str] | None, str]:
        """→ (품목명 n개, '') 또는 (None, 실패 사유)."""
        from pricer_ai import log_call

        if not self._reserve():
            return None, f"품목명 AI 일일 상한 {self.daily_limit}건"
        rec = {"ts": datetime.now().isoformat(timespec="seconds"), "source": "item_text", "model": MODEL,
               "tag": tag, "client": client_name}
        try:
            resp = self._client().messages.create(
                model=MODEL, max_tokens=MAX_TOKENS, thinking={"type": "disabled"},
                output_config={"effort": "low"}, system=SYSTEM,
                messages=[{"role": "user", "content": msg}])
        except Exception as e:  # noqa: BLE001 — 어떤 실패든 폴백 (발행을 막지 않음)
            rec.update(error=f"{type(e).__name__}: {e}"[:200], cost_usd=0.0)
            self._log(log_call, rec)
            return None, f"품목명 AI 실패({type(e).__name__})"
        u = getattr(resp, "usage", None)
        cost = ((getattr(u, "input_tokens", 0) or 0) * PRICE["input"]
                + (getattr(u, "output_tokens", 0) or 0) * PRICE["output"]) / 1_000_000
        text = next((b.text for b in getattr(resp, "content", []) if getattr(b, "type", "") == "text"), "") or ""
        text = text.strip().splitlines()[0].strip().strip("'\"`") if text.strip() else ""
        rec.update(stop_reason=getattr(resp, "stop_reason", None), input_tokens=getattr(u, "input_tokens", 0),
                   output_tokens=getattr(u, "output_tokens", 0), cost_usd=round(cost, 6), answer=text)
        why = ""
        if getattr(resp, "stop_reason", "") in ("refusal", "max_tokens"):
            why = f"품목명 AI {resp.stop_reason}"
        elif not text:
            why = "품목명 AI 빈 출력"
        else:
            pieces = split_y(text)
            if len(pieces) != n:
                why = f"품목명 AI 조각 {len(pieces)}개 ≠ 품목 {n}개"
        if why:
            rec["error"] = why
        self._log(log_call, rec)
        return (None, why) if why else (split_y(text), "")

    def strip_notes(self, name: str, sheet: str, unsure: list[str], tag: str = "") -> str | None:
        """이력 품목명에서 행별 특이사항을 뺀 골격 (애매한 조각 판단용). 실패하면 None (규칙 결과 그대로)."""
        from pricer_ai import log_call

        if not self._reserve():
            return None
        msg = (f"과거 명세표 품목명: {name}\n이번 행 시트 글(D·E·Q): {sheet or '(없음)'}\n"
               f"애매한 조각: {', '.join(unsure)}\n\n"
               "과거 품목명에서 거래처 양식의 골격(품명·공정·품번·모델명)은 그대로 두고, 그때 행에만 해당하던 상태·통보·수정·"
               "치수 메모 중 이번 행 시트 글에 근거가 없는 것을 뺀 품목명 한 줄만 답하라. 글자를 더하거나 바꾸지 말고 빼기만.")
        rec = {"ts": datetime.now().isoformat(timespec="seconds"), "source": "item_text", "model": MODEL,
               "tag": f"{tag} 이력정리".strip(), "client": tag}
        try:
            resp = self._client().messages.create(
                model=MODEL, max_tokens=MAX_TOKENS, thinking={"type": "disabled"},
                output_config={"effort": "low"}, system="너는 거래명세표 품목명을 정리하는 사람이다. 품목명 한 줄만 답한다.",
                messages=[{"role": "user", "content": msg}])
        except Exception as e:  # noqa: BLE001
            rec.update(error=f"{type(e).__name__}: {e}"[:200], cost_usd=0.0)
            self._log(log_call, rec)
            return None
        u = getattr(resp, "usage", None)
        cost = ((getattr(u, "input_tokens", 0) or 0) * PRICE["input"]
                + (getattr(u, "output_tokens", 0) or 0) * PRICE["output"]) / 1_000_000
        text = next((b.text for b in getattr(resp, "content", []) if getattr(b, "type", "") == "text"), "") or ""
        text = text.strip().splitlines()[0].strip().strip("'\"`") if text.strip() else ""
        rec.update(stop_reason=getattr(resp, "stop_reason", None), input_tokens=getattr(u, "input_tokens", 0),
                   output_tokens=getattr(u, "output_tokens", 0), cost_usd=round(cost, 6), answer=text)
        self._log(log_call, rec)
        return text or None

    def lang_check(self, text: str, tag: str = "") -> list[str] | None:
        """품목명에 한국어·숫자·기술 기호(재질·규격·단위)·영문 부품명·품번 외 낱말(인도네시아어 등)이 있으면 그 낱말들.
        없으면 [], 실패·상한이면 None. ≤200토큰, logs/ai_calls.jsonl source=item_text_lang."""
        from pricer_ai import log_call

        if not self._reserve():
            return None
        msg = (f"거래명세표 품목명: {text}\n\n"
               "이 품목명에 한국어·숫자·기술 기호(재질·규격·단위 SUS304·Ø·mm·HOLE 등)·영문 부품명·품번이 아닌 낱말"
               "(예: 인도네시아어 coba, dihoning, tipis)이 있으면 그 낱말만 쉼표로 이어 답하라. 없으면 '없음'만.")
        rec = {"ts": datetime.now().isoformat(timespec="seconds"), "source": "item_text_lang", "model": MODEL,
               "tag": tag, "client": tag}
        try:
            resp = self._client().messages.create(
                model=MODEL, max_tokens=MAX_TOKENS, thinking={"type": "disabled"}, output_config={"effort": "low"},
                system="너는 거래명세표 품목명의 언어를 검사하는 사람이다. 낱말 목록 또는 '없음'만 답한다.",
                messages=[{"role": "user", "content": msg}])
        except Exception as e:  # noqa: BLE001
            rec.update(error=f"{type(e).__name__}: {e}"[:200], cost_usd=0.0)
            self._log(log_call, rec)
            return None
        u = getattr(resp, "usage", None)
        cost = ((getattr(u, "input_tokens", 0) or 0) * PRICE["input"]
                + (getattr(u, "output_tokens", 0) or 0) * PRICE["output"]) / 1_000_000
        answer = next((b.text for b in getattr(resp, "content", []) if getattr(b, "type", "") == "text"), "") or ""
        rec.update(input_tokens=getattr(u, "input_tokens", 0), output_tokens=getattr(u, "output_tokens", 0),
                   cost_usd=round(cost, 6), answer=answer.strip()[:200])
        self._log(log_call, rec)
        if not answer.strip() or "없음" in answer:
            return []
        return [w for w in _ALPHA_RE.findall(answer)]

    def _log(self, log_call, rec) -> None:
        try:
            log_call(rec, self.log_path)
        except OSError:
            pass


# ---------------------------------------------------------------- 작성
def compose(row: RowText, index=None, cutoff: date | None = None, ai: NameWriter | None = None,
            path: Path | None = None) -> Composed:
    """행 → Y에 쓸 품목명. ai=None이면 이력·기본 방식만."""
    from issuer.excel_upload import job_items

    cutoff = cutoff or date.today()
    parts = job_items(row.getter())
    ok = known_words(index) | english_words([row.client])   # 이력 품목명·거래처 영문 낱말은 외국어 아님
    removed = []
    for col, text in (("D", row.d), ("E", row.e), ("Q", row.q)):
        for _, _, seg in foreign_segments(strip_private(text), path, ok):
            removed.append(seg)
            logger.info('[품목 제외: ID "{}"] 거래처={} {}열', seg, row.client or "-", col)
    if removed:   # 뺀 구간에서만 나온 품번 토큰은 품목명에 되살리지 않음
        kept = " ".join(strip_foreign(strip_private(t), path, ok) for t in (row.d, row.e, row.q))
        for p in parts:
            p.tokens = [t for t in p.tokens if t in kept or not any(t in seg for seg in removed)]
    sheet = strip_private(" ".join((row.d, row.e, row.q)))
    fixed: dict[int, str] = {}
    exact_items: list[str] = []
    for i, p in enumerate(parts):
        ln = exact_history(index, row.client, row.reg_no, p, cutoff)
        if ln is not None:   # 이력 품목명 그대로 — 단, 이번 행에 근거 없는 행별 특이사항은 뺌
            exact_items.append(ln.item)
            fixed[i] = clean_history(ln.item, sheet, ai, tag=row.client) or ln.item
    refs = history_refs(index, row.client, row.reg_no, parts, cutoff)
    dims_ok = uses_dims(exact_items + [ln.item for ln in refs])   # 거래처 양식이 품목명에 치수를 씀
    src = src_fingerprint(row, [ln.id for ln in refs])
    names: list[str] | None = None
    method, error = "기본", ""
    if len(fixed) == len(parts):
        names, method = [fixed[i] for i in range(len(parts))], "이력"
    elif ai is not None:
        msg = build_message(row, parts, fixed, refs, path, dims_ok, ok)
        got, error = ai.write(msg, len(parts), tag=row.client, client_name=row.client)
        if got:
            names, method = got, "AI"
            for i, v in fixed.items():
                names[i] = v
        else:
            logger.info("품목명 AI 폴백 거래처={} ({}) → 기본 방식", row.client or "-", error)
    if names is None:
        names = [fixed.get(i) or p.default_name for i, p in enumerate(parts)]
    out = []
    for i, (p, nm) in enumerate(zip(parts, names)):
        if method != "기본" or i in fixed:
            nm = ground(nm, sheet)
        nm = strip_difficulty(nm)
        if not dims_ok:
            nm = strip_dims(nm)
        nm = enforce(clean_name(nm, ok), p.tokens, p.keywords)
        if getattr(p, "holes", 1) > 1 and i not in fixed:   # 다홀품 + 이력 양식 없음 → '2HOLE 시린더호닝'
            from issuer.excel_upload import hole_name
            nm = hole_name(nm, p.holes)
        out.append(clean_name(nm, ok) or clean_name(p.default_name, ok) or "시린더호닝")
    # 검사: 시트 D·E·Q의 한국어 낱말이 (제외 규칙에 안 걸리면) 품목명에서 빠지지 않게 — 빠졌으면 끝에 다시 붙임
    own = [sheet_words(p.plain, path, ok) for p in parts]
    common = [w for w in sheet_words(" ".join((row.d, row.e, row.q)), path, ok) if not any(w in o for o in own)]
    fixed_out = keep_sheet_words(out, own, common)
    if fixed_out != out:
        logger.info("품목명 시트 낱말 보충 거래처={} {!r} → {!r}", row.client or "-", SEP.join(out), SEP.join(fixed_out))
    out = [clean_name(n, ok) for n in fixed_out]
    if ai is not None:
        out = lang_recheck(out, ai, ok, [t for p in parts for t in p.tokens], row.client)
    return Composed(SEP.join(out), out, method, src, refs, error)


def suspect_words(names: list[str], ok: frozenset = frozenset(), tokens=()) -> list[str]:
    """품목명 속 화이트리스트(TECH_WORDS·이력 영문·거래처 영문·품번 토큰) 밖 알파벳 낱말 — 있을 때만 언어 판정 AI."""
    toks = {_norm_tok(t) for t in tokens}
    out = []
    for nm in names:
        for w in _alpha_tokens(nm):   # 띄어 쓴 알파벳 낱말만 (STO-401 같은 품번 속 글자는 아님)
            if _unknown_alpha(w, ok) and w.upper() not in toks and w not in out:
                out.append(w)
    return out


def _alpha_tokens(text: str) -> list[str]:
    return [t for t in (x.strip(".:!?'\"()[]/,·;") for x in str(text or "").split()) if t and _ALPHA_WORD_RE.match(t)]


def drop_words(name: str, words) -> str:
    """품목명에서 그 낱말이 든 구간(/·,·괄호 …로 나뉜)을 통째로 뺌."""
    targets = {w.lower() for w in words}
    s = name
    for m in reversed(list(_SEG_RE.finditer(name))):
        if {w.lower() for w in _alpha_tokens(m.group(0))} & targets:
            s = s[:m.start()] + " " + s[m.end():]
    return _tidy(re.sub(r"[(\[]\s*[)\]]", "", s))


def lang_recheck(names: list[str], ai: "NameWriter", ok: frozenset, tokens, client: str = "") -> list[str]:
    """완성된 품목명에 한국어·숫자·기술 기호 외 낱말이 있는지 Haiku 판정 (행당 1회, source=item_text_lang).
    화이트리스트 밖 알파벳 낱말이 없으면 묻지 않음. AI 가 짚은 낱말 중 화이트리스트 밖인 것만 그 구간째 빼고 다시 정리."""
    sus = suspect_words(names, ok, tokens)
    if not sus:
        return names
    bad = [w for w in (ai.lang_check(SEP.join(names), tag=client) or []) if any(w.lower() == x.lower() for x in sus)]
    if not bad:
        return names
    new = [clean_name(drop_words(nm, bad), ok) or "시린더호닝" for nm in names]
    for w in bad:
        logger.info('[품목 제외: ID "{}"] 거래처={} (언어 판정 AI)', w, client or "-")
    return new
