"""테스트 격리: 운영 파일 경로가 임시로 바뀌어 있고, data/·logs/ 쓰기 안전망이 동작."""
from pathlib import Path

import desktop_run
import hangwatch
import ops
from gyeongri import lock, web
from tests import conftest

ROOT = Path(__file__).resolve().parent.parent


def test_ops_paths_not_in_repo():
    for p in (ops.LOCK_PATH, ops.STOP_PATH, ops.RESTARTS_PATH, ops.HEARTBEAT_PATH, hangwatch.LOG_DIR,
              desktop_run.JOBS, lock.LOCK_PATH, web.CRASH_LOG):
        assert ROOT not in Path(p).resolve().parents, p


def test_heartbeat_and_dump_go_to_tmp():
    ops.write_heartbeat(3)
    assert ops.HEARTBEAT_PATH.exists()
    assert hangwatch.dump_stacks(reason="시험").parent == hangwatch.LOG_DIR


def test_guard_flags_repo_writes_only():
    conftest._audit("open", (str(ROOT / "data" / "heartbeat.json"), "r", 0))
    assert conftest._hits == []
    conftest._audit("open", (str(ROOT / "data" / "heartbeat.json"), "w", 0))
    conftest._audit("os.remove", (str(ROOT / "logs" / "hang_backstop.txt"), -1))
    assert len(conftest._hits) == 2
    conftest._hits.clear()
