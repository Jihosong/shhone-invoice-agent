"""단가 ③ — 같은 거래처 6개월 내 경리나라 견적서 유사품 (gyeongri/quotes_sync.py 가 채운 quotes·quote_items).

우선순위 (pricer): ① D열 사람 단가(사전단가) → ② 같은 거래처 동일품 거래 이력 → ③ 여기 → ④ 논리 산출(AI).
- 같은 거래처 견적만: 사업자번호가 둘 다 있으면 번호로만, 아니면 정식명·client_name_aliases(옛 이름)·같은 번호 clients 이름.
  다른 거래처 견적은 절대 안 씀. 견적일자 6개월 넘은 것 제외.
- 1차: 동일품 규칙(pricer_job.same_item_lines — 구경 ±0.3·공차·치대·기장 ±5%·품목 성질 키워드, 수량은 안 봄)으로 일치 →
  채택(여럿이면 가장 최근 견적). high.
- 2차: 1차 실패면 Haiku 에 '현황표 D·E·Q vs 견적 품목·규격'(최근 후보 최대 8줄)을 주고 같은 물건인 번호를 물음 (행당 1회,
  ≤200토큰, logs/ai_calls.jsonl source=quote_match). 번호를 답할 때만 채택 — mid(견적확인필요, 사람이 확인).
- 산출근거 앞 '[견적서 20261214-D001 2026-12-14 130,000 적용]' (+ 견적 비고가 있으면 ' / 5개인 경우' 그대로).
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path

from loguru import logger

from cases import DbLine, LineIndex

ROOT = Path(__file__).parent
CALL_LOG = ROOT / "logs" / "ai_calls.jsonl"
M_QUOTE = "견적서"
MODEL = "claude-haiku-5-5"
MAX_TOKENS = 200
API_TIMEOUT = 15.0
DAILY_LIMIT = 300
PRICE = {"input": 0.10, "output": 0.50}    # USD / 1M tokens
AI_CANDS = 8


@dataclass
class QuoteLine:
    quote_no: str
    quote_date: date
    client: str
    reg_no: str
    item: str
    spec: str
    qty: float | None
    unit_price: int
    remark: str
    line: DbLine | None      # 동일품 규칙용 (규격에서 구경·공차·기장, 파이프·규격 없음은 None)


def quote_lines(con: sqlite3.Connection, client: str, reg_no: str = "", today: date | None = None,
                months: int = 6) -> list[QuoteLine]:
    """그 거래처의 견적서 품목 (견적일자 6개월 안, 단가 있는 줄만) — 최근 순."""
    from feedback import parse_spec
    from gyeongri import quotes_sync as qs

    if not client and not reg_no:
        return []
    since = qs.since_of(today, months)
    keys = qs.client_names(con, client, reg_no)
    out = []
    try:
        cur = con.execute(
            "SELECT q.quote_no, q.quote_date, q.client, q.reg_no, i.seq, i.item, i.spec, i.qty, i.unit_price,"
            " i.remark FROM quotes q JOIN quote_items i ON i.quote_no=q.quote_no"
            " WHERE q.quote_date >= ? AND i.unit_price > 0 ORDER BY q.quote_date DESC, q.quote_no DESC, i.seq", (since,))
        rows = cur.fetchall()
    except sqlite3.OperationalError:   # 표 없음 (sync 전)
        return []
    for n, (no, qd, qc, qr, seq, item, spec, qty, up, rm) in enumerate(rows):
        if not qs.same_client({"client": qc, "reg_no": qr}, reg_no, keys):
            continue
        d = date.fromisoformat(qd)
        p = parse_spec(spec or "", item or "")
        ln = None
        if p["kind"] == "job" and p["dia"] is not None:
            ln = DbLine(-(n + 1), d, qc or "", qs.fmt_reg(qr) or reg_no or "", item or "", spec or "", qty, int(up),
                        None, p["dia"], p["length"], p["tol_lo"], p["tol_hi"], no)
        out.append(QuoteLine(no, d, qc or "", qr or "", item or "", spec or "", qty, int(up), rm or "", ln))
    return out


def match_rule(inp, lines: list[QuoteLine], today: date | None = None) -> QuoteLine | None:
    """1차: 동일품 규칙으로 같은 물건 → 가장 최근 견적 줄 (없으면 None)."""
    from pricer_job import same_item_lines

    by_id = {ql.line.id: ql for ql in lines if ql.line is not None}
    if not by_id or inp.dia is None:
        return None
    # 견적 줄은 이미 이 거래처 것만 — 색인 키(번호·이름)를 입력에 맞춰 같은 거래처로 묶음
    probe = replace(inp, client=inp.client or "견적")
    idx = LineIndex.build([replace(ql.line, reg_no=probe.reg_no, client=probe.client) for ql in by_id.values()])
    cands = same_item_lines(probe, idx, (today or date.today()) + timedelta(days=1), loose_kw=True)
    if not cands:
        return None
    return max((by_id[c.id] for c in cands), key=lambda q: (q.quote_date, q.quote_no))


def tag(ql: QuoteLine) -> str:
    """'[견적서 20261214-D001 2026-12-14 130,000 적용 / 5개인 경우]'."""
    rm = f" / {ql.remark}" if ql.remark else ""
    return f"[견적서 {ql.quote_no} {ql.quote_date.isoformat()} {ql.unit_price:,} 적용{rm}]"


def desc(ql: QuoteLine) -> str:
    q = f" {ql.qty:g}개" if ql.qty else ""
    return f"{ql.item} {ql.spec}".strip() + q


# ---------------------------------------------------------------- 2차: Haiku
SYSTEM = ("너는 호닝(실린더 내경 연마) 임가공 업체 직원이다. 작업현황표 한 행과 같은 거래처 견적서 품목들을 보고 "
          "같은 물건(같은 부품·같은 구경, 규격·치수 표기·수량 차이는 무시)인 견적 품목 번호를 고른다. "
          "답은 숫자 하나만: 같은 물건인 번호(여럿이면 가장 위 번호), 없으면 0.")


def build_message(raw: dict, cands: list[QuoteLine]) -> str:
    lines = ["작업현황표 행:"]
    for label, k in (("D 주요 메시지", "main_msg"), ("E 공차x갯수", "spec_qty"), ("Q 물품 세부 정보", "pre_note")):
        if (raw.get(k) or "").strip():
            lines.append(f"- {label}: {raw[k].strip()}")
    lines.append("같은 거래처 견적서 품목 (최근순):")
    lines += [f"{i}. {ql.item} | {ql.spec}".rstrip(" |") for i, ql in enumerate(cands, 1)]
    lines.append("\n같은 물건인 번호 하나 (없으면 0)만 답하라.")
    return "\n".join(lines)


class QuoteJudge:
    """2차 판정 (claude-haiku-5-5). client 는 anthropic.Anthropic (테스트에서는 가짜). 실패하면 None — ④로."""

    def __init__(self, client=None, log_path: Path = CALL_LOG, daily_limit: int | None = DAILY_LIMIT):
        self.client = client
        self.log_path = log_path
        self.daily_limit = daily_limit
        self._today = None
        self.memo: dict[str, int | None] = {}    # 같은 행(내용·후보) → 답 — 행당 1회

    def _client(self):
        if self.client is None:
            from pricer_ai import make_client
            self.client = make_client(timeout=API_TIMEOUT, max_retries=1)
        return self.client

    def _reserve(self) -> bool:
        if self.daily_limit is None:
            return True
        from pricer_ai import calls_today
        day = date.today()
        if self._today is None or self._today[0] != day:
            self._today = (day, calls_today("quote_match", self.log_path, day))
        if self._today[1] >= self.daily_limit:
            return False
        self._today = (day, self._today[1] + 1)
        return True

    def pick(self, raw: dict, cands: list[QuoteLine], client_name: str = "") -> int | None:
        """→ 같은 물건인 후보 번호(0부터) 또는 None."""
        from pricer_ai import log_call

        msg = build_message(raw, cands)
        key = hashlib.sha1(f"{client_name}\n{msg}".encode("utf-8")).hexdigest()
        if key in self.memo:
            return self.memo[key]
        if not self._reserve():
            return None
        rec = {"ts": datetime.now().isoformat(timespec="seconds"), "source": "quote_match", "model": MODEL,
               "client": client_name}
        try:
            resp = self._client().messages.create(
                model=MODEL, max_tokens=MAX_TOKENS, thinking={"type": "disabled"}, output_config={"effort": "low"},
                system=SYSTEM, messages=[{"role": "user", "content": msg}])
        except Exception as e:  # noqa: BLE001 — 실패하면 ④ (견적을 막지 않음)
            rec.update(error=f"{type(e).__name__}: {e}"[:200], cost_usd=0.0)
            self._log(log_call, rec)
            return None
        u = getattr(resp, "usage", None)
        cost = ((getattr(u, "input_tokens", 0) or 0) * PRICE["input"]
                + (getattr(u, "output_tokens", 0) or 0) * PRICE["output"]) / 1_000_000
        text = next((b.text for b in getattr(resp, "content", []) if getattr(b, "type", "") == "text"), "") or ""
        m = re.search(r"\d+", text)
        n = int(m.group(0)) if m else 0
        got = n - 1 if 1 <= n <= len(cands) else None
        rec.update(input_tokens=getattr(u, "input_tokens", 0), output_tokens=getattr(u, "output_tokens", 0),
                   cost_usd=round(cost, 6), answer=text.strip()[:50])
        self._log(log_call, rec)
        self.memo[key] = got
        return got

    def _log(self, log_call, rec) -> None:
        try:
            log_call(rec, self.log_path)
        except OSError:
            pass


def find(con: sqlite3.Connection, inp, judge: QuoteJudge | None = None, today: date | None = None,
         use_ai: bool = True) -> tuple[QuoteLine, str] | None:
    """③: (견적 줄, '1차'|'2차') 또는 None. inp = pricer_job.JobInput (거래처 해석 결과 포함)."""
    lines = quote_lines(con, inp.client, inp.reg_no, today)
    if not lines:
        return None
    hit = match_rule(inp, lines, today)
    if hit is not None:
        return hit, "1차"
    if not use_ai or judge is None:
        return None
    cands = lines[:AI_CANDS]
    i = judge.pick(inp.raw, cands, inp.client)
    if i is None:
        logger.info("견적서 유사품 2차 판정: 같은 물건 없음 거래처={} 후보 {}줄", inp.client, len(cands))
        return None
    return cands[i], "2차"
