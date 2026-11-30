"""멈춤 3건 재현·회귀 (logs/hang_20261130_095035.txt).

사람 단가 확정 → pricer.learn_sheet_row → sheet_lines.add_sheet_lines → feedback.ensure_columns →
dbmigrate.before_migration → backup → con.backup() 이 같은 연결의 쓰기 트랜잭션 잠금을 무한 대기
(백업 파일 0바이트). 고친 뒤:
- 런타임 경로는 마이그레이션·백업 없이 확인만 (모자라면 SchemaNotReady, 즉시)
- 마이그레이션은 시작 때 schema.migrate 한 번
- backup 은 열린 트랜잭션 먼저 commit → 별도 읽기 전용 연결, 잠금 10초(BACKUP_TIMEOUT_SEC) 넘으면 건너뜀
"""
import sqlite3
import threading
import time
from datetime import date

import pytest

import dbmigrate
import schema
import sheet_lines
from issuer.excel_upload import Line

LINES = [Line("시린더호닝", "Ø50 +0~+0.05 / 300", 2, 40000)]


@pytest.fixture(autouse=True)
def _fresh():
    dbmigrate.reset()
    schema.reset()
    yield
    dbmigrate.reset()
    schema.reset()


def _seed(path):
    """지킬 데이터가 있는 파일 DB (백업 대상이 되게)."""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE keep(x)")
    con.execute("INSERT INTO keep VALUES(1)")
    con.commit()
    return con


def _in_thread(fn, limit=5.0):
    """fn 을 limit 초 안에 끝내는지. → (끝났나, 결과 또는 예외, 걸린 초)."""
    box = {}

    def run():
        try:
            box["v"] = fn()
        except BaseException as e:  # noqa: BLE001
            box["v"] = e

    t0 = time.monotonic()
    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(limit)
    return not th.is_alive(), box.get("v"), time.monotonic() - t0


def _write_tx(con):
    con.execute("INSERT INTO keep VALUES(2)")   # 파이썬 sqlite3: 커밋 전까지 쓰기 트랜잭션 열림
    assert con.in_transaction


# ---------------------------------------------------------------- 원래 멈춤 재현 (고치기 전 동작)
def test_raw_sqlite_backup_in_write_tx_hangs(tmp_path):
    """근본 원인 확인: 같은 연결이 쓰기 트랜잭션 중이면 con.backup 은 끝나지 않는다 (0바이트)."""
    src = _seed(tmp_path / "agent.db")
    src.close()
    con = sqlite3.connect(tmp_path / "agent.db", check_same_thread=False)
    _write_tx(con)
    out = sqlite3.connect(tmp_path / "b.db", check_same_thread=False)
    done, _, _ = _in_thread(lambda: con.backup(out), limit=1.5)
    assert not done                                   # 무한 대기 — 이게 멈춤 3건
    assert (tmp_path / "b.db").stat().st_size == 0


# ---------------------------------------------------------------- 런타임: 쓰기 트랜잭션 중 add_sheet_lines
def test_add_sheet_lines_in_write_tx_finishes_within_5s(tmp_path):
    con = _seed(tmp_path / "agent.db")
    con.close()
    con = sqlite3.connect(tmp_path / "agent.db", check_same_thread=False)
    schema.migrate(con)                               # 시작 때 (백업 1개)
    n_backups = len(list((tmp_path / "backups").glob("*.db")))
    _write_tx(con)
    done, res, sec = _in_thread(lambda: sheet_lines.add_sheet_lines(con, "R1", "가사", "123-45-67890",
                                                                    date(2026, 11, 30), LINES, note="시트 확정"))
    assert done and sec < 5, f"add_sheet_lines 멈춤 ({sec:.1f}s)"
    assert res == 1
    assert con.in_transaction                         # 호출자 트랜잭션을 몰래 commit 하지 않음
    assert len(list((tmp_path / "backups").glob("*.db"))) == n_backups   # 런타임 백업 없음


