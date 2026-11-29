"""명세표 인쇄 뒤처리 — agent.py gyeongri print / print-pending · issuer web 모드 자동 인쇄(issue.auto_print)가 같이 쓴다.

성공(대기열에 들어갔다가 빠짐): 메모 색 초록(issue.print_color) · DB issue_file_blocks.printed_at(파일 다 되면 issue_files.printed_at)
  · 묶음 행 상태 명세표인쇄완료(AI) (DB rows + 시트 상태 칸, 지금 명세표발행완료(AI)인 행만).
실패: 색 노랑 그대로 · 상태 명세표발행완료(AI) 유지 · 문자 4번 "[삼화AI] 인쇄 실패(사유) — 직접 인쇄: 거래처 금액".
"""
from __future__ import annotations

import sqlite3

from loguru import logger

import notifier

PREFIX = notifier.PREFIX


def label(blocks: list[dict]) -> str:
    """'(주)선기산업 525,800 외 1장'."""
    if not blocks:
        return ""
    b = blocks[0]
    return f"{b['client']} {int(b['total']):,}" + (f" 외 {len(blocks) - 1}장" if len(blocks) > 1 else "")


def fail_message(reason: str, blocks: list[dict]) -> str:
    return f"{PREFIX} 인쇄 실패({reason}) — 직접 인쇄: {label(blocks)}"


def done_message(statements_label: str) -> str:
    """등록 + 인쇄 모두 성공 (web 모드 자동 인쇄)."""
    return f"{PREFIX} 명세표 등록·인쇄 완료: {statements_label}"


def print_color(cfg: dict) -> str:
    return (cfg.get("issue") or {}).get("print_color") or "초록"


def finish(con: sqlite3.Connection, cfg: dict, web, results: list[dict], blocks: dict[str, dict],
           wss: dict | None = None, notify: bool = True) -> dict:
    """인쇄 결과 반영. results = web.print_statements 결과, blocks = record.blocks_by_numbers.
    → {ok: [번호], fail: [(번호, 사유)], color_ok: bool, messages: [보낸 실패 문자]}."""
    from gyeongri import record
    from watcher import ST_PRINTED
    ok = [r["no"] for r in results if r.get("ok")]
    fail = [(r["no"], r.get("reason") or "알 수 없음") for r in results if not r.get("ok")]
    out = {"ok": ok, "fail": fail, "color_ok": True, "messages": []}
    if ok:
        color_ok = False
        try:
            from gyeongri.web import StepResult
            res = web.set_color(ok, print_color(cfg), {n: blocks[n]["block_date"] for n in ok if n in blocks})
            color_ok = not isinstance(res, StepResult) and all(r["ok"] for r in res)
            if not color_ok:
                logger.warning("인쇄 뒤 색 {} 실패: {}", print_color(cfg),
                               res.note if isinstance(res, StepResult) else [r for r in res if not r["ok"]])
        except Exception as e:  # noqa: BLE001
            logger.warning("인쇄 뒤 색 지정 예외: {}", e)
        out["color_ok"] = color_ok
        record.record_printed(con, ok)
        mine = [blocks[n] for n in ok if n in blocks]
        if mine:
            try:
                cells = record.write_sheets(con, cfg, mine, wss=wss, status=ST_PRINTED, only_states={ST_PRINTED})
                for sheet, cs in cells.items():
                    logger.info("인쇄 완료 시트 {} {}", sheet, ", ".join(f"{a}={v}" for a, v in cs) or "쓴 셀 없음")
            except Exception as e:  # noqa: BLE001
                logger.exception("인쇄 완료 시트 쓰기 실패 — DB엔 기록됨: {}", e)
    if fail and notify:
        by_reason: dict[str, list[dict]] = {}
        for no, reason in fail:
            by_reason.setdefault(reason, []).append(blocks.get(no) or {"client": no, "total": 0})
        for reason, bs in by_reason.items():
            msg = fail_message(reason, bs)
            out["messages"].append(msg)
            notifier.upload_failed(msg)
    return out


def step_failure(res, nos: list[str], blocks: dict[str, dict]) -> list[dict]:
    """print_statements 가 StepResult(화면·프린터 준비 실패)를 돌려줬을 때 → 번호마다 실패 결과."""
    return [{"no": str(n), "ok": False, "reason": res.note[:60], "seconds": 0.0} for n in nos]
