"""임가공 과거 사례(DB lines, kind='job', 파이프 판매 줄 제외) 적재 + 유사건 검색 인터페이스.

견적 엔진(아직 없음)과 백테스트가 함께 쓴다. **유사건 검색은 반드시 cutoff_date 이전 자료만** 본다 —
백테스트에서 그 행의 실제 발행 단가(=정답)나 그 뒤 자료가 후보로 새어 들어오지 않게.

DB lines에는 사업자번호가 비어 있어, 같은 날·같은 거래처 명세표(statements)에서 번호와 statement_id를 가져오고
(없으면 clients 표에서 그 이름의 번호가 하나뿐일 때만) 붙인다.
"""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date


@dataclass
class DbLine:
    id: int
    date: date
    client: str
    reg_no: str
    item: str
    spec: str
    qty: float | None
    unit_price: int | None
    supply: int | None
    dia: float | None
    length: float | None
    tol_lo: float | None = None
    tol_hi: float | None = None
    statement_id: str = ""

    @property
    def client_key(self) -> str:
        """같은 거래처 판정 키: 사업자번호, 없으면 정규화 거래처명."""
        from watcher import compact_name

        return self.reg_no or "name:" + compact_name(self.client)[0]


# 자재 따로 결제 거래처(client_aliases.yaml material_separate)의 자재 성격 줄
_MATERIAL_WORD_RE = re.compile(r"파이|자재|재료|소재")
_MATERIAL_SOFT_RE = re.compile(r"소관|용접용")
_PROCESS_RE = re.compile(r"호닝|가공|연마|보링")


def is_material_line(item: str, spec: str) -> bool:
    """자재 성격 줄: 품목명에 파이프·파이·자재·재료·소재 / 소관·용접용인데 작업 말(호닝·가공·연마·보링) 없음 /
    규격이 파이프 규격. '소관용접후호닝'·'용접용시린더호닝'은 임가공 그대로. ('외 N건' 합계 줄은 aggregate로 이미 빠짐)"""
    from feedback import is_pipe_spec

    c = re.sub(r"\s+", "", item or "")
    if _MATERIAL_WORD_RE.search(c) or is_pipe_spec(spec):
        return True
    return bool(_MATERIAL_SOFT_RE.search(c) and not _PROCESS_RE.search(c))


def material_separate_regs(path=None) -> frozenset:
    """config/client_aliases.yaml material_separate: 사업자번호 목록 (파일·구역이 없으면 빈 집합)."""
    from pathlib import Path

    import yaml

    path = Path(path or Path(__file__).parent / "config" / "client_aliases.yaml")
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except OSError:
        return frozenset()
    return frozenset(str(x).strip() for x in (data.get("material_separate") or []) if str(x or "").strip())


def load_job_lines(con: sqlite3.Connection, start: str = "0000-00-00", end: str = "9999-99-99",
                   official_only: bool = False, material_separate=None) -> list[DbLine]:
    """lines(kind='job') + 같은 날·같은 거래처 명세표 → 사업자번호·statement_id. 날짜·id 순.
    시트 확정 줄(source='sheet', sheet_lines.py)도 포함 — official_only=True면 공식 import 줄만 (백테스트).
    파이프 판매 줄(feedback.is_pipe_line — 호닝파이프/소관파이프/H.P로 시작, 또는 작업 단어 없는 파이프 품목·규격)은
    kind와 무관하게 뺀다 — 옛 분류로
    job이 된 호닝파이프 줄('160-190-2340')이 동일품·유사품·거래처 단가·AI 참고 사례에 섞이지 않게.
    합계 줄(aggregate=1, '외 N건' — 단가가 명세표 공급가 합계)도 뺀다 (feedback.is_aggregate_line).
    material_separate(사업자번호 집합, None이면 client_aliases.yaml)의 거래처는 자재 성격 줄(is_material_line)도 뺀다."""
    from feedback import is_pipe_line

    if material_separate is None:
        material_separate = material_separate_regs()

    stm = defaultdict(list)
    for sid, d, client, reg, item, spec in con.execute(
            "SELECT id, date, client, reg_no, item, spec FROM statements WHERE date BETWEEN ? AND ?", (start, end)):
        stm[(d, client)].append((sid, reg or "", item, spec))
    name_reg = defaultdict(set)
    for name, reg in con.execute("SELECT name, reg_no FROM clients WHERE reg_no IS NOT NULL AND reg_no<>''"):
        name_reg[name].add(reg)
    # 연결 전 미등록 거래처 학습 줄(lines.unreg)은 일반 색인에서 뺌 — load_unreg_lines (AI 프롬프트 전용)
    unreg_sql = " AND unreg IS NULL" if _has_unreg(con) else ""
    out = []
    for lid, d, client, item, spec, qty, up, sup, dia, length, lo, hi, reg in con.execute(
            "SELECT id, date, client, item, spec, qty, unit_price, supply, dia, length, tol_lo, tol_hi, reg_no"
            " FROM lines WHERE kind='job' AND COALESCE(aggregate, 0)=0 AND date BETWEEN ? AND ?"
            + (" AND COALESCE(source, 'export')<>'sheet'" if official_only else "") + unreg_sql
            + " ORDER BY date, id", (start, end)):
        if is_pipe_line(item, spec):
            continue
        cands = stm.get((d, client), [])
        pick = [c for c in cands if c[2] == item and (c[3] or "") == (spec or "")] or cands
        sid = "|".join(str(c[0]) for c in pick) if len(pick) > 1 and len(cands) > 1 else (
            str(pick[0][0]) if pick else "")
        regs = {c[1] for c in pick if c[1]} or name_reg.get(client, set())
        reg = reg if reg and not str(reg).startswith("동명:") else (next(iter(regs)) if len(regs) == 1 else "")
        if reg and reg in material_separate and is_material_line(item or "", spec or ""):
            continue
        out.append(DbLine(lid, date.fromisoformat(d), client or "", reg, item or "", spec or "", qty, up, sup, dia,
                          length, lo, hi, sid))
    return out


