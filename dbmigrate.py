"""DB 스키마 마이그레이션 전 자동 백업.

스키마를 바꾸는 곳(watcher·feedback·notifier·gyeongri.record·pricer 의 ensure 함수)은 바꾸기 전에
before_migration(con, 스키마 스크립트, {표: {칸: 타입}}, 사유) 을 부른다. 만들 표나 더할 칸이 실제로 있을 때만:
  data/backups/<DB이름>_<YYYYmmdd_HHMMSS>_<사유>.db  (sqlite backup API — 다른 연결이 열려 있어도 일관된 사본)
를 만든 뒤 진행한다. 백업은 BACKUP_KEEP(30)개 넘으면 오래된 것부터 지운다.
- 메모리 DB(테스트)·표가 하나도 없는 새 DB는 백업하지 않는다(지킬 데이터 없음).
- 한 프로세스에서 같은 DB를 DEDUPE_SEC(10분) 안에 또 바꾸면 백업은 한 번 (시작할 때 여러 모듈이 잇달아 바꾸는 경우).
"""
from __future__ import annotations

import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from loguru import logger

BACKUP_KEEP = 30
DEDUPE_SEC = 600
_recent: dict[str, float] = {}   # DB 파일 → 마지막 백업 시각 (time.monotonic)

_CREATE_RE = re.compile(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_]\w*)", re.I)


def db_file(con: sqlite3.Connection) -> Path | None:
    """연결의 main DB 파일 경로 (메모리·임시면 None)."""
    for _seq, name, path in con.execute("PRAGMA database_list"):
        if name == "main":
            return Path(path) if path else None
    return None


def _tables(con) -> set[str]:
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def pending(con: sqlite3.Connection, script: str | None = None, columns: dict[str, dict] | None = None) -> list[str]:
    """이번에 바뀔 것: 새로 만들 표 '+표', 더할 칸 '표.칸'. 비면 바꿀 것 없음."""
    have = _tables(con)
    out = [f"+{t}" for t in _CREATE_RE.findall(script or "") if t not in have]
    for table, cols in (columns or {}).items():
        if table not in have:
            continue  # 표째 새로 만들어지면 칸도 같이 생김 (위 '+표'에 포함되거나 스크립트 밖)
        exist = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        out += [f"{table}.{c}" for c in cols if c not in exist]
    return out


def _safe(reason: str) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣_.+-]+", "_", reason).strip("_")[:60] or "migration"


def prune(folder: Path, stem: str, keep: int = BACKUP_KEEP) -> list[Path]:
    """<stem>_*.db 가 keep 개 넘으면 오래된 것(수정 시각)부터 지움. 지운 목록."""
    files = sorted(folder.glob(f"{stem}_*.db"), key=lambda p: (p.stat().st_mtime, p.name))
    gone = files[:-keep] if keep and len(files) > keep else []
    for p in gone:
        try:
            p.unlink()
        except OSError as e:
            logger.warning("오래된 DB 백업 삭제 실패 {}: {}", p, e)
    return gone


def backup(con: sqlite3.Connection, reason: str, keep: int = BACKUP_KEEP, now: datetime | None = None,
           folder: Path | None = None) -> Path | None:
    """지금 DB를 data/backups/<stem>_<시각>_<사유>.db 로 복사. 메모리 DB면 None."""
    src = db_file(con)
    if src is None:
        return None
    folder = folder or src.parent / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    ts = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    dest = folder / f"{src.stem}_{ts}_{_safe(reason)}.db"
    n = 2
    while dest.exists():
        dest = folder / f"{src.stem}_{ts}_{_safe(reason)}_{n}.db"
        n += 1
    out = sqlite3.connect(dest)
    try:
        con.backup(out)
    finally:
        out.close()
    gone = prune(folder, src.stem, keep)
    logger.info("DB 마이그레이션 전 백업: {}{}", dest, f" (오래된 백업 {len(gone)}개 삭제)" if gone else "")
    return dest


def before_migration(con: sqlite3.Connection, script: str | None = None, columns: dict[str, dict] | None = None,
                     reason: str = "") -> Path | None:
    """바뀔 게 있으면(그리고 지킬 데이터가 있으면) 백업. 백업 경로 또는 None. 실패하면 예외 — 백업 없이 바꾸지 않는다."""
    changes = pending(con, script, columns)
    if not changes:
        return None
    src = db_file(con)
    if src is None or not _tables(con):
        return None
    key = str(src.resolve())
    last = _recent.get(key)
    if last is not None and time.monotonic() - last < DEDUPE_SEC:
        return None
    why = reason or changes[0]
    if len(changes) > 1 and not reason:
        why += f"+{len(changes) - 1}"
    path = backup(con, why)
    _recent[key] = time.monotonic()
    logger.info("DB 마이그레이션: {}", ", ".join(changes))
    return path


def reset() -> None:
    _recent.clear()
