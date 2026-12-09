"""임가공 견적 B단계: 사다리(pricer_job)에서 미결인 행을 Claude로 견적한다. 운영(pricer)과 백테스트가 같이 쓴다.

- 모델 claude-sonnet-5-5, 시스템 프롬프트 = config/pricing_rules.md 전문 (prompt caching).
- 사용자 메시지 = 견적할 행(원문·파싱값) + 참고 사례:
    같은 거래처 유사 8건(모자라면 같은 거래처 최근 건으로 채움, 사다리 hint는 맨 위)
    · 타 거래처 유사 5건 · 거래처 인상 성향(같은 품목 연도쌍 최근 3쌍).
  참고 사례는 모두 cutoff_date 이전, exclude_ids(백테스트 정답 줄) 제외.
- 견적할 행은 D·E·F·H·Q 원문 전부(빈 칸 생략) + 파싱값(구경·공차·기장·수량·재질·특이사항·치대).
- 출력은 부록 B.5 JSON 하나 (structured outputs로 형식 강제). max_tokens 300.
  다품목 한 행(E에 '+'로 품목 여럿)은 quote_multi: 구간 목록(규칙으로 정해진 구간은 단가 표시)을 주고
  미결 구간들을 한 번의 호출로 {"items": [{segment, …B.5}]} 배열로 받는다 (호출 1건으로 셈).
  사다리가 max_conf를 주면(24개월 초과 동일품) 결과 confidence를 그 아래로 깎는다.
- 운영자 지시(D·Q, pricer_job.directive_text)가 있는 미결 행: 프롬프트 맨 위에 '※ 운영자 지시(최우선): …',
  결과는 최대 mid (config pricing.directive_ai_high: true면 high 허용), 산출근거 '[지시] AI-… | [지시 반영] …'.
- temperature: Sonnet 5.5는 기본값이 아닌 temperature를 400으로 거절 → 보내지 않는다.
  thinking: max_tokens 300 안에서 답만 내도록 between_tools(사고 없음).
- 클라이언트 timeout API_TIMEOUT(45초)·max_retries API_RETRIES(2). 시간 초과·연결 실패·429·5xx는 AiError(transient=True)
  → pricer가 그 행을 이번 바퀴 건너뜀 (같은 행 3회 연속이면 '[AI 응답 없음 — 재시도 중]').
- 호출마다 토큰·비용을 logs/ai_calls.jsonl에 한 줄씩 남긴다. 운영 호출은 하루 DAILY_LIMIT건까지,
  운영 첫날(로그에 운영 호출이 오늘 것뿐)은 FIRST_DAY_LIMIT건까지.
"""
from __future__ import annotations

import json
import random
import threading
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from loguru import logger

from cases import CaseQuery, DbLine, LineIndex, find_similar_cases
from job_parse import is_stock_removal
from pricer_job import JobInput, Quote

ROOT = Path(__file__).parent
RULES_PATH = ROOT / "config" / "pricing_rules.md"
CALL_LOG = ROOT / "logs" / "ai_calls.jsonl"

MODEL = "claude-sonnet-5-5"
MAX_TOKENS = 300
API_TIMEOUT = 45.0           # 초 — 요청 하나 (연결·응답 포함). SDK 기본 600초면 바퀴가 10분씩 멈춤
API_RETRIES = 2              # SDK 자동 재시도 (시간 초과·연결·429·5xx) → 최악 약 3×45초
DAILY_LIMIT = 300            # 운영(source=ops) 하루 API 호출 상한
FIRST_DAY_LIMIT = 60         # 운영 첫날 상한 (밀린 확정 행이 한꺼번에 AI로 가는 날)
SAME_CLIENT_CASES = 8
OTHER_CLIENT_CASES = 5
UNREG_CASES = 5   # 유사 사례(미등록 거래처) — 사람이 정한 단가지만 사업자번호 미연결
# USD / 1M tokens (claude-sonnet-5-5): 입력, 출력, 캐시 쓰기(5분), 캐시 읽기
PRICE = {"input": 2.00, "output": 10.00, "cache_write": 2.50, "cache_read": 0.10}

