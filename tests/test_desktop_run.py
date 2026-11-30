"""scripts\desktop_run.bat → desktop_run.py: SSH에서 데스크톱 세션 일회성 예약 작업(/IT)으로 agent.py 실행."""
import json
import sys
from datetime import datetime

import desktop_run as dr


def test_create_args_interactive_once():
    a = dr.create_args("T", "cmd", now=datetime(2026, 11, 30, 9, 59))
    assert a[:3] == ["/Create", "/TN", "T"] and "/IT" in a and a[a.index("/SC") + 1] == "ONCE"
    assert a[a.index("/ST") + 1] == "10:00"


def test_task_command_short_enough(tmp_path):
    tr = dr.task_command(sys.executable, dr.JOBS / "20261130_095900_12345")
    assert len(tr) < 261 and " exec " in tr


def test_run_remote_streams_output_and_rc(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(dr, "JOBS", tmp_path)

    def fake(*a):
        calls.append(a[0])
        if a[0] == "/Run":   # 예약 작업이 돈 것처럼: 출력·종료 코드
            job = next(tmp_path.iterdir())
            assert json.loads((job / "args.json").read_text(encoding="utf-8")) == ["gyeongri", "status", "한글"]
            (job / "out.txt").write_bytes("로그인 완료\n".encode("utf-8"))
            (job / "rc.txt").write_text("3", encoding="utf-8")
        return 0, ""
    monkeypatch.setattr(dr, "_schtasks", fake)
    out = []
    assert dr.run_remote(["gyeongri", "status", "한글"], timeout=5, poll=0.01, write=out.append) == 3
    assert "로그인 완료\n" in out and calls == ["/Create", "/Run", "/Delete"]   # 끝나면 작업 지움


def test_create_failure_returns_1(tmp_path, monkeypatch):
    monkeypatch.setattr(dr, "JOBS", tmp_path)
    monkeypatch.setattr(dr, "_schtasks", lambda *a: (1, "액세스 거부"))
    out = []
    assert dr.run_remote(["x"], timeout=1, write=out.append) == 1 and "만들기 실패" in out[0]


def test_hint_mentions_bat():
    assert "desktop_run.bat gyeongri print-pending" in dr.hint("gyeongri print-pending")
