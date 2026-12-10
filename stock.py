"""호닝파이프 재고 자동 차감 + 최소재고 경고 (agent.py run 바퀴마다 StockWatch.tick).

목적: 소관(자재) 수급이 늦지 않게 — 당월 탭 행이 절단완료(G)되면 쓴 길이만큼 '재고현황' 탭에서 빼고,
최소재고 아래로 떨어지면 알린다.

재고표 ('재고현황' 탭, 시트 설정 pipe.stock.tab — 월 탭 무시 목록 ignore_tabs 에 그대로 두고 여기서 따로 읽음):
  열은 머리글 글자로 찾는다 — 규격(Spec) / 길이(mm)=본 길이 / 파이프 갯수=현재 재고(본, 소수 허용) / 최소재고수량
  (사람이 채움; 비면 그 줄은 경고 없음). note_col(J) = 에이전트 메모 '최근 변동' (머리글이 비면 써 넣음,
  다른 글이 있으면 메모를 쓰지 않음). 같은 규격이 길이별로 여러 줄 (30x40 3000 / 30x40 6000). 규격 비교는
  pricer.size_key ('25x33(32)' → '25x33').

차감 (당월 탭 행마다, 행ID 기준, DB stock_rows 상태 + stock_moves 기록):
  - G TRUE 가 된 행 1회: 사용량 = 길이(E) × 갯수(F) mm. 소관·H.P. 구분 없음.
  - 재고 줄 = 그 규격의 재고 길이 중 주문 길이 이상인 것 가운데 가장 짧은 줄. 모든 재고 길이보다 길면 가장 긴 줄 +
    M(비고1) '재고 길이 초과' (행마다 한 번).
  - 본 수 = 사용량 ÷ 그 줄 본 길이. 재고 C = (쓰기 직전에 다시 읽은) C − 본 수, 소수 첫째 자리 반올림.
    작업자가 입고분을 더해 놓은 값을 덮지 않게 늘 그 순간의 C 에서 뺀다.
  - G 를 풀면 되돌림(+본 수), 완료 뒤 규격·길이·갯수가 바뀌면 차이만큼 조정 (줄이 바뀌면 옛 줄 되돌리고 새 줄 차감).
  - 길이·갯수가 숫자가 아닌 행('1본')은 숫자가 될 때까지 보류.
  - 재고표에 없는 규격 → 차감 없이 M '재고표 없음 (규격)' 한 번 (배경색 없음). 나중에 재고표에 그 규격을 넣어도
    그 행은 차감하지 않음 (지난 작업) — 규격·길이·갯수를 고치면 다시 판단.
  - 행이 시트에서 지워지거나 다른 탭으로 가도 차감은 그대로 (자재는 이미 씀).
  - 켠 첫 바퀴(DB stock_meta.baseline 없음)에 이미 G TRUE 인 행은 '기준'으로만 기록하고 빼지 않음.
  - J(최근 변동)에 마지막 변동 한 칸 덮어쓰기: '12/10 −0.7 영성기공 60x70 1995×1'.

경고 (교차 순간이 아니라 '현재 상태' 기준 — 바퀴마다 재고표를 읽을 때 판정, 켠 직후 첫 읽기 포함):
  - 줄마다 C < 최소재고수량이면 '부족', 아니면 '정상'. 최소재고 칸이 비면 판정 안 함(정상 취급 — 표시 지움),
    C 칸이 숫자가 아니면 이전 상태 유지. 최소수량을 나중에 적어 처음부터 부족한 줄도 부족.
  - ① 재고현황 그 줄 A~J 배경 연한 노랑(#fff2cc), 정상으로 돌아오면 지움 (빨강 배경은 쓰지 않음 — 글씨에 빨강이 있음).
    켠 뒤 첫 판정 때 부족한 줄은 한 번 더 노랑으로 칠함. 예전 버전이 칠한 빨강 배경(경고 줄·당월 M)은 첫 판정 때 지움.
  - ② 문자: 줄이 부족 상태에 '들어갈 때' 1회 (정상 복귀 뒤 다시 부족해지면 또 1회). 한 바퀴에 들어간 줄은 한 통으로
    '재고 부족 3종: 50x65 3000 2.5본/최소 5, …'. 상태·마지막 문자 시각은 DB stock_low (재시작해도 중복 없음).
    파일 생성 문자와 같은 조용시간·일일 한도 규칙.
  - ③ 부족 상태인 줄에서 빼는 당월 행(절단완료 G)마다 M 에 '재고주문 확인 요망 (규격)' 빨간 글씨 (그 부분만,
    M 에 글이 있으면 ' / ' 로 이어 붙이고 사람 글은 지우지 않음).
  - 일일 요약 '재고 경고 N종 (30x40 3000, …)'.

재고표 줄은 행 번호가 아니라 '규격 길이' 키(line_key)로 찾는다 — stock_rows·stock_moves·stock_low 에도 키만 저장하고,
행 번호는 쓰기 직전에 다시 읽은 표에서 그때그때 찾는다 (줄을 끼워 넣거나 합계 줄을 지워도 그대로).
규격이 비었거나 규격 모양이 아닌 줄(합계 등)·길이가 숫자가 아닌 줄은 무시.

시트 읽기: 바퀴마다 재고표 1회 (+ 바꿀 게 있으면 쓰기 직전 재고표·당월 탭 다시 읽기), 쓰기 batchUpdate 1회.
도구: agent.py stock status / stock moves <행ID|규격> / stock undo <행ID>.
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from loguru import logger

MINUS = "−"
YELLOW = {"red": 1.0, "green": 242 / 255, "blue": 204 / 255}   # #fff2cc 부족 줄 배경
RED_TEXT = {"red": 1.0, "green": 0.0, "blue": 0.0}             # M '재고주문 확인 요망' 글씨
NOTE_HEADER = "최근 변동"
JOIN = " / "
NOTE_MISSING = "재고표 없음 ({})"
NOTE_OVER = "재고 길이 초과"
NOTE_ORDER = "재고주문 확인 요망 ({})"
ORDER_PREFIX = NOTE_ORDER.split("{")[0]
LEGACY_META = "paint_v2"   # 예전 빨강 배경(stock_alerts·stock_alert_rows) 지우고 stock_low 로 옮김
DEFAULTS = {"enabled": True, "tab": "재고현황", "note_col": 10, "paint_cols": 10}
BASELINE_WAIT = 10     # 켠 첫 기준 잡기: 행ID 없는 완료 행이 있으면 이만큼 바퀴까지 기다림 (watcher가 ID를 씀)
TENTH = Decimal("0.1")

SCHEMA = """
CREATE TABLE IF NOT EXISTS stock_rows(
  row_id TEXT PRIMARY KEY, state TEXT, sig TEXT, spec TEXT, line TEXT, bon REAL, noted TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS stock_moves(
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, row_id TEXT, spec TEXT, line TEXT, bon REAL, kind TEXT,
  c_before REAL, c_after REAL, detail TEXT);
CREATE TABLE IF NOT EXISTS stock_alerts(line TEXT PRIMARY KEY, since TEXT, c REAL, min REAL);
CREATE TABLE IF NOT EXISTS stock_alert_rows(line TEXT, row_id TEXT, at TEXT, PRIMARY KEY(line, row_id));
CREATE TABLE IF NOT EXISTS stock_meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS stock_low(
  line TEXT PRIMARY KEY, low INTEGER, since TEXT, c REAL, min REAL, sms_at TEXT, updated_at TEXT);
"""
# stock_rows.state: baseline(켤 때 이미 완료 — 안 뺌) / applied(뺌, bon·line) / idle(완료 아님) / hold(길이·갯수 숫자 아님)
#   / missing(재고표에 없는 규격) / undone(stock undo 로 되돌림 — G 를 풀 때까지 다시 안 뺌)
# stock_low: 줄(규격 길이)마다 부족(low=1)/정상(0) 상태, since=그 상태가 된 때, sms_at=마지막 부족 문자 시각
# stock_alerts·stock_alert_rows: 예전 버전 (교차 경고·빨강 배경) — 첫 판정 때 stock_low 로 옮기고 비움
# stock_moves.bon: 재고 변화 (음수 = 뺌). kind: 차감 / 취소(G 풀림) / 조정(입력 변경) / 되돌림(stock undo)


def ensure_tables(con: sqlite3.Connection) -> None:
    import dbmigrate
    dbmigrate.before_migration(con, SCHEMA)
    con.executescript(SCHEMA)


def require_tables(con: sqlite3.Connection) -> None:
    import dbmigrate
    dbmigrate.require(con, SCHEMA, None, "stock")


# ---------------------------------------------------------------- 순수 함수
def num(text) -> Decimal | None:
    """'4.7' / '1,200' / 4 → Decimal. 빈 칸·글자 → None."""
    if text is None or isinstance(text, bool):
        return None
    s = str(text).replace(",", "").strip()
    if not s:
        return None
    try:
        return Decimal(s)
    except InvalidOperation:
        return None


def round1(d: Decimal) -> Decimal:
    return d.quantize(TENTH, rounding=ROUND_HALF_UP)


def fmt(d) -> str:
    """Decimal/float → '4.7' / '5' (끝 0 없음)."""
    d = Decimal(str(d))
    s = format(d.normalize(), "f")
    return "0" if s in ("-0", "") else s


def fmt_delta(change: Decimal) -> str:
    """재고 변화 → '−0.7' / '+0.7' (0.05 미만은 소수 둘째 자리까지)."""
    mag = abs(change)
    txt = fmt(mag.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) if mag < Decimal("0.05") \
        else fmt(round1(mag))
    return (MINUS if change < 0 else "+") + txt


def cell_number(d: Decimal):
    """시트에 쓸 숫자 (정수면 int)."""
    d = round1(d)
    return int(d) if d == d.to_integral_value() else float(d)


def spec_key(text) -> str | None:
    from pricer import size_key
    return size_key(text)


def parse_length(text) -> Decimal | None:
    s = str(text or "").replace(",", "").strip().lower()
    s = re.sub(r"\s*(mm|l)$", "", s)
    d = num(s)
    return d if d is not None and d > 0 else None


def parse_qty(text) -> int | None:
    s = str(text or "").replace(",", "").strip()
    m = re.fullmatch(r"(\d+)\s*(개|ea|EA|본|pcs|PCS)?", s)
    return int(m.group(1)) if m and int(m.group(1)) > 0 else None


def line_key(spec: str, length: Decimal) -> str:
    return f"{spec} {fmt(length)}"


def add_note(cur: str, note: str) -> str | None:
    """M 칸 글 cur 에 note 이어 붙인 새 글 (이미 있으면 None)."""
    cur = (cur or "").strip()
    if note in cur:
        return None
    return f"{cur}{JOIN}{note}" if cur else note


def _compact(text) -> str:
    return re.sub(r"\s+", "", str(text or ""))


# ---------------------------------------------------------------- 재고표
@dataclass
class Line:
    key: str
    spec: str            # size_key
    spec_text: str       # 시트 글자 그대로
    length: Decimal
    rownum: int
    c: Decimal | None
    c_text: str
    min: Decimal | None


@dataclass
class StockTable:
    lines: dict[str, Line] = field(default_factory=dict)
    by_spec: dict[str, list[Line]] = field(default_factory=dict)
    cols: dict[str, int] = field(default_factory=dict)   # 0 기준 열 번호 spec/length/count/min/note
    header_row: int = 0                                  # 1 기준
    note_ok: bool = False                                # J 머리글이 '최근 변동'이거나 비었음
    note_header_blank: bool = False
    error: str = ""
    warnings: list[str] = field(default_factory=list)

    def candidates(self, spec: str) -> list[Line]:
        return self.by_spec.get(spec) or []


def parse_table(values: list[list], note_col: int = 10) -> StockTable:
    """재고현황 탭 값 → StockTable. 머리글 행 = 앞 5행 중 '규격' 칸이 있는 첫 행."""
    t = StockTable()
    for i, row in enumerate(values[:5]):
        if any("규격" in _compact(c) for c in row):
            t.header_row = i + 1
            break
    if not t.header_row:
        t.error = "재고표 머리글('규격') 행 없음"
        return t
    head = [_compact(c) for c in values[t.header_row - 1]]

    def find(*words):
        for j, h in enumerate(head):
            if any(w in h for w in words):
                return j
        return None

    want = {"spec": find("규격"), "length": find("길이"), "count": find("갯수", "개수", "수량(본)", "재고수량"),
            "min": find("최소재고", "최소")}
    if want["count"] == want["min"]:
        want["count"] = None
    missing = [n for n, k in (("규격", "spec"), ("길이", "length"), ("파이프 갯수", "count")) if want[k] is None]
    if missing:
        t.error = "재고표 머리글 없음: " + ", ".join(missing)
        return t
    t.cols = {k: v for k, v in want.items() if v is not None}
    nidx = note_col - 1
    nh = values[t.header_row - 1][nidx] if nidx < len(values[t.header_row - 1]) else ""
    t.note_header_blank = not str(nh).strip()
    t.note_ok = t.note_header_blank or _compact(nh) == _compact(NOTE_HEADER)
    if not t.note_ok:
        t.warnings.append(f"재고표 {chr(64 + note_col)}열 머리글이 '{nh}' — '최근 변동' 메모 안 씀")
    t.cols["note"] = nidx
    for i in range(t.header_row, len(values)):
        row = list(values[i])

        def c(k):
            j = t.cols.get(k)
            return row[j] if j is not None and j < len(row) else ""

        sk, ln = spec_key(c("spec")), parse_length(c("length"))
        if sk is None or ln is None:
            continue
        key = line_key(sk, ln)
        if key in t.lines:
            t.warnings.append(f"재고표 {key} 줄이 둘 이상 — 위쪽({t.lines[key].rownum}행)만 씀")
            continue
        ln_obj = Line(key, sk, str(c("spec")).strip(), ln, i + 1, num(c("count")), str(c("count")).strip(),
                      num(c("min")) if "min" in t.cols else None)
        t.lines[key] = ln_obj
        t.by_spec.setdefault(sk, []).append(ln_obj)
    for lst in t.by_spec.values():
        lst.sort(key=lambda x: x.length)
    return t


def choose_line(lines: list[Line], length: Decimal) -> tuple[Line, bool]:
    """주문 길이 이상인 줄 중 가장 짧은 줄. 없으면 가장 긴 줄 + 초과 표시 True."""
    ok = [x for x in lines if x.length >= length]
    if ok:
        return min(ok, key=lambda x: x.length), False
    return max(lines, key=lambda x: x.length), True


# ---------------------------------------------------------------- 당월 탭 행
@dataclass
class PipeRow:
    rownum: int
    row_id: str
    done: bool
    spec_text: str
    length_text: str
    qty_text: str
    client: str
    note: str = ""

    @property
    def sig(self) -> str:
        return f"{_compact(self.spec_text)}|{_compact(self.length_text)}|{_compact(self.qty_text)}"


def pipe_rows(values: list[list], cols: dict, start: int, clients: dict[str, str] | None = None
              ) -> tuple[list[PipeRow], int]:
    """당월 탭 → 품목 행 목록 (행ID 있는 것만, 중복 ID는 위쪽만), 행ID 없는 완료 행 수."""
    from watcher import ROW_ID_RE
    width = max(cols.values())
    out, seen, no_id = [], set(), 0
    client = ""
    for idx in range(start - 1, len(values)):
        row = list(values[idx]) + [""] * (width - len(values[idx]))

        def c(name):
            return str(row[cols[name] - 1]).strip()

        if c("date"):
            client = c("client")
        if not (c("size") or c("length") or c("qty")):
            continue
        done = c("work_end").upper() == "TRUE"
        rid = c("row_id")
        if not ROW_ID_RE.match(rid) or rid in seen:
            no_id += done
            continue
        seen.add(rid)
        name = (clients or {}).get(rid) or re.sub(r"[\d/.\s]+$", "", client) or client
        out.append(PipeRow(idx + 1, rid, done, c("size"), c("length"), c("qty"), name, c("note1")))
    return out, no_id


# ---------------------------------------------------------------- 계획 (DB·시트 안 만짐)
@dataclass
class RowState:
    row_id: str
    state: str
    sig: str = ""
    spec: str = ""
    line: str = ""
    bon: float = 0.0
    noted: str = ""


@dataclass
class Move:
    row: PipeRow
    line: str
    change: Decimal          # 재고 변화 (음수 = 뺌)
    kind: str
    spec: str


@dataclass
class Plan:
    moves: list[Move] = field(default_factory=list)
    states: dict[str, RowState] = field(default_factory=dict)   # 바뀐 행 상태
    notes: dict[str, list[str]] = field(default_factory=dict)    # row_id → M 에 붙일 글
    logs: list[str] = field(default_factory=list)

    def note(self, rid: str, text: str) -> None:
        lst = self.notes.setdefault(rid, [])
        if text not in lst:
            lst.append(text)


def plan(rows: list[PipeRow], table: StockTable, states: dict[str, RowState], baseline: bool = False) -> Plan:
    p = Plan()
    for r in rows:
        st = states.get(r.row_id)
        if baseline:
            if r.done and st is None:
                p.states[r.row_id] = RowState(r.row_id, "baseline", r.sig)
            continue
        new = _plan_row(r, st, table, p)
        if new is not None:
            p.states[r.row_id] = new
    return p


def _plan_row(r: PipeRow, st: RowState | None, table: StockTable, p: Plan) -> RowState | None:
    applied = st is not None and st.state == "applied"

    def revert(kind: str) -> None:
        p.moves.append(Move(r, st.line, Decimal(str(st.bon)), kind, st.spec))

    if not r.done:
        if applied:
            revert("취소")
            return RowState(r.row_id, "idle", r.sig, noted=st.noted)
        if st is not None and st.state != "idle":
            return RowState(r.row_id, "idle", r.sig, noted=st.noted)
        return None
    if st is not None and st.state in ("baseline", "undone"):
        return None
    if st is not None and st.state in ("missing", "hold") and st.sig == r.sig:
        return None
    if applied and st.sig == r.sig:
        return None
    noted = st.noted if st else ""
    sk = spec_key(r.spec_text)
    length, qty = parse_length(r.length_text), parse_qty(r.qty_text)
    if not r.spec_text:
        return None   # 규격이 비면 판단 안 함 (입력 중)
    if sk is not None and (length is None or qty is None):
        if not applied:   # 이미 뺀 행은 그대로 두고 숫자가 될 때까지 기다림
            p.logs.append(f"보류 {r.row_id} {r.spec_text} {r.length_text}×{r.qty_text} (길이·갯수 숫자 아님)")
            return RowState(r.row_id, "hold", r.sig, noted=noted)
        return None
    lines = table.candidates(sk) if sk else []
    if not lines:
        if applied:
            revert("조정")
        note = NOTE_MISSING.format(r.spec_text)
        if note not in noted.split("\n"):
            p.note(r.row_id, note)
            noted = "\n".join(x for x in (noted, note) if x)
        p.logs.append(f"재고표 없음 {r.row_id} {r.spec_text}")
        return RowState(r.row_id, "missing", r.sig, sk or "", noted=noted)
    line, over = choose_line(lines, length)
    bon = length * qty / line.length
    if applied and st.line == line.key:
        diff = Decimal(str(st.bon)) - bon
        if diff:
            p.moves.append(Move(r, line.key, diff, "조정", sk))
    else:
        if applied:
            revert("조정")
        p.moves.append(Move(r, line.key, -bon, "차감" if not applied else "조정", sk))
    if over and NOTE_OVER not in noted.split("\n"):
        p.note(r.row_id, NOTE_OVER)
        noted = "\n".join(x for x in (noted, NOTE_OVER) if x)
    return RowState(r.row_id, "applied", r.sig, sk, line.key, float(bon), noted)


def note_text(day: datetime, m: Move) -> str:
    kind = "" if m.kind == "차감" else f" {m.kind}"
    return (f"{day.month}/{day.day} {fmt_delta(m.change)}{kind} {m.row.client} {m.row.spec_text} "
            f"{m.row.length_text}×{parse_qty(m.row.qty_text) or m.row.qty_text}").replace("  ", " ")


def low_set(table: StockTable, prev: set[str], cur: dict[str, Decimal] | None = None) -> set[str]:
    """지금 부족인 줄 키. C < 최소 → 부족, 최소 비움 → 판정 안 함(정상), C 숫자 아님 → prev 그대로.
    cur = 이번에 바꿔 쓸 C (표 값 대신). 표에서 없어진 줄은 빠짐."""
    out = set()
    for key, ln in table.lines.items():
        if ln.min is None:
            continue
        c = (cur or {}).get(key, ln.c)
        if c is None:
            if key in prev:
                out.add(key)
        elif c < ln.min:
            out.add(key)
    return out


def low_sms(items: list[tuple[Line, Decimal | None]]) -> str:
    parts = [f"{ln.key} {'?' if c is None else fmt(c)}본/최소 {fmt(ln.min)}" for ln, c in items]
    return f"재고 부족 {len(parts)}종: " + ", ".join(parts)


def _u16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def order_runs(text: str) -> list[dict]:
    """M 글에서 '재고주문 확인 요망 (…)' 부분만 빨간 글씨인 textFormatRuns (없으면 [])."""
    runs: list[dict] = []
    pos = 0
    parts = text.split(JOIN)
    for i, part in enumerate(parts):
        end = pos + _u16(part)
        if part.strip().startswith(ORDER_PREFIX):
            if pos > 0 and not runs:
                runs.append({"startIndex": 0, "format": {}})
            if runs and runs[-1]["startIndex"] == pos:
                runs.pop()
            runs.append({"startIndex": pos, "format": {"foregroundColor": RED_TEXT}})
            if i < len(parts) - 1:
                runs.append({"startIndex": end, "format": {}})
        pos = end + _u16(JOIN)
    return runs


# ---------------------------------------------------------------- DB
def load_states(con) -> dict[str, RowState]:
    return {r[0]: RowState(r[0], r[1], r[2] or "", r[3] or "", r[4] or "", r[5] or 0.0, r[6] or "")
            for r in con.execute("SELECT row_id, state, sig, spec, line, bon, noted FROM stock_rows")}


def save_state(con, s: RowState, at: str) -> None:
    con.execute("INSERT OR REPLACE INTO stock_rows(row_id, state, sig, spec, line, bon, noted, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?)", (s.row_id, s.state, s.sig, s.spec, s.line, s.bon, s.noted, at))


def meta(con, key: str) -> str | None:
    r = con.execute("SELECT value FROM stock_meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else None


@dataclass
class LowState:
    line: str
    low: bool
    since: str = ""
    c: float | None = None
    min: float | None = None
    sms_at: str = ""


def low_states(con) -> dict[str, LowState]:
    try:
        rows = con.execute("SELECT line, low, since, c, min, sms_at FROM stock_low").fetchall()
    except sqlite3.OperationalError:   # stock status 를 마이그레이션 전 DB 로 (에이전트 재시작 전)
        return {}
    return {r[0]: LowState(r[0], bool(r[1]), r[2] or "", r[3], r[4], r[5] or "") for r in rows}


def alert_lines(con) -> list[tuple[str, str, float, float]]:
    """부족 상태인 줄 (line, since, c, min)."""
    return con.execute("SELECT line, since, c, min FROM stock_low WHERE low=1 ORDER BY line").fetchall()


def legacy_alerts(con) -> tuple[list[tuple[str, str, float, float]], list[str]] | None:
    """예전 버전 경고 기록 (빨강 배경 칠한 줄, M 배경 칠한 행ID). 이미 옮겼으면 None."""
    if meta(con, LEGACY_META) is not None:
        return None
    lines = con.execute("SELECT line, since, c, min FROM stock_alerts ORDER BY line").fetchall()
    rows = sorted({r[0] for r in con.execute("SELECT row_id FROM stock_alert_rows")})
    return lines, rows


def summary_line(con) -> str | None:
    """일일 요약 한 줄 '재고 경고 N종 (30x40 3000, …)' — 경고 중인 줄이 없으면 None."""
    try:
        rows = alert_lines(con)
    except sqlite3.OperationalError:
        return None
    if not rows:
        return None
    names = [r[0] for r in rows]
    more = f" 외 {len(names) - 4}" if len(names) > 4 else ""
    return f"재고 경고 {len(names)}종 ({', '.join(names[:4])}{more})"


# ---------------------------------------------------------------- 시트 쓰기 요청
def _cell_req(sheet_id: int, row: int, col: int, value=None, bg=None, clear_bg: bool = False,
              set_value: bool = True) -> dict:
    """row·col 1 기준. value(글/숫자) 쓰기와/또는 배경(bg 색, clear_bg=지움)."""
    from watcher import cell_value
    cell, fields = {}, []
    if set_value:
        cell["userEnteredValue"] = cell_value(value)
        fields.append("userEnteredValue")
    if bg is not None:
        cell["userEnteredFormat"] = {"backgroundColor": bg}
        fields.append("userEnteredFormat.backgroundColor")
    elif clear_bg:
        fields.append("userEnteredFormat.backgroundColor")
    return {"updateCells": {"rows": [{"values": [cell]}], "fields": ",".join(fields),
                            "start": {"sheetId": sheet_id, "rowIndex": row - 1, "columnIndex": col - 1}}}


def _note_req(sheet_id: int, row: int, col: int, text: str) -> dict:
    """M 칸 글 쓰기 — '재고주문 확인 요망 (…)' 부분만 빨간 글씨 (그 밖의 글은 칸 기본 서식)."""
    req = _cell_req(sheet_id, row, col, text)
    runs = order_runs(text)
    if runs:
        u = req["updateCells"]
        u["rows"][0]["values"][0]["textFormatRuns"] = runs
        u["fields"] += ",textFormatRuns"
    return req


def _range_bg(sheet_id: int, row: int, ncols: int, bg=None) -> dict:
    fmt_ = {"backgroundColor": bg} if bg is not None else {}
    return {"repeatCell": {"range": {"sheetId": sheet_id, "startRowIndex": row - 1, "endRowIndex": row,
                                     "startColumnIndex": 0, "endColumnIndex": ncols},
                           "cell": {"userEnteredFormat": fmt_}, "fields": "userEnteredFormat.backgroundColor"}}


# ---------------------------------------------------------------- 감시
class StockWatch:
    """agent.py run 바퀴마다 tick(watcher) — 재고표 1회 읽기, 바꿀 게 있으면 다시 읽고 batchUpdate 1회."""

    def __init__(self, cfg: dict, con: sqlite3.Connection, key: str = "pipe", now_fn=datetime.now):
        self.cfg = cfg
        self.key = key
        self.con = con
        self.now_fn = now_fn
        scfg = cfg["sheets"][key]
        self.scfg = scfg
        self.opts = {**DEFAULTS, **(scfg.get("stock") or {})}
        self._last_values = None
        self._logged: dict[str, str] = {}
        self._baseline_waits = 0
        self._painted = False   # 켠 뒤 부족 줄 노랑을 한 번 칠했는지
        require_tables(con)

    @property
    def enabled(self) -> bool:
        return bool(self.opts.get("enabled", True))

    def _once(self, ident: str, level: str, msg: str) -> None:
        if self._logged.get(ident) != msg:
            self._logged[ident] = msg
            logger.log(level, msg)

    def stock_ws(self, tabs):
        name = str(self.opts["tab"]).strip()
        hits = [ws for ws in tabs or [] if ws.title.strip() == name]
        return hits[0] if len(hits) == 1 else None

    # ------------------------------------------------------------
    def tick(self, w, dry_run: bool = False) -> Plan | None:
        if not self.enabled:
            return None
        snap = (w.snapshots or {}).get(self.key)
        if not snap or snap.get("quote"):
            return None
        values = snap.get("values")
        if values is None or values is self._last_values:   # 이번 바퀴 감시가 그 탭을 못 읽음 (열 밀림 등)
            return None
        self._last_values = values
        from watcher import column_shift
        if column_shift(values, self.scfg):
            return None
        d = getattr(w, "__dict__", {})
        sh = d.get("_books", {}).get(self.key)
        sws = self.stock_ws(d.get("_tabs", {}).get(self.key))
        if sh is None or sws is None:
            self._once("tab", "WARNING", f"재고 차감: '{self.opts['tab']}' 탭 없음(또는 둘 이상) → 건너뜀")
            return None
        table = parse_table(sws.get_all_values(), int(self.opts["note_col"]))
        if table.error:
            self._once("table", "WARNING", f"재고 차감: {table.error} → 건너뜀")
            return None
        self._once("table", "INFO", f"재고 차감: 재고표 {len(table.lines)}줄")
        for wmsg in table.warnings:
            self._once("w:" + wmsg, "WARNING", "재고 차감: " + wmsg)
        clients = {r["row_id"]: r.get("client_resolved") or "" for r in snap.get("rows") or [] if r.get("row_id")}
        rows, no_id = pipe_rows(values, self.scfg["columns"], self.scfg["data_start_row"], clients)
        baseline = meta(self.con, "baseline") is None
        p: Plan | None = None
        if baseline and no_id and self._baseline_waits < BASELINE_WAIT:
            self._baseline_waits += 1
            logger.info("재고 차감 기준 잡기: 행ID 없는 완료 행 {}개 — 다음 바퀴에 ({}/{})", no_id,
                        self._baseline_waits, BASELINE_WAIT)
        else:
            p = plan(rows, table, load_states(self.con), baseline)
            for s in p.logs:
                self._once("log:" + s, "INFO", "재고 차감: " + s)
        if dry_run:
            for m in (p.moves if p else []):
                logger.info("재고 차감(dry-run): {} {} {} {}", m.row.row_id, m.line, fmt_delta(m.change), m.kind)
            prev = {k for k, v in low_states(self.con).items() if v.low}
            logger.info("재고 부족(dry-run): {}", ", ".join(sorted(low_set(table, prev))) or "없음")
            return p
        now = self.now_fn()
        at = now.isoformat(timespec="seconds")
        work = Plan()
        if p is not None and baseline:
            for s in p.states.values():
                save_state(self.con, s, at)
            self.con.execute("INSERT OR REPLACE INTO stock_meta(key, value) VALUES('baseline', ?)", (at,))
            self.con.commit()
            logger.info("재고 차감 시작: 이미 절단완료된 {}행은 빼지 않음 (기준 {})", len(p.states), at)
        elif p is not None:
            work = p
        if work.moves or work.notes or self.alerts_dirty(table):
            try:
                self.apply(sh, sws, snap, work, now)
            except Exception as e:  # noqa: BLE001 — 시트·DB 안 바뀜 → 다음 바퀴에 다시 (같은 오류는 로그 한 번)
                self.con.rollback()
                self._once("apply", "ERROR", f"재고 차감 쓰기 실패 — 다음 바퀴에 다시: {type(e).__name__}: {e}")
                return p
            self._logged.pop("apply", None)
        elif work.states:
            for s in work.states.values():
                save_state(self.con, s, at)
            self.con.commit()
        return p

    def alerts_dirty(self, table: StockTable) -> bool:
        """부족 상태 판정이 DB 와 다르거나, 켠 뒤 아직 노랑을 안 칠했거나, 예전 빨강 배경이 남았으면 True."""
        legacy = legacy_alerts(self.con)
        if legacy is not None:
            if legacy[0] or legacy[1]:
                return True
            self.con.execute("INSERT OR REPLACE INTO stock_meta(key, value) VALUES(?, ?)",
                             (LEGACY_META, self.now_fn().isoformat(timespec="seconds")))
            self.con.commit()
        prev = {k for k, v in low_states(self.con).items() if v.low}
        want = low_set(table, prev)
        if want != prev:
            return True
        if not self._painted:
            if want:
                return True
            self._painted = True
        return False

    # ------------------------------------------------------------
    def apply(self, sh, sws, snap, p: Plan, now: datetime) -> None:
        """그 순간의 재고표·당월 탭을 다시 읽어 C 계산·부족 판정 → batchUpdate 1회 → 성공하면 DB 기록·문자."""
        import notifier

        at = now.isoformat(timespec="seconds")
        fresh = parse_table(sws.get_all_values(), int(self.opts["note_col"]))
        if fresh.error:
            logger.warning("재고 차감: 다시 읽은 재고표 {} → 다음 바퀴에", fresh.error)
            return
        reqs: list[dict] = []
        sid = sws.id
        ncols = int(self.opts["paint_cols"])
        cur: dict[str, Decimal] = {}
        before: dict[str, Decimal] = {}
        records: list[tuple] = []
        last_note: dict[str, str] = {}
        skip_rows: set[str] = set()
        for m in p.moves:   # 숫자가 아닌 갯수 칸 → 그 행의 변동은 전부 다음 바퀴로 (반쪽만 기록되지 않게)
            ln = fresh.lines.get(m.line)
            if ln is not None and ln.c is None and ln.c_text:
                self._once("c:" + m.line, "WARNING", f"재고 차감: {m.line} 갯수 칸 '{ln.c_text}' 숫자 아님 → 보류")
                skip_rows.add(m.row.row_id)
        for m in p.moves:
            if m.row.row_id in skip_rows:
                continue
            ln = fresh.lines.get(m.line)
            if ln is None:
                logger.warning("재고 차감: {} 줄이 재고표에 없음 → {} {} 기록만", m.line, m.row.row_id, m.kind)
                records.append((at, m.row.row_id, m.spec, m.line, float(m.change), m.kind, None, None,
                                "재고줄 없음 — 시트 반영 못 함"))
                continue
            if m.line not in cur:
                cur[m.line] = before[m.line] = ln.c if ln.c is not None else Decimal(0)
            b = cur[m.line]
            cur[m.line] = round1(b + m.change)
            records.append((at, m.row.row_id, m.spec, m.line, float(m.change), m.kind, float(b),
                            float(cur[m.line]), f"{m.row.spec_text} {m.row.length_text}×{m.row.qty_text}"))
            last_note[m.line] = note_text(now, m)
        if fresh.note_header_blank and fresh.note_ok and last_note:
            reqs.append(_cell_req(sid, fresh.header_row, fresh.cols["note"] + 1, NOTE_HEADER))
        for key, c in cur.items():
            ln = fresh.lines[key]
            if c != before[key]:
                reqs.append(_cell_req(sid, ln.rownum, fresh.cols["count"] + 1, cell_number(c)))
            if fresh.note_ok and key in last_note:
                reqs.append(_cell_req(sid, ln.rownum, fresh.cols["note"] + 1, last_note[key]))
        # 부족 상태 판정 (이번에 쓸 C 기준) — 행 번호는 지금 읽은 표에서 키로 찾음
        prev_states = low_states(self.con)
        legacy = legacy_alerts(self.con)
        legacy_lines, legacy_rows = legacy if legacy is not None else ([], [])
        for line, since, c, mn in legacy_lines:   # 예전 경고 줄 = 이미 문자 보낸 부족 상태
            if line not in prev_states:
                prev_states[line] = LowState(line, True, since or at, c, mn, since or at)
        prev = {k for k, v in prev_states.items() if v.low}
        want = low_set(fresh, prev, cur)
        enter = sorted(want - prev, key=lambda k: fresh.lines[k].rownum)
        leave = prev - want
        paint = set(enter) | (want if not self._painted else set())
        clear = (leave | {r[0] for r in legacy_lines}) - want
        for key in sorted(paint, key=lambda k: fresh.lines[k].rownum):
            reqs.append(_range_bg(sid, fresh.lines[key].rownum, ncols, YELLOW))
        for key in sorted(clear):
            ln = fresh.lines.get(key)
            if ln is not None:
                reqs.append(_range_bg(sid, ln.rownum, ncols))
        for m in p.moves:   # 부족 상태인 줄에서 빼는 행마다 M '재고주문 확인 요망'
            if m.row.row_id not in skip_rows and m.change < 0 and m.line in want:
                p.note(m.row.row_id, NOTE_ORDER.format(fresh.lines[m.line].spec_text))
        # 당월 탭 M (비고1): 글 이어 붙이기 (재고주문 부분만 빨간 글씨) + 예전 빨강 배경 지움
        notes = {rid: ts for rid, ts in p.notes.items() if rid not in skip_rows}
        unred = set(legacy_rows)
        if notes or unred:
            pws = snap["ws"]
            pvals = pws.get_all_values()
            from watcher import column_shift
            if column_shift(pvals, self.scfg):
                logger.warning("재고 차감: 당월 탭 열 밀림 → 비고1 쓰기 안 함")
                notes, unred = {}, set()
            mcol = self.scfg["columns"]["note1"]
            idcol = self.scfg["columns"]["row_id"]
            where = {}
            for i in range(self.scfg["data_start_row"] - 1, len(pvals)):
                rid = str(pvals[i][idcol - 1]).strip() if idcol - 1 < len(pvals[i]) else ""
                if rid and rid not in where:
                    where[rid] = i
            for rid, texts in notes.items():
                i = where.get(rid)
                if i is None:
                    continue
                curm = str(pvals[i][mcol - 1]) if mcol - 1 < len(pvals[i]) else ""
                newm = curm.strip()
                for t in texts:
                    newm = add_note(newm, t) or newm
                if newm != curm.strip():
                    reqs.append(_note_req(pws.id, i + 1, mcol, newm))
            for rid in unred:
                i = where.get(rid)
                if i is not None:
                    reqs.append(_cell_req(pws.id, i + 1, mcol, clear_bg=True, set_value=False))
        if reqs:
            sh.batch_update({"requests": reqs})   # 실패하면 예외 → DB 안 바뀜, 다음 바퀴에 다시
        con = self.con
        for s in p.states.values():
            if s.row_id in skip_rows:
                continue
            save_state(con, s, at)
        con.executemany("INSERT INTO stock_moves(at, row_id, spec, line, bon, kind, c_before, c_after, detail)"
                        " VALUES(?,?,?,?,?,?,?,?,?)", records)
        for key in want | prev:
            old = prev_states.get(key)
            ln = fresh.lines.get(key)
            low = key in want
            c = cur.get(key, ln.c) if ln else None
            con.execute("INSERT OR REPLACE INTO stock_low(line, low, since, c, min, sms_at, updated_at)"
                        " VALUES(?,?,?,?,?,?,?)",
                        (key, int(low), old.since if old and old.low == low and old.since else at,
                         float(c) if c is not None else (old.c if old else None),
                         float(ln.min) if ln and ln.min is not None else (old.min if old else None),
                         at if key in enter else (old.sms_at if old else ""), at))
        if legacy is not None:
            con.execute("DELETE FROM stock_alerts")
            con.execute("DELETE FROM stock_alert_rows")
            con.execute("INSERT OR REPLACE INTO stock_meta(key, value) VALUES(?, ?)", (LEGACY_META, at))
        con.commit()
        self._painted = True
        for r in records:
            logger.info("재고 {}: {} {} {} → {} ({}행 {})", r[5], r[3], fmt_delta(Decimal(str(r[4]))),
                        "?" if r[6] is None else fmt(r[6]), "?" if r[7] is None else fmt(r[7]), r[1], r[8])
        for key in sorted(leave):
            logger.info("재고 부족 해제: {} (최소재고 이상·최소 비움·줄 없어짐)", key)
        if legacy_lines or legacy_rows:
            logger.info("재고 경고: 예전 빨강 배경 지움 (재고 줄 {}개, 당월 M {}칸)", len(legacy_lines), len(legacy_rows))
        if enter:
            text = low_sms([(fresh.lines[k], cur.get(k, fresh.lines[k].c)) for k in enter])
            logger.warning("{}", text)
            notifier.stock_alert(text)


# ---------------------------------------------------------------- CLI
def _short(at: str) -> str:
    return at[5:16].replace("T", " ") if at else ""


def cmd_status(con, table: StockTable | None = None) -> list[str]:
    """줄마다 부족/정상 상태와 마지막 문자 시각. table(지금 읽은 재고현황)이 있으면 그 값으로 판정, 없으면 DB 기록."""
    states = low_states(con)
    out: list[str] = []
    if table is not None and not table.error:
        lows = low_set(table, {k for k, v in states.items() if v.low})
        lines = sorted(table.lines.values(), key=lambda x: x.rownum)
        judged = [x for x in lines if x.min is not None]
        held = [x for x in judged if x.c is None and x.key not in lows]
        out.append(f"재고현황 {len(lines)}줄 — 부족 {len(lows)} · 정상 {len(judged) - len(lows) - len(held)} · "
                   f"갯수 칸 비어 보류 {len(held)} · 최소재고 비어 판정 안 함 {len(lines) - len(judged)}")
        for ln in lines:
            st = states.get(ln.key)
            if ln.min is None:
                tag = "판정 안 함"
            elif ln.c is None:   # 갯수 칸 비었음/숫자 아님 → 이전 상태 유지
                tag = "보류(부족 유지)" if ln.key in lows else "보류"
            else:
                tag = "부족" if ln.key in lows else "정상"
            c = f"{fmt(ln.c)}본" if ln.c is not None else f"갯수 '{ln.c_text}'" if ln.c_text else "갯수 빈칸"
            mn = f" / 최소 {fmt(ln.min)}" if ln.min is not None else ""
            sms = f" — 마지막 문자 {_short(st.sms_at)}" if st and st.sms_at else (" — 문자 없음" if ln.min is not None else "")
            since = f", {_short(st.since)}부터" if st and st.low and ln.key in lows and st.since else ""
            out.append(f"  [{tag}] {ln.key}: {c}{mn}{since}{sms}")
        gone = sorted(k for k, v in states.items() if v.low and k not in table.lines)
        if gone:
            out.append("  재고표에서 없어진 부족 줄 (다음 바퀴에 해제): " + ", ".join(gone))
    else:
        if table is not None:
            out.append(f"재고현황 읽기 실패: {table.error} — DB 기록만")
        rows = sorted(states.values(), key=lambda v: (not v.low, v.line))
        out.append(f"부족 상태 줄 {sum(v.low for v in rows)}개 (DB 마지막 판정 — 에이전트가 켜져 있을 때 바퀴마다 갱신)")
        for v in rows:
            c = "?" if v.c is None else fmt(v.c)
            mn = "?" if v.min is None else fmt(v.min)
            out.append(f"  [{'부족' if v.low else '정상'}] {v.line}: {c}본 / 최소 {mn}, {_short(v.since)}부터"
                       f" — 마지막 문자 {_short(v.sms_at) or '없음'}")
    base = meta(con, "baseline")
    out.append(f"차감 시작(기준): {base or '아직 — 에이전트가 켜지면 첫 바퀴에 잡음'}")
    cnt = dict(con.execute("SELECT state, COUNT(*) FROM stock_rows GROUP BY state").fetchall())
    if cnt:
        out.append("행 상태: " + ", ".join(f"{k} {v}" for k, v in sorted(cnt.items())))
    return out


def open_stock(cfg: dict, key: str = "pipe", gc=None):
    """(시트, 재고현황 탭, 재고 설정) — 재고현황 탭만 엶 (그 밖의 탭은 안 읽음)."""
    scfg = cfg["sheets"][key]
    opts = {**DEFAULTS, **(scfg.get("stock") or {})}
    if gc is None:
        import watcher
        gc = watcher.sheets_client(cfg["common"]["credentials_file"])
    sh = gc.open_by_key(scfg["spreadsheet_id"])
    return sh, sh.worksheet(str(opts["tab"]).strip()), opts


def read_table(cfg: dict, key: str = "pipe", gc=None) -> StockTable:
    """재고현황 읽기 전용 (stock status)."""
    _sh, sws, opts = open_stock(cfg, key, gc)
    return parse_table(sws.get_all_values(), int(opts["note_col"]))


def cmd_moves(con, ref: str, limit: int = 50) -> list[str]:
    from watcher import ROW_ID_RE
    ref = ref.strip()
    if ROW_ID_RE.match(ref):
        q = con.execute("SELECT at, row_id, line, bon, kind, c_before, c_after, detail FROM stock_moves"
                        " WHERE row_id=? ORDER BY id DESC LIMIT ?", (ref, limit)).fetchall()
    else:
        sk = spec_key(ref) or ref
        q = con.execute("SELECT at, row_id, line, bon, kind, c_before, c_after, detail FROM stock_moves"
                        " WHERE spec=? OR line=? OR line LIKE ? ORDER BY id DESC LIMIT ?",
                        (sk, ref, sk + " %", limit)).fetchall()
    if not q:
        return [f"변동 기록 없음: {ref}"]
    out = []
    for at, rid, line, bon, kind, b, a, detail in q:
        ba = f"{fmt(b)}→{fmt(a)}" if b is not None else "시트 반영 없음"
        out.append(f"{at[5:16].replace('T', ' ')} {rid} {line} {fmt_delta(Decimal(str(bon)))} {kind} ({ba}) {detail or ''}")
    return out


def undo(cfg: dict, con, row_id: str, key: str = "pipe", gc=None, now_fn=datetime.now) -> str:
    """행 하나의 차감을 되돌림 (재고 C += 본 수, 그 순간의 C 기준). 행 상태 undone — G 를 풀 때까지 다시 안 뺌."""
    states = load_states(con)
    st = states.get(row_id)
    if st is None or st.state != "applied" or not st.bon:
        return f"되돌릴 차감 없음: {row_id} (상태 {st.state if st else '기록 없음'})"
    sh, sws, opts = open_stock(cfg, key, gc)
    t = parse_table(sws.get_all_values(), int(opts["note_col"]))
    ln = t.lines.get(st.line)
    if t.error or ln is None or ln.c is None:
        return f"재고표에서 {st.line} 줄(또는 숫자 갯수)을 못 찾음 — 되돌리지 않음"
    now = now_fn()
    at = now.isoformat(timespec="seconds")
    new_c = round1(ln.c + Decimal(str(st.bon)))
    reqs = [_cell_req(sws.id, ln.rownum, t.cols["count"] + 1, cell_number(new_c))]
    change = Decimal(str(st.bon))
    if t.note_ok:
        reqs.append(_cell_req(sws.id, ln.rownum, t.cols["note"] + 1,
                              f"{now.month}/{now.day} {fmt_delta(change)} 되돌림 {row_id}"))
    sh.batch_update({"requests": reqs})
    con.execute("INSERT INTO stock_moves(at, row_id, spec, line, bon, kind, c_before, c_after, detail)"
                " VALUES(?,?,?,?,?,?,?,?,?)", (at, row_id, st.spec, st.line, float(change), "되돌림",
                                               float(ln.c), float(new_c), "agent.py stock undo"))
    save_state(con, RowState(row_id, "undone", st.sig, st.spec, "", 0.0, st.noted), at)
    con.commit()
    return f"되돌림: {row_id} {st.line} {fmt_delta(change)} ({fmt(ln.c)}→{fmt(new_c)}) — 절단완료를 풀었다 다시 켜면 다시 뺌"
