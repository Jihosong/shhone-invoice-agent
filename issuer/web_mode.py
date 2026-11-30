"""발행기 web 모드 (config issue.mode: web) — outbox 파일이 만들어진 그 자리에서 경리나라 웹에 자동 업로드.

Issuer.bundle 이 파일을 만든 직후 handle_new_file() 을 부른다(파일 하나씩, 만든 순서대로). 결과별:
- 성공: issue_files 기록 · 파일 → data/outbox/uploaded/ · 묶음 행 상태 명세표발행완료(AI) · 명세표번호 칸 · 첫 행 작성자 AI
  (시트 쓰기는 SheetWriter) · 임가공 줄 즉시 학습 · 명세표 메모 색 노랑(인쇄 대기 표시) · 문자 1번
  "[삼화AI] 명세표 등록: (주)선기산업 525,800 외 N장 — 인쇄 대기(노랑)".
- 실패·불명: 파일은 outbox 그대로, 상태 명세표발행대기 유지, 산출근거 끝 "[자동업로드 실패: 단계명]", 문자 4번
  "[삼화AI] 자동 업로드 실패(단계명) — 직접 업로드 필요: 파일명". 같은 파일은 자동으로 다시 시도하지 않는다
  (업로드는 파일을 만든 직후 한 번뿐) — 사람이 agent.py gyeongri upload <파일> 로 재시도하거나 직접 올리고 작성자 AI(1단계 마감).
- 중복 의심(명세표 일자=발행일 목록에 같은 거래처·같은 합계가 있는데 우리가 기록한 명세표번호가 아님): 업로드 안 함,
  파일·상태 그대로 + 산출근거 "[자동업로드 실패: 중복 의심 — 확인]", 문자 "[삼화AI] 자동 업로드 중단(중복 의심 — 확인): 파일명 …".
- issue.auto_print: true 면 성공 직후 그 명세표들을 바로 인쇄(gyeongri/print_flow.py): 인쇄 성공 → 색 초록·명세표인쇄완료(AI)·
  printed_at, 문자 "[삼화AI] 명세표 등록·인쇄 완료: (주)선기산업 525,800 외 N장" / 인쇄 실패 → 노랑·명세표발행완료(AI) 그대로,
  등록 문자 + "[삼화AI] 인쇄 실패(사유) — 직접 인쇄: 거래처 금액".
- 화면 없음(SSH·세션 0): 업로드를 시도하지 않고 파일은 outbox에, 산출근거 "[자동업로드 보류: 화면 없음]", 문자 4번.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Callable

from loguru import logger

import notifier
from watcher import SheetWriter, with_block_tag

PREFIX = notifier.PREFIX
FAIL_TAG = "[자동업로드 실패: {step}]"
HOLD_TAG = "[자동업로드 보류: 화면 없음]"

STEP_LABELS = {  # upload_file 단계 → 사람이 읽을 단계명
    "read_file": "파일 읽기", "open": "크롬 열기", "login": "로그인", "duplicate": "중복 확인", "find": "목록 조회",
    "list": "목록 조회", "list_dates": "목록 기간", "excel_upload": "엑셀일괄등록 이동", "upload": "파일 넣기",
    "compare": "대조", "save": "저장", "verify": "저장 확인", "exception": "예외", "duplicate": "중복 의심 — 확인",
    "timeout": "시간 초과", "color": "색",
}


def mode(cfg: dict) -> str:
    m = str((cfg.get("issue") or {}).get("mode") or "file").strip().lower()
    return m if m in ("file", "web") else "file"


def auto_print(cfg: dict) -> bool:
    """issue.auto_print: true 면 업로드 성공 직후 바로 인쇄까지."""
    return bool((cfg.get("issue") or {}).get("auto_print", False))


def step_label(step: str) -> str:
    return STEP_LABELS.get(step or "", step or "알 수 없음")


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


# ---------------------------------------------------------------- 브라우저 쪽 (기본 구현)
class BrowserUploader:
    """GyeongriWeb 하나로 업로드 → (성공이면) 색까지. 크롬은 열어 둔 채 연결만 끊는다."""

    def __init__(self, color: str = "노랑", con=None, cfg: dict | None = None):
        self.color = color
        self.web = None
        self.con = con            # 인쇄 뒤처리(DB)용 — 발행기와 같은 연결
        self.cfg_all = cfg or {}  # sheets.yaml 전체 (인쇄 뒤 시트 쓰기·print_color)

    def upload(self, path: Path, known_nos=()) -> dict:
        from gyeongri.web import GyeongriWeb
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
                results = self.web.print_statements(nos, {n: b["block_date"] for n, b in blocks.items()})
            if isinstance(results, StepResult):
                results = print_flow.step_failure(results, nos, blocks)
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


def count_print_waiting(cfg: dict, days: int | None = None) -> int | None:
    """인쇄 대기(노랑) 수 — 매출거래명세표 목록 최근 days일(issue.print_wait_days, 기본 31)에서 메모 색=노랑 개수.
    화면 없는 세션이거나 실패하면 None."""
    from datetime import date, timedelta

    from gyeongri.web import GyeongriWeb, StepResult, headless_session
    if headless_session():
        return None
    days = int(days or (cfg.get("issue") or {}).get("print_wait_days", 31))
    from gyeongri.web import STEP_SEC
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
    """산출근거 끝에 tag (이미 있으면 그대로). SheetWriter로."""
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
                if tag in base:
                    continue
                writer.add(r["rownum"], "basis", f"{base} {tag}".strip(), r["row"], row_id=r["row_id"])
        writer.flush(snapshots[key]["ws"], issuer.dry_run)


def handle_new_file(issuer, path: Path, cands, snapshots: dict,
                    uploader_factory: Callable[[], object] | None = None,
                    headless: Callable[[], bool] | None = None) -> str:
    """bundle 이 만든 파일 하나를 자동 업로드하고 결과대로 기록. → 결과 상태 (성공·실패·불명·중복 의심·보류)."""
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
        notifier.upload_failed(hold_message(name))
        return "보류"
    color = (issuer.icfg.get("web_color") or "노랑")
    up = (uploader_factory or (lambda: BrowserUploader(color, con=con, cfg=issuer.cfg)))()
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
        # 실패·불명·중복 의심 → 1단계로 후퇴 (파일·상태 그대로)
        label = step_label("duplicate" if status == "중복 의심" else step) + (" — 결과 불명" if status == "불명" else "")
        record.set_auto_status(con, name, status or "실패", label)
        _tag_basis(issuer, snapshots, cands, FAIL_TAG.format(step=label))
        notifier.upload_failed(duplicate_message(name, res.get("duplicates")) if status == "중복 의심"
                               else failure_message(label, name))
        logger.warning("issuer web 모드: {} 자동 업로드 {}({}) — 파일 outbox 그대로, 직접 업로드 필요. {} {}", name, status,
                       label, res.get("note", ""), res.get("screenshot", ""))
        return status or "실패"
    finally:
        try:
            up.close()
        except Exception:  # noqa: BLE001
            pass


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
