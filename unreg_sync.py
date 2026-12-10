"""보류-미등록 행이 있으면 바퀴 끝에 거래처 sync (gyeongri sync --clients-only) 자동 실행.

- 이번 바퀴 스냅샷에 상태 '보류-미등록' 행이 하나라도 있을 때만. 30분에 최대 1회 (조용 시간에도 함 — 문자 아님).
- 경리나라 잠금 규칙 그대로: 에이전트처럼 기다리지 않고 try_acquire, CLI가 쥐고 있으면 이번 바퀴는 건너뛰고 다음 바퀴에
  다시 (그때는 30분을 세지 않음).
- sync 가 clients 에 새 거래처를 넣으면 다음 바퀴 watcher 가 마스터를 다시 읽어 그 행을 보통처럼 견적한다
  (보류-미등록 해제는 기존 흐름). sync 뒤에도 미등록이면 30분 안에는 다시 안 돌림 — 행은 기존대로 보류.
- 같은 보류-미등록 행들에 대해 sync 결과가 2회 연속 '신규 0곳'이면 그 뒤로는 2시간 간격, 그때 문자 1통
  ('임가공 12행 <거래처> 경리나라 미등록 또는 이름 불일치 — 등록하거나 alias 추가', 같은 행은 한 번).
  새 보류-미등록 행이 생기면 다시 30분 간격(연속 횟수 처음부터). sync 실패·headless·'신규 N곳'을 못 읽은 결과는 세지 않음.
- 어떤 예외도 밖으로 안 냄 (견적·발행 바퀴는 그대로).
"""
from __future__ import annotations

import contextlib
import io
import re
import time

from loguru import logger

INTERVAL_SEC = 30 * 60
SLOW_INTERVAL_SEC = 2 * 60 * 60   # 같은 행들에 '신규 0곳' 2회 연속 뒤
ZERO_STREAK = 2
NEW_RE = re.compile(r"신규\s*(\d+)\s*곳")
ALERT_TAIL = "경리나라 미등록 또는 이름 불일치 — 등록하거나 alias 추가"


def unregistered_rows(snapshots: dict | None) -> list[dict]:
    """스냅샷의 보류-미등록 행들 → [{key, label, rownum, client}] (key = row_id, 없으면 탭+행 번호)."""
    from watcher import ST_UNREG
    out = []
    for name, snap in (snapshots or {}).items():
        label = snap.get("label", "?")
        for r in snap.get("rows") or []:
            if r.get("status") == ST_UNREG:
                rownum = r.get("rownum", "?")
                out.append({"key": r.get("row_id") or f"{name}:{rownum}", "label": label, "rownum": rownum,
                            "client": (r.get("client_text") or "").strip() or "?"})
    return out


def has_unregistered(snapshots: dict | None) -> list[str]:
    """스냅샷의 보류-미등록 행들 → ['시트 12행', …] (없으면 빈 목록)."""
    return [f"{r['label']} {r['rownum']}행" for r in unregistered_rows(snapshots)]


def new_count(lines: list[str]) -> int | None:
    """sync 출력의 '거래처 목록 …: 신규 N곳' → N (못 찾으면 None)."""
    for ln in lines:
        m = NEW_RE.search(ln)
        if m:
            return int(m.group(1))
    return None


def alert_text(rows: list[dict]) -> str:
    """'임가공 12·13행 신규정밀, 견적 5행 대한 경리나라 미등록 또는 이름 불일치 — 등록하거나 alias 추가'
    (같은 탭·같은 거래처 표기는 행 번호를 묶음)."""
    groups: dict[tuple[str, str], list[str]] = {}
    for r in rows:
        groups.setdefault((r["label"], r["client"]), []).append(str(r["rownum"]))
    parts = [f"{label} {'·'.join(nums)}행 {client}" for (label, client), nums in groups.items()]
    return f"{', '.join(parts)} {ALERT_TAIL}"


def _default_alert(text: str) -> None:
    import notifier
    notifier.unreg_alert(text)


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
                 headless=None, slow_interval: float = SLOW_INTERVAL_SEC, alert=None):
        self.runner = runner or _default_runner
        self.lock_factory = lock_factory or _default_lock
        self.clock = clock
        self.interval = interval
        self.slow_interval = slow_interval
        self.headless = headless
        self.alert = alert or _default_alert
        self.last_run: float | None = None
        self._busy_logged = False
        self.seen: set[str] = set()       # 지금 보류-미등록 행 key들 (여기 없던 행이 생기면 30분으로 되돌림)
        self.zero_streak = 0              # 지금 행들에 대해 연속 '신규 0곳' 횟수
        self.slow = False                 # True → 2시간 간격
        self.alerted: set[str] = set()    # 문자 보낸 행 key (같은 행은 한 번)

    def current_interval(self) -> float:
        return self.slow_interval if self.slow else self.interval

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
        found = unregistered_rows(snapshots)
        keys = {r["key"] for r in found}
        if keys - self.seen and (self.slow or self.zero_streak):
            logger.info("보류-미등록 새 행 → 거래처 sync 다시 30분 간격")
        if keys - self.seen or not keys:
            self.zero_streak, self.slow = 0, False
        self.seen = keys
        self.alerted &= keys
        if not found:
            return "none"
        rows = [f"{r['label']} {r['rownum']}행" for r in found]
        now = self.clock()
        if self.last_run is not None and now - self.last_run < self.current_interval():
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
            logger.warning("거래처 sync 실패(종료 코드 {}) — {}분 뒤 다시", rc, int(self.current_interval() // 60))
            return "fail"
        self._after_sync(new_count(lines), found)
        return "ok"

    def _after_sync(self, n: int | None, found: list[dict]) -> None:
        if n is None:
            return
        if n:
            self.zero_streak, self.slow = 0, False
            return
        self.zero_streak += 1
        if self.zero_streak < ZERO_STREAK or self.slow:
            return
        self.slow = True
        logger.info("보류-미등록 거래처 sync '신규 0곳' {}회 연속 → 2시간 간격", self.zero_streak)
        todo = [r for r in found if r["key"] not in self.alerted]
        if todo:
            text = alert_text(todo)
            logger.warning("{}", text)
            self.alerted |= {r["key"] for r in todo}
            self.alert(text)
