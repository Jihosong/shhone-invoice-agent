"""경리나라 웹 업로드 성공 뒤 기록: DB(issue_files·issue_file_blocks·rows) · 시트(상태·명세표번호·작성자) · 파일 이동.

agent.py gyeongri upload 가 '성공'일 때만 부른다 (dry-run·실패·불명·중복 의심은 기록 안 함).
- issue_files.uploaded_at / statement_nos(JSON) — 업로드 시각·명세표번호들
- issue_file_blocks.statement_no / issued_at — 묶음(=명세표 한 장)마다 명세표번호
- rows: 묶음 행 상태 명세표발행완료(AI)·issued_at, 첫 행 작성자 AI
- 시트: 묶음 행 상태 칸 명세표발행완료(AI), 명세표번호 칸(시트 설정 statement_no — 임가공 Y·호닝파이프 U),
  첫 행 작성자 칸(임가공 O·호닝파이프 I)에 AI — 지금까지 사람이 업로드 후 하던 일
- 파일: data/outbox/<파일> → data/outbox/uploaded/<파일>
명세표번호 = 경리나라 목록 줄의 TRANS_STAT_SEQ (24자리 고유번호).
"""
from __future__ import annotations

import json
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from loguru import logger

from gyeongri.statements import norm_reg

# uploaded_at·statement_nos: 업로드 성공 / auto_*: 에이전트 web 모드 자동 업로드 결과(성공·실패·불명·중복 의심·보류·사람 업로드)
UPLOAD_FILE_COLUMNS = {"uploaded_at": "TEXT", "statement_nos": "TEXT", "auto_status": "TEXT", "auto_step": "TEXT",
                       "auto_at": "TEXT", "printed_at": "TEXT",   # printed_at: 파일의 명세표가 다 인쇄된 시각
                       # handoff_*: 실패 확정 파일을 드롭박스 미업로드 폴더로 넘긴 기록 (issuer/handoff.py)
                       "handoff_name": "TEXT", "handoff_at": "TEXT", "handoff_reason": "TEXT", "handoff_done_at": "TEXT"}
# statement_no: 경리나라 명세표번호 / gy_*: 그 번호로 경리나라 목록에서 다시 읽은 지금 값(agent.py gyeongri sync) —
# 사람이 거래일·금액을 바꿔도 따라감. gy_status: 있음 | 못 찾음(지워졌거나 범위 밖 — 오류 아님)
UPLOAD_BLOCK_COLUMNS = {"statement_no": "TEXT", "gy_date": "TEXT", "gy_total": "INTEGER", "gy_status": "TEXT",
                        "gy_checked_at": "TEXT", "printed_at": "TEXT",   # printed_at: 그 명세표 인쇄 확인 시각
                        "print_color_at": "TEXT"}   # print_color_at: 인쇄 뒤 색(초록) 바꾼 시각 — 비면 색 재시도 대상
SKIP_STATES = ("", None, "제외-월말일괄")
# 월말 결산(month_end — 삼화연마 말일자 명세표 한 장) 묶음 id 머리. 이 묶음의 행은 제외-월말일괄이어도 발행 기록
MONTH_END_PREFIX = "월말-"


def require_upload_columns(con: sqlite3.Connection) -> None:
    """런타임 확인만 — 마이그레이션은 시작 때 schema.migrate. 모자라면 dbmigrate.SchemaNotReady."""
    import dbmigrate
    import watcher
    dbmigrate.require(con, watcher.SCHEMA, {"issue_files": UPLOAD_FILE_COLUMNS, "issue_file_blocks": UPLOAD_BLOCK_COLUMNS},
                      "gyeongri.record")


def ensure_upload_columns(con: sqlite3.Connection) -> None:
    import dbmigrate
    import watcher
    watcher.ensure_columns(con)
    dbmigrate.before_migration(con, None, {"issue_files": UPLOAD_FILE_COLUMNS,
                                           "issue_file_blocks": UPLOAD_BLOCK_COLUMNS})   # 바뀔 게 있으면 먼저 백업
    for table, cols in (("issue_files", UPLOAD_FILE_COLUMNS), ("issue_file_blocks", UPLOAD_BLOCK_COLUMNS)):
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, typ in cols.items():
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
    con.commit()


def match_blocks(blocks: list[dict], matched: list[tuple[dict, dict]]) -> tuple[list[dict], list[dict]]:
    """파일의 묶음들 ↔ 업로드로 확인된 (우리 명세표, 목록 줄) → ([{block…, 'no'}], 못 짝지은 묶음).
    짝: 거래일 + 사업자번호(숫자만) + 합계(공급가액+세액)."""
    left = list(matched)
    done, missing = [], []
    for b in blocks:
        total = int(b.get("supply") or 0) + int(b.get("tax") or 0)
        hit = next(((s, r) for s, r in left if s["date"] == b["block_date"]
                    and norm_reg(s["reg_no"]) == norm_reg(b["reg_no"]) and s["total"] == total), None)
        if hit is None:
            missing.append(b)
            continue
        left.remove(hit)
        done.append({**b, "no": hit[1]["no"]})
    return done, missing


