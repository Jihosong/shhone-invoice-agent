"""미업로드 인계 폴더 (config issue.handoff_dir, 기본 C:\\Users\\ss243\\Dropbox\\SHHONE_LAB\\00_AGENT).

NUC에는 키보드·마우스가 없으므로 자동 업로드가 실패 확정(재시도까지 끝난 뒤)된 파일을 드롭박스로 넘겨
사람이 메인 PC에서 올린다.
- 실패 확정: outbox 파일을 <handoff_dir>\\미업로드\\YYYYMMDD_HHMM_<거래처[ 외N]>_<합계>.xls 로 복사(원본은 outbox 유지),
  issue_files.handoff_* 기록, 실패 문자 끝에 " → 드롭박스 00_AGENT\\미업로드".
- <handoff_dir>\\미업로드\\_목록.txt: 남은 파일·거래처·금액·실패 사유·시각 — 바뀔 때마다 다시 씀.
- 처리됨(발행기 바퀴마다 확인): 업로드 성공(자동 재시도·gyeongri upload) · outbox archive('사람 업로드') ·
  시트 작성자 AI 마감(issued_at) · 사람 작성자(human_flag_at/ack) · 묶음 뺌(removed_at) → 사본을 <handoff_dir>\\처리완료\\ 로.
- 폴더가 없으면 만들고, 드롭박스가 꺼져 있거나 못 쓰면 경고 로그만 (에이전트는 멈추지 않음).
- 시작 때 1회: outbox에 남은 실패 파일(아직 인계 안 한 것)을 인계.
issue.handoff_dir: "" / false 면 끔.
"""
from __future__ import annotations

import re
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path

from loguru import logger

DEFAULT_DIR = r"C:\Users\ss243\Dropbox\SHHONE_LAB\00_AGENT"
PENDING_DIR = "미업로드"
DONE_DIR = "처리완료"
LIST_NAME = "_목록.txt"
GIVEN_UP_STATES = ("실패", "불명", "중복 의심", "보류")   # 자동 업로드가 손을 뗀 상태 (재시도 대기 제외)
_BAD = re.compile(r'[\\/:*?"<>|\s]+')


def handoff_dir(cfg: dict) -> Path | None:
    v = (cfg.get("issue") or {}).get("handoff_dir", DEFAULT_DIR)
    if v is None:
        v = DEFAULT_DIR
    if v is False or not str(v).strip():
        return None
    return Path(str(v).strip())


def sms_suffix(cfg: dict) -> str:
    d = handoff_dir(cfg)
    return f" → 드롭박스 {d.name}\\{PENDING_DIR}" if d else ""


def _now(now: datetime | None) -> str:
    return (now or datetime.now()).isoformat(timespec="seconds")


def _safe(text: str) -> str:
    return _BAD.sub("_", str(text or "")).strip("_.") or "거래처"


def file_info(con: sqlite3.Connection, file_name: str) -> dict | None:
    row = con.execute("SELECT file_name, path, total, created_at FROM issue_files WHERE file_name=?",
                      (file_name,)).fetchone()
    if not row:
        return None
    clients = [c for (c,) in con.execute("SELECT client FROM issue_file_blocks WHERE file_name=? AND removed_at IS NULL"
                                         " ORDER BY rowid", (file_name,))]
    first = clients[0] if clients else ""
    label = first + (f" 외{len(clients) - 1}" if len(clients) > 1 else "")
    return {"file_name": row[0], "path": row[1], "total": int(row[2] or 0), "created_at": row[3] or "",
            "clients": clients, "label": label}


def handoff_name(info: dict) -> str:
    """'20261130_1246_원창진공주식회사_55,000.xls' (여러 장이면 '첫거래처_외2'). 앞부분 = outbox 파일 이름(시각)."""
    stem = Path(info["file_name"]).stem
    return f"{stem}_{_safe(info['label'])}_{info['total']:,}.xls"


def send(con: sqlite3.Connection, cfg: dict, file_name: str, reason: str, now: datetime | None = None) -> bool:
    """실패 확정 파일 하나를 미업로드 폴더로 복사·기록·목록 갱신. 못 하면 경고만 → False."""
    d = handoff_dir(cfg)
    if d is None:
        return False
    info = file_info(con, file_name)
    if info is None:
        return False
    src = Path(info["path"] or "")
    if not src.is_file():
        logger.warning("미업로드 인계: {} outbox 파일 없음 ({}) — 건너뜀", file_name, src)
        return False
    name = handoff_name(info)
    try:
        dest_dir = d / PENDING_DIR
        dest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest_dir / name)
    except OSError as e:
        logger.warning("미업로드 인계 실패 {} → {}: {} (드롭박스 폴더 확인 — 에이전트는 계속)", file_name, d, e)
        return False
    con.execute("UPDATE issue_files SET handoff_name=?, handoff_at=?, handoff_reason=?, handoff_done_at=NULL"
                " WHERE file_name=?", (name, _now(now), reason, file_name))
    con.commit()
    logger.info("미업로드 인계: {} → {}", file_name, dest_dir / name)
    write_list(con, cfg, now)
    return True


