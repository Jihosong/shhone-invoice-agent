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
                       "auto_at": "TEXT"}
UPLOAD_BLOCK_COLUMNS = {"statement_no": "TEXT"}
SKIP_STATES = ("", None, "제외-월말일괄")


def ensure_upload_columns(con: sqlite3.Connection) -> None:
    import watcher
    watcher.ensure_columns(con)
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
    ensure_upload_columns(con)
    con.execute("UPDATE issue_files SET uploaded_at=?, statement_nos=? WHERE file_name=?",
                (ts, json.dumps([b["no"] for b in assigned]), file_name))
    for b in assigned:
        con.execute("UPDATE issue_file_blocks SET statement_no=?, issued_at=COALESCE(issued_at, ?) WHERE block_id=?",
                    (b["no"], ts, b["block_id"]))
        for i, rid in enumerate(b["row_ids"]):
            st = con.execute("SELECT status FROM rows WHERE row_id=?", (rid,)).fetchone()
            if st is None or st[0] in SKIP_STATES:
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
    ensure_upload_columns(con)
    con.execute("UPDATE issue_files SET auto_status=?, auto_step=?, auto_at=? WHERE file_name=?",
                (status, step, now or datetime.now().isoformat(timespec="seconds"), file_name))
    con.commit()


def write_sheets(con: sqlite3.Connection, cfg: dict, assigned: list[dict], ai: str = "AI", gc=None,
                 wss: dict | None = None) -> dict[str, list]:
    """시트 쓰기: 묶음 행 상태·명세표번호, 첫 행 작성자 — SheetWriter(flush: 쓰기 직전 다시 읽고 row_id로 옮겨 씀).
    wss={시트키: 워크시트} 를 주면 그걸 쓰고(에이전트 바퀴의 스냅숏), 없으면 서비스 계정으로 연다.
    → {'시트/탭': [(셀 A1, 값), …]} (실제 쓴 셀). 읽은 뒤 행이 삭제·이동·수정돼 못 쓴 것은 빠짐(로그)."""
    from watcher import ST_ISSUED, SheetWriter
    if gc is None and not wss:
        import gspread
        gc = gspread.service_account(filename=cfg["common"]["credentials_file"])
    out: dict[str, int] = {}
    by_sheet: dict[tuple, list[dict]] = {}
    for b in assigned:
        by_sheet.setdefault((b["sheet"], b["tab"]), []).append(b)
    for (key, tab), blocks in by_sheet.items():
        scfg = cfg["sheets"][key]
        cols = scfg["columns"]
        if "statement_no" not in cols:
            logger.warning("sheet={} statement_no 열 설정 없음 — 명세표번호 안 씀", key)
        writer = SheetWriter(cols, scfg["data_start_row"], scfg["hash_columns"], label=key)
        gid = None
        for b in blocks:
            for i, rid in enumerate(b["row_ids"]):
                r = con.execute("SELECT row_number, status, tab_gid FROM rows WHERE row_id=?", (rid,)).fetchone()
                if r is None:
                    continue
                rownum, _status, gid = r[0], r[1], r[2] or gid
                writer.add(rownum, "status", ST_ISSUED, [], row_id=rid)
                if "statement_no" in cols:
                    writer.add(rownum, "statement_no", b["no"], [], row_id=rid)
                if i == 0:
                    writer.add(rownum, "author", ai, [], row_id=rid)
        ws = (wss or {}).get(key)
        if ws is None or getattr(ws, "title", tab) != tab:
            if gc is None:
                import gspread
                gc = gspread.service_account(filename=cfg["common"]["credentials_file"])
            sh = gc.open_by_key(scfg["spreadsheet_id"])
            ws = sh.get_worksheet_by_id(int(gid)) if gid else sh.worksheet(tab)
        n = writer.flush(ws)
        if n < len(writer.items):
            logger.warning("sheet={} 쓰기 {}건 중 {}건만 (나머지는 행 삭제·이동·수정으로 보류)", key, len(writer.items), n)
        out[f"{key}/{getattr(ws, 'title', tab)}"] = [(u["range"], u["values"][0][0]) for u in writer.last_updates]
    return out


def move_uploaded(con: sqlite3.Connection, path: Path, outbox: Path) -> Path:
    dest_dir = outbox / "uploaded"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / path.name
    shutil.move(str(path), str(dest))
    con.execute("UPDATE issue_files SET path=? WHERE file_name=?", (str(dest), path.name))
    con.commit()
    return dest
