"""테스트 공통: 미업로드 인계 폴더를 임시 폴더로 — 테스트가 실제 드롭박스(config issue.handoff_dir)에 쓰지 않게."""
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _handoff_tmp(tmp_path, monkeypatch):
    from issuer import handoff
    safe = tmp_path / "Dropbox" / "00_AGENT"
    monkeypatch.setattr(handoff, "DEFAULT_DIR", str(safe))
    orig = handoff.handoff_dir

    def guarded(cfg):
        d = orig(cfg)
        if d is None:
            return None
        # 테스트가 정한 임시 경로(또는 DEFAULT_DIR 바꾼 값)만 허용, 그 밖(실제 sheets.yaml 경로)은 임시로
        allowed = (Path(tmp_path).resolve(), Path(handoff.DEFAULT_DIR).resolve().parent)
        r = d.resolve()
        return d if any(r == a or a in r.parents for a in allowed) else safe
    monkeypatch.setattr(handoff, "handoff_dir", guarded)


@pytest.fixture(autouse=True)
def _crash_log_tmp(tmp_path, monkeypatch):
    """크롬 탭 크래시 횟수 파일을 임시로 — 테스트가 실제 data/chrome_crashes.json 을 읽거나 쓰지 않게."""
    from gyeongri import web
    monkeypatch.setattr(web, "CRASH_LOG", tmp_path / "chrome_crashes.json")


@pytest.fixture(autouse=True)
def _gyeongri_lock_tmp(tmp_path, monkeypatch):
    """경리나라 사용 잠금 파일을 임시로 — 테스트가 실제 data/gyeongri.lock 을 잡거나 지우지 않게."""
    from gyeongri import lock
    monkeypatch.setattr(lock, "LOCK_PATH", tmp_path / "gyeongri.lock")