def file_blocks(con: sqlite3.Connection, file_name: str) -> list[dict]:
    cur = con.execute("SELECT block_id, sheet, tab, client, reg_no, block_date, supply, tax, row_ids"
                      " FROM issue_file_blocks WHERE file_name=? AND removed_at IS NULL", (file_name,))
    cols = [d[0] for d in cur.description]
    out = []
    for r in cur.fetchall():
        b = dict(zip(cols, r))
        b["row_ids"] = json.loads(b["row_ids"] or "[]")
        out.append(b)
    return out


def record_upload_db(con: sqlite3.Connection, file_name: str, assigned: list[dict], ai: str = "AI",
                     now: str | None = None) -> None:
    """DB 기록 (commit 포함)."""
    from watcher import ST_ISSUED
    ts = now or datetime.now().isoformat(timespec="seconds")
    require_upload_columns(con)
    con.execute("UPDATE issue_files SET uploaded_at=?, statement_nos=? WHERE file_name=?",
                (ts, json.dumps([b["no"] for b in assigned]), file_name))
    for b in assigned:
        con.execute("UPDATE issue_file_blocks SET statement_no=?, issued_at=COALESCE(issued_at, ?) WHERE block_id=?",
                    (b["no"], ts, b["block_id"]))
        for i, rid in enumerate(b["row_ids"]):
            st = con.execute("SELECT status FROM rows WHERE row_id=?", (rid,)).fetchone()
            if st is None or (st[0] in SKIP_STATES and not str(b["block_id"]).startswith(MONTH_END_PREFIX)):
                continue
            if i == 0:
                con.execute("UPDATE rows SET status=?, author=?, issued_at=COALESCE(issued_at, ?) WHERE row_id=?",
                            (ST_ISSUED, ai, ts, rid))
            else:
                con.execute("UPDATE rows SET status=?, issued_at=COALESCE(issued_at, ?) WHERE row_id=?",
                            (ST_ISSUED, ts, rid))
    con.commit()


def set_auto_status(con: sqlite3.Connection, file_name: str, status: str, step: str = "",
                    now: str | None = None) -> None:
    require_upload_columns(con)
    con.execute("UPDATE issue_files SET auto_status=?, auto_step=?, auto_at=? WHERE file_name=?",
                (status, step, now or datetime.now().isoformat(timespec="seconds"), file_name))
    con.commit()


def write_sheets(con: sqlite3.Connection, cfg: dict, assigned: list[dict], ai: str = "AI", gc=None,
                 wss: dict | None = None, status: str | None = None, only_states=None,
                 numbers_only: bool = False) -> dict[str, list]:
    """시트 쓰기: 묶음 행 상태·명세표번호, 첫 행 작성자 — SheetWriter(flush: 쓰기 직전 다시 읽고 row_id로 옮겨 씀).
    wss={시트키: 워크시트} 를 주면 그걸 쓰고(에이전트 바퀴의 스냅숏), 없으면 서비스 계정으로 연다.
    → {'시트/탭': [(셀 A1, 값), …]} (실제 쓴 셀). 읽은 뒤 행이 삭제·이동·수정돼 못 쓴 것은 빠짐(로그).
    status 를 주면(인쇄 완료) 상태 칸만 그 값으로 — 명세표번호·작성자는 안 씀. only_states 면 DB 상태가 그중인 행만.
    numbers_only 면 명세표번호 칸만 (outbox archive — 사람이 올린 파일, 상태·작성자는 사람 몫)."""
    from watcher import ST_ISSUED, SheetWriter
    issue = status is None
    status = status or ST_ISSUED
    if gc is None and not wss:
        from watcher import sheets_client
        gc = sheets_client(cfg["common"]["credentials_file"])
    out: dict[str, int] = {}
    by_sheet: dict[tuple, list[dict]] = {}
    for b in assigned:
        by_sheet.setdefault((b["sheet"], b["tab"]), []).append(b)
    for (key, tab), blocks in by_sheet.items():
        scfg = cfg["sheets"][key]
        cols = scfg["columns"]
        if "statement_no" not in cols:
            logger.warning("sheet={} statement_no 열 설정 없음 — 명세표번호 안 씀", key)
        writer = SheetWriter(cols, scfg["data_start_row"], scfg["hash_columns"], label=key, check=scfg, ai_value=ai)
        gid = None
        for b in blocks:
            for i, rid in enumerate(b["row_ids"]):
                r = con.execute("SELECT row_number, status, tab_gid FROM rows WHERE row_id=?", (rid,)).fetchone()
                if r is None:
                    continue
                rownum, cur, gid = r[0], r[1], r[2] or gid
                if only_states is not None and cur not in only_states:
                    continue
                if not numbers_only:
                    writer.add(rownum, "status", status, [], row_id=rid)
                if (issue or numbers_only) and "statement_no" in cols:
                    writer.add(rownum, "statement_no", b["no"], [], row_id=rid)
                if issue and i == 0 and not numbers_only:
                    writer.add(rownum, "author", ai, [], row_id=rid)
        if not writer.items:
            continue
        ws = (wss or {}).get(key)
        if ws is None or getattr(ws, "title", tab) != tab:
            if gc is None:
                from watcher import sheets_client
                gc = sheets_client(cfg["common"]["credentials_file"])
            sh = gc.open_by_key(scfg["spreadsheet_id"])
            ws = sh.get_worksheet_by_id(int(gid)) if gid else sh.worksheet(tab)
        n = writer.flush(ws)
        if n < len(writer.items):
            logger.warning("sheet={} 쓰기 {}건 중 {}건만 (나머지는 행 삭제·이동·수정으로 보류)", key, len(writer.items), n)
        out[f"{key}/{getattr(ws, 'title', tab)}"] = [(u["range"], u["values"][0][0]) for u in writer.last_updates]
    return out


