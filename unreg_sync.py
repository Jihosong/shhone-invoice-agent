"""보류-미등록 행이 있으면 바퀴 끝에 거래처 sync (gyeongri sync --clients-only) 자동 실행.

- 이번 바퀴 스냅샷에 상태 '보류-미등록' 행이 하나라도 있을 때만. 30분에 최대 1회 (조용 시간에도 함 — 문자 아님).
- 경리나라 잠금 규칙 그대로: 에이전트처럼 기다리지 않고 try_acquire, CLI가 쥐고 있으면 이번 바퀴는 건너뛰고 다음 바퀴에
  다시 (그때는 30분을 세지 않음).
- sync 가 clients 에 새 거래처를 넣으면 다음 바퀴 watcher 가 마스터를 다시 읽어 그 행을 보통처럼 견적한다
  (보류-미등록 해제는 기존 흐름). sync 뒤에도 미등록이면 30분 안에는 다시 안 돌림 — 행은 기존대로 보류.
- 어떤 예외도 밖으로 안 냄 (견적·발행 바퀴는 그대로).
"""
from __future__ import annotations

import contextlib
import io
import time

from loguru import logger

INTERVAL_SEC = 30 * 60


def has_unregistered(snapshots: dict | None) -> list[str]:
    """스냅샷의 보류-미등록 행들 → ['시트 12행 거래처표기', …] (없으면 빈 목록)."""
    from watcher import ST_UNREG
    out = []
    for snap in (snapshots or {}).values():
        for r in snap.get("rows") or []:
            if r.get("status") == ST_UNREG:
                out.append(f"{snap.get('label', '?')} {r.get('rownum', '?')}행")
    return out


def _default_runner() -> tuple[int, list[str]]:
    from gyeongri import cli
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cli.cmd_sync(statements=False, clients=True)
    return rc, [ln for ln in buf.getvalue().splitlines() if ln.strip()]


def _default_lock():
    from gyeongri.lock import GyeongriLock
    return GyeongriLock("agent clients sync")


class UnregSync:
    def __init__(self, runner=None, lock_factory=None, clock=time.monotonic, interval: float = INTERVAL_SEC,
                 headless=None):
        self.runner = runner or _default_runner
        self.lock_factory = lock_factory or _default_lock
        self.clock = clock
        self.interval = interval
        self.headless = headless
        self.last_run: float | None = None
        self._busy_logged = False

    def _is_headless(self) -> bool:
        if self.headless is not None:
            return bool(self.headless)
        from gyeongri.web import headless_session
        return headless_session()

    def maybe_run(self, snapshots: dict | None) -> str:
        """→ 'none'(미등록 없음) / 'wait'(30분 안) / 'busy'(잠금) / 'headless' / 'ok' / 'fail'. 예외 없음."""
        try:
            return self._maybe_run(snapshots)
        except Exception as e:  # noqa: BLE001
            self.last_run = self.clock()
            logger.warning("보류-미등록 거래처 sync 예외 — 30분 뒤 다시: {}: {}", type(e).__name__, e)
            return "fail"

    def _maybe_run(self, snapshots) -> str:
        rows = has_unregistered(snapshots)
        if not rows:
            return "none"
        now = self.clock()
        if self.last_run is not None and now - self.last_run < self.interval:
            return "wait"
        if self._is_headless():
            self.last_run = now
            return "headless"
        lk = self.lock_factory()
        if not lk.try_acquire():
            if not self._busy_logged:
                logger.info("보류-미등록 거래처 sync: 경리나라 사용 중 — 다음 바퀴에 다시")
                self._busy_logged = True
            return "busy"
        self._busy_logged = False
        try:
            logger.info("보류-미등록 {}행({}) → 거래처 sync (gyeongri sync --clients-only)", len(rows),
                        ", ".join(rows[:5]) + (" …" if len(rows) > 5 else ""))
            try:
                import hangwatch
                hangwatch.progress("거래처 sync")
            except Exception:  # noqa: BLE001
                pass
            rc, lines = self.runner()
        finally:
            lk.release()
            self.last_run = self.clock()
        for ln in lines:
            logger.info("거래처 sync: {}", ln)
        if rc:
            logger.warning("거래처 sync 실패(종료 코드 {}) — 30분 뒤 다시", rc)
            return "fail"
        return "ok"