def test_add_sheet_lines_on_unmigrated_db_raises_fast_not_hangs(tmp_path):
    """옛 DB(lines.unmatched 없음 — F 배포 직후 상황) + 쓰기 트랜잭션 → 즉시 명확한 예외, 백업·변경 없음."""
    con = _seed(tmp_path / "agent.db")
    schema.migrate(con)
    con.execute("ALTER TABLE lines DROP COLUMN unmatched")
    con.commit()
    con.close()
    schema.reset()
    con = sqlite3.connect(tmp_path / "agent.db", check_same_thread=False)
    _write_tx(con)
    before = set((tmp_path / "backups").glob("*.db")) if (tmp_path / "backups").exists() else set()
    done, res, sec = _in_thread(lambda: sheet_lines.add_sheet_lines(con, "R1", "가사", "", date(2026, 11, 30), LINES))
    assert done and sec < 5
    assert isinstance(res, dbmigrate.SchemaNotReady) and "lines.unmatched" in str(res)
    after = set((tmp_path / "backups").glob("*.db")) if (tmp_path / "backups").exists() else set()
    assert after == before


# ---------------------------------------------------------------- backup 자체 안전장치
def test_backup_with_open_write_tx_commits_then_copies(tmp_path):
    con = _seed(tmp_path / "agent.db")
    con.close()
    con = sqlite3.connect(tmp_path / "agent.db", check_same_thread=False)
    _write_tx(con)
    done, path, sec = _in_thread(lambda: dbmigrate.before_migration(con, "CREATE TABLE IF NOT EXISTS z(x)"))
    assert done and sec < 5
    assert path is not None and path.stat().st_size > 0
    assert sqlite3.connect(path).execute("SELECT COUNT(*) FROM keep").fetchone()[0] == 2   # commit 된 뒤 사본


def test_backup_lock_timeout_skips_with_warning(tmp_path, monkeypatch):
    """다른 연결이 배타 잠금을 쥐고 안 놓으면: 제한 시간 뒤 백업 건너뜀(None) + WARNING, 0바이트 파일 안 남김."""
    from loguru import logger
    con = _seed(tmp_path / "agent.db")
    hog = sqlite3.connect(tmp_path / "agent.db", isolation_level=None)
    hog.execute("BEGIN EXCLUSIVE")
    monkeypatch.setattr(dbmigrate, "BACKUP_TIMEOUT_SEC", 0.5)
    msgs = []
    sink = logger.add(lambda m: msgs.append(m.record), level="WARNING")
    try:
        t0 = time.monotonic()
        assert dbmigrate.backup(con, "t") is None
        assert time.monotonic() - t0 < 3
    finally:
        logger.remove(sink)
        hog.execute("ROLLBACK")
    assert any("백업 건너뜀" in r["message"] for r in msgs)
    assert list((tmp_path / "backups").glob("*.db")) == []
    # 마이그레이션은 백업 없이 계속 — 다음 시작 때 같은 중복 방지에 막히지 않음
    assert dbmigrate.before_migration(con, "CREATE TABLE IF NOT EXISTS z(x)") is not None


# ---------------------------------------------------------------- 시작 때 1회만
def test_migration_runs_once_per_process(tmp_path, monkeypatch):
    _seed(tmp_path / "agent.db").close()
    calls = []
    real = dbmigrate.before_migration
    monkeypatch.setattr(dbmigrate, "before_migration", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    assert schema.migrate_path(tmp_path / "agent.db") is True        # agent.main 진입
    n = len(calls)
    assert n > 0
    con = sqlite3.connect(tmp_path / "agent.db")
    assert schema.migrate(con) is False                               # Watcher.__init__ — 이미 함
    assert schema.migrate_path(tmp_path / "agent.db") is False
    _write_tx(con)
    for i in range(5):                                                # 사람 단가 확정 → 즉시 학습 반복
        sheet_lines.add_sheet_lines(con, f"R{i}", "가사", "", date(2026, 11, 30), LINES)
    sheet_lines.mark_unmatched(con, today=date(2026, 11, 30))
    assert len(calls) == n                                            # 런타임 경로는 before_migration 안 부름
    backups = list((tmp_path / "backups").glob("*.db"))
    assert len(backups) == 1 and backups[0].stat().st_size > 0        # 시작 때 백업 한 번


def test_agent_main_migrates_before_command(tmp_path, monkeypatch):
    import sys

    import agent
    from config.settings import settings
    monkeypatch.setattr(settings, "DB_PATH", str(tmp_path / "agent.db"))
    seen = []
    monkeypatch.setattr(agent, "cmd_notify_log",
                        lambda args: seen.append({r[0] for r in sqlite3.connect(tmp_path / "agent.db")
                                                  .execute("SELECT name FROM sqlite_master WHERE type='table'")}))
    monkeypatch.setattr(sys, "argv", ["agent.py", "notify", "log"])
    agent.main()
    assert seen and {"rows", "lines", "job_quotes", "notify_queue", "issue_files"} <= seen[0]
