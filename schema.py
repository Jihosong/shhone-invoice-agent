"""DB 스키마 맞추기 — 프로세스 시작 때 한 번만.

migrate(con) 이 모든 모듈의 ensure_*(표·칸 추가, 바뀔 게 있으면 dbmigrate 백업)를 차례로 부르고 commit 한다.
부르는 곳: agent.main(모든 CLI 명령 진입, run 포함) · Watcher.__init__ · feedback.main(독립 실행).
같은 DB 파일은 프로세스당 한 번 (두 번째부터 즉시 반환). 메모리 DB(테스트)는 매번 (백업 없음, 빠름).

런타임 경로(sheet_lines.add_sheet_lines, gyeongri.record, pricer job_quotes, notifier …)는 마이그레이션하지 않고
dbmigrate.require 로 확인만 — 모자라면 dbmigrate.SchemaNotReady.
(2026-11-29~30 멈춤 3건: 사람 단가 확정 → 즉시 학습 → feedback.ensure_columns → 백업이 같은 연결의
 쓰기 트랜잭션 잠금을 무한 대기.)
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import dbmigrate

_done: set[str] = set()   # 이 프로세스에서 마이그레이션을 마친 DB 파일


def _key(con: sqlite3.Connection) -> str | None:
    f = dbmigrate.db_file(con)
    return str(f.resolve()) if f else None


def migrate(con: sqlite3.Connection) -> bool:
    """모든 표·칸을 맞추고 commit. 실제로 돌았으면 True, 이 프로세스에서 이미 했으면 False."""
    key = _key(con)
    if key is not None and key in _done:
        return False
    import feedback
    import notifier
    import pricer
    import stock
    import watcher
    from cert import store as cert_store
    from gyeongri import quotes_sync, record

    if con.in_transaction:
        con.commit()
    watcher.ensure_columns(con)
    feedback.ensure_columns(con)
    record.ensure_upload_columns(con)
    notifier.ensure_tables(con)
    pricer.ensure_job_quotes(con)
    stock.ensure_tables(con)
    quotes_sync.ensure_tables(con)
    cert_store.ensure_tables(con)
    con.commit()
    if key is not None:
        _done.add(key)
    return True


def migrate_path(path: str | Path) -> bool:
    """DB 파일을 열어 migrate 후 닫음 (CLI 진입용)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=10)
    try:
        return migrate(con)
    finally:
        con.close()


def reset() -> None:
    _done.clear()
