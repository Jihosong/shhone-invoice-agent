"""경리나라 명세표번호 변경 추적.

경리나라에서 명세표를 수정 저장하면 번호(TRANS_STAT_SEQ)가 새로 발급된다 (삭제가 아니어도). 번호로 목록을 찾는 곳
(gyeongri print / print-pending / sync, 발행 뒤 색·인쇄, 인쇄 뒤 색 재시도)에서 번호를 못 찾으면 DB에 기록된
거래일자(경리나라에서 다시 읽은 gy_date, 없으면 묶음 날짜)·거래처(사업자번호, 없으면 이름)로 목록을 다시 찾는다.
- 후보(그날·그 거래처 줄 중 우리가 이미 기록한 번호가 아닌 것) 1건 → 그 번호로 진행 + DB(issue_file_blocks·
  issue_files.statement_nos·statements) · 시트 명세표번호 칸 갱신 + 묶음 첫 행 산출근거 앞 '[번호 갱신 HH:MM]'
  (합계가 달라졌으면 '[번호 갱신 HH:MM 합계 385,000→440,000]').
- 0건·2건 이상 → 지금처럼 실패 (그 흐름의 실패 문자). 10분 점검(check_today)은 문자 하루 1회.
인쇄 여부는 묶음(issue_file_blocks.printed_at)에 붙어 있어 번호가 바뀌어도 그대로 — 이미 인쇄된 것은 다시 인쇄 안 함.
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime

from loguru import logger

RENUM_TAG_RE = re.compile(r"\[번호 갱신 \d{1,2}:\d{2}[^\]]*\]\s*")
CHECK_GAP_SEC = 600
NOT_FOUND = "목록에서 못 찾음"   # web.print_statements reason / set_color note
_renamed: dict[str, str] = {}   # 이 프로세스에서 갱신한 옛 번호 → 새 번호 (같은 바퀴 뒤 단계가 옛 번호로 부를 때)


def block_of(con: sqlite3.Connection, no: str) -> dict | None:
    r = con.execute("SELECT block_id, file_name, sheet, tab, client, reg_no, block_date, gy_date,"
                    " COALESCE(supply,0)+COALESCE(tax,0), gy_total, row_ids, printed_at FROM issue_file_blocks"
                    " WHERE statement_no=? AND removed_at IS NULL ORDER BY rowid DESC LIMIT 1", (str(no),)).fetchone()
    if r is None:
        return None
    keys = ("block_id", "file_name", "sheet", "tab", "client", "reg_no", "block_date", "gy_date", "total", "gy_total",
            "row_ids", "printed_at")
    b = dict(zip(keys, r))
    b["row_ids"] = json.loads(b["row_ids"] or "[]")
    b["no"] = str(no)
    b["day"] = b["gy_date"] or b["block_date"]
    b["prev_total"] = b["gy_total"] if b["gy_total"] is not None else int(b["total"] or 0)
    return b


def candidates(rows: list[dict], b: dict, known: set[str]) -> list[dict]:
    """목록 줄 중 그 묶음의 새 번호 후보: 같은 거래일 + 같은 거래처(사업자번호, 없으면 이름) + 우리가 모르는 번호."""
    from gyeongri.statements import client_matches, norm_date, norm_reg
    key = b["reg_no"] if len(norm_reg(b.get("reg_no") or "")) == 10 else b.get("client")
    day = norm_date(b["day"])
    return [r for r in rows if r.get("date") == day and client_matches(r, key) and str(r["no"]) not in known]


def renum_tag(now: datetime, prev_total: int | None, total: int | None) -> str:
    extra = f" 합계 {prev_total:,}→{total:,}" if prev_total is not None and total is not None and prev_total != total else ""
    return f"[번호 갱신 {now:%H:%M}{extra}]"


def put_tag(basis: str, tag: str) -> str:
    """산출근거 앞(봉투·묶음 표시 뒤)에 tag — 이전 '[번호 갱신 …]'은 바꿈."""
    from watcher import BLOCK_TAG_RE, ENVELOPE_MARK_RE
    basis = basis or ""
    env = ENVELOPE_MARK_RE.match(basis)
    head = env.group(0) if env else ""
    rest = basis[len(head):]
    bt = BLOCK_TAG_RE.match(rest)
    head += bt.group(0) if bt else ""
    rest = RENUM_TAG_RE.sub("", rest[len(bt.group(0)) if bt else 0:], count=1).strip()
    if head and not head.endswith(" "):
        head += " "
    return f"{head}{tag} {rest}".strip()


def update_db(con: sqlite3.Connection, b: dict, row: dict, now: datetime) -> None:
    old, new = b["no"], str(row["no"])
    ts = now.isoformat(timespec="seconds")
    con.execute("UPDATE issue_file_blocks SET statement_no=?, gy_date=?, gy_total=?, gy_status='있음', gy_checked_at=?"
                " WHERE block_id=?", (new, row.get("date"), row.get("total"), ts, b["block_id"]))
    for fname, nos in con.execute("SELECT file_name, statement_nos FROM issue_files WHERE statement_nos LIKE ?",
                                  (f"%{old}%",)).fetchall():
        try:
            lst = [new if str(n) == old else n for n in json.loads(nos or "[]")]
        except ValueError:
            continue
        con.execute("UPDATE issue_files SET statement_nos=? WHERE file_name=?", (json.dumps(lst), fname))
    try:   # 경리나라 내려받기 적재(feedback) 짝
        con.execute("UPDATE statements SET statement_no=? WHERE statement_no=?", (new, old))
    except sqlite3.OperationalError:
        pass
    con.commit()


def write_sheet(con: sqlite3.Connection, cfg: dict, b: dict, new: str, tag: str, gc=None, wss=None) -> int:
    """묶음 행 명세표번호 칸 = new, 첫 행 산출근거 앞 tag (SheetWriter — 쓰기 직전 다시 읽고 row_id로)."""
    from watcher import SheetWriter
    scfg = cfg["sheets"][b["sheet"]]
    cols = scfg["columns"]
    writer = SheetWriter(cols, scfg["data_start_row"], scfg["hash_columns"], label=b["sheet"], check=scfg)
    gid = None
    for i, rid in enumerate(b["row_ids"]):
        r = con.execute("SELECT row_number, tab_gid FROM rows WHERE row_id=?", (rid,)).fetchone()
        if r is None:
            continue
        gid = r[1] or gid
        if "statement_no" in cols:
            writer.add(r[0], "statement_no", new, [], row_id=rid)
        if i == 0 and "basis" in cols:
            writer.add(r[0], "basis", lambda cur: put_tag(cur, tag), [], row_id=rid)
    if not writer.items:
        return 0
    ws = (wss or {}).get(b["sheet"])
    if ws is None or getattr(ws, "title", b["tab"]) != b["tab"]:
        if gc is None:
            from watcher import sheets_client
            gc = sheets_client(cfg["common"]["credentials_file"])
        sh = gc.open_by_key(scfg["spreadsheet_id"])
        ws = sh.get_worksheet_by_id(int(gid)) if gid else sh.worksheet(b["tab"])
    return writer.flush(ws)


def apply(con, cfg, b: dict, row: dict, now: datetime | None = None, gc=None, wss=None) -> str:
    """새 번호 반영 (DB → 시트). 시트 실패는 경고만 (DB는 갱신됨). → 설명 한 줄."""
    now = now or datetime.now()
    tag = renum_tag(now, b["prev_total"], row.get("total"))
    update_db(con, b, row, now)
    try:
        write_sheet(con, cfg, b, str(row["no"]), tag, gc=gc, wss=wss)
    except Exception as e:  # noqa: BLE001
        logger.warning("번호 갱신 시트 쓰기 실패 — DB엔 기록됨 {} → {}: {}", b["no"], row["no"], e)
    note = f"{b['client']} {b['day']} 명세표번호 {b['no']} → {row['no']} {tag}"
    logger.warning("경리나라 명세표번호 변경 추적: {}", note)
    return note


def fail_message(b: dict, n: int) -> str:
    import notifier
    why = "후보 없음" if n == 0 else f"후보 {n}건"
    return (f"{notifier.PREFIX} 명세표번호 못 찾음({why}) — 경리나라 확인: {b['client']} {b['day']} "
            f"{int(b['prev_total'] or 0):,}")


def recover(con, cfg, web, missing: list[str], rows_for=None, notify: bool = False, now: datetime | None = None,
            gc=None, wss=None) -> dict[str, str]:
    """번호로 못 찾은 것들 → {옛 번호: 새 번호} (1건으로 정해진 것만).
    rows_for(day) → 그날 목록 줄 (없으면 web.find_statements(day), 날마다 한 번). notify면 실패 문자(하루 1회)."""
    from gyeongri.statements import known_statement_nos
    from gyeongri.web import StepResult
    cache: dict[str, list[dict] | None] = {}

    def rows_of(day):
        if day not in cache:
            got = rows_for(day) if rows_for else web.find_statements(day)
            cache[day] = None if isinstance(got, StepResult) else got
        return cache[day]

    known = {str(n) for n in known_statement_nos(con)}
    out: dict[str, str] = {}
    for no in missing:
        if str(no) in _renamed:   # 이미 갱신함 (같은 바퀴 앞 단계)
            out[str(no)] = _renamed[str(no)]
            continue
        b = block_of(con, str(no))
        if b is None or not b["day"]:
            continue   # 우리가 올린 것이 아님 — 다시 찾을 근거 없음
        rows = rows_of(b["day"])
        if rows is None:
            logger.warning("명세표번호 {} 다시 찾기: {} 목록 읽기 실패", no, b["day"])
            continue
        cands = candidates(rows, b, known)
        if len(cands) != 1:
            msg = fail_message(b, len(cands))
            logger.warning("{} (번호 {}{})", msg, no,
                           "; 후보 " + ", ".join(f"{c['no']} {c.get('total', 0):,}" for c in cands) if cands else "")
            if notify:
                import notifier
                notifier.daily_alert(msg, cfg)
            continue
        apply(con, cfg, b, cands[0], now=now, gc=gc, wss=wss)
        out[str(no)] = _renamed[str(no)] = str(cands[0]["no"])
        known.add(str(cands[0]["no"]))
    return out


def resolve(con, cfg, web, nos: list[str], dates: dict[str, str] | None = None, wss=None) -> tuple[list[str], dict]:
    """번호들을 목록에서 찾고, 못 찾은 것은 recover → (새 번호로 바꾼 목록, {옛: 새}). 정하지 못한 번호는 그대로 둔다
    (뒤 흐름이 지금처럼 '목록에서 못 찾음' 실패·문자). 목록 읽기 자체가 실패하면 그대로."""
    from gyeongri.web import StepResult
    nos = [str(n) for n in nos]
    if not nos or con is None:
        return nos, {}
    try:
        found = web.locate(nos, dates)
    except Exception as e:  # noqa: BLE001
        logger.warning("명세표번호 확인 예외: {}", e)
        return nos, {}
    if isinstance(found, StepResult):
        return nos, {}
    missing = [n for n in nos if n not in found]
    if not missing:
        return nos, {}
    m = recover(con, cfg, web, missing, wss=wss)
    return [m.get(n, n) for n in nos], m


def redo_missing(con, cfg, web, results, redo, key: str = "reason", skip_printed: bool = False, wss=None):
    """번호별 결과(print_statements·set_color) 중 '목록에서 못 찾음' → recover → 새 번호로 redo(새 번호들, {번호: 거래일})
    한 번 더, 옛 번호 결과를 새 번호 결과로 바꿈 → (결과, {옛: 새}). 정하지 못한 번호는 원래 실패 그대로.
    skip_printed: 이미 인쇄된 묶음(printed_at)의 새 번호는 다시 하지 않고 결과에서 뺌 (다시 인쇄 안 함)."""
    from gyeongri.web import StepResult
    if con is None or not isinstance(results, list):
        return results, {}
    missing = [r["no"] for r in results if not r.get("ok") and r.get(key) == NOT_FOUND]
    if not missing:
        return results, {}
    try:
        m = recover(con, cfg, web, missing, wss=wss)
    except Exception as e:  # noqa: BLE001 — 번호 추적 실패가 원래 흐름(실패 처리)을 막지 않게
        logger.warning("명세표번호 다시 찾기 예외: {}", e)
        return results, {}
    if not m:
        return results, {}
    blocks = {new: block_of(con, new) for new in m.values()}
    done = {new for new, b in blocks.items() if skip_printed and b and b["printed_at"]}
    for new in done:
        logger.info("명세표 {} 번호 갱신 — 이미 인쇄됨, 다시 인쇄 안 함", new)
    todo = [new for new in m.values() if new not in done]
    by_new: dict[str, dict] = {}
    if todo:
        again = redo(todo, {n: blocks[n]["day"] for n in todo if blocks.get(n)})
        if isinstance(again, StepResult):
            again = [{"no": n, "ok": False, key: again.note[:60]} for n in todo]
        by_new = {str(r["no"]): r for r in again}
    out = []
    for r in results:
        new = m.get(str(r["no"]))
        if new is None:
            out.append(r)
        elif new in by_new:
            out.append(by_new[new])
    return out, m


# ---------------------------------------------------------------- 10분 점검
def today_blocks(con: sqlite3.Connection, today: date | None = None) -> list[dict]:
    """오늘 AI가 발행(업로드)한 명세표 묶음."""
    day = (today or date.today()).isoformat()
    nos = [r[0] for r in con.execute(
        "SELECT b.statement_no FROM issue_file_blocks b JOIN issue_files f ON f.file_name=b.file_name"
        " WHERE b.statement_no IS NOT NULL AND b.removed_at IS NULL"
        " AND substr(COALESCE(b.issued_at, f.uploaded_at, ''), 1, 10)=? ORDER BY b.rowid", (day,))]
    return [b for b in (block_of(con, n) for n in nos) if b is not None]


def check_today(con, cfg, web, today: date | None = None, now: datetime | None = None, gc=None) -> dict:
    """오늘 AI 발행 명세표 중 번호가 목록에 없는 것을 갱신. 목록은 그 명세표들 거래일 범위로 한 번만 읽는다.
    → {checked, missing: [옛 번호], renumbered: {옛: 새}}."""
    from gyeongri.web import StepResult
    blocks = today_blocks(con, today)
    if not blocks:
        return {"checked": 0, "missing": [], "renumbered": {}}
    days = sorted(b["day"] for b in blocks)
    rows = web.find_statements(days[0], end=days[-1])
    if isinstance(rows, StepResult):
        logger.warning("명세표번호 점검: 목록 읽기 실패 {}", rows.note)
        return {"checked": len(blocks), "missing": [], "renumbered": {}, "error": rows.note}
    listed = {str(r["no"]) for r in rows}
    missing = [b["no"] for b in blocks if b["no"] not in listed]
    m = recover(con, cfg, web, missing, rows_for=lambda _day: rows, notify=True, now=now, gc=gc) if missing else {}
    if missing:
        logger.info("명세표번호 점검: 오늘 {}장 중 목록에 없음 {} → 갱신 {}", len(blocks), len(missing), len(m))
    return {"checked": len(blocks), "missing": missing, "renumbered": m}
