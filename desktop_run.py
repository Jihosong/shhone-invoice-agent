"""화면 없는 세션(SSH·세션 0)에서 `agent.py <인자…>`를 데스크톱 세션에서 실행 — scripts\\desktop_run.bat 이 부름.

크롬·인쇄처럼 화면이 필요한 명령(gyeongri …)은 SSH에서 바로 못 돌린다. 그래서:
1) data/desktop_run/<시각>_<pid>/ 에 인자(args.json)를 두고
2) 일회성 예약 작업(/IT = 로그온한 사용자의 데스크톱 세션에서만)을 만들어 바로 실행 (`python desktop_run.py exec <폴더>`)
3) 끝날 때까지 기다리며 출력(out.txt)을 그대로 보여 주고, 종료 코드(rc.txt)로 끝냄
4) 예약 작업 삭제. 이미 데스크톱 세션이면 그냥 그 자리에서 실행.

사용:  scripts\\desktop_run.bat gyeongri status
       python desktop_run.py [--timeout 초] -- gyeongri print-pending
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
JOBS = ROOT / "data" / "desktop_run"
TASK_PREFIX = "ShhoneDesktopRun"
DEFAULT_TIMEOUT = 30 * 60   # 초
HINT = "화면 필요 명령 — SSH에서는 scripts\\desktop_run.bat {cmd} 로 실행 (데스크톱 세션에 일회성 예약 작업으로 넘겨 실행)"


def hint(args: str = "<agent.py 인자…>") -> str:
    return HINT.format(cmd=args)


def task_command(python: str, job: Path) -> str:
    """예약 작업 /TR 값 (261자 제한 — 인자는 파일로)."""
    return f'"{python}" "{ROOT / "desktop_run.py"}" exec "{job}"'


def create_args(name: str, tr: str, now: datetime | None = None) -> list[str]:
    st = ((now or datetime.now()) + timedelta(minutes=1)).strftime("%H:%M")
    return ["/Create", "/TN", name, "/TR", tr, "/SC", "ONCE", "/ST", st, "/IT", "/F"]


def run_exec(job: Path) -> int:
    """예약 작업 안(데스크톱 세션): agent.py 를 실행해 출력 → out.txt, 종료 코드 → rc.txt."""
    args = json.loads((job / "args.json").read_text(encoding="utf-8"))
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    with open(job / "out.txt", "wb") as out:
        try:
            rc = subprocess.run([sys.executable, str(ROOT / "agent.py"), *args], cwd=str(ROOT), stdout=out,
                                stderr=subprocess.STDOUT, env=env).returncode
        except Exception as e:  # noqa: BLE001
            out.write(f"실행 실패: {type(e).__name__}: {e}\n".encode("utf-8"))
            rc = 1
    (job / "rc.txt").write_text(str(rc), encoding="utf-8")
    return rc


def _schtasks(*a: str) -> tuple[int, str]:
    from ops import _schtasks as st
    return st(*a)


def run_remote(args: list[str], timeout: float = DEFAULT_TIMEOUT, poll: float = 0.5, write=None) -> int:
    write = write or (lambda s: (sys.stdout.write(s), sys.stdout.flush()))
    job = JOBS / f"{datetime.now():%Y%m%d_%H%M%S}_{os.getpid()}"
    job.mkdir(parents=True, exist_ok=True)
    (job / "args.json").write_text(json.dumps(args, ensure_ascii=False), encoding="utf-8")
    name = f"{TASK_PREFIX}_{os.getpid()}"
    rc, out = _schtasks(*create_args(name, task_command(sys.executable, job)))
    if rc != 0:
        write(f"예약 작업 만들기 실패: {out}\n")
        return 1
    try:
        rc, out = _schtasks("/Run", "/TN", name)
        if rc != 0:
            write(f"예약 작업 실행 실패: {out}\n")
            return 1
        write(f"[desktop_run] 데스크톱 세션에서 실행: agent.py {' '.join(args)}\n")
        end = time.monotonic() + timeout
        pos = 0
        out_path, rc_path = job / "out.txt", job / "rc.txt"
        while True:
            if out_path.exists():
                data = out_path.read_bytes()
                if len(data) > pos:
                    write(data[pos:].decode("utf-8", errors="replace"))
                    pos = len(data)
            if rc_path.exists():
                if out_path.exists() and out_path.stat().st_size > pos:
                    continue
                code = int(rc_path.read_text(encoding="utf-8").strip() or 1)
                write(f"[desktop_run] 종료 코드 {code}\n")
                return code
            if time.monotonic() > end:
                write(f"[desktop_run] {timeout:.0f}초 안에 안 끝남 — 예약 작업은 지움(실행 중이면 계속 돎), 출력 {out_path}\n")
                return 124
            time.sleep(poll)
    finally:
        _schtasks("/Delete", "/TN", name, "/F")


def main(argv: list[str]) -> int:
    sys.stdout.reconfigure(errors="replace")      # SSH 콘솔(cp949)에서 '—' 같은 글자로 중계가 죽지 않게
    if argv[:1] == ["exec"] and len(argv) == 2:
        return run_exec(Path(argv[1]))
    timeout = DEFAULT_TIMEOUT
    if argv[:1] == ["--timeout"] and len(argv) >= 2:
        timeout, argv = float(argv[1]), argv[2:]
    if argv[:1] == ["--"]:
        argv = argv[1:]
    if not argv:
        print("사용: scripts\\desktop_run.bat <agent.py 인자…>   (예: gyeongri status)")
        return 2
    from gyeongri.web import headless_session
    if not headless_session():   # 이미 데스크톱 세션 → 그 자리에서
        return subprocess.run([sys.executable, str(ROOT / "agent.py"), *argv], cwd=str(ROOT)).returncode
    return run_remote(argv, timeout)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