def numbered_blocks(con: sqlite3.Connection, since: str | None = None) -> list[dict]:
    """명세표번호가 기록된 묶음 (since=YYYY-MM-DD 이후 파일만). → [{block_id, statement_no, block_date, total, gy_date, …}]"""
    require_upload_columns(con)
    sql = ("SELECT b.block_id, b.statement_no, b.block_date, COALESCE(b.supply,0)+COALESCE(b.tax,0), b.gy_date, b.gy_total,"
           " b.gy_status, b.client FROM issue_file_blocks b JOIN issue_files f ON f.file_name=b.file_name"
           " WHERE b.statement_no IS NOT NULL AND b.removed_at IS NULL")
    args: tuple = ()
    if since:
        sql += " AND COALESCE(f.uploaded_at, f.created_at) >= ?"
        args = (since,)
    keys = ("block_id", "statement_no", "block_date", "total", "gy_date", "gy_total", "gy_status", "client")
    return [dict(zip(keys, r)) for r in con.execute(sql + " ORDER BY b.rowid", args)]


def apply_lookup(con: sqlite3.Connection, blocks: list[dict], found: dict, now: str | None = None) -> list[str]:
    """번호로 읽은 지금 값을 gy_* 에 기록. found = {번호: 줄 요약 | None}. → 바뀐 점 설명 목록 (거래일·합계 변경, 못 찾음)."""
    ts = now or datetime.now().isoformat(timespec="seconds")
    notes = []
    for b in blocks:
        no = b["statement_no"]
        if no not in found:
            continue
        r = found[no]
        if r is None:
            con.execute("UPDATE issue_file_blocks SET gy_status='못 찾음', gy_checked_at=? WHERE block_id=?",
                        (ts, b["block_id"]))
            if b.get("gy_status") != "못 찾음":
                notes.append(f"{no} {b['client']}: 경리나라 목록에서 못 찾음 (지워졌거나 조회 범위 밖)")
            continue
        con.execute("UPDATE issue_file_blocks SET gy_date=?, gy_total=?, gy_status='있음', gy_checked_at=? WHERE block_id=?",
                    (r["date"], r["total"], ts, b["block_id"]))
        prev_date = b.get("gy_date") or b["block_date"]
        prev_total = b.get("gy_total") if b.get("gy_total") is not None else b["total"]
        if r["date"] != prev_date:
            notes.append(f"{no} {b['client']}: 거래일 {prev_date} → {r['date']}")
        if r["total"] != prev_total:
            notes.append(f"{no} {b['client']}: 합계 {prev_total:,} → {r['total']:,}")
    con.commit()
    return notes


def move_uploaded(con: sqlite3.Connection, path: Path, outbox: Path) -> Path:
    dest_dir = outbox / "uploaded"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / path.name
    shutil.move(str(path), str(dest))
    con.execute("UPDATE issue_files SET path=? WHERE file_name=?", (str(dest), path.name))
    con.commit()
    return dest