AI_METHODS = ["동일품", "유사품", "규칙계산", "사전단가", "특약"]
CONFIDENCES = ["high", "mid", "low"]
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "unit_price": {"type": "integer"},
        "method": {"type": "string", "enum": AI_METHODS},
        "basis": {"type": "string"},
        "confidence": {"type": "string", "enum": CONFIDENCES},
    },
    "required": ["unit_price", "method", "basis", "confidence"],
    "additionalProperties": False,
}
# 다품목 한 행: 한 번의 호출로 구간별 답 배열 (structured outputs는 최상위가 object여야 함)
MULTI_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"segment": {"type": "integer"}, **OUTPUT_SCHEMA["properties"]},
        "required": ["segment", *OUTPUT_SCHEMA["required"]],
        "additionalProperties": False}}},
    "required": ["items"],
    "additionalProperties": False,
}
MULTI_TOKENS_PER_ITEM = 200   # 다품목 호출 max_tokens = 100 + 견적할 구간 수 × 이 값

FIELD_LABELS = {"main_msg": "D 주요 메시지", "spec_qty": "E 공차x갯수·조도", "difficulty": "F 난이도",
                "pre_size": "H 연마량/치대", "pre_note": "Q 물품 세부 정보"}
CONF_RANK = {"low": 0, "mid": 1, "high": 2}
AI_PRESET_MAX = "mid"   # AI가 D열 숫자를 근거로 낸 사전단가의 confidence 상한
DIRECTIVE_MAX = "mid"   # 운영자 자유 지시를 AI가 반영한 결과의 confidence 상한 (config로 high 허용)

_log_lock = threading.Lock()


class AiError(RuntimeError):
    """Claude 견적 실패 (API 오류·형식 오류·상한 초과) — 견적확인필요 사유.
    transient=True: 시간 초과·연결 실패·429·5xx — 내용 문제가 아니라 다음 바퀴에 다시 해 볼 일."""

    def __init__(self, msg: str, transient: bool = False):
        super().__init__(msg)
        self.transient = transient


def make_client(api_key: str | None = None, timeout: float = API_TIMEOUT, max_retries: int = API_RETRIES):
    """anthropic.Anthropic — 시간 제한·재시도 고정 (운영·백테스트·agent.py ai test 공통)."""
    import anthropic

    if api_key is None:
        from config.settings import settings

        api_key = settings.ANTHROPIC_API_KEY
    return anthropic.Anthropic(api_key=api_key or None, timeout=timeout, max_retries=max_retries)


# ---------------------------------------------------------------- 참고 사례
def _fmt_line(ln: DbLine, cutoff: date) -> str:
    dims = [f"Ø{ln.dia:g}" if ln.dia is not None else "", f"L{ln.length:g}" if ln.length else ""]
    if ln.tol_hi is not None:
        dims.append(f"공차 {ln.tol_lo or 0:+g}~{ln.tol_hi:+g}")
    months = (cutoff - ln.date).days // 30
    return (f"{ln.date.isoformat()} ({months}개월 전) {ln.client} | {ln.item} {ln.spec}".rstrip()
            + f" | {' '.join(d for d in dims if d)}" + (f" | {ln.qty:g}개" if ln.qty is not None else "")
            + f" | 단가 {ln.unit_price:,}원")


def same_client_cases(inp: JobInput, index: LineIndex, cutoff: date, exclude_ids=(), n=SAME_CLIENT_CASES):
    """같은 거래처: 구경 유사 순, 모자라면 같은 거래처 최근 건(재질·형상 유추용)."""
    if not (inp.reg_no or inp.client):
        return []
    out: list[DbLine] = []
    if inp.dia is not None:
        q = CaseQuery(inp.dia, inp.reg_no, inp.client, inp.tol_lo, inp.tol_hi, inp.length, inp.qty)
        out = [c.line for c in find_similar_cases(index, q, cutoff, limit=n + len(exclude_ids),
                                                   same_client_only=True) if c.line.id not in exclude_ids][:n]
    if len(out) < n:
        ids = {ln.id for ln in out} | set(exclude_ids)
        recent = sorted((ln for ln in index.client_lines(inp.reg_no, inp.client)
                         if ln.date < cutoff and ln.id not in ids and ln.unit_price),
                        key=lambda ln: (ln.date, ln.id), reverse=True)
        out += recent[:n - len(out)]
    return out


