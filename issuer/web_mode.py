"""발행기 web 모드 (config issue.mode: web) — outbox 파일이 만들어진 그 자리에서 경리나라 웹에 자동 업로드.

Issuer.bundle 이 파일을 만든 직후 handle_new_file() 을 부른다(파일 하나씩, 만든 순서대로). 결과별:
- 성공: issue_files 기록 · 파일 → data/outbox/uploaded/ · 묶음 행 상태 명세표발행완료(AI) · 명세표번호 칸 · 첫 행 작성자 AI
  (시트 쓰기는 SheetWriter) · 임가공 줄 즉시 학습 · 명세표 메모 색 노랑(인쇄 대기 표시) · 문자 1번
  "[삼화AI] 명세표 등록: (주)선기산업 525,800 외 N장 — 인쇄 대기(노랑)".
- 실패·불명: 파일은 outbox 그대로, 상태 명세표발행대기 유지, 산출근거 끝 "[자동업로드 실패: 단계명]", 문자 4번
  "[삼화AI] 자동 업로드 실패(단계명) — 직접 업로드 필요: 파일명". 단, 등록(저장) 버튼을 누르기 전 단계(크롬 열기·로그인·
  메뉴 이동·목록 조회·파일 선택) 실패는 중복 위험이 없으므로 issue.upload_retry_min(기본 5)분 뒤 자동으로 한 번 더 —
  그동안 auto_status '재시도 대기'·산출근거 "[자동업로드 재시도 대기 12:52]", 문자 없음. 다시 실패하면 그때 실패 문자.
  저장을 누른 뒤의 실패·불명은 재시도 없음 — 사람이 agent.py gyeongri upload <파일> 로 재시도하거나 직접 올리고 작성자 AI.
- 중복 의심(명세표 일자=발행일 목록에 같은 거래처·같은 합계가 있는데 우리가 기록한 명세표번호가 아님): 업로드 안 함,
  파일·상태 그대로 + 산출근거 "[자동업로드 실패: 중복 의심 — 확인]", 문자 "[삼화AI] 자동 업로드 중단(중복 의심 — 확인): 파일명 …".
- issue.auto_print: true 면 성공 직후 그 명세표들을 바로 인쇄(gyeongri/print_flow.py): 인쇄 성공 → 색 초록·명세표인쇄완료(AI)·
  printed_at, 문자 "[삼화AI] 명세표 등록·인쇄 완료: (주)선기산업 525,800 외 N장" / 인쇄 실패 → 노랑·명세표발행완료(AI) 그대로,
  등록 문자 + "[삼화AI] 인쇄 실패(사유) — 직접 인쇄: 거래처 금액".
- 화면 없음(SSH·세션 0): 업로드를 시도하지 않고 파일은 outbox에, 산출근거 "[자동업로드 보류: 화면 없음]", 문자 4번.
- 실패 확정(재시도까지 끝난 실패·불명·중복 의심·보류·예외)이면 파일 사본을 드롭박스 인계 폴더 미업로드\ 로 넘기고
  문자 끝에 " → 드롭박스 00_AGENT\미업로드" (issuer/handoff.py — 사람이 메인 PC에서 올림).
"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

from loguru import logger

import notifier
from watcher import SheetWriter, with_block_tag

PREFIX = notifier.PREFIX
FAIL_TAG = "[자동업로드 실패: {step}]"
HOLD_TAG = "[자동업로드 보류: 화면 없음]"
RETRY_TAG = "[자동업로드 재시도 대기 {at}]"
RETRY_RE = re.compile(r"\s*\[자동업로드 재시도 대기 \d{1,2}:\d{2}\]")
RETRY_STATUS = "재시도 대기"
# 등록(저장) 버튼을 누르기 전 단계 — 실패해도 경리나라에 아무것도 안 들어갔으므로 자동 재시도 안전
PRE_SAVE_STEPS = frozenset({"open", "login", "security", "popups", "find", "list", "list_dates", "statement_list",
                            "excel_upload", "upload", "file_chooser", "crash"})   # crash = 저장 전 탭 크래시

STEP_LABELS = {  # upload_file 단계 → 사람이 읽을 단계명
    "read_file": "파일 읽기", "open": "크롬 열기", "login": "로그인", "duplicate": "중복 확인", "find": "목록 조회",
    "list": "목록 조회", "list_dates": "목록 기간", "excel_upload": "엑셀일괄등록 이동", "upload": "파일 넣기",
    "compare": "대조", "save": "저장", "verify": "저장 확인", "exception": "예외", "duplicate": "중복 의심 — 확인",
    "timeout": "시간 초과", "color": "색", "crash": "크롬 탭 크래시",
}


def mode(cfg: dict) -> str:
    m = str((cfg.get("issue") or {}).get("mode") or "file").strip().lower()
    return m if m in ("file", "web") else "file"


def auto_print(cfg: dict) -> bool:
    """issue.auto_print: true 면 업로드 성공 직후 바로 인쇄까지."""
    return bool((cfg.get("issue") or {}).get("auto_print", False))


def step_label(step: str) -> str:
    return STEP_LABELS.get(step or "", step or "알 수 없음")


def retry_minutes(cfg: dict) -> float:
    return float((cfg.get("issue") or {}).get("upload_retry_min", 5))


def pre_save_failure(res: dict) -> bool:
    """등록 버튼을 누르기 전 단계의 실패인가 (시간 초과도 저장 전이면 status '실패' — 저장 뒤면 '불명')."""
    return res.get("status") == "실패" and res.get("step") in (PRE_SAVE_STEPS | {"timeout"})


# ---------------------------------------------------------------- 문자 문구
def first_label(statements) -> str:
    """'(주)선기산업 525,800 외 1장'."""
    if not statements:
        return ""
    s = statements[0]
    total = s["total"] if isinstance(s, dict) else s.supply + s.tax
    client = s["client"] if isinstance(s, dict) else s.client
    more = f" 외 {len(statements) - 1}장" if len(statements) > 1 else ""
    return f"{client} {total:,}{more}"


def success_message(statements, color_ok: bool = True) -> str:
    tail = " — 인쇄 대기(노랑)" if color_ok else " — 인쇄 대기(색 지정 실패, 직접 노랑)"
    return f"{PREFIX} 명세표 등록: {first_label(statements)}{tail}"


def failure_message(step: str, file_name: str) -> str:
    return f"{PREFIX} 자동 업로드 실패({step}) — 직접 업로드 필요: {file_name}"


def duplicate_message(file_name: str, dups) -> str:
    first = ""
    if dups:
        s, r = dups[0]
        first = f" — {s['client']} {s['total']:,} 기존 {r['no']}" + (f" 외 {len(dups) - 1}장" if len(dups) > 1 else "")
    return f"{PREFIX} 자동 업로드 중단(중복 의심 — 확인): {file_name}{first}"


def hold_message(file_name: str) -> str:
    return f"{PREFIX} 자동 업로드 보류(화면 없음) — 직접 업로드 필요: {file_name}"


def give_up(issuer, name: str, reason: str, message: str) -> bool:
    """실패 확정: 인계 폴더로 사본(되면 문자 끝에 위치 안내) + 실패 문자. 인계 실패는 경고만. → 인계됐나."""
    from issuer import handoff
    ok = False
    try:
        ok = handoff.send(issuer.con, issuer.cfg, name, reason)
    except Exception as e:  # noqa: BLE001 — 인계 때문에 발행기가 멈추면 안 됨
        logger.warning("미업로드 인계 예외 {}: {}", name, e)
    notifier.upload_failed(message + (handoff.sms_suffix(issuer.cfg) if ok else ""))
    return ok


# ---------------------------------------------------------------- 브라우저 쪽 (기본 구현)
class BrowserUploader:
    """GyeongriWeb 하나로 업로드 → (성공이면) 색까지. 크롬은 열어 둔 채 연결만 끊는다."""

    def __init__(self, color: str = "노랑", con=None, cfg: dict | None = None):
        self.color = color
        self.web = None
        self.con = con            # 인쇄 뒤처리(DB)용 — 발행기와 같은 연결
        self.cfg_all = cfg or {}  # sheets.yaml 전체 (인쇄 뒤 시트 쓰기·print_color)

    def upload(self, path: Path, known_nos=()) -> dict:
        """같은 바퀴의 다음 파일이면 이미 붙은 GyeongriWeb·탭을 그대로 씀 (open() 이 '이미 열림(재사용)')."""
        from gyeongri.web import GyeongriWeb
        if self.web is None:
            self.web = GyeongriWeb()
        try:
            return self.web.upload_file(path, known_nos=known_nos)
        except Exception as e:  # noqa: BLE001
            logger.exception("자동 업로드 예외 {}", path.name)
            return {"status": "실패", "step": "exception", "note": f"{type(e).__name__}: {e}"}

    def set_color(self, nos: list[str], dates: dict[str, str]) -> bool:
        from gyeongri.web import STEP_SEC, StepResult
        try:
            with self.web.limit(STEP_SEC):   # 색도 한 단계 — 90초 넘으면 색만 실패 (등록은 성공)
                self.web.begin_step("color")
                out = self.web.set_color(nos, self.color, dates)
                if isinstance(out, list) and self.con is not None:   # 번호가 바뀐 명세표 → 새 번호로 한 번 더
                    from gyeongri import renumber
                    out, _ = renumber.redo_missing(self.con, self.cfg_all, self.web, out,
                                                   lambda ns, ds: self.web.set_color(ns, self.color, ds), key="note")
        except Exception as e:  # noqa: BLE001 — StepTimeout 포함
            logger.warning("색 지정 예외: {}", e)
            return False
        if isinstance(out, StepResult):
            logger.warning("색 지정 실패: {} {}", out.note, out.screenshot)
            return False
        for r in out:
            (logger.info if r["ok"] else logger.warning)("색 {} {} {}", r["no"], r["note"], r.get("screenshot", ""))
        return all(r["ok"] for r in out)

    def print(self, nos: list[str], snapshots: dict | None = None) -> dict | None:
        """업로드 직후 바로 인쇄 → 뒤처리(초록·명세표인쇄완료(AI)·printed_at / 실패 문자). 예외면 실패로 문자 후 dict."""
        import sqlite3

        import hangwatch
        from gyeongri import print_flow, record
        from gyeongri.web import StepResult
        con = self.con if self.con is not None else sqlite3.connect(":memory:")
        blocks = record.blocks_by_numbers(con, nos)
        wss = {k: v["ws"] for k, v in (snapshots or {}).items() if isinstance(v, dict) and v.get("ws") is not None}
        try:
            self.web.print_progress = hangwatch.progress
            with self.web.limit(150 * max(1, len(nos)) + 120):   # 장마다 최대 약 2분 반 + 크롬 재시작
                self.web.begin_step("print")
                results = self.web.print_statements(nos, {n: b["block_date"] for n, b in blocks.items()},
                                                    clients={n: b["client"] for n, b in blocks.items()
                                                             if b.get("client")})
                if isinstance(results, StepResult):
                    results = print_flow.step_failure(results, nos, blocks)
                results, blocks = print_flow.renumbered(con, self.cfg_all, self.web, results, blocks, wss=wss)
        except Exception as e:  # noqa: BLE001 — StepTimeout 포함
            logger.warning("자동 인쇄 예외: {}", e)
            results = [{"no": n, "ok": False, "reason": "시간 초과" if "Timeout" in type(e).__name__
                        else f"예외 {type(e).__name__}", "seconds": 0.0} for n in nos]
            try:
                self.web.close_viewers()
            except Exception:  # noqa: BLE001
                pass
        for r in results:
            (logger.info if r["ok"] else logger.warning)("자동 인쇄 {} {} {}초 {}", r["no"],
                                                       "성공" if r["ok"] else f"실패({r.get('reason')})",
                                                       r.get("seconds", 0), r.get("queue", ""))
        try:
            return print_flow.finish(con, self.cfg_all, self.web, results, blocks, wss=wss)
        except Exception as e:  # noqa: BLE001
            logger.exception("자동 인쇄 뒤처리 실패: {}", e)
            return None

    def close(self) -> None:
        if self.web is not None:
            self.web.detach()
            self.web = None


# 탭 상태를 알 수 없는 실패 — 같은 바퀴 다음 파일은 새 탭에서 (그 밖의 실패는 같은 탭 계속)
RESET_STEPS = frozenset({"exception", "timeout", "crash", "open"})


class RoundUploads:
    """발행기 한 바퀴의 outbox 파일들(새 파일 + 재시도 대기)이 업로더(경리나라 탭) 하나를 같이 쓴다:
    첫 파일에서 열고, 순서대로 업로드·인쇄, 바퀴 끝 close() 에서 닫는다. 중간 파일이 실패해도 다음 파일은 계속
    (실패 처리는 파일별). 탭 상태를 모르는 실패(예외·시간 초과·크래시)면 그 업로더만 닫고 다음 파일은 새로."""

    def __init__(self, factory: Callable[[], object]):
        self.factory = factory
        self.up = None
        self.files = 0
        self.opened = 0

    def get(self):
        if self.up is None:
            self.up = self.factory()
            self.opened += 1
        self.files += 1
        return self.up

    def after(self, res: dict | None) -> None:
        if res is None or (res.get("status") != "성공" and (res.get("step") in RESET_STEPS or res.get("crash"))):
            self.close()

    def close(self) -> None:
        if self.up is not None:
            try:
                self.up.close()
            except Exception:  # noqa: BLE001
                pass
            self.up = None

    def finish(self) -> None:
        self.close()
        if self.files > 1:
            logger.info("issuer web 모드: 이번 바퀴 파일 {}개를 경리나라 탭 {}번 열어 처리", self.files, self.opened)


def count_print_waiting(cfg: dict, days: int | None = None) -> int | None:
    """인쇄 대기(노랑) 수 — 매출거래명세표 목록 최근 days일(issue.print_wait_days, 기본 31)에서 메모 색=노랑 개수.
    화면 없는 세션이거나 실패하면 None."""
    from datetime import date, timedelta

    from gyeongri.web import GyeongriWeb, StepResult, headless_session
    if headless_session():
        return None
    days = int(days or (cfg.get("issue") or {}).get("print_wait_days", 31))
    from gyeongri.lock import GyeongriLock
    from gyeongri.web import STEP_SEC
    lk = GyeongriLock("agent")
    if not lk.try_acquire():   # CLI가 경리나라 사용 중 — 요약엔 '모름'
        logger.info("인쇄 대기(노랑) 세기 건너뜀 — 경리나라 사용 중")
        return None
    web = GyeongriWeb()
    try:
        with web.limit(STEP_SEC):   # 일일 요약용 — 90초 넘으면 None (StepTimeout은 아래 except)
            web.begin_step("count")
            res = web.open()
            if res.ok:
                res = web.ensure_logged_in()
            if not res.ok:
                return None
            today = date.today()
            rows = web.find_statements((today - timedelta(days=days)).isoformat(), end=today.isoformat())
        if isinstance(rows, StepResult):
            return None
        return sum(1 for r in rows if r.get("color") == "yellow")
    except Exception as e:  # noqa: BLE001
        logger.warning("인쇄 대기(노랑) 세기 실패: {}", e)
        return None
    finally:
        web.detach()
        lk.release()


# ---------------------------------------------------------------- 인쇄 뒤 색 재시도
def retry_print_colors(issuer, web_factory=None, headless=None, now=None) -> dict | None:
    """인쇄는 됐는데(printed_at) 색이 아직인 명세표를 다시 초록으로 — 발행기 바퀴마다 부르되 issue.color_retry_min(기본 3분)
    간격으로만, 인쇄 뒤 하루까지. 대상이 없으면 브라우저를 열지 않는다. 화면 없는 세션이면 건너뜀. → retry_colors 결과 또는 None."""
    import time

    from gyeongri import print_flow, record
    from gyeongri.web import STEP_SEC, GyeongriWeb, headless_session
    gap = float(issuer.icfg.get("color_retry_min", 3)) * 60
    last = getattr(issuer, "_color_retry_at", None)
    if last is not None and time.monotonic() - last < gap:
        return None
    issuer._color_retry_at = time.monotonic()
    from datetime import datetime, timedelta
    since = ((now or datetime.now()) - timedelta(hours=24)).isoformat(timespec="seconds")
    if not record.color_retry_numbers(issuer.con, since):
        return None
    if (headless or headless_session)():
        return None
    import hangwatch
    web = (web_factory or GyeongriWeb)()
    try:
        hangwatch.progress("색 재시도")
        with web.limit(STEP_SEC):
            web.begin_step("color")
            res = web.open()
            if res.ok:
                res = web.ensure_logged_in()
            if not res.ok:
                logger.warning("인쇄 뒤 색 재시도: 경리나라 열기 실패 {}", res.note)
                return None
            return print_flow.retry_colors(issuer.con, issuer.cfg, web, now=now)
    except Exception as e:  # noqa: BLE001 — StepTimeout 포함, 다음 간격에 다시
        logger.warning("인쇄 뒤 색 재시도 예외: {}", e)
        return None
    finally:
        try:
            web.detach()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 명세표번호 변경 점검 (10분마다)
def renumber_check(issuer, web_factory=None, headless=None, now=None) -> dict | None:
    """오늘 AI 발행 명세표 중 번호가 경리나라 목록에 없는 것을 거래일·거래처로 다시 찾아 갱신 (gyeongri.renumber.check_today).
    발행기 바퀴(경리나라 잠금을 쥔 동안)마다 부르되 renumber.CHECK_GAP_SEC(10분) 간격으로만, 목록은 한 번만 읽는다.
    오늘 발행한 것이 없으면 브라우저를 열지 않는다. 화면 없는 세션이면 건너뜀."""
    import time
    from datetime import datetime

    from gyeongri import renumber
    from gyeongri.web import STEP_SEC, GyeongriWeb, headless_session
    last = getattr(issuer, "_renumber_at", None)
    if last is not None and time.monotonic() - last < renumber.CHECK_GAP_SEC:
        return None
    issuer._renumber_at = time.monotonic()
    now = now or datetime.now()
    if not renumber.today_blocks(issuer.con, now.date()):
        return None
    if (headless or headless_session)():
        return None
    import hangwatch
    web = (web_factory or GyeongriWeb)()
    try:
        hangwatch.progress("명세표번호 점검")
        with web.limit(STEP_SEC):
            web.begin_step("renumber")
            res = web.open()
            if res.ok:
                res = web.ensure_logged_in()
            if not res.ok:
                logger.warning("명세표번호 점검: 경리나라 열기 실패 {}", res.note)
                return None
            return renumber.check_today(issuer.con, issuer.cfg, web, today=now.date(), now=now)
    except Exception as e:  # noqa: BLE001 — StepTimeout 포함, 다음 간격에 다시
        logger.warning("명세표번호 점검 예외: {}", e)
        return None
    finally:
        try:
            web.detach()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 파일 하나 처리
def _block_dicts(cands, name: str) -> list[dict]:
    out = []
    for c in cands:
        s = c.statement
        out.append({"block_id": s.block_id, "sheet": c.sheet, "tab": c.tab, "client": s.client, "reg_no": s.reg_no,
                    "block_date": s.day.isoformat(), "supply": s.supply, "tax": s.tax,
                    "row_ids": [r["row_id"] for r in c.rows], "file_name": name})
    return out


def _stmt_dicts(cands) -> list[dict]:
    return [{"date": c.statement.day.isoformat(), "client": c.statement.client, "reg_no": c.statement.reg_no,
             "total": c.statement.supply + c.statement.tax} for c in cands]


def _tag_basis(issuer, snapshots: dict, cands, tag: str) -> None:
    """산출근거 끝에 tag (이미 있으면 그대로, '[자동업로드 재시도 대기 …]'는 뗌 — tag '' 면 떼기만). SheetWriter로."""
    by_sheet: dict[str, list] = {}
    for c in cands:
        by_sheet.setdefault(c.sheet, []).append(c)
    for key, cs in by_sheet.items():
        scfg = issuer.cfg["sheets"][key]
        if "basis" not in scfg["columns"] or key not in snapshots:
            continue
        writer = SheetWriter(scfg["columns"], scfg["data_start_row"], scfg["hash_columns"], check=scfg)
        for c in cs:
            for r in c.rows:
                cur = issuer._cell(scfg, r, "basis")
                head = (r.get("block_tag") or "") + f" [→ {c.file_name}]" if getattr(c, "file_name", None) else ""
                base = with_block_tag(head.strip(), cur) if head.strip() else cur
                base = RETRY_RE.sub("", base).strip()   # 재시도 대기 표시는 다음 결과로 바뀜 (tag '' = 떼기만)
                new = base if not tag or tag in base else f"{base} {tag}".strip()
                if new == cur:
                    continue
                writer.add(r["rownum"], "basis", new, r["row"], row_id=r["row_id"])
        writer.flush(snapshots[key]["ws"], issuer.dry_run)


def handle_new_file(issuer, path: Path, cands, snapshots: dict,
                    uploader_factory: Callable[[], object] | None = None,
                    headless: Callable[[], bool] | None = None, retry: bool = False,
                    now: datetime | None = None, uploads: RoundUploads | None = None) -> str:
    """bundle 이 만든 파일 하나를 자동 업로드하고 결과대로 기록. → 결과 상태 (성공·실패·불명·중복 의심·보류·재시도 대기).
    retry=True 는 retry_pending_uploads 의 두 번째 시도 — 또 실패하면 재시도 없이 실패 문자.
    uploads(RoundUploads)를 주면 그 바퀴의 업로더(탭)를 같이 쓰고 닫지 않음 (바퀴 끝에 발행기가 닫음)."""
    from gyeongri import record
    from gyeongri.web import headless_session
    con: sqlite3.Connection = issuer.con
    name = path.name
    for c in cands:
        c.file_name = name
    record.require_upload_columns(con)
    if (headless or headless_session)():
        logger.warning("issuer web 모드: 화면 없음 — 업로드 보류 {} (파일은 outbox에, 데스크톱에서 사람이 재시도)", name)
        record.set_auto_status(con, name, "보류", "화면 없음")
        _tag_basis(issuer, snapshots, cands, HOLD_TAG)
        give_up(issuer, name, "화면 없음(보류)", hold_message(name))
        return "보류"
    color = (issuer.icfg.get("web_color") or "노랑")
    factory = uploader_factory or (lambda: BrowserUploader(color, con=con, cfg=issuer.cfg))
    up = uploads.get() if uploads is not None else factory()
    res = None
    try:
        logger.info("issuer web 모드: {} 자동 업로드 시작 (명세표 {}장)", name, len(cands))
        import hangwatch
        from gyeongri.statements import known_statement_nos
        hangwatch.progress("업로드 시작")   # 업로드는 최대 3분 + 색 90초 — 감시견(4분)을 단계마다 새로
        res = up.upload(path, known_statement_nos(con))
        hangwatch.progress("업로드 끝")
        status, step = res.get("status"), res.get("step", "")
        logger.info("issuer web 모드: {} → {} [{}] {}", name, status, step, res.get("note", ""))
        blocks = _block_dicts(cands, name)
        ours = _stmt_dicts(cands)
        if status == "성공":
            assigned, missing = record.match_blocks(blocks, res.get("matched") or [])
            for b in missing:
                logger.warning("issuer web 모드: {} 묶음 {} 명세표번호 못 짝지음 — 시트 확인 필요", name, b["block_id"])
            if retry:
                _tag_basis(issuer, snapshots, cands, "")   # '[자동업로드 재시도 대기 …]' 떼기
            _finish(issuer, snapshots, cands, name, assigned, path)
            color_ok = up.set_color([b["no"] for b in assigned], {b["no"]: b["block_date"] for b in assigned}) \
                if assigned else False
            record.set_auto_status(con, name, "성공", "" if color_ok else "색 실패")
            if assigned and auto_print(issuer.cfg):
                from gyeongri import print_flow
                hangwatch.progress("인쇄 시작")
                pr = up.print([b["no"] for b in assigned], snapshots)
                hangwatch.progress("인쇄 끝")
                if pr is not None and not pr["fail"]:
                    notifier.uploaded(print_flow.done_message(first_label(ours)))
                else:   # 인쇄 실패 문자는 print_flow.finish 가 이미 보냄 (4번, 즉시)
                    notifier.uploaded(success_message(ours, color_ok=color_ok))
                return "성공"
            notifier.uploaded(success_message(ours, color_ok=color_ok))
            return "성공"
        if not retry and pre_save_failure(res):
            # 등록 버튼 전 단계 실패 → 중복 위험 없음: N분 뒤 한 번 더 (문자는 그때도 실패하면)
            now = now or datetime.now()
            at = now + timedelta(minutes=retry_minutes(issuer.cfg))
            label = step_label(step)
            record.set_auto_status(con, name, RETRY_STATUS, label, now=now.isoformat(timespec="seconds"))
            _tag_basis(issuer, snapshots, cands, RETRY_TAG.format(at=at.strftime("%H:%M")))
            logger.warning("issuer web 모드: {} 자동 업로드 실패({}) — 등록 전 단계라 {} 에 자동 재시도. {} {}", name, label,
                           at.strftime("%H:%M"), res.get("note", ""), res.get("screenshot", ""))
            return RETRY_STATUS
        # 실패·불명·중복 의심 → 1단계로 후퇴 (파일·상태 그대로)
        label = step_label("duplicate" if status == "중복 의심" else step) + (" — 결과 불명" if status == "불명" else "")
        record.set_auto_status(con, name, status or "실패", label)
        _tag_basis(issuer, snapshots, cands, FAIL_TAG.format(step=label))
        give_up(issuer, name, label, duplicate_message(name, res.get("duplicates")) if status == "중복 의심"
                else failure_message(label, name))
        logger.warning("issuer web 모드: {} 자동 업로드 {}({}) — 파일 outbox 그대로, 직접 업로드 필요. {} {}", name, status,
                       label, res.get("note", ""), res.get("screenshot", ""))
        return status or "실패"
    finally:
        if uploads is not None:
            uploads.after(res)
        else:
            try:
                up.close()
            except Exception:  # noqa: BLE001
                pass


def _rebuild_cands(issuer, name: str, snapshots: dict):
    """재시도할 파일의 묶음들을 DB(issue_file_blocks) + 이번 바퀴 스냅숏 행으로 다시 → (cands, 이유).
    시트 스냅숏이 없으면 (None, '') = 다음 바퀴로 미룸. 행이 없어졌거나 상태가 명세표발행대기가 아니거나 작성자가 있으면
    (None, 이유) = 사람이 손댄 것 → 재시도 취소."""
    from issuer.outbox import Candidate
    from watcher import ST_PENDING
    cands = []
    for key, tab, bid, client, reg_no, bdate, supply, tax, row_ids in issuer.con.execute(
            "SELECT sheet, tab, block_id, client, reg_no, block_date, supply, tax, row_ids FROM issue_file_blocks"
            " WHERE file_name=? AND removed_at IS NULL ORDER BY rowid", (name,)).fetchall():
        snap = snapshots.get(key)
        if not snap or key not in issuer.cfg["sheets"]:
            return None, ""
        scfg = issuer.cfg["sheets"][key]
        by_id = {r["row_id"]: r for r in snap["rows"]}
        rows = [by_id.get(i) for i in json.loads(row_ids or "[]")]
        if not rows or any(r is None for r in rows):
            return None, f"묶음 {bid} 행이 시트에서 없어짐"
        if any(r["status"] != ST_PENDING for r in rows):
            return None, f"묶음 {bid} 상태가 바뀜"
        if any(issuer._cell(scfg, r, "author") or r.get("author") for r in rows):
            return None, f"묶음 {bid} 작성자 있음"
        st = SimpleNamespace(block_id=bid, client=client, reg_no=reg_no, day=date.fromisoformat(bdate),
                             supply=int(supply or 0), tax=int(tax or 0))
        cands.append(Candidate(key, tab, rows, st))
    if not cands:
        return None, "파일에 묶음 없음"
    return cands, ""


def retry_pending_uploads(issuer, snapshots: dict, uploader_factory=None, headless=None,
                          now: datetime | None = None, uploads: RoundUploads | None = None) -> list[str]:
    """'재시도 대기' 파일 중 실패 뒤 upload_retry_min 분이 지난 것을 한 번 더 업로드 (발행기 바퀴마다). DB에 남으므로
    에이전트를 다시 켜도 이어서 함. 그사이 사람이 손댔으면(행 상태·작성자·삭제·파일 이동) 재시도 취소(문자 없음).
    → 처리한 파일 이름들."""
    from gyeongri import record
    con = issuer.con
    record.require_upload_columns(con)
    now = now or datetime.now()
    wait = timedelta(minutes=retry_minutes(issuer.cfg))
    done = []
    for name, path, step_lbl, at in con.execute(
            "SELECT file_name, path, auto_step, auto_at FROM issue_files WHERE auto_status=? ORDER BY auto_at",
            (RETRY_STATUS,)).fetchall():
        try:
            if now - datetime.fromisoformat(at) < wait:
                continue
        except (TypeError, ValueError):
            pass
        label = step_lbl or "알 수 없음"
        cands, why = _rebuild_cands(issuer, name, snapshots)
        if cands is None and not why:
            continue   # 이번 바퀴에 그 시트를 못 읽음 → 다음 바퀴
        p = Path(path or "")
        if cands is not None and not p.is_file():
            cands, why = None, "outbox 파일 없음"
        if cands is None:
            # 기다리는 사이 사람이 손댐(직접 올리고 작성자 입력·행 삭제·파일 이동) → 올리지 않음. 문자 없음(사람이 처리 중)
            logger.warning("issuer web 모드: {} 자동 재시도 취소 — {} (사람이 처리한 것으로 봄)", name, why)
            record.set_auto_status(con, name, "실패", f"{label} — 재시도 취소({why})")
            done.append(name)
            continue
        logger.info("issuer web 모드: {} 자동 재시도 (1차 실패: {})", name, label)
        try:
            handle_new_file(issuer, p, cands, snapshots, uploader_factory, headless, retry=True, uploads=uploads)
        except Exception:
            logger.exception("issuer web 모드: {} 재시도 중 예외 — 직접 업로드 필요", name)
            record.set_auto_status(con, name, "실패", "예외")
            give_up(issuer, name, "예외", failure_message("예외", name))
        done.append(name)
    return done


def _finish(issuer, snapshots, cands, name, assigned, path: Path) -> None:
    """성공: DB·시트(SheetWriter)·파일 이동·줄 학습."""
    from gyeongri import record
    con = issuer.con
    record.record_upload_db(con, name, assigned, issuer.ai)
    wss = {k: v["ws"] for k, v in snapshots.items() if isinstance(v, dict) and v.get("ws") is not None}
    try:
        cells = record.write_sheets(con, issuer.cfg, assigned, issuer.ai, wss=wss)
        for sheet, cs in cells.items():
            logger.info("issuer web 모드: 시트 {} {}", sheet, ", ".join(f"{a}={v}" for a, v in cs) or "쓴 셀 없음")
    except Exception as e:  # noqa: BLE001
        logger.exception("issuer web 모드: 시트 쓰기 실패 {} — DB엔 기록됨, 다음 바퀴에 watcher가 상태를 맞춤", e)
    dest_dir = issuer.outbox_dir() / "uploaded"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / name
    try:
        path.replace(dest)
        con.execute("UPDATE issue_files SET path=? WHERE file_name=?", (str(dest), name))
        con.commit()
    except OSError as e:
        logger.warning("파일 이동 실패 {} → {}: {}", path, dest, e)
    done = {b["block_id"] for b in assigned}
    for c in cands:
        if c.statement.block_id in done and issuer.cfg["sheets"][c.sheet].get("kind") == "job" and c.sheet in snapshots:
            for r in c.rows:
                r["status"] = "명세표발행완료(AI)"
            try:
                issuer._learn(issuer.cfg["sheets"][c.sheet], snapshots[c.sheet], c.rows)
                con.commit()
            except Exception as e:  # noqa: BLE001
                logger.warning("명세표발행완료(AI) 줄 학습 실패 {}: {}", c.statement.block_id, e)
