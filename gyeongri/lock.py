"""경리나라 사용 잠금 data/gyeongri.lock — 에이전트와 CLI(gyeongri upload/print/… · outbox archive, desktop_run 경유 포함)가
같은 크롬·경리나라 화면을 동시에 만지지 않게.

- 파일 내용(JSON): pid, created(프로세스 생성 시각 — PID 재사용 구분), owner('agent' / 'cli gyeongri upload' …), at.
- 쥔 프로세스가 죽었으면(PID 없음·생성 시각 다름) 묵은 잠금으로 보고 덮어씀.
- 같은 프로세스가 다시 잡으면 그냥 통과(겹쳐 잡기 — 바깥이 풀 때 지움).
- 에이전트: 발행기 web 바퀴 동안 try_acquire. CLI가 쥐고 있으면 그 바퀴 발행(파일 묶기·업로드·재시도·색 재시도)을 건너뛰고 다음 바퀴에.
- CLI: cli_acquire — 잠겨 있으면 '에이전트가 경리나라 작업 중 — N초 뒤 다시'를 찍으며 최대 3분 기다린 뒤 포기.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

import ops

LOCK_PATH = ops.DATA / "gyeongri.lock"
CLI_WAIT_SEC = 180
CLI_RETRY_SEC = 10


def read(path: Path | None = None) -> dict | None:
    try:
        d = json.loads(Path(path or LOCK_PATH).read_text(encoding="utf-8"))
        d["pid"] = int(d["pid"])
        return d
    except (OSError, ValueError, KeyError, TypeError):
        return None


class GyeongriLock:
    def __init__(self, owner: str, path: Path | None = None, pid: int | None = None, probe=ops.process_create_time):
        self.owner = owner
        self.path = Path(path or LOCK_PATH)
        self.pid = pid or os.getpid()
        self.probe = probe
        self.held = False      # 내가 파일을 만들었나 (release 가 지움)
        self.nested = False    # 같은 프로세스가 이미 쥐고 있어 통과만

    def holder(self) -> dict | None:
        """잠금을 쥔 살아 있는 프로세스 기록 (없으면 None)."""
        cur = read(self.path)
        if cur and ops.pid_alive(cur["pid"], cur.get("created"), self.probe):
            return cur
        return None

    def try_acquire(self) -> bool:
        """잡으면 True. 다른 살아 있는 프로세스가 쥐고 있으면 False (기다리지 않음)."""
        if self.held or self.nested:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(3):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                other = self.holder()
                if other is not None:
                    if other["pid"] == self.pid:
                        self.nested = True
                        return True
                    return False
                try:   # 죽은 프로세스의 잠금(또는 읽다 만 파일) → 지우고 다시
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                except PermissionError:
                    time.sleep(0.2)
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"pid": self.pid, "created": self.probe(self.pid) or 0, "owner": self.owner,
                           "at": datetime.now().isoformat(timespec="seconds")}, f, ensure_ascii=False)
            self.held = True
            return True
        return False

    def release(self) -> None:
        """내가 만든 잠금만 지움."""
        if self.held:
            cur = read(self.path)
            if cur and cur["pid"] == self.pid:
                try:
                    self.path.unlink()
                except OSError:
                    pass
        self.held = self.nested = False

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def describe(d: dict | None) -> str:
    if not d:
        return "?"
    return f"{d.get('owner') or '?'} PID {d.get('pid')}" + (f", {d['at'][11:16]}부터" if d.get("at") else "")


def cli_acquire(owner: str, wait: float = CLI_WAIT_SEC, step: float = CLI_RETRY_SEC, out=print,
                sleep=time.sleep, clock=time.monotonic, path: Path | None = None) -> GyeongriLock | None:
    """CLI용: 잡힐 때까지 step 초 간격으로 최대 wait 초. 못 잡으면 None (안내는 out 으로)."""
    lk = GyeongriLock(owner, path=path)
    end = clock() + wait
    while not lk.try_acquire():
        left = end - clock()
        who = lk.holder()
        if left <= 0:
            out(f"경리나라 잠금 {int(wait)}초 기다렸지만 안 풀림({describe(who)}) — 포기. 잠시 뒤 다시 실행하세요")
            return None
        n = int(min(step, left) + 0.999)
        out(("에이전트가" if (who or {}).get("owner") == "agent" else f"다른 작업({describe(who)})이")
            + f" 경리나라 작업 중 — {n}초 뒤 다시")
        sleep(min(step, left))
    return lk
