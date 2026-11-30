"""무응답 감시견 — `agent.py run` 메인 루프가 멈추면 스택을 남기고 프로세스를 끝낸다 (run_agent.bat 이 60초 뒤 재시작).

- 메인 루프가 바퀴를 끝낼 때마다 round_done() (data/heartbeat.json 에 마지막 바퀴 완료 시각 → agent_ctl status).
  바퀴 안의 긴 단계(경리나라 업로드 최대 3분) 앞뒤에는 progress() — 정상적인 긴 업로드 도중에 끊지 않게.
- 감시 스레드가 POLL_SEC마다 확인: 마지막 round_done/progress 뒤 LIMIT_SEC(4분) 넘게 소식이 없으면
  ERROR 로그 → 모든 스레드 스택을 logs/hang_<YYYYmmdd_HHMMSS>.txt → 4번(오류) 문자 "[삼화AI] 에이전트 4분 무응답 — 재시작"
  → 종료 코드 1 (os._exit — 멈춘 메인 스레드를 기다리지 않음).
- 비상 정지(C 수준): 파이썬 감시 스레드조차 못 도는 멈춤(GIL을 쥔 C 코드 — 정규식 폭주 등)에 대비해
  faulthandler.dump_traceback_later(LIMIT_SEC+BACKSTOP_EXTRA_SEC, exit=True) 를 소식마다 다시 건다. 터지면 스택을
  logs/hang_backstop.txt 에 쓰고 종료 코드 1 → 다음 시작 때 check_backstop() 이 hang_<시각>_backstop.txt 로 옮기고
  ERROR 로그 + 오류 문자.
"""
from __future__ import annotations

import faulthandler
import os
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

from loguru import logger

ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "logs"
LIMIT_SEC = 240
POLL_SEC = 5
BACKSTOP_EXTRA_SEC = 60
BACKSTOP_NAME = "hang_backstop.txt"
ALERT_MSG = "에이전트 4분 무응답 — 재시작"
BACKSTOP_ALERT = "직전 실행이 {}분 무응답으로 강제 종료됨(C 수준) — {}"


def dump_stacks(log_dir: Path | None = None, now: datetime | None = None, reason: str = "") -> Path:
    """모든 스레드 스택 → logs/hang_<시각>.txt (파이썬 스택 + faulthandler 원본). → 파일 경로."""
    now = now or datetime.now()
    log_dir = Path(log_dir or LOG_DIR)   # 기본값은 부를 때 읽음 (테스트가 LOG_DIR 를 임시로 바꿀 수 있게)
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"hang_{now:%Y%m%d_%H%M%S}.txt"
    frames = sys._current_frames()
    threads = {t.ident: t for t in threading.enumerate()}
    main_id = threading.main_thread().ident
    with open(path, "w", encoding="utf-8") as f:
        f.write(f"# {now:%Y-%m-%d %H:%M:%S} PID {os.getpid()} {reason}\n")
        # 메인 스레드 먼저 (멈춘 지점)
        for ident in sorted(frames, key=lambda i: i != main_id):
            t = threads.get(ident)
            name = t.name if t else "?"
            f.write(f"\n--- 스레드 {name} (id {ident}){' [메인]' if ident == main_id else ''}"
                    f"{' daemon' if t is not None and t.daemon else ''}\n")
            f.write("".join(traceback.format_stack(frames[ident])))
        f.write("\n=== faulthandler ===\n")
        f.flush()
        try:
            faulthandler.dump_traceback(file=f, all_threads=True)
        except Exception as e:  # noqa: BLE001
            f.write(f"(faulthandler 실패: {e})\n")
    return path


def _bounded(fn, seconds: float) -> None:
    """fn() 을 별도 스레드에서 최대 seconds초 (문자·로그 flush가 다시 멈춰도 종료는 함)."""
    t = threading.Thread(target=fn, name="watchdog-aux", daemon=True)
    t.start()
    t.join(seconds)


def send_alert(msg: str) -> None:
    """4번(오류) 문자 1통. 감시 스레드에서 부르므로 메인 스레드의 DB 연결은 쓰지 않음 (sms_log는 로그로만)."""
    import notifier

    try:
        import watcher

        cfg = watcher.load_config()
    except Exception:  # noqa: BLE001
        cfg = {}
    n = notifier.Notifier(cfg, None)
    if n.on("errors"):
        n.send("error", msg)