def _has_unreg(con: sqlite3.Connection) -> bool:
    return bool(con.execute("SELECT 1 FROM pragma_table_info('lines') WHERE name='unreg'").fetchone())


def load_unreg_lines(con: sqlite3.Connection) -> list[DbLine]:
    """연결 전 미등록 거래처 시트 학습 줄 (sheet_lines — 사업자번호 없음, client = 시트 표기). 날짜·id 순."""
    if not _has_unreg(con):
        return []
    return [DbLine(lid, date.fromisoformat(d), client or "", "", item or "", spec or "", qty, up, sup, dia, length, lo,
                   hi, "")
            for lid, d, client, item, spec, qty, up, sup, dia, length, lo, hi in con.execute(
                "SELECT id, date, client, item, spec, qty, unit_price, supply, dia, length, tol_lo, tol_hi"
                " FROM lines WHERE unreg IS NOT NULL AND kind='job' ORDER BY date, id")]


@dataclass
class LineIndex:
    """거래처별 색인 (사업자번호 / 정규화 이름). unreg = 연결 전 미등록 거래처 학습 줄 (색인 밖, AI 참고 전용)."""
    by_reg: dict = field(default_factory=lambda: defaultdict(list))
    by_name: dict = field(default_factory=lambda: defaultdict(list))
    lines: list = field(default_factory=list)
    unreg: list = field(default_factory=list)

    @classmethod
    def build(cls, lines: list[DbLine], unreg: list[DbLine] | None = None) -> "LineIndex":
        from watcher import compact_name

        idx = cls(lines=list(lines), unreg=list(unreg or []))
        for ln in lines:
            if ln.reg_no:
                idx.by_reg[ln.reg_no].append(ln)
            key = compact_name(ln.client)[0]
            if key:
                idx.by_name[key].append(ln)
        return idx

    def client_lines(self, reg_no: str, name: str) -> list[DbLine]:
        from watcher import compact_name

        """같은 거래처 줄: 사업자번호가 같은 줄 + 이름(정규화)이 같고 번호가 없는 줄.
        번호가 다른 동명 거래처(대진엔지니어링 3곳 등)의 줄은 넣지 않는다. reg_no가 없으면 이름만으로."""
        out = list(self.by_reg.get(reg_no, [])) if reg_no else []
        ids = {ln.id for ln in out}
        key = compact_name(name or "")[0]
        out += [ln for ln in self.by_name.get(key, [])
                if ln.id not in ids and not (reg_no and ln.reg_no)] if key else []
        return out


# ---------------------------------------------------------------- 유사건 검색 (엔진용 인터페이스)
@dataclass
class CaseQuery:
    """견적할 품목 하나. backtest 행(parse_row 결과)에서 그대로 만들 수 있다."""
    dia: float
    reg_no: str = ""
    client: str = ""
    tol_lo: float | None = None
    tol_hi: float | None = None
    length: float | None = None
    qty: int | None = None


@dataclass
class Case:
    line: DbLine
    same_client: bool
    score: float  # 작을수록 비슷함


def find_similar_cases(index: LineIndex, query: CaseQuery, cutoff_date: date, *, limit: int = 20,
                       dia_tol: float = 1.0, same_client_only: bool = False) -> list[Case]:
    """cutoff_date **이전**(당일 제외) DB 사례 중 구경이 ±max(dia_tol, 1%) 안인 것, 비슷한 순.

    순서: 같은 거래처 > 구경 차 > 공차 차 > 기장 비율 차 > 최근. 점수 가중치는 엔진에서 다시 정한다
    (지금은 정렬 기준만 고정). cutoff_date는 필수 — 백테스트에서 정답 누출 방지."""
    if cutoff_date is None:
        raise ValueError("cutoff_date 필수 (백테스트 정답 누출 방지)")
    from watcher import compact_name

    width = max(dia_tol, query.dia * 0.01)
    qkey = compact_name(query.client)[0] if query.client else ""
    out = []
    for ln in index.lines:
        if ln.date >= cutoff_date or ln.dia is None or abs(ln.dia - query.dia) > width:
            continue
        same = bool((query.reg_no and ln.reg_no == query.reg_no)
                    or (qkey and compact_name(ln.client)[0] == qkey))
        if same_client_only and not same:
            continue
        score = abs(ln.dia - query.dia) / width
        if query.tol_hi is not None and ln.tol_hi is not None:
            score += min(1.0, abs((ln.tol_hi - (ln.tol_lo or 0)) - (query.tol_hi - (query.tol_lo or 0))) / 0.05)
        if query.length and ln.length:
            score += min(1.0, abs(ln.length - query.length) / query.length)
        score += (cutoff_date - ln.date).days / 3650  # 10년에 1점: 같은 조건이면 최근
        out.append(Case(ln, same, score if same else score + 10))
    out.sort(key=lambda c: (c.score, -c.line.id))
    return out[:limit]
