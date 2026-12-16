"""테스트 공통: 운영 파일·폴더를 임시로 — 테스트가 실제 드롭박스(config issue.handoff_dir)·data/·logs/ 에 쓰지 않게.

- 미업로드 인계 폴더, 크롬 크래시 기록, 경리나라 잠금, 실행 잠금·중지·재시작·heartbeat(ops), 감시견 로그(hangwatch),
  desktop_run 작업 폴더를 테스트마다 tmp_path 아래로.
- 안전망: 테스트 중 저장소 data/·logs/ 아래에 파일을 쓰거나(열기 w/a/x/+)·지우거나·옮기면 그 테스트를 실패시킨다.
"""
import os
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parent.parent
_GUARDED = tuple(str(_ROOT / d).lower() + os.sep for d in ("data", "logs"))
_WRITE_EVENTS = {"os.remove", "os.rename", "os.replace", "os.rmdir", "shutil.rmtree", "shutil.move"}
_CERT_REAL = os.sep + os.path.join("00_agent", "성적서") + os.sep   # 실제 드롭박스 성적서 폴더 (테스트 임시 폴더는 제외)
_hits: list[str] = []


def _audit(event, args):
    try:
        if event == "open":
            path, mode = args[0], args[1]
            if isinstance(mode, str):
                if not any(c in mode for c in "wax+"):
                    return
            elif isinstance(mode, int):
                if not mode & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND):
                    return
            else:
                return
        elif event in _WRITE_EVENTS:
            path = args[0]
        elif event == "sqlite3.connect":   # 운영 DB(data/agent.db)에 연결 — 문자 기록(sms_log) 등이 실제 DB로 감
            path = args[0]
            if not isinstance(path, (str, bytes, os.PathLike)) or str(path) == ":memory:":
                return
        else:
            return
        if isinstance(path, int):
            return
        ap = os.path.abspath(os.fsdecode(path)).lower()
        if ap.startswith(_GUARDED) or (_CERT_REAL in ap and "dropbox" in ap and "pytest" not in ap):
            _hits.append(f"{event} {ap}")
    except Exception:  # noqa: BLE001 — 감사 훅은 절대 예외를 내지 않음
        pass


sys.addaudithook(_audit)


@pytest.fixture(autouse=True)
def _no_ops_file_writes():
    _hits.clear()
    yield
    if _hits:
        found = sorted(set(_hits))
        _hits.clear()
        pytest.fail("테스트가 운영 파일(data/·logs/)을 건드림 — conftest 에서 임시 경로로: " + "; ".join(found[:5]))


@pytest.fixture
def ops_tmp(tmp_path_factory):
    """운영 파일용 임시 폴더 — 테스트의 tmp_path 와 따로 (tmp_path 안 파일 목록을 보는 테스트가 있어서)."""
    return tmp_path_factory.mktemp("ops")


@pytest.fixture(autouse=True)
def _ops_paths_tmp(ops_tmp, monkeypatch):
    """ops(실행 잠금·중지·재시작·heartbeat)·hangwatch(무응답 스택·비상 정지)·desktop_run 작업 폴더를 임시로."""
    import desktop_run
    import hangwatch
    import ops
    run = ops_tmp
    for name in ("LOCK_PATH", "STOP_PATH", "RESTARTS_PATH", "HEARTBEAT_PATH"):
        monkeypatch.setattr(ops, name, run / getattr(ops, name).name)
    monkeypatch.setattr(hangwatch, "LOG_DIR", ops_tmp / "logs")
    monkeypatch.setattr(desktop_run, "JOBS", ops_tmp / "desktop_run")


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
def _cert_safe(ops_tmp, monkeypatch):
    """성적서: 실제 Claude API·로그·data/cert 를 안 씀 — 비전 클라이언트를 넣지 않은 테스트는 호출하는 순간 실패."""
    from cert import blanks, cli, vision

    def no_api(self):
        if self.client is None:
            raise AssertionError("테스트: 실제 Claude API 호출 금지 (가짜 client 를 넣을 것)")
        return self.client
    monkeypatch.setattr(vision.CertVision, "_client", no_api)
    monkeypatch.setattr(vision, "CALL_LOG", ops_tmp / "ai_calls.jsonl")
    monkeypatch.setattr(cli, "OUT", ops_tmp / "cert")
    orig = blanks.blank_dir

    def safe_dir(cfg):             # 실제 sheets.yaml 의 빈성적서 폴더 → 임시
        d = orig(cfg)
        return ops_tmp / "빈성적서" if d is not None and "pytest" not in str(d) else d
    monkeypatch.setattr(blanks, "blank_dir", safe_dir)


def pytest_configure(config):
    config.addinivalue_line("markers", "real_gyeongri_open: GyeongriWeb.open 자체를 (가짜 크롬으로) 시험하는 테스트")


@pytest.fixture(autouse=True)
def _no_real_gyeongri(request, monkeypatch):
    """테스트가 실제 크롬·경리나라를 열지 않게 — 진짜 GyeongriWeb.open 은 실패 (가짜 web 을 쓰는 테스트는 그대로).
    open 자체를 가짜 크롬으로 시험하는 테스트는 @pytest.mark.real_gyeongri_open."""
    from gyeongri import web

    if request.node.get_closest_marker("real_gyeongri_open"):
        return
    monkeypatch.setattr(web.GyeongriWeb, "open",
                        lambda self: web.StepResult(False, "테스트: 실제 경리나라 열기 금지", data={"step": "open"}))


@pytest.fixture(autouse=True)
def _crash_log_tmp(tmp_path, monkeypatch):
    """크롬 탭 크래시 횟수 파일을 임시로 — 테스트가 실제 data/chrome_crashes.json 을 읽거나 쓰지 않게."""
    from gyeongri import web
    monkeypatch.setattr(web, "CRASH_LOG", tmp_path / "chrome_crashes.json")


@pytest.fixture(autouse=True)
def _gyeongri_lock_tmp(ops_tmp, monkeypatch):
    """경리나라 사용 잠금 파일을 임시로 — 테스트가 실제 data/gyeongri.lock 을 잡거나 지우지 않게."""
    from gyeongri import lock
    monkeypatch.setattr(lock, "LOCK_PATH", ops_tmp / "gyeongri.lock")