# ---------------------------------------------------------------- 인쇄
def blocks_by_numbers(con: sqlite3.Connection, nos: list[str]) -> dict[str, dict]:
    """명세표번호 → 묶음 {no, block_id, file_name, sheet, tab, client, block_date, total, row_ids, printed_at}.
    우리가 올린 것만 (DB에 없는 번호는 빠짐)."""
    require_upload_columns(con)
    out = {}
    for no in nos:
        r = con.execute("SELECT block_id, file_name, sheet, tab, client, block_date, COALESCE(supply,0)+COALESCE(tax,0),"
                        " row_ids, printed_at FROM issue_file_blocks WHERE statement_no=? AND removed_at IS NULL"
                        " ORDER BY rowid DESC LIMIT 1", (str(no),)).fetchone()
        if r:
            out[str(no)] = {"no": str(no), "block_id": r[0], "file_name": r[1], "sheet": r[2], "tab": r[3],
                            "client": r[4], "block_date": r[5], "total": int(r[6] or 0),
                            "row_ids": json.loads(r[7] or "[]"), "printed_at": r[8]}
    return out


def unprinted_numbers(con: sqlite3.Connection, since: str | None = None) -> list[str]:
    """우리가 올린(명세표번호 있는) 것 중 아직 인쇄 기록이 없는 번호 (since=YYYY-MM-DD 이후 업로드)."""
    require_upload_columns(con)
    sql = ("SELECT b.statement_no FROM issue_file_blocks b JOIN issue_files f ON f.file_name=b.file_name"
           " WHERE b.statement_no IS NOT NULL AND b.removed_at IS NULL AND b.printed_at IS NULL")
    args: tuple = ()
    if since:
        sql += " AND COALESCE(f.uploaded_at, f.created_at) >= ?"
        args = (since,)
    return [r[0] for r in con.execute(sql + " ORDER BY b.rowid", args)]


def record_printed(con: sqlite3.Connection, nos: list[str], now: str | None = None) -> list[str]:
    """인쇄 확인된 번호: issue_file_blocks.printed_at, 묶음 행 상태 명세표발행완료(AI) → 명세표인쇄완료(AI),
    파일의 명세표가 다 인쇄됐으면 issue_files.printed_at. (commit 포함) → 상태를 바꾼 row_id 목록."""
    from watcher import ST_ISSUED, ST_PRINTED
    ts = now or datetime.now().isoformat(timespec="seconds")
    require_upload_columns(con)
    changed, files = [], set()
    for no, b in blocks_by_numbers(con, nos).items():
        con.execute("UPDATE issue_file_blocks SET printed_at=COALESCE(printed_at, ?) WHERE block_id=?", (ts, b["block_id"]))
        files.add(b["file_name"])
        for rid in b["row_ids"]:
            cur = con.execute("UPDATE rows SET status=? WHERE row_id=? AND status=?", (ST_PRINTED, rid, ST_ISSUED))
            if cur.rowcount:
                changed.append(rid)
    for f in files:
        left = con.execute("SELECT COUNT(*) FROM issue_file_blocks WHERE file_name=? AND removed_at IS NULL"
                           " AND statement_no IS NOT NULL AND printed_at IS NULL", (f,)).fetchone()[0]
        if not left:
            con.execute("UPDATE issue_files SET printed_at=COALESCE(printed_at, ?) WHERE file_name=?", (ts, f))
    con.commit()
    return changed


def record_print_colored(con: sqlite3.Connection, nos: list[str], now: str | None = None) -> None:
    """인쇄 뒤 색(초록)이 확인된 번호: issue_file_blocks.print_color_at (commit 포함)."""
    if not nos:
        return
    ts = now or datetime.now().isoformat(timespec="seconds")
    require_upload_columns(con)
    for no in nos:
        con.execute("UPDATE issue_file_blocks SET print_color_at=COALESCE(print_color_at, ?)"
                    " WHERE statement_no=? AND removed_at IS NULL", (ts, str(no)))
    con.commit()


def color_retry_numbers(con: sqlite3.Connection, since: str) -> list[str]:
    """인쇄는 됐는데(printed_at) 색이 아직 아닌(print_color_at 없음) 번호 — printed_at >= since 인 것만 (최대 하루 재시도)."""
    require_upload_columns(con)
    return [r[0] for r in con.execute(
        "SELECT statement_no FROM issue_file_blocks WHERE statement_no IS NOT NULL AND removed_at IS NULL"
        " AND printed_at IS NOT NULL AND printed_at >= ? AND print_color_at IS NULL ORDER BY rowid", (since,))]


def unprinted_among(con: sqlite3.Connection, nos: list[str]) -> list[str]:
    """nos 중 아직 인쇄 기록(printed_at)이 없는 번호 (순서 유지)."""
    b = blocks_by_numbers(con, nos)
    return [n for n in nos if n in b and not b[n]["printed_at"]]