def other_client_cases(inp: JobInput, index: LineIndex, cutoff: date, exclude_ids=(), n=OTHER_CLIENT_CASES):
    if inp.dia is None:
        return []
    q = CaseQuery(inp.dia, inp.reg_no, inp.client, inp.tol_lo, inp.tol_hi, inp.length, inp.qty)
    cands = find_similar_cases(index, q, cutoff, limit=200, dia_tol=max(1.0, inp.dia * 0.05))
    return [c.line for c in cands if not c.same_client and c.line.id not in exclude_ids
            and c.line.unit_price][:n]


def unreg_cases(inp: JobInput, index: LineIndex, cutoff: date, exclude_ids=(), n=UNREG_CASES) -> list[DbLine]:
    """연결 전 미등록 거래처 학습 줄(index.unreg): 같은 표기(inp.unreg_name, 정규화 일치) 먼저(구경 가까운 순 → 최근 순),
    그다음 다른 미등록 거래처 중 구경 ±max(1mm, 5%) (구경 가까운 순)."""
    from watcher import compact_name

    pool = [ln for ln in getattr(index, "unreg", None) or []
            if ln.date < cutoff and ln.id not in exclude_ids and ln.unit_price]
    if not pool:
        return []
    key = compact_name(inp.unreg_name)[0] if inp.unreg_name else ""

    def near(ln):
        return (abs(ln.dia - inp.dia) if inp.dia is not None and ln.dia is not None else 1e9, -ln.date.toordinal())

    same = sorted((ln for ln in pool if key and compact_name(ln.client)[0] == key), key=near)
    other = []
    if inp.dia is not None:
        tol = max(1.0, inp.dia * 0.05)
        other = sorted((ln for ln in pool if ln not in same and ln.dia is not None and abs(ln.dia - inp.dia) <= tol),
                       key=near)
    return (same + other)[:n]


def unreg_section(cases: list[DbLine], inps, cutoff: date) -> list[str]:
    """'# 참고: 유사 사례(미등록 거래처)' — 줄이 없으면 빈 목록 (프롬프트 그대로)."""
    if not cases:
        return []
    from watcher import compact_name

    names = {compact_name(x.unreg_name)[0] for x in inps if x.unreg_name}
    out = [f"\n# 참고: 유사 사례(미등록 거래처) ({len(cases)}건 — 사람이 시트에서 정한 단가, 사업자번호 미연결)"]
    out += [f"- {'(같은 거래처) ' if compact_name(ln.client)[0] in names else ''}{_fmt_line(ln, cutoff)}"
            for ln in cases]
    return out


def client_tendency(inp: JobInput, index: LineIndex, cutoff: date, exclude_ids=()) -> str:
    """같은 거래처 재주문 쌍(같은 품목, 연속한 두 해)의 단가 변화 (cutoff 이전) → 한 줄.
    최근 3쌍 평균 인상률 > 5%면 인상형 (inflation.client_trend — 동일품 12~24개월 규칙과 같은 판정)."""
    import inflation

    if not (inp.reg_no or inp.client):
        return "거래처 미상"
    lines = [ln for ln in index.client_lines(inp.reg_no, inp.client)
             if ln.date < cutoff and ln.id not in exclude_ids]
    return inflation.client_trend(lines).line()


def directive_head(directive: str) -> list[str]:
    """프롬프트 맨 위 운영자 지시 (최우선)."""
    if not directive:
        return []
    return [f"※ 운영자 지시(최우선): {directive}",
            "  위 지시를 아래 규칙·참고 사례보다 먼저 따르고, basis에 지시를 어떻게 반영했는지 적어라.", ""]


