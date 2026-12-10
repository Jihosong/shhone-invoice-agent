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

경고:
  - 차감 후 C < 최소재고수량 → ① 문자 '[삼화AI] 재고 경고 30x40 3000: 4.7본 (최소 15)' — 그 줄이 처음 내려갈 때만
    (DB stock_alerts; 올라갔다 다시 내려가면 또 한 번). 파일 생성 문자와 같은 조용시간·일일 한도 규칙.
    ② 재고현황 그 줄 A~J 배경 빨강 ③ 차감을 일으킨 당월 행 M 에 '재고주문 확인 요망 (30x40)' + M 배경 빨강
    (M 에 글이 있으면 ' / ' 로 이어 붙임).
  - 바퀴마다 재고표를 읽어 C ≥ 최소재고수량(또는 최소재고 칸을 비움)으로 돌아온 경고 줄은 빨간 배경을 지운다
    (그 줄 때문에 칠한 당월 행 M 배경도). M 의 글은 기록으로 남긴다.
  - 일일 요약 '재고 경고 N종 (30x40 3000, …)'.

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
RED = {"red": 0.96, "green": 0.45, "blue": 0.45}
NOTE_HEADER = "최근 변동"
JOIN = " / "
NOTE_MISSING = "재고표 없음 ({})"
NOTE_OVER = "재고 길이 초과"
NOTE_ORDER = "재고주문 확인 요망 ({})"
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
"""
# stock_rows.state: baseline(켤 때 이미 완료 — 안 뺌) / applied(뺌, bon·line) / idle(완료 아님) / hold(길이·갯수 숫자 아님)
#   / missing(재고표에 없는 규격) / undone(stock undo 로 되돌림 — G 를 풀 때까지 다시 안 뺌)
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


def alert_sms(line: Line, c: Decimal) -> str:
    return f"재고 경고 {line.key}: {fmt(c)}본 (최소 {fmt(line.min)})"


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


def alert_lines(con) -> list[tuple[str, str, float, float]]:
    return con.execute("SELECT line, since, c, min FROM stock_alerts ORDER BY line").fetchall()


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
        if baseline and no_id and self._baseline_waits < BASELINE_WAIT:
            self._baseline_waits += 1
            logger.info("재고 차감 기준 잡기: 행ID 없는 완료 행 {}개 — 다음 바퀴에 ({}/{})", no_id,
                        self._baseline_waits, BASELINE_WAIT)
            return None
        p = plan(rows, table, load_states(self.con), baseline)
        clears = self.recovered(table)
        for s in p.logs:
            self._once("log:" + s, "INFO", "재고 차감: " + s)
        if dry_run:
            for m in p.moves:
                logger.info("재고 차감(dry-run): {} {} {} {}", m.row.row_id, m.line, fmt_delta(m.change), m.kind)
            return p
        now = self.now_fn()
        at = now.isoformat(timespec="seconds")
        if baseline:
            for s in p.states.values():
                save_state(self.con, s, at)
            self.con.execute("INSERT OR REPLACE INTO stock_meta(key, value) VALUES('baseline', ?)", (at,))
            self.con.commit()
            logger.info("재고 차감 시작: 이미 절단완료된 {}행은 빼지 않음 (기준 {})", len(p.states), at)
            return p
        if p.moves or p.notes or clears:
            try:
                self.apply(sh, sws, snap, p, clears, now)
            except Exception as e:  # noqa: BLE001 — 시트·DB 안 바뀜 → 다음 바퀴에 다시 (같은 오류는 로그 한 번)
                self.con.rollback()
                self._once("apply", "ERROR", f"재고 차감 쓰기 실패 — 다음 바퀴에 다시: {type(e).__name__}: {e}")
                return p
            self._logged.pop("apply", None)
        else:
            for s in p.states.values():
                save_state(self.con, s, at)
            if p.states:
                self.con.commit()
        return p

    def recovered(self, table: StockTable) -> list[str]:
        """경고 중인 줄 중 C ≥ 최소(또는 최소 비움·줄 없어짐)로 돌아온 줄."""
        out = []
        for line, _since, _c, _m in alert_lines(self.con):
            ln = table.lines.get(line)
            if ln is None or ln.min is None or (ln.c is not None and ln.c >= ln.min):
                out.append(line)
        return out

    # ------------------------------------------------------------
    def apply(self, sh, sws, snap, p: Plan, clears: list[str], now: datetime) -> None:
        """그 순간의 재고표·당월 탭을 다시 읽어 C 계산 → batchUpdate 1회 → 성공하면 DB 기록·문자."""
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
        lows: dict[str, list[Move]] = {}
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
            if m.change < 0 and ln.min is not None and cur[m.line] < ln.min:
                lows.setdefault(m.line, []).append(m)
        if fresh.note_header_blank and fresh.note_ok and last_note:
            reqs.append(_cell_req(sid, fresh.header_row, fresh.cols["note"] + 1, NOTE_HEADER))
        for key, c in cur.items():
            ln = fresh.lines[key]
            if c != before[key]:
                reqs.append(_cell_req(sid, ln.rownum, fresh.cols["count"] + 1, cell_number(c)))
            if fresh.note_ok and key in last_note:
                reqs.append(_cell_req(sid, ln.rownum, fresh.cols["note"] + 1, last_note[key]))
        alerted = {r[0] for r in alert_lines(self.con)}
        new_alerts, sms = [], []
        for key in lows:
            ln = fresh.lines[key]
            reqs.append(_range_bg(sid, ln.rownum, ncols, RED))
            for m in lows[key]:
                p.note(m.row.row_id, NOTE_ORDER.format(ln.spec_text))
            if key not in alerted:
                new_alerts.append((key, at, float(cur[key]), float(ln.min)))
                sms.append(alert_sms(ln, cur[key]))
        # 회복: 이번 차감 결과로 다시 올라간 줄 + 바퀴 처음 표에서 이미 회복된 줄
        for key, c in cur.items():
            ln = fresh.lines[key]
            if key in alerted and (ln.min is None or c >= ln.min) and key not in clears:
                clears.append(key)
        clears = [k for k in clears if k not in lows]
        clear_rows: list[tuple[str, str]] = []
        for key in clears:
            ln = fresh.lines.get(key)
            if ln is not None:
                reqs.append(_range_bg(sid, ln.rownum, ncols))
            clear_rows += [(key, r[0]) for r in self.con.execute(
                "SELECT row_id FROM stock_alert_rows WHERE line=?", (key,))]
        # 당월 탭 M (비고1): 글 이어 붙이기 + 경고 행 배경 / 회복 줄 행 배경 지움
        red_rows = {m.row.row_id for ms in lows.values() for m in ms}
        notes = {rid: ts for rid, ts in p.notes.items() if rid not in skip_rows}
        marks = ",".join("?" * len(clears))
        still_red = {r[0] for r in self.con.execute(
            f"SELECT row_id FROM stock_alert_rows WHERE line NOT IN ({marks})", clears)}   # 다른 경고 줄 때문에 칠한 행
        unred = {rid for _, rid in clear_rows} - red_rows - still_red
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
                newm = curm
                for t in texts:
                    newm = add_note(newm, t) or newm
                red = RED if rid in red_rows else None
                if newm != curm.strip() or red is not None:
                    reqs.append(_cell_req(pws.id, i + 1, mcol, newm, bg=red, set_value=newm != curm.strip()))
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
        con.executemany("INSERT OR REPLACE INTO stock_alerts(line, since, c, min) VALUES(?,?,?,?)", new_alerts)
        for key, ms in lows.items():
            con.execute("UPDATE stock_alerts SET c=? WHERE line=?", (float(cur[key]), key))
            con.executemany("INSERT OR IGNORE INTO stock_alert_rows(line, row_id, at) VALUES(?,?,?)",
                            [(key, m.row.row_id, at) for m in ms])
        for key in clears:
            con.execute("DELETE FROM stock_alerts WHERE line=?", (key,))
            con.execute("DELETE FROM stock_alert_rows WHERE line=?", (key,))
        con.commit()
        for r in records:
            logger.info("재고 {}: {} {} {} → {} ({}행 {})", r[5], r[3], fmt_delta(Decimal(str(r[4]))),
                        "?" if r[6] is None else fmt(r[6]), "?" if r[7] is None else fmt(r[7]), r[1], r[8])
        for key in clears:
            logger.info("재고 경고 해제: {} (최소재고 이상)", key)
        for text in sms:
            logger.warning("{}", text)
            notifier.stock_alert(text)


# ---------------------------------------------------------------- CLI
def cmd_status(con) -> list[str]:
    rows = alert_lines(con)
    out = [f"경고 중인 재고 줄 {len(rows)}개"]
    out += [f"  {line}: {fmt(c)}본 (최소 {fmt(mn)}) — {since[5:16].replace('T', ' ')}부터"
            for line, since, c, mn in rows]
    base = meta(con, "baseline")
    out.append(f"차감 시작(기준): {base or '아직 — 에이전트가 켜지면 첫 바퀴에 잡음'}")
    cnt = dict(con.execute("SELECT state, COUNT(*) FROM stock_rows GROUP BY state").fetchall())
    if cnt:
        out.append("행 상태: " + ", ".join(f"{k} {v}" for k, v in sorted(cnt.items())))
    return out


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
    scfg = cfg["sheets"][key]
    opts = {**DEFAULTS, **(scfg.get("stock") or {})}
    if gc is None:
        import watcher
        gc = watcher.sheets_client(cfg["common"]["credentials_file"])
    sh = gc.open_by_key(scfg["spreadsheet_id"])
    sws = sh.worksheet(str(opts["tab"]).strip())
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
