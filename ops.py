"""운영 도구 — 실행 잠금, 중지 요청, 재시작 반복 감지, 로그 회전, agent_ctl (Windows 작업 스케줄러).

- 실행 잠금 data/agent.lock: 1줄 PID, 2줄 프로세스 생성 시각. `agent.py run` 시작 시 잡고, 살아 있는 PID가 쥐고 있으면
  AlreadyRunning (agent.py가 종료 코드 2). 죽은 PID(또는 PID가 재사용돼 생성 시각이 다른 프로세스)의 잠금은 덮어씀.
- 중지 요청 data/agent.stop: agent_ctl stop이 만들면 run 루프가 0.5초 안에 알아채고 정상 종료(코드 0) — 다른 콘솔의
  프로세스에는 CTRL_BREAK를 보낼 수 없고 taskkill(/F 없이)은 콘솔 프로그램을 못 끄므로 파일로 신호.
- 재시작 기록 data/restarts.json: 최근 시작 시각들. 10분 안에 3회 이상이면 오류 문자 1통 (반복이 끝날 때까지 다시 안 보냄,
  그동안 '치명적 종료' 문자도 보내지 않음 — 1분마다 재시작하며 문자 수백 통 나가는 것 방지).
- 마지막 바퀴 data/heartbeat.json: run 루프가 바퀴마다 {pid, round_done_at, rounds} — status의 '마지막 바퀴 완료: n초 전'
  (무응답 감시견 hangwatch.py가 4분 넘게 소식이 없으면 스택을 남기고 종료 코드 1).
- 일일 재시작: 작업 스케줄러 "ShhoneInvoiceAgent-DailyRestart"가 매일 06:00 `agent_ctl.bat restart`. restart는 중지 파일
  2줄에 사유 'restart'를 적고, run 루프는 그 사유를 보면 로그 '일일 재시작(계획)' + restarts.json에 planned_at 표시
  → 다음 시작은 재시작 반복 감지에서 셈하지 않음 (정상 종료라 종료 문자도 없음). 5초 안에 안 끝나 강제 종료되면 ctl이 표시.

사용 (scripts/agent_ctl.bat 이 부름):
    python ops.py ctl start|stop|restart|status
    python ops.py rotate <파일> [최대바이트]
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
LOCK_PATH = DATA / "agent.lock"
STOP_PATH = DATA / "agent.stop"
RESTARTS_PATH = DATA / "restarts.json"
HEARTBEAT_PATH = DATA / "heartbeat.json"
TASK_NAME = "ShhoneInvoiceAgent"
RESTART_TASK_NAME = "ShhoneInvoiceAgent-DailyRestart"   # scripts/install_task.ps1 이 같이 등록
RESTART_AT = "06:00"
STOP_REASON_RESTART = "restart"   # agent_ctl restart가 중지 파일에 적는 사유 → 일일 재시작(계획)
PLANNED_LOG = "일일 재시작(계획)"
ROTATE_BYTES = 10 * 1024 * 1024
STORM_WINDOW = timedelta(minutes=10)
STORM_COUNT = 3
STOP_WAIT_SEC = 5


# ---------------------------------------------------------------- 프로세스 확인
def process_create_time(pid: int) -> int | None:
    """프로세스 생성 시각(Windows FILETIME 정수). 프로세스가 없거나 끝났으면 None.
    Windows가 아니면 살아 있을 때 0 (생성 시각 비교 없이 생존만)."""
    if pid <= 0:
        return None
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        except PermissionError:
            return 0
        return 0
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        # 5 = 접근 거부 → 프로세스는 있음 (다른 사용자·관리자 권한)
        return 0 if ctypes.get_last_error() == 5 else None
    try:
        code = wintypes.DWORD()
        if k32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value != 259:  # 259 = STILL_ACTIVE
            return None
        c, e, k, u = (wintypes.FILETIME() for _ in range(4))
        if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
            return 0
        return (c.dwHighDateTime << 32) | c.dwLowDateTime
    finally:
        k32.CloseHandle(h)


def pid_alive(pid: int, created: int | None = None, probe=process_create_time) -> bool:
    """PID가 살아 있고, created를 주면 생성 시각도 같아야 (PID 재사용 구분)."""
    ct = probe(pid)
    if ct is None:
        return False
    return not created or not ct or ct == created


# ---------------------------------------------------------------- 실행 잠금
class AlreadyRunning(Exception):
    def __init__(self, pid: int):
        super().__init__(f"이미 실행 중(PID {pid})")
        self.pid = pid


def read_lock(path: Path | None = None) -> tuple[int, int | None] | None:
    path = path or LOCK_PATH
    try:
        lines = path.read_text(encoding="ascii").split()
        pid = int(lines[0])
        created = int(lines[1]) if len(lines) > 1 else None
        return pid, created
    except (OSError, ValueError, IndexError):
        return None


class RunLock:
    def __init__(self, path: Path | None = None, pid: int | None = None, probe=process_create_time):
        self.path = Path(path or LOCK_PATH)
        self.pid = pid or os.getpid()
        self.probe = probe
        self.held = False

    def holder(self) -> int | None:
        """잠금을 쥔 살아 있는 PID (없으면 None)."""
        cur = read_lock(self.path)
        if cur and pid_alive(cur[0], cur[1], self.probe):
            return cur[0]
        return None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        created = self.probe(self.pid) or 0
        for _ in range(3):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                other = self.holder()
                if other is not None and other != self.pid:
                    raise AlreadyRunning(other) from None
                try:  # 죽은 PID의 잠금(또는 내 것) → 지우고 다시
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                except PermissionError:
                    time.sleep(0.2)
                continue
            with os.fdopen(fd, "w", encoding="ascii") as f:
                f.write(f"{self.pid}\n{created}\n")
            self.held = True
            return
        raise AlreadyRunning(self.holder() or 0)

    def release(self) -> None:
        """내가 쥔 잠금만 지움."""
        if not self.held:
            return
        cur = read_lock(self.path)
        if cur and cur[0] == self.pid:
            try:
                self.path.unlink()
            except OSError:
                pass
        self.held = False


# ---------------------------------------------------------------- 중지 요청
def clear_stop(path: Path | None = None) -> None:
    try:
        (path or STOP_PATH).unlink()
    except FileNotFoundError:
        pass


def request_stop(path: Path | None = None, reason: str = "") -> None:
    """중지 파일: 1줄 요청 시각, 2줄 사유 (agent_ctl restart → 'restart', stop → 빈칸)."""
    path = path or STOP_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(datetime.now().isoformat(timespec="seconds") + "\n" + reason, encoding="ascii")


def stop_reason(path: Path | None = None) -> str:
    """중지 파일 2줄의 사유 (없거나 옛 1줄 형식이면 '')."""
    try:
        lines = (path or STOP_PATH).read_text(encoding="ascii", errors="replace").splitlines()
    except OSError:
        return ""
    return lines[1].strip() if len(lines) > 1 else ""


def wait_or_stop(seconds: float, path: Path | None = None, step: float = 0.5, sleep=time.sleep,
                 clock=time.monotonic) -> bool:
    """seconds 동안 기다리되 중지 요청이 있으면 바로 True. (seconds<=0이어도 한 번 확인)"""
    path = path or STOP_PATH
    end = clock() + max(0.0, seconds)
    while True:
        if path.exists():
            return True
        left = end - clock()
        if left <= 0:
            return False
        sleep(min(step, left))


# ---------------------------------------------------------------- 로그 회전
def rotate(path: Path, max_bytes: int = ROTATE_BYTES) -> bool:
    """path가 max_bytes를 넘으면 path.1로 밀기 (기존 .1은 덮어씀). 밀었으면 True."""
    path = Path(path)
    try:
        if path.stat().st_size <= max_bytes:
            return False
    except FileNotFoundError:
        return False
    os.replace(path, path.with_name(path.name + ".1"))
    return True


# ---------------------------------------------------------------- 재시작 반복 감지
def _load_restarts(path: Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def record_start(path: Path | None = None, now: datetime | None = None, window: timedelta = STORM_WINDOW,
                 count: int = STORM_COUNT) -> int | None:
    """시작 한 번 기록. window 안 시작이 count 이상이고 이번 반복에서 아직 안 알렸으면 그 횟수(→ 문자 1통), 아니면 None.
    window 안 시작이 count 밑으로 내려가면(안정적으로 돌았으면) 알림 기록을 지워 다음 반복에 다시 알림."""
    path = path or RESTARTS_PATH
    now = now or datetime.now()
    d = _load_restarts(path)
    starts = []
    for s in d.get("starts") or []:
        try:
            t = datetime.fromisoformat(s)
        except (TypeError, ValueError):
            continue
        if now - t < window:
            starts.append(t)
    starts.append(now)
    alert = None
    if len(starts) >= count:
        if not d.get("alerted_at"):
            d["alerted_at"] = now.isoformat(timespec="seconds")
            alert = len(starts)
    else:
        d["alerted_at"] = None
    d["starts"] = [t.isoformat(timespec="seconds") for t in starts]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    return alert


def mark_planned_restart(path: Path | None = None, now: datetime | None = None) -> None:
    """계획된 재시작(agent_ctl restart)으로 내려감 → 다음 시작 한 번은 재시작 반복 감지에서 셈하지 않음."""
    path = path or RESTARTS_PATH
    d = _load_restarts(path)
    d["planned_at"] = (now or datetime.now()).isoformat(timespec="seconds")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def consume_planned_restart(path: Path | None = None, now: datetime | None = None,
                            window: timedelta = STORM_WINDOW) -> bool:
    """시작 시: window 안에 계획된 재시작 표시가 있으면 지우고 True (이번 시작은 record_start 안 함).
    오래된 표시는 지우기만 하고 False (평소처럼 셈)."""
    path = path or RESTARTS_PATH
    d = _load_restarts(path)
    planned = d.pop("planned_at", None)
    if planned is None:
        return False
    path.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    try:
        return (now or datetime.now()) - datetime.fromisoformat(planned) < window
    except (TypeError, ValueError):
        return False


def storm_alerted(path: Path | None = None) -> bool:
    """재시작 반복 문자를 이미 보낸 반복 중인지 (그동안 치명적 종료 문자는 생략)."""
    return bool(_load_restarts(path or RESTARTS_PATH).get("alerted_at"))


# ---------------------------------------------------------------- 마지막 바퀴
def write_heartbeat(rounds: int, path: Path | None = None, now: datetime | None = None, pid: int | None = None) -> None:
    """바퀴 완료 기록 (임시 파일 → 교체, 읽는 쪽이 반쯤 쓴 파일을 보지 않게)."""
    path = path or HEARTBEAT_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"pid": pid or os.getpid(), "rounds": rounds,
                               "round_done_at": (now or datetime.now()).isoformat(timespec="seconds")}),
                   encoding="utf-8")
    os.replace(tmp, path)


def heartbeat_line(pid: int | None, path: Path | None = None, now: datetime | None = None) -> str:
    """status 한 줄: '마지막 바퀴 완료: 12초 전 (바퀴 345)'. pid가 다르면(지난 실행 기록) 그렇다고 표시."""
    try:
        d = json.loads((path or HEARTBEAT_PATH).read_text(encoding="utf-8"))
        at = datetime.fromisoformat(d["round_done_at"])
    except (OSError, ValueError, KeyError, TypeError):
        return "마지막 바퀴 완료: 기록 없음"
    sec = max(0, int(((now or datetime.now()) - at).total_seconds()))
    line = f"마지막 바퀴 완료: {sec}초 전 (바퀴 {d.get('rounds', '?')})"
    if pid and d.get("pid") != pid:
        line += f" — 지난 실행(PID {d.get('pid')}) 기록, 지금 실행은 아직 한 바퀴도 못 끝냄"
    elif pid and sec > 240:
        line += " — 4분 넘음: 멈췄을 수 있음 (감시견이 곧 재시작)"
    return line


def git_version(root: Path = ROOT) -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--short=7", "HEAD"], cwd=root, capture_output=True, text=True,
                             timeout=5)
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


# ---------------------------------------------------------------- agent_ctl
def _decode(b: bytes) -> str:
    """schtasks 출력: 콘솔 코드 페이지에 따라 UTF-8(65001) 또는 CP949 — UTF-8 먼저, 안 되면 CP949, 그래도 안 되면 대체 문자."""
    for enc in ("utf-8", "cp949"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            pass
    return b.decode("utf-8", errors="replace")


def _schtasks(*args: str) -> tuple[int, str]:
    try:
        r = subprocess.run(["schtasks", *args], capture_output=True, timeout=30)
        return r.returncode, (_decode(r.stdout or b"") + _decode(r.stderr or b"")).strip()
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)


def last_line(path: Path) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 8192))
            lines = [ln for ln in f.read().decode("utf-8", errors="replace").splitlines() if ln.strip()]
        return lines[-1] if lines else ""
    except OSError:
        return ""


def outbox_today(outbox: Path, today: date | None = None) -> int:
    today = today or date.today()
    return sum(1 for p in Path(outbox).glob(f"{today:%Y%m%d}_*") if p.is_file())


def next_daily_restart(now: datetime | None = None, at: str = RESTART_AT) -> str:
    """다음 일일 재시작 시각 '오늘 06:00' / '내일 06:00'."""
    now = now or datetime.now()
    h, m = (int(x) for x in at.split(":"))
    return f"{'오늘' if (now.hour, now.minute) < (h, m) else '내일'} {at}"


def task_registered(name: str) -> bool:
    return _schtasks("/Query", "/TN", name)[0] == 0


def ctl_status() -> int:
    lock = RunLock()
    cur = read_lock()
    pid = lock.holder()
    if pid:
        print(f"에이전트: 실행 중 (PID {pid})")
    elif cur:
        print(f"에이전트: 멈춤 (잠금 파일에 죽은 PID {cur[0]})")
    else:
        print("에이전트: 멈춤 (잠금 파일 없음)")
    code, out = _schtasks("/Query", "/TN", TASK_NAME, "/FO", "LIST")
    st = next((ln.split(":", 1)[1].strip() for ln in out.splitlines() if ln.split(":", 1)[0].strip() in ("상태", "Status")),
              None)
    print(f"작업 스케줄러 {TASK_NAME}: " + (st or "상태 알 수 없음") if code == 0 else
          f"작업 스케줄러 {TASK_NAME}: 등록 안 됨 (scripts\\install_task.ps1)")
    print(f"다음 일일 재시작: {next_daily_restart()} ({'등록됨' if task_registered(RESTART_TASK_NAME) else '안 됨'})")
    print(heartbeat_line(pid))
    print("마지막 로그: " + (last_line(ROOT / "logs" / "agent.log") or "(없음)"))
    print(f"오늘 outbox 파일: {outbox_today(DATA / 'outbox')}개")
    return 0 if pid else 1


def ctl_stop(reason: str = "") -> int:
    """중지 요청 파일(사유 포함) → 최대 5초 정상 종료 대기 → schtasks /End(재시작 막기) → 아직 살아 있으면 강제 종료.
    reason='restart'(agent_ctl restart)로 강제 종료까지 갔으면 run 루프가 표시를 못 남기므로 여기서 계획된 재시작 표시."""
    lock = RunLock()
    pid = lock.holder()
    if pid:
        request_stop(reason=reason)
        print(f"정상 종료 요청 (PID {pid}) …")
        deadline = time.monotonic() + STOP_WAIT_SEC
        while time.monotonic() < deadline and lock.holder():
            time.sleep(0.25)
    _schtasks("/End", "/TN", TASK_NAME)  # 작업(run_agent.bat 재시작 루프)도 끝냄 — 안 끝내면 다시 띄움
    if pid and lock.holder():
        print(f"{STOP_WAIT_SEC}초 안에 안 끝남 → 강제 종료 (PID {pid})")
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        time.sleep(1)
        if reason == STOP_REASON_RESTART:
            mark_planned_restart()
    clear_stop()
    if lock.holder():
        print("중지 실패: 아직 실행 중")
        return 1
    print("중지됨" if pid else "실행 중인 에이전트 없음 (작업 스케줄러 작업도 끝냄)")
    return 0


def ctl_start() -> int:
    pid = RunLock().holder()
    if pid:
        print(f"이미 실행 중(PID {pid})")
        return 0
    clear_stop()
    code, out = _schtasks("/Run", "/TN", TASK_NAME)
    if code != 0:
        print(f"schtasks /Run 실패: {out}\n작업 등록: powershell -ExecutionPolicy Bypass -File scripts\\install_task.ps1"
              "\n(또는 scripts\\run_agent.bat 을 직접 실행)")
        return 1
    print(f"시작 요청함 ({TASK_NAME}). 몇 초 뒤 scripts\\agent_ctl.bat status 로 확인")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "rotate":
        rotate(Path(argv[1]), int(argv[2]) if len(argv) > 2 else ROTATE_BYTES)
        return 0
    if len(argv) == 2 and argv[0] == "ctl":
        cmd = argv[1].lower()
        if cmd == "status":
            return ctl_status()
        if cmd == "stop":
            return ctl_stop()
        if cmd == "start":
            return ctl_start()
        if cmd == "restart":
            ctl_stop(STOP_REASON_RESTART)
            return ctl_start()
    print("사용: python ops.py ctl start|stop|restart|status  |  python ops.py rotate <파일> [최대바이트]")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