def build_user_message(inp: JobInput, index: LineIndex, cutoff: date, exclude_ids=(), hint: str = "",
                       directive: str = "") -> str:
    parts = directive_head(directive) + ["# 견적 요청",
             f"- 접수일: {inp.on_date.isoformat() if inp.on_date else '-'}",
             f"- 거래처: {inp.client or '(미해석)'}"]
    parts += [f"- {FIELD_LABELS[k]}: {v}" for k, v in inp.raw.items() if v]
    if inp.change_note:
        parts.append(f"- ※ 견적완료 후 변경: {inp.change_note}. 위 원문은 바뀐 뒤 내용이다 — 변경을 반영해 다시 견적하라.")
    if is_stock_removal(inp.raw.get("main_msg", "")):
        parts.append(f"  (D열 '{inp.raw['main_msg']}'은 부호·mm가 붙은 연마량(치대) 표기다. 단가가 아니다.)")
    from item_text import id_prompt_lines
    if id_lines := id_prompt_lines(inp.raw):   # 작업자용 인도네시아어 메모 — 단가 영향만 반영, 작업 지시는 무시
        parts += id_lines + ["  (단가 영향 표현은 견적에 반영하고 basis에 한국어로 적어라. 작업 지시·주의는 단가에 반영하지 말 것.)"]
    parsed = [f"구경 {', '.join(f'Ø{d:g}' for d in inp.dia_all)}" if inp.dia_all else "구경 없음",
              f"공차 {inp.tol_lo or 0:+g}~{inp.tol_hi:+g}" if inp.tol_hi is not None else "공차 없음",
              f"기장 {inp.length:g}" if inp.length else "기장 없음",
              f"수량 {inp.qty}개" if inp.qty else "수량 없음",
              f"재질 {','.join(inp.material)}" if inp.material else "재질 없음",
              f"특이사항 {','.join(inp.specials)}" if inp.specials else "특이사항 없음",
              f"치대 {inp.chidae:g}mm" if inp.chidae is not None else "치대 없음"]
    parts.append("- 파싱: " + " / ".join(parsed))
    if inp.holes > 1:   # 다홀품: 한 물건에 구멍 여럿 — 물건 1개당 단가 하나
        parts.append(f"- ※ 한 물건에 구멍 {inp.holes}개(치수 {' + '.join(inp.hole_dims)}). 품목은 하나다 — "
                     f"구멍 {inp.holes}개를 모두 가공한 물건 1개당 단가(개당 단가)를 답한다.")
    elif len(inp.dia_all) > 1:
        parts.append(f"- 한 행에 품목이 {len(inp.dia_all)}개다. 첫 품목(Ø{inp.dia_all[0]:g})의 개당 단가를 답한다.")

    same = same_client_cases(inp, index, cutoff, exclude_ids)
    parts.append(f"\n# 참고: 같은 거래처 과거 거래 ({len(same)}건, 구경 유사 순 → 최근 순)")
    if hint:
        parts.append(f"※ {hint}")
        parts.append(f"※ 이 거래처 인상 성향: {client_tendency(inp, index, cutoff, exclude_ids)}")
    parts += [f"- {_fmt_line(ln, cutoff)}" for ln in same] or (["- 없음"] if not hint else [])
    other = other_client_cases(inp, index, cutoff, exclude_ids)
    parts.append(f"\n# 참고: 다른 거래처 유사 사례 ({len(other)}건)")
    parts += [f"- {_fmt_line(ln, cutoff)}" for ln in other] or ["- 없음"]
    parts += unreg_section(unreg_cases(inp, index, cutoff, exclude_ids), [inp], cutoff)
    parts.append(f"\n# 거래처 인상 성향\n- {client_tendency(inp, index, cutoff, exclude_ids)}")
    parts.append("\n부록 B.5 형식의 JSON 하나만 답하라. unit_price는 개당 원 단위 정수(100원 단위), basis는 한 줄.")
    return "\n".join(parts)