class Watchdog:
    def __init__(self, limit: float = LIMIT_SEC, poll: float = POLL_SEC, log_dir: Path | None = None,
                 alert=send_alert, exit_fn=os._exit, clock=time.monotonic, backstop: bool = True,
                 heartbeat=None):
        self.limit = limit
        self.poll = poll
        self.log_dir = Path(log_dir or LOG_DIR)
        self.alert = alert            # None이면 문자 없음 (dry-run·테스트)
        self.exit_fn = exit_fn
        self.clock = clock
        self.backstop = backstop
        self.heartbeat = heartbeat    # round_done 때 부를 함수(rounds) — ops.write_heartbeat
        self.last = clock()           # 마지막 소식 (round_done·progress) — 시작 시각부터 셈
        self.last_what = "시작"
        self.rounds = 0
        self.fired = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._fh = None

    # ------------------------------------------------------------ 소식
    def round_done(self) -> None:
        self.rounds += 1
        self._touch("바퀴 완료")
        if self.heartbeat is not None:
            try:
                self.heartbeat(self.rounds)
            except Exception as e:  # noqa: BLE001
                logger.debug("heartbeat 기록 실패: {}", e)

    def progress(self, what: str) -> None:
        self._touch(what)

    def _touch(self, what: str) -> None:
        self.last = self.clock()
        self.last_what = what
        self._arm_backstop()

    def idle_for(self) -> float:
        return self.clock() - self.last

    # ------------------------------------------------------------ 감시
    def start(self) -> "Watchdog":
        if self.backstop:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            self._fh = open(self.log_dir / BACKSTOP_NAME, "w", encoding="utf-8")
            self._arm_backstop()
        self._thread = threading.Thread(target=self._run, name="watchdog", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._fh is not None:
            try:
                faulthandler.cancel_dump_traceback_later()
                empty = self._fh.tell() == 0
                self._fh.close()
                if empty:
                    (self.log_dir / BACKSTOP_NAME).unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass
            self._fh = None

    def _arm_backstop(self) -> None:
        if self._fh is not None and not self.fired:
            faulthandler.dump_traceback_later(self.limit + BACKSTOP_EXTRA_SEC, exit=True, file=self._fh)

    def _run(self) -> None:
        while not self._stop.wait(self.poll):
            if self.check():
                return

    def check(self) -> bool:
        """한도를 넘었으면 fire() 하고 True."""
        if self.fired or self.idle_for() <= self.limit:
            return False
        self.fire()
        return True

    def fire(self) -> Path | None:
        self.fired = True
        idle = self.idle_for()
        if self._fh is not None:   # 파이썬 쪽이 처리 중 — C 비상 정지는 거둠
            try:
                faulthandler.cancel_dump_traceback_later()
            except Exception:  # noqa: BLE001
                pass
        path = None
        try:
            path = dump_stacks(self.log_dir, reason=f"무응답 {idle:.0f}초 (마지막 소식: {self.last_what})")
        except Exception as e:  # noqa: BLE001
            logger.error("감시견: 스택 기록 실패: {}", e)
        logger.error("감시견: 메인 루프 {:.0f}초 무응답 (마지막 소식: {}, 바퀴 {}) → 스택 {} · 오류 문자 · 종료 코드 1"
                     " (run_agent.bat 이 60초 뒤 재시작)", idle, self.last_what, self.rounds,
                     path.name if path else "(실패)")
        if self.alert is not None:
            _bounded(lambda: self.alert(ALERT_MSG), 20)
        _bounded(logger.complete, 5)   # enqueue 로그 비우기 (멈춰 있으면 5초만)
        self.exit_fn(1)
        return path


def check_backstop(log_dir: Path | None = None, alert=send_alert, now: datetime | None = None) -> Path | None:
    """시작 시: 직전 실행의 C 수준 비상 정지 기록(hang_backstop.txt, 비어 있지 않음) → hang_<시각>_backstop.txt 로
    옮기고 ERROR + 오류 문자. → 옮긴 경로 (없으면 None)."""
    src = Path(log_dir or LOG_DIR) / BACKSTOP_NAME
    try:
        if not src.exists() or src.stat().st_size == 0:
            return None
        when = now or datetime.fromtimestamp(src.stat().st_mtime)
        dest = src.with_name(f"hang_{when:%Y%m%d_%H%M%S}_backstop.txt")
        os.replace(src, dest)
    except OSError as e:
        logger.warning("비상 정지 기록 확인 실패: {}", e)
        return None
    minutes = (LIMIT_SEC + BACKSTOP_EXTRA_SEC) // 60
    logger.error("직전 실행이 {}분 무응답으로 비상 정지(faulthandler)됨 → 스택 {}", minutes, dest.name)
    if alert is not None:
        _bounded(lambda: alert(BACKSTOP_ALERT.format(minutes, dest.name)), 20)
    return dest


# ---------------------------------------------------------------- 전역 (agent.py run 이 start, 다른 모듈은 progress만)
_dog: Watchdog | None = None


def start(**kw) -> Watchdog:
    global _dog
    _dog = Watchdog(**kw).start()
    return _dog


def stop() -> None:
    global _dog
    if _dog is not None:
        _dog.stop()
    _dog = None


def round_done() -> None:
    if _dog is not None:
        _dog.round_done()


def progress(what: str) -> None:
    """긴 단계 앞뒤 (감시견이 없으면 아무것도 안 함)."""
    if _dog is not None:
        _dog.progress(what)