def pending(con: sqlite3.Connection) -> list[tuple]:
    """인계했고 아직 처리 안 된 파일: (file_name, handoff_name, handoff_at, handoff_reason, total)."""
    try:
        return con.execute("SELECT file_name, handoff_name, handoff_at, handoff_reason, total FROM issue_files"
                           " WHERE handoff_at IS NOT NULL AND handoff_done_at IS NULL ORDER BY handoff_at").fetchall()
    except sqlite3.OperationalError:   # 칸 없음 (마이그레이션 전 DB)
        return []


def count_pending(con: sqlite3.Connection | None) -> int:
    return len(pending(con)) if con is not None else 0


def resolved(con: sqlite3.Connection, file_name: str) -> str:
    """처리됐으면 이유('' = 아직). 업로드 성공·사람 업로드 정리·묶음마다 마감/사람 작성자/뺌."""
    st, up = con.execute("SELECT auto_status, uploaded_at FROM issue_files WHERE file_name=?", (file_name,)).fetchone() \
        or (None, None)
    if st == "성공" or up:
        return "업로드 성공"
    if st == "사람 업로드":
        return "outbox archive"
    blocks = con.execute("SELECT issued_at, removed_at, human_flag_at, human_ack_at FROM issue_file_blocks"
                         " WHERE file_name=?", (file_name,)).fetchall()
    if blocks and all(any(v for v in b) for b in blocks):
        return "시트 마감"
    return ""


def write_list(con: sqlite3.Connection, cfg: dict, now: datetime | None = None) -> bool:
    """<handoff_dir>\\미업로드\\_목록.txt 다시 쓰기. 실패하면 경고만."""
    d = handoff_dir(cfg)
    if d is None:
        return False
    rows = pending(con)
    stamp = (now or datetime.now()).strftime("%Y-%m-%d %H:%M")
    lines = [f"미업로드 {len(rows)}건 (갱신 {stamp})" if rows else f"미업로드 없음 (갱신 {stamp})", ""]
    for fn, name, at, reason, total in rows:
        info = file_info(con, fn) or {"label": "", "total": total or 0}
        when = (at or "").replace("T", " ")[:16]
        lines.append(f"- {name}")
        lines.append(f"    거래처 {info['label']} · 합계 {int(info['total']):,}원 · 실패 {reason or '-'} · {when}")
    if rows:
        lines += ["", "경리나라 엑셀일괄등록으로 올린 뒤 시트 작성자를 AI(또는 본인)로 마감하면 '처리완료'로 자동 이동합니다.",
                  "'중복 의심'은 경리나라에 이미 있는지 먼저 확인하세요."]
    try:
        p = d / PENDING_DIR
        p.mkdir(parents=True, exist_ok=True)
        tmp = p / (LIST_NAME + ".tmp")
        tmp.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8-sig")   # 메모장에서 바로 읽히게
        tmp.replace(p / LIST_NAME)
        return True
    except OSError as e:
        logger.warning("미업로드 목록 쓰기 실패 {}: {} (에이전트는 계속)", d, e)
        return False


def reconcile(con: sqlite3.Connection, cfg: dict, now: datetime | None = None) -> list[str]:
    """처리된 인계 파일 → 처리완료 폴더로 옮기고 기록·목록 갱신. → 처리된 파일 이름들."""
    d = handoff_dir(cfg)
    if d is None:
        return []
    done = []
    for fn, name, _at, _reason, _total in pending(con):
        why = resolved(con, fn)
        if not why:
            continue
        src = d / PENDING_DIR / (name or "")
        try:
            if name and src.exists():
                (d / DONE_DIR).mkdir(parents=True, exist_ok=True)
                dest = d / DONE_DIR / name
                if dest.exists():
                    dest.unlink()
                src.replace(dest)
        except OSError as e:
            logger.warning("미업로드 인계 사본 옮기기 실패 {}: {} — 다음 바퀴에 다시", src, e)
            continue
        con.execute("UPDATE issue_files SET handoff_done_at=? WHERE file_name=?", (_now(now), fn))
        con.commit()
        logger.info("미업로드 인계 처리완료: {} ({})", name, why)
        done.append(fn)
    if done:
        write_list(con, cfg, now)
    return done


def sweep(con: sqlite3.Connection, cfg: dict, outbox: Path, now: datetime | None = None) -> list[str]:
    """시작 때 1회: outbox에 남아 있는 실패 파일 중 아직 인계 안 했고 처리도 안 된 것을 인계."""
    if handoff_dir(cfg) is None:
        return []
    try:
        rows = con.execute(f"SELECT file_name, path, auto_step FROM issue_files WHERE handoff_at IS NULL AND auto_status IN"
                           f" ({','.join('?' * len(GIVEN_UP_STATES))})", GIVEN_UP_STATES).fetchall()
    except sqlite3.OperationalError:
        return []
    out = []
    for fn, path, step in rows:
        p = Path(path or "")
        if p.parent.resolve() != Path(outbox).resolve() or not p.is_file() or resolved(con, fn):
            continue
        if send(con, cfg, fn, step or "실패", now):
            out.append(fn)
    if out:
        logger.info("미업로드 인계: 시작 때 outbox에 남은 실패 파일 {}개 인계", len(out))
    return out