def _parsed_line(inp: JobInput) -> str:
    return " / ".join([f"구경 {', '.join(f'Ø{d:g}' for d in inp.dia_all)}" if inp.dia_all else "구경 없음",
                       f"공차 {inp.tol_lo or 0:+g}~{inp.tol_hi:+g}" if inp.tol_hi is not None else "공차 없음",
                       f"기장 {inp.length:g}" if inp.length else "기장 없음",
                       f"수량 {inp.qty}개" if inp.qty else "수량 없음",
                       f"재질 {','.join(inp.material)}" if inp.material else "재질 없음",
                       f"특이사항 {','.join(inp.specials)}" if inp.specials else "특이사항 없음",
                       f"치대 {inp.chidae:g}mm" if inp.chidae is not None else "치대 없음"])


def _merge_cases(lists, n: int) -> list[DbLine]:
    out, seen = [], set()
    for ln in (x for lst in lists for x in lst):
        if ln.id not in seen:
            seen.add(ln.id)
            out.append(ln)
    return out[:n]


def build_multi_message(inp: JobInput, segs: list[JobInput], quotes: list[Quote], pending: list[int],
                        index: LineIndex, cutoff: date, exclude_ids=(), directive: str = "") -> str:
    """다품목 한 행: 행 원문 + 구간 목록(규칙으로 정해진 구간은 단가와 함께) + 견적할 구간 번호들."""
    parts = directive_head(directive) + ["# 견적 요청 (한 행에 품목 여럿 — 구간별 견적)",
             f"- 접수일: {inp.on_date.isoformat() if inp.on_date else '-'}",
             f"- 거래처: {inp.client or '(미해석)'}"]
    parts += [f"- {FIELD_LABELS[k]}: {v}" for k, v in inp.raw.items() if v]
    if inp.change_note:
        parts.append(f"- ※ 견적완료 후 변경: {inp.change_note}. 위 원문은 바뀐 뒤 내용이다 — 변경을 반영해 다시 견적하라.")
    if is_stock_removal(inp.raw.get("main_msg", "")):
        parts.append(f"  (D열 '{inp.raw['main_msg']}'은 부호·mm가 붙은 연마량(치대) 표기다. 단가가 아니다.)")
    from item_text import id_prompt_lines
    if id_lines := id_prompt_lines(inp.raw):   # 작업자용 인도네시아어 메모 — 단가 영향만 반영, 작업 지시는 무시
        parts += id_lines + ["  (단가 영향 표현은 견적에 반영하고 basis에 한국어로 적어라. 작업 지시·주의는 단가에 반영하지 말 것.)"]
    parts.append(f"\n# 품목 구간 ({len(segs)}개 — 뒤 구간은 앞 구간의 재질·구경·공차·조도를 물려받은 글)")
    for i, (seg, q) in enumerate(zip(segs, quotes)):
        text = seg.raw.get("spec_qty") or seg.raw.get("main_msg", "")
        parts.append(f"- 구간 {i + 1}: {text}")
        parts.append(f"  파싱: {_parsed_line(seg)}")
        if i in pending:
            parts.append("  → 견적 필요" + (f" (※ {q.hint})" if q.hint else ""))
        else:
            parts.append(f"  → 이미 정함: {q.unit_price:,}원 ({q.method} | {q.basis}) — 답하지 않는다")
    todo = [segs[i] for i in pending]
    same = _merge_cases([same_client_cases(s, index, cutoff, exclude_ids) for s in todo], SAME_CLIENT_CASES)
    parts.append(f"\n# 참고: 같은 거래처 과거 거래 ({len(same)}건, 구경 유사 순 → 최근 순)")
    parts += [f"- {_fmt_line(ln, cutoff)}" for ln in same] or ["- 없음"]
    other = _merge_cases([other_client_cases(s, index, cutoff, exclude_ids) for s in todo], OTHER_CLIENT_CASES)
    parts.append(f"\n# 참고: 다른 거래처 유사 사례 ({len(other)}건)")
    parts += [f"- {_fmt_line(ln, cutoff)}" for ln in other] or ["- 없음"]
    parts += unreg_section(_merge_cases([unreg_cases(s, index, cutoff, exclude_ids) for s in todo], UNREG_CASES),
                           [inp], cutoff)
    parts.append(f"\n# 거래처 인상 성향\n- {client_tendency(inp, index, cutoff, exclude_ids)}")
    nums = ", ".join(str(i + 1) for i in pending)
    parts.append(f'\n견적할 구간: {nums} ({len(pending)}개). JSON 하나 {{"items": [...]}}로 답하라. items는 이 구간들을 '
                 "순서대로 하나씩, 각 원소는 부록 B.5 필드 + segment(구간 번호). unit_price는 그 구간 품목의 "
                 "개당 원 단위 정수(100원 단위), basis는 한 줄.")
    return "\n".join(parts)


