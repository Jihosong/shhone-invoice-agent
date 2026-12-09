"""명세표 인쇄 뒤처리 — agent.py gyeongri print / print-pending · issuer web 모드 자동 인쇄(issue.auto_print)가 같이 쓴다.

성공(대기열에 들어갔다가 빠짐): 메모 색 초록(issue.print_color) · DB issue_file_blocks.printed_at(파일 다 되면 issue_files.printed_at)
  · 묶음 행 상태 명세표인쇄완료(AI) (DB rows + 시트 상태 칸, 지금 명세표발행완료(AI)인 행만).
실패: 색 노랑 그대로 · 상태 명세표발행완료(AI) 유지 · 문자 4번 "[삼화AI] 인쇄 실패(사유) — 직접 인쇄: 거래처 금액".
인쇄 성공·색 실패: 인쇄 기록·상태는 그대로 성공, 문자 "[삼화AI] 인쇄 완료, 색 변경 실패 — 재시도: 거래처 금액",
  색은 printed_at 있고 print_color_at 없는 것을 매 바퀴(issue.color_retry_min 간격) 하루까지 재시도(retry_colors).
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


def color_fail_message(blocks: list[dict]) -> str:
    """인쇄는 됐고 색만 못 바꿈 — '인쇄 실패'가 아님 (색은 매 바퀴 재시도)."""
    return f"{PREFIX} 인쇄 완료, 색 변경 실패 — 재시도: {label(blocks)}"


def apply_color(con: sqlite3.Connection, cfg: dict, web, nos: list[str], dates: dict[str, str]) -> tuple[list[str], list[str]]:
    """인쇄된 번호들 색(print_color) → 확인된 번호는 print_color_at 기록. → (성공 번호, 실패 번호). 예외도 실패로."""
    from gyeongri import record
    from gyeongri.web import StepResult
    if not nos:
        return [], []
    try:
        res = web.set_color(nos, print_color(cfg), dates)
        if isinstance(res, list):   # 번호가 바뀐 명세표 → 거래일·거래처로 다시 찾아 새 번호로 한 번 더
            from gyeongri import renumber
            res, m = renumber.redo_missing(con, cfg, web, res, lambda ns, ds: web.set_color(ns, print_color(cfg), ds),
                                           key="note")
            nos = [m.get(n, n) for n in nos]
    except Exception as e:  # noqa: BLE001
        logger.warning("인쇄 뒤 색 {} 예외: {}", print_color(cfg), e)
        return [], list(nos)
    if isinstance(res, StepResult):
        logger.warning("인쇄 뒤 색 {} 실패: {} {}", print_color(cfg), res.note, res.screenshot)
        return [], list(nos)
    good = [r["no"] for r in res if r.get("ok")]
    bad = [n for n in nos if n not in good]
    for r in res:
        if not r.get("ok"):
            logger.warning("인쇄 뒤 색 {} 실패 {} {}", print_color(cfg), r["no"], r.get("note", ""))
    record.record_print_colored(con, good)
    return good, bad


def renumbered(con, cfg: dict, web, results: list[dict], blocks: dict[str, dict], wss=None,
               clients=None) -> tuple[list[dict], dict[str, dict]]:
    """인쇄 결과 중 '목록에서 못 찾음' → 거래일·거래처로 새 번호를 찾으면(gyeongri.renumber) 새 번호로 한 번 더 인쇄.
    이미 인쇄됐던 묶음은 다시 인쇄하지 않고 결과에서 뺌. → (결과, 새 번호까지 넣은 blocks)."""
    from gyeongri import record, renumber

    def redo(nos, dates):
        bs = record.blocks_by_numbers(con, nos)
        return web.print_statements(nos, dates, clients={n: b["client"] for n, b in bs.items() if b.get("client")})

    results, m = renumber.redo_missing(con, cfg, web, results, redo, key="reason", skip_printed=True, wss=wss)
    if m:
        blocks = {**{k: v for k, v in blocks.items() if k not in m}, **record.blocks_by_numbers(con, list(m.values()))}
    return results, blocks


def finish(con: sqlite3.Connection, cfg: dict, web, results: list[dict], blocks: dict[str, dict],
           wss: dict | None = None, notify: bool = True) -> dict:
    """인쇄 결과 반영. results = web.print_statements 결과, blocks = record.blocks_by_numbers.
    인쇄 성공과 뒤처리를 나눈다: 대기열·스풀러로 인쇄가 확인된 장은 바로 printed_at + 명세표인쇄완료(AI)(DB·시트),
    그다음 색. 색이 실패해도 인쇄 실패가 아니다 → 문자 '인쇄 완료, 색 변경 실패 — 재시도', 색은 retry_colors 가 매 바퀴.
    → {ok: [번호], fail: [(번호, 사유)], color_ok: bool, color_fail: [번호], messages: [보낸 문자]}."""
    from gyeongri import record
    from watcher import ST_PRINTED
    ok = [r["no"] for r in results if r.get("ok")]
    fail = [(r["no"], r.get("reason") or "알 수 없음") for r in results if not r.get("ok")]
    out = {"ok": ok, "fail": fail, "color_ok": True, "color_fail": [], "messages": [], "envelopes": []}
    if ok:
        record.record_printed(con, ok)       # 인쇄 확인 즉시 — 뒤에서 무엇이 실패해도 다시 인쇄하지 않게
        mine = [blocks[n] for n in ok if n in blocks]
        if mine:
            try:
                cells = record.write_sheets(con, cfg, mine, wss=wss, status=ST_PRINTED, only_states={ST_PRINTED})
                for sheet, cs in cells.items():
                    logger.info("인쇄 완료 시트 {} {}", sheet, ", ".join(f"{a}={v}" for a, v in cs) or "쓴 셀 없음")
            except Exception as e:  # noqa: BLE001
                logger.exception("인쇄 완료 시트 쓰기 실패 — DB엔 기록됨: {}", e)
        if mine:   # 택배 봉투 (envelope.py) — 명세표인쇄완료 직후, 트리거면 봉투 1장. 실패해도 명세표 흐름은 그대로
            import envelope
            out["envelopes"] = envelope.after_print(con, cfg, mine, wss=wss, notify=notify)
        _, bad = apply_color(con, cfg, web, ok, {n: blocks[n]["block_date"] for n in ok if n in blocks})
        out["color_ok"], out["color_fail"] = not bad, bad
        if bad:
            msg = color_fail_message([blocks.get(n) or {"client": n, "total": 0} for n in bad])
            logger.warning("{} ({})", msg, ", ".join(bad))
            if notify:
                out["messages"].append(msg)
                notifier.upload_failed(msg)
    if fail and notify:
        by_reason: dict[str, list[dict]] = {}
        for no, reason in fail:
            by_reason.setdefault(reason, []).append(blocks.get(no) or {"client": no, "total": 0})
        for reason, bs in by_reason.items():
            msg = fail_message(reason, bs)
            out["messages"].append(msg)
            notifier.upload_failed(msg)
    return out


def retry_colors(con: sqlite3.Connection, cfg: dict, web, now=None, max_hours: float = 24) -> dict:
    """인쇄는 됐는데(printed_at) 색이 아직인 것 다시 색 지정 — 인쇄 뒤 max_hours(하루)까지만.
    → {nos: [대상], ok: [성공], fail: [실패]}. 대상이 없으면 web 을 건드리지 않는다."""
    from datetime import datetime, timedelta

    from gyeongri import record
    now = now or datetime.now()
    nos = record.color_retry_numbers(con, (now - timedelta(hours=max_hours)).isoformat(timespec="seconds"))
    if not nos:
        return {"nos": [], "ok": [], "fail": []}
    blocks = record.blocks_by_numbers(con, nos)
    good, bad = apply_color(con, cfg, web, nos, {n: b["block_date"] for n, b in blocks.items()})
    logger.info("인쇄 뒤 색 재시도 {}장 → 성공 {} 실패 {}", len(nos), len(good), len(bad))
    return {"nos": nos, "ok": good, "fail": bad}


def step_failure(res, nos: list[str], blocks: dict[str, dict]) -> list[dict]:
    """print_statements 가 StepResult(화면·프린터 준비 실패)를 돌려줬을 때 → 번호마다 실패 결과."""
    return [{"no": str(n), "ok": False, "reason": res.note[:60], "seconds": 0.0} for n in nos]
