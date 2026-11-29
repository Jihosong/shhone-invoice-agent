"""agent.py gyeongri check — 웹 자동화 타당성 확인 (읽기·이동만, 실제 업로드·인쇄 없음).

열기 → 로그인 → 팝업 정리 → 메인 dump → 엑셀일괄등록 이동 → dump(파일 input·업로드 버튼) →
거래명세표 목록 이동 → dump(인쇄 버튼·색/플래그·작성자) → 인쇄 버튼 반응 확인(window.print 막음) → 크롬은 열어 둔 채 끝.
결과 표 + 판정 한 줄을 콘솔과 data/probe/web_check_<시각>.txt 에 남긴다.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from gyeongri.web import PROBE_DIR, GyeongriWeb, StepResult, _ts, format_rows_summary, summarize_rows


@dataclass
class Row:
    step: str
    status: str   # 성공 / 실패 / 건너뜀
    secs: float
    note: str = ""


def verdict(rows: list[Row]) -> str:
    """'웹 자동화 가능' / '조건부 (막힌 곳: …)' / '불가 (…)'. 열기·로그인이 막히면 불가."""
    st = {r.step: r for r in rows}
    for k in ("열기", "로그인"):
        r = st.get(k)
        if r is None or r.status != "성공":
            return f"불가 ({k}: {r.note if r else '실행 안 됨'})"
    bad = [r for r in rows if r.status != "성공"]
    if not bad:
        return "웹 자동화 가능"
    return "조건부 (막힌 곳: " + "; ".join(f"{r.step} — {r.note or r.status}" for r in bad) + ")"


def _w(s: str) -> int:
    """터미널 폭 (한글 2칸)."""
    return sum(2 if ord(ch) > 0x1100 else 1 for ch in s)


def _pad(s: str, n: int) -> str:
    return s + " " * max(0, n - _w(s))


def format_table(rows: list[Row]) -> str:
    w1 = max([_w("단계")] + [_w(r.step) for r in rows])
    lines = [f"{_pad('단계', w1)}  결과  소요(초)  비고", "-" * (w1 + 30)]
    for r in rows:
        lines.append(f"{_pad(r.step, w1)}  {_pad(r.status, 4)}  {r.secs:7.1f}  {r.note}")
    return "\n".join(lines)


def _kw(res: StepResult, group: str) -> str:
    labels = (res.data.get("summary") or {}).get("keywords", {}).get(group) or []
    return ", ".join(labels[:8]) if labels else "없음"


def run_check(web: GyeongriWeb | None = None) -> tuple[list[Row], str]:
    web = web or GyeongriWeb()
    rows: list[Row] = []
    alive = {"ok": True}

    def step(name: str, fn, needs_alive: bool = True) -> StepResult | None:
        if needs_alive and not alive["ok"]:
            rows.append(Row(name, "건너뜀", 0.0, "앞 단계 실패"))
            return None
        t0 = time.time()
        try:
            res = fn()
        except Exception as e:  # noqa: BLE001
            shot = web.screenshot(f"error_{name}") if web.page else ""
            res = StepResult(False, f"예외 {type(e).__name__}: {str(e)[:150]}", shot)
        note = res.note + (f" [스크린샷 {res.screenshot}]" if (not res.ok and res.screenshot) else "")
        rows.append(Row(name, "성공" if res.ok else "실패", time.time() - t0, note))
        return res

    r = step("열기", web.open)
    if not r or not r.ok:
        alive["ok"] = False
    r = step("로그인", web.ensure_logged_in)
    if not r or not r.ok:
        alive["ok"] = False
    step("팝업 정리", web.close_popups)
    step("메인 dump", lambda: web.dump("main"))
    main_page = web.page

    nav = step("엑셀일괄등록 이동", web.goto_excel_upload)
    if nav and nav.ok:
        d = step("엑셀일괄등록 dump", lambda: web.dump("excel_upload"))
        if d is not None:
            n = (d.data.get("summary") or {}).get("file_inputs", 0)
            up = _kw(d, "업로드")
            fc = step("파일 선택창", web.probe_file_chooser)
            ok = bool(n) or bool(fc and fc.ok)
            rows.append(Row("파일 input", "성공" if ok else "실패", 0.0,
                            f"화면의 파일 input {n}개 · 파일열기 → {'파일 넣을 곳 있음' if fc and fc.ok else '파일 넣을 곳 없음'}"
                            f" · 업로드 관련 글자: {up}"))
    else:
        rows.append(Row("파일 input", "건너뜀", 0.0, "엑셀일괄등록 화면 못 감"))

    def to_list():
        if main_page is not None and not main_page.is_closed():
            web.page = main_page
        return web.goto_statement_list()

    nav = step("목록 이동", to_list)
    if nav and nav.ok:
        d = step("목록 dump", lambda: web.dump("statement_list"))
        if d is not None:
            rows.append(Row("목록 요소", "성공", 0.0,
                            f"인쇄: {_kw(d, '인쇄')} | 색/플래그: {_kw(d, '색/플래그')} | 작성자: {_kw(d, '작성자')}"))
            data = web.list_rows()
            rows.append(Row("목록 줄 데이터", "성공" if data else "실패", 0.0,
                            format_rows_summary(summarize_rows(data))))
        step("인쇄 버튼 반응", web.probe_print)
    else:
        rows.append(Row("인쇄 버튼 반응", "건너뜀", 0.0, "목록 화면 못 감"))

    v = verdict(rows)
    web.detach()  # 크롬은 열어 둔 채 연결만 끊음
    return rows, v


def main() -> int:
    rows, v = run_check()
    text = format_table(rows) + f"\n\n판정: {v}\n"
    print(text)
    PROBE_DIR.mkdir(parents=True, exist_ok=True)
    out = PROBE_DIR / f"web_check_{_ts()}.txt"
    out.write_text(text, encoding="utf-8")
    print(f"결과 파일: {out}")
    return 0 if v == "웹 자동화 가능" else 1