# ---------------------------------------------------------------- 호출
def call_cost(usage) -> float:
    g = lambda k: getattr(usage, k, 0) or 0  # noqa: E731
    return (g("input_tokens") * PRICE["input"] + g("output_tokens") * PRICE["output"]
            + g("cache_creation_input_tokens") * PRICE["cache_write"]
            + g("cache_read_input_tokens") * PRICE["cache_read"]) / 1_000_000


def log_call(rec: dict, path: Path = CALL_LOG) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with _log_lock, open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def first_call_day(source: str = "ops", path: Path = CALL_LOG) -> date | None:
    """로그에서 그 source의 첫 호출 날짜 (없으면 None)."""
    if not path.exists():
        return None
    first = None
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
                d = date.fromisoformat(str(r.get("ts", ""))[:10]) if r.get("source") == source else None
            except ValueError:
                continue
            if d and (first is None or d < first):
                first = d
    return first


def calls_today(source: str = "ops", path: Path = CALL_LOG, today: date | None = None) -> int:
    day = (today or date.today()).isoformat()
    if not path.exists():
        return 0
    n = 0
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            n += r.get("source") == source and str(r.get("ts", "")).startswith(day)
    return n


def _load_json(text: str):
    try:
        return json.loads(text)
    except ValueError as e:
        raise AiError(f"AI 응답 JSON 아님: {text[:80]!r}") from e


def parse_answer(text) -> dict:
    """답 하나 (JSON 글 또는 dict) 검사·정리."""
    d = _load_json(text) if isinstance(text, str) else dict(text)
    price = d.get("unit_price")
    if not isinstance(price, int) or price <= 0:
        raise AiError(f"AI 단가 이상: {price!r}")
    if d.get("confidence") not in CONFIDENCES:
        raise AiError(f"AI confidence 이상: {d.get('confidence')!r}")
    d["unit_price"] = int(round(price / 100) * 100) or 100
    d["method"] = d.get("method") if d.get("method") in AI_METHODS else "규칙계산"
    d["basis"] = " ".join(str(d.get("basis", "")).split())
    return d


def parse_multi_answer(text: str, pending: list[int]) -> list[dict]:
    """다품목 답 {"items": [...]} → pending 구간 순서의 답 목록. 구간이 빠지거나 남으면 AiError."""
    d = _load_json(text)
    items = d.get("items") if isinstance(d, dict) else None
    if not isinstance(items, list):
        raise AiError("AI 다품목 응답에 items 없음")
    want = [i + 1 for i in pending]
    by_seg = {it.get("segment"): it for it in items if isinstance(it, dict)}
    if len(items) != len(want) or sorted(by_seg) != want:
        raise AiError(f"AI 다품목 구간 불일치 (요청 {want}, 응답 {[it.get('segment') for it in items if isinstance(it, dict)]})")
    return [parse_answer(by_seg[k]) for k in want]


@dataclass
class AiPricer:
    """Claude 견적기. client는 anthropic.Anthropic (테스트에서는 가짜)."""
    client: object = None
    rules: str = ""
    source: str = "ops"          # 비용 로그 구분 (ops / backtest)
    daily_limit: int | None = DAILY_LIMIT
    first_day_limit: int | None = FIRST_DAY_LIMIT
    log_path: Path = CALL_LOG

    def __post_init__(self):
        if not self.rules:
            self.rules = RULES_PATH.read_text(encoding="utf-8")
        if self.client is None:
            self.client = make_client()
        self._count_lock = threading.Lock()
        self._today = (date.today(), calls_today(self.source, self.log_path))
        self._first_day = first_call_day(self.source, self.log_path)

    def limit_for(self, day: date) -> int | None:
        """그날 상한: 첫 호출 날(또는 아직 호출 없음)이면 first_day_limit, 아니면 daily_limit."""
        if self.daily_limit is None:
            return None
        if self.first_day_limit is not None and (self._first_day is None or self._first_day >= day):
            return min(self.first_day_limit, self.daily_limit)
        return self.daily_limit

    def _reserve(self) -> None:
        """하루 상한 검사 + 1건 예약 (스레드 안전)."""
        if self.daily_limit is None:
            return
        with self._count_lock:
            day, n = self._today
            if day != date.today():
                day, n = date.today(), calls_today(self.source, self.log_path)
                self._first_day = first_call_day(self.source, self.log_path)
            limit = self.limit_for(day)
            if n >= limit:
                self._today = (day, n)
                raise AiError(f"AI 일일 상한 {limit}건 도달")
            self._today = (day, n + 1)

    def request(self, user_msg: str, schema: dict = OUTPUT_SCHEMA, max_tokens: int = MAX_TOKENS):
        return self.client.messages.create(
            model=MODEL,
            max_tokens=max_tokens,
            thinking={"type": "between_tools"},
            system=[{"type": "text", "text": self.rules, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user_msg}],
            output_config={"format": {"type": "json_schema", "schema": schema}},
        )

    def _call(self, user_msg: str, tag: str, client: str, parse, schema: dict = OUTPUT_SCHEMA,
              max_tokens: int = MAX_TOKENS):
        """API 호출 1건 (일일 상한 1건 예약·비용 로그) → (parse(응답 글), 비용). 실패하면 AiError."""
        import anthropic

        self._reserve()
        rec = {"ts": datetime.now().isoformat(timespec="seconds"), "source": self.source, "model": MODEL,
               "tag": tag, "client": client}
        try:
            resp = self.request(user_msg, schema, max_tokens)
        except anthropic.APIStatusError as e:
            rec.update(error=f"{e.status_code} {e.message}"[:200], cost_usd=0.0)
            log_call(rec, self.log_path)
            raise AiError(f"AI API 오류 {e.status_code}", transient=e.status_code in (408, 409, 429)
                          or e.status_code >= 500) from e
        except anthropic.APITimeoutError as e:   # APIConnectionError의 하위 — 먼저 잡음
            rec.update(error=f"timeout {API_TIMEOUT:g}s x{API_RETRIES + 1}", cost_usd=0.0)
            log_call(rec, self.log_path)
            raise AiError("AI 응답 시간 초과", transient=True) from e
        except anthropic.APIConnectionError as e:
            rec.update(error="connection", cost_usd=0.0)
            log_call(rec, self.log_path)
            raise AiError("AI 연결 실패", transient=True) from e
        u = resp.usage
        cost = call_cost(u)
        rec.update(request_id=getattr(resp, "_request_id", None), stop_reason=resp.stop_reason,
                   input_tokens=u.input_tokens, output_tokens=u.output_tokens,
                   cache_write=getattr(u, "cache_creation_input_tokens", 0) or 0,
                   cache_read=getattr(u, "cache_read_input_tokens", 0) or 0, cost_usd=round(cost, 6))
        try:
            if resp.stop_reason == "refusal":
                raise AiError("AI 거절(refusal)")
            if resp.stop_reason == "max_tokens":
                raise AiError(f"AI 응답 잘림(max_tokens {max_tokens})")
            text = next((b.text for b in resp.content if b.type == "text"), "")
            ans = parse(text)
        except AiError as e:
            rec["error"] = str(e)
            log_call(rec, self.log_path)
            raise
        rec["answer"] = ans
        log_call(rec, self.log_path)
        return ans, cost

    @staticmethod
    def _to_quote(ans: dict, cost: float, max_conf: str | None, directive: str = "") -> Quote:
        """답 → Quote. max_conf(24개월 초과 동일품)·AI 사전단가·운영자 지시(최대 mid, config로 high 허용) 상한 적용."""
        from pricer_job import DIRECTIVE_TAG, directive_ai_high

        conf, basis = ans["confidence"], ans["basis"]
        if max_conf and CONF_RANK[conf] > CONF_RANK[max_conf]:
            conf, basis = max_conf, f"{basis} (24개월 초과 동일품 → 최대 {max_conf})"
        if ans["method"] == "사전단가" and conf == "high":  # 규칙 단계가 거른 D열 숫자를 AI가 단가로 읽은 것
            conf, basis = AI_PRESET_MAX, f"{basis} (AI 사전단가 → 최대 {AI_PRESET_MAX})"
        if not directive:
            return Quote("AI-" + ans["method"], ans["unit_price"], conf, basis, cost_usd=cost)
        basis = f"[지시 반영] {basis}"
        if CONF_RANK[conf] > CONF_RANK[DIRECTIVE_MAX] and not directive_ai_high():
            conf, basis = DIRECTIVE_MAX, f"{basis} (운영자 지시 AI → 최대 {DIRECTIVE_MAX})"
        return Quote("AI-" + ans["method"], ans["unit_price"], conf, basis, cost_usd=cost, directive=directive,
                     tag=DIRECTIVE_TAG)

    def quote(self, inp: JobInput, index: LineIndex, cutoff: date, exclude_ids=(), hint: str = "",
              tag: str = "", max_conf: str | None = None, directive: str = "") -> Quote:
        """미결 행 → Quote(method='AI-<방법>'). max_conf가 있으면 confidence를 그 아래로.
        directive(운영자 지시)가 있으면 프롬프트 맨 위에 최우선으로, 결과 최대 mid. 실패하면 AiError."""
        user_msg = build_user_message(inp, index, cutoff, exclude_ids, hint, directive)
        ans, cost = self._call(user_msg, tag, inp.client, parse_answer)
        logger.debug("AI 견적 {} {} → {:,} ({}/{}) ${:.4f}", tag, inp.client, ans["unit_price"], ans["method"],
                     ans["confidence"], cost)
        return self._to_quote(ans, cost, max_conf, directive)

    def quote_multi(self, inp: JobInput, segs: list[JobInput], quotes: list[Quote], index: LineIndex,
                    cutoff: date, exclude_ids=(), tag: str = "") -> list[Quote]:
        """다품목 행: quotes(구간별 사다리 결과) 중 미결 구간을 한 번의 호출로 견적
        → 미결 구간 순서의 Quote 목록 (비용은 첫 것에). 구간마다 Quote.max_conf 적용. 실패하면 AiError."""
        from pricer_job import M_PENDING

        pending = [i for i, q in enumerate(quotes) if q.method == M_PENDING]
        if not pending:
            return []
        directive = next((quotes[i].directive for i in pending if quotes[i].directive), "")
        user_msg = build_multi_message(inp, segs, quotes, pending, index, cutoff, exclude_ids, directive)
        answers, cost = self._call(user_msg, tag, inp.client, lambda t: parse_multi_answer(t, pending),
                                   MULTI_SCHEMA, 100 + MULTI_TOKENS_PER_ITEM * len(pending))
        logger.debug("AI 다품목 견적 {} {} → {} ${:.4f}", tag, inp.client,
                     "/".join(f"{a['unit_price']:,}" for a in answers), cost)
        return [self._to_quote(a, cost if k == 0 else 0.0, quotes[i].max_conf, quotes[i].directive)
                for k, (i, a) in enumerate(zip(pending, answers))]


def sample_pending(rows: list, n: int, seed: int) -> list:
    """미결 행에서 무작위 n개 (seed 고정 → 재현 가능)."""
    return random.Random(seed).sample(rows, min(n, len(rows)))
