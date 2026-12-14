"""agent.py gyeongri upload / find / color / manager / print / status — 에이전트와 무관한 단독 명령.

데스크톱 세션(크롬이 보이는 곳)에서 실행. SSH라면 scripts/desktop_run.bat <인자…> (일회성 예약 작업 /IT로 넘겨 실행).
"""
from __future__ import annotations

import json
import socket
import sqlite3
import time
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROBE_DIR = ROOT / "data" / "probe"


def _no_screen(cmd: str = "") -> str:
    import desktop_run
    return "화면 없음(SSH·세션 0) — " + desktop_run.hint(cmd or "gyeongri …")


def _db() -> sqlite3.Connection:
    from config.settings import settings
    path = Path(settings.DB_PATH)
    return sqlite3.connect(path if path.is_absolute() else ROOT / path)


def _cfg() -> dict:
    import watcher
    return watcher.load_config()


def _ai(cfg: dict) -> str:
    return cfg["common"].get("author_ai_value", "AI")


def _save_json(name: str, data) -> Path:
    PROBE_DIR.mkdir(parents=True, exist_ok=True)
    path = PROBE_DIR / f"{name}_{datetime.now():%Y%m%d_%H%M%S}.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return path


def _stmt_line(s: dict) -> str:
    return f"{s['date']}  {s['client']:<20} {s['reg_no']:<13} 품목 {s['n_items']}  합계 {s['total']:>12,}"


def statement_dates(con: sqlite3.Connection, nos: list[str]) -> dict[str, str]:
    """명세표번호 → 거래일 (우리가 올린 것만 DB에 있음). 없으면 빈 dict 항목 → 최근 90일 조회."""
    out = {}
    try:
        for no in nos:
            r = con.execute("SELECT block_date FROM issue_file_blocks WHERE statement_no=?", (no,)).fetchone()
            if r and r[0]:
                out[no] = r[0]
    except sqlite3.OperationalError:
        pass
    return out


# ---------------------------------------------------------------- upload
def cmd_upload(xls: str, dry_run: bool = False, color: str | None = None) -> int:
    """업로드 → (성공이면) DB·시트·파일 이동 → (color 주면) 그 명세표들 메모 색. 단계별 소요 시간 출력."""
    import time

    from gyeongri import record
    from gyeongri.web import GyeongriWeb, StepResult
    t0 = time.time()
    path = Path(xls)
    if not path.is_absolute():
        path = (Path.cwd() / path) if (Path.cwd() / path).exists() else ROOT / path
    if not path.exists():
        print(f"파일 없음: {path}")
        return 2
    from gyeongri.statements import known_statement_nos
    web = GyeongriWeb()
    try:
        res = web.upload_file(path, dry_run=dry_run, known_nos=known_statement_nos(_db()))
        t_up = time.time() - t0
        print(f"파일: {path.name}{'  (dry-run)' if dry_run else ''}")
        for s in res.get("ours") or []:
            print("  우리 파일  " + _stmt_line(s))
        for s in res.get("grid") or []:
            print("  화면 읽힘  " + _stmt_line(s))
        for e in res.get("grid_errors") or []:
            print("  화면 오류  " + e)
        msg = res.get("message") or {}
        if "messages" in msg:
            print("저장 알림 원문: " + (" | ".join(repr(m) for m in msg["messages"]) or "(없음)"))
        print(f"결과: {res['status']}  [{res.get('step', '')}]  {res.get('note', '')}")
        if res.get("nos"):
            print("명세표번호: " + ", ".join(res["nos"]))
        if res.get("screenshot"):
            print(f"스크린샷: {res['screenshot']}")
        print(f"업로드 소요: {t_up:.1f}초")
        res["elapsed_upload_s"] = round(t_up, 1)
        if res["status"] != "성공" or dry_run:
            print(f"기록: {_save_json('upload', res)}")
            return 0 if res["status"] in ("dry-run 일치",) else 1
        # ---- 성공 → DB·시트·파일
        t1 = time.time()
        cfg = _cfg()
        con = _db()
        record.require_upload_columns(con)
        blocks = record.file_blocks(con, path.name)
        assigned, missing = record.match_blocks(blocks, res.get("matched") or [])
        if not blocks:
            print(f"경고: DB issue_file_blocks 에 {path.name} 묶음이 없음 — 시트·DB 기록 건너뜀 (파일은 옮김)")
        record.record_upload_db(con, path.name, assigned, _ai(cfg))
        print(f"DB 기록: issue_files.uploaded_at·statement_nos, 묶음 {len(assigned)}개")
        for b in missing:
            print(f"경고: 묶음 {b['block_id']} {b['client']} {b['block_date']} 명세표번호 못 짝지음 — 시트 확인 필요")
        res["sheet_cells"] = {}
        try:
            wrote = record.write_sheets(con, cfg, assigned, _ai(cfg))
            res["sheet_cells"] = wrote
            for sheet, cells in wrote.items():
                print(f"시트 {sheet}: " + (", ".join(f"{a1}={v}" for a1, v in cells) or "쓴 셀 없음"))
        except Exception as e:  # noqa: BLE001
            print(f"경고: 시트 쓰기 실패 {type(e).__name__}: {e} — DB엔 기록됨, 시트는 사람이 확인")
        dest = record.move_uploaded(con, path, ROOT / "data" / "outbox")
        print(f"파일 이동: {dest}")
        for b in assigned:
            print(f"  {b['client']} {b['block_date']} → 명세표번호 {b['no']}")
        print(f"기록 소요: {time.time() - t1:.1f}초")
        # ---- 색
        if color and res.get("nos"):
            t2 = time.time()
            dates = {b["no"]: b["block_date"] for b in assigned}
            out = web.set_color(res["nos"], color, dates)
            if isinstance(out, StepResult):
                print(f"색 실패 [{out.data.get('step', '')}] {out.note} {out.screenshot}")
                res["color"] = {"ok": False, "note": out.note, "screenshot": out.screenshot}
            else:
                for r in out:
                    print(f"색 {r['no']}: {'성공' if r['ok'] else '실패'} {r['note']} {r.get('screenshot', '')}")
                res["color"] = out
            print(f"색 소요: {time.time() - t2:.1f}초")
        print(f"전체 소요: {time.time() - t0:.1f}초")
        print(f"기록: {_save_json('upload', res)}")
        return 0
    finally:
        web.detach()   # 크롬은 열어 둔 채


# ---------------------------------------------------------------- find
def format_rows(rows: list[dict]) -> list[str]:
    out = []
    for r in rows:
        out.append(f"{r['no']}  {r['date']}  {r['client'][:18]:<18} {r['reg_no']:<10} 합계 {r['total']:>11,}  "
                   f"색 {r['color_label'] or '-'}  담당 {r['manager'] or '-'}  {r['item'][:24]}")
    return out


def cmd_find(day: str, client: str | None = None, total: int | None = None) -> int:
    from gyeongri.web import GyeongriWeb, StepResult
    web = GyeongriWeb()
    try:
        res = web.open()
        if res.ok:
            res = web.ensure_logged_in()
        if not res.ok:
            print(f"실패 [{res.data.get('step', '')}] {res.note} {res.screenshot}")
            return 1
        rows = web.find_statements(day, client=client, total=total)
    finally:
        web.detach()
    if isinstance(rows, StepResult):
        print(f"실패 [{rows.data.get('step', '')}] {rows.note} {rows.screenshot}")
        return 1
    print(f"{day}{' ' + client if client else ''}: {len(rows)}건")
    for line in format_rows(rows):
        print("  " + line)
    return 0


# ---------------------------------------------------------------- color / manager
def cmd_color(nos: list[str], color: str) -> int:
    from gyeongri.statements import color_code
    from gyeongri.web import GyeongriWeb, StepResult
    cfg_colors = _cfg().get("gyeongri", {}).get("colors")
    try:
        code = color_code(color, cfg_colors)
    except ValueError as e:
        print(e)
        return 2
    web = GyeongriWeb()
    try:
        res = web.open()
        if res.ok:
            res = web.ensure_logged_in()
        if not res.ok:
            print(f"실패 [{res.data.get('step', '')}] {res.note} {res.screenshot}")
            return 1
        out = web.set_color(nos, code, statement_dates(_db(), nos))
    finally:
        web.detach()
    if isinstance(out, StepResult):
        print(f"실패 [{out.data.get('step', '')}] {out.note} {out.screenshot}")
        return 1
    for r in out:
        print(f"  {r['no']}  {'성공' if r['ok'] else '실패'}  {r['note']}  {r.get('screenshot', '')}")
    return 0 if all(r["ok"] for r in out) else 1


def cmd_manager(nos: list[str], name: str) -> int:
    from gyeongri.web import GyeongriWeb
    web = GyeongriWeb()
    try:
        res = web.open()
        if res.ok:
            res = web.ensure_logged_in()
        if res.ok:
            res = web.set_manager(nos, name, statement_dates(_db(), nos))
    finally:
        web.detach()
    print(("성공 " if res.ok else "실패 ") + res.note + (f" {res.screenshot}" if res.screenshot else ""))
    return 0 if res.ok else 1


# ---------------------------------------------------------------- print
def run_print(web, con: sqlite3.Connection, cfg: dict, nos: list[str], progress=None) -> dict:
    """열린(로그인된) web 으로 번호들 인쇄 → 뒤처리(초록·DB·시트·실패 문자). → print_flow.finish 결과 + results."""
    from gyeongri import print_flow, record
    from gyeongri.web import StepResult
    blocks = record.blocks_by_numbers(con, nos)
    dates = {n: b["block_date"] for n, b in blocks.items()}
    if progress is not None:
        web.print_progress = progress
    results = web.print_statements(nos, dates, clients={n: b["client"] for n, b in blocks.items() if b.get("client")})
    if isinstance(results, StepResult):
        results = print_flow.step_failure(results, nos, blocks)
    results, blocks = print_flow.renumbered(con, cfg, web, results, blocks)   # 번호가 바뀐 명세표 → 새 번호로 한 번 더
    out = print_flow.finish(con, cfg, web, results, blocks)
    out["results"] = results
    out["blocks"] = blocks
    return out


def cmd_print(nos: list[str]) -> int:
    """명세표번호들 인쇄 (한 장씩, 대기열 확인) → 성공: 초록·명세표인쇄완료(AI)·printed_at / 실패: 노랑 그대로 + 문자."""
    import time

    import notifier
    from gyeongri.web import GyeongriWeb, headless_session
    if headless_session():
        print(_no_screen())
        return 1
    cfg, con = _cfg(), _db()
    notifier.setup(cfg, con)
    t0 = time.monotonic()
    web = GyeongriWeb()
    try:
        res = web.open()
        if res.ok:
            res = web.ensure_logged_in()
        if not res.ok:
            print(f"실패 [{res.data.get('step', '')}] {res.note} {res.screenshot}")
            return 1
        out = run_print(web, con, cfg, nos)
    finally:
        web.detach()
        notifier.tick(summary=False)
        notifier.close()
    for r in out["results"]:
        b = out["blocks"].get(r["no"], {})
        who = f"{b.get('client', '?')} {b.get('total', 0):,}" if b else "(DB에 없는 번호)"
        print(f"  {r['no']}  {who}  {'성공' if r['ok'] else '실패(' + r.get('reason', '') + ')'}  "
              f"{r.get('seconds', 0)}초  {r.get('queue', '')}")
    if out["ok"]:
        print(f"인쇄 완료 {len(out['ok'])}장 · 상태 명세표인쇄완료(AI) · 색 "
              + ("초록" if out["color_ok"] else f"변경 실패 {len(out['color_fail'])}장 — 에이전트가 재시도"))
    for m in out["messages"]:
        print("문자: " + m)
    print(f"전체 {time.monotonic() - t0:.1f}초")
    return 0 if not out["fail"] else 1


def cmd_print_pending(days: int = 31) -> int:
    """우리가 올린 것 중 인쇄 기록(printed_at)이 없는 명세표만 인쇄 + 초록 — 다시 실행해도 이미 인쇄한 장은 대상이 아님
    (중복 인쇄 없음). 후보를 목록에서 색으로 한 번 더 거른다(노랑만 — 사람이 직접 인쇄하고 색을 바꾼 장은 건너뜀)."""
    from datetime import timedelta

    from gyeongri import record
    from gyeongri.web import GyeongriWeb, StepResult, headless_session
    if headless_session():
        print(_no_screen())
        return 1
    con = _db()
    cand = record.unprinted_numbers(con, (date.today() - timedelta(days=days)).isoformat())
    if not cand:
        print(f"인쇄 안 한 명세표 없음 (최근 {days}일, 우리가 올린 것)")
        return 0
    web = GyeongriWeb()
    try:
        res = web.open()
        if res.ok:
            res = web.ensure_logged_in()
        if not res.ok:
            print(f"실패 [{res.data.get('step', '')}] {res.note} {res.screenshot}")
            return 1
        blocks = record.blocks_by_numbers(con, cand)
        found = web.locate(cand, {n: b["block_date"] for n, b in blocks.items()})
        if not isinstance(found, StepResult) and (missing := [n for n in cand if n not in found]):
            from gyeongri import renumber   # 목록에 없는 번호 → 거래일·거래처로 다시 찾아 새 번호 (DB·시트 갱신)
            m = renumber.recover(con, _cfg(), web, missing)
            if m:
                again = web.locate(list(m.values()))
                if not isinstance(again, StepResult):
                    found.update(again)
                cand = [m.get(n, n) for n in cand]
                cand = [n for n in cand if n not in m.values() or n in record.unprinted_among(con, [n])]
                blocks = record.blocks_by_numbers(con, cand)
                print("번호 갱신: " + ", ".join(f"{a} → {b}" for a, b in m.items()))
    finally:
        web.detach()
    if isinstance(found, StepResult):
        print(f"실패 [{found.data.get('step', '')}] {found.note} {found.screenshot}")
        return 1
    yellow = [n for n in cand if (found.get(n) or {}).get("color") == "yellow"]
    skipped = [n for n in cand if n not in yellow]
    if skipped:
        print(f"노랑 아님·목록에 없음 → 건너뜀 {len(skipped)}장: " + ", ".join(
            f"{n}({(found.get(n) or {}).get('color_label') or (found.get(n) or {}).get('color') or '없음'})" for n in skipped))
    if not yellow:
        print("인쇄할 노랑 명세표 없음")
        return 0
    yellow = record.unprinted_among(con, yellow)   # 목록 보는 사이 다른 곳(에이전트)이 인쇄했으면 빠짐
    if not yellow:
        print("인쇄할 노랑 명세표 없음 (그새 인쇄 기록됨)")
        return 0
    print(f"노랑 {len(yellow)}장 인쇄: " + ", ".join(f"{n}({blocks[n]['client']} {blocks[n]['total']:,})"
                                                 if n in blocks else n for n in yellow))
    return cmd_print(yellow)


# ---------------------------------------------------------------- sync (번호로 지금 값 다시 읽기 + 거래처 목록)
def cmd_sync(days: int = 62, quiet: bool = False, statements: bool = True, clients: bool = True,
             dry_run: bool = False) -> int:
    """① 우리가 올린 명세표(issue_file_blocks.statement_no)를 번호로 경리나라 목록에서 찾아 지금 거래일·합계를 기록(gy_*).
    날짜로 맞추지 않으므로 사람이 거래일을 바꿔도 따라간다. 못 찾은 번호는 '못 찾음'으로 남길 뿐 오류 아님.
    ② 거래처조회(등록 목록) 전부 → clients 보강 (신규 거래처 추가, 비어 있는 대표자·주소·전화만 채움, 덮어쓰기·삭제 없음).
    화면 글자 기록 data/probe/web_client_list_*.txt + 목록 원본 data/probe/client_list_<시각>.json.
    dry_run: ②를 DB 사본에만 해 보고 숫자만 (DB 안 바꿈)."""
    from datetime import timedelta

    from gyeongri import record
    from gyeongri.web import GyeongriWeb, StepResult, headless_session
    con = _db()
    blocks = []
    if statements:
        since = (date.today() - timedelta(days=days)).isoformat()
        blocks = record.numbered_blocks(con, since)
        if not blocks:
            print(f"번호로 확인할 명세표 없음 (최근 {days}일)")
    if not blocks and not clients:
        return 0
    if headless_session():
        print("화면 없음 — 번호 확인·거래처 목록 건너뜀 (데스크톱 세션에서 실행)")
        return 1
    web = GyeongriWeb()
    rc = 0
    found = listed = None
    try:
        res = web.open()
        if res.ok:
            res = web.ensure_logged_in()
        if not res.ok:
            print(f"실패 [{res.data.get('step', '')}] {res.note} {res.screenshot}")
            return 1
        if blocks:
            hints = {b["statement_no"]: b["gy_date"] or b["block_date"] for b in blocks}
            found = web.lookup_numbers([b["statement_no"] for b in blocks], hints)
            # 처음 못 찾은 번호 → 거래일·거래처로 다시 찾아 새 번호 (경리나라에서 수정 저장하면 번호가 새로 발급됨)
            new_missing = [b["statement_no"] for b in blocks if not isinstance(found, StepResult)
                           and found.get(b["statement_no"]) is None and b.get("gy_status") != "못 찾음"]
            if new_missing:
                from gyeongri import renumber
                m = renumber.recover(con, _cfg(), web, new_missing)
                for old_no, new_no in m.items():
                    found.pop(old_no, None)
                    print(f"  번호 갱신 {old_no} → {new_no}")
                blocks = [b for b in blocks if b["statement_no"] not in m]
        if clients:
            listed = web.read_client_list()
    finally:
        web.detach()
    if isinstance(found, StepResult):
        print(f"실패 [{found.data.get('step', '')}] {found.note} {found.screenshot}")
        rc = 1
    elif found is not None:
        notes = record.apply_lookup(con, blocks, found)
        n_ok = sum(1 for v in found.values() if v)
        print(f"명세표번호로 확인: {n_ok}/{len(found)}장 찾음" + (f", 못 찾음 {len(found) - n_ok}" if n_ok < len(found) else ""))
        for line in notes:
            print("  " + line)
    if isinstance(listed, StepResult):
        print(f"거래처 목록 실패 [{listed.data.get('step', '')}] {listed.note} {listed.screenshot}")
        rc = 1
    elif listed is not None:
        rc = max(rc, _apply_client_list(con, listed, dry_run))
    return rc


def _apply_client_list(con: sqlite3.Connection, listed: dict, dry_run: bool = False) -> int:
    from gyeongri import clients_sync
    raw = _save_json("client_list", listed["rows"])
    print(f"거래처조회 {len(listed['rows'])}/{listed['total']}줄 읽음 — 화면 기록 {Path(listed['dump']).name if listed['dump'] else '-'},"
          f" 원본 {raw.name}")
    if listed["total"] and len(listed["rows"]) < listed["total"]:
        print(f"  주의: 화면 총 {listed['total']}건 중 {len(listed['rows'])}줄만 받음 — 받은 것만 보강")
    target = con
    if dry_run:
        target = sqlite3.connect(":memory:")
        con.backup(target)
    try:
        st = clients_sync.merge(target, listed["rows"])
    except Exception as e:  # noqa: BLE001
        print(f"거래처 목록 보강 실패: {type(e).__name__}: {e}")
        return 1
    print(("(dry-run, DB 안 바꿈) " if dry_run else "") + clients_sync.summary_line(st, clients_sync.coverage(target)))
    for line in clients_sync.rename_lines(st):
        print("  " + line)
    return 0


def cmd_probe_clients() -> int:
    """거래처조회 화면 조사만 (읽기 전용) — data/probe/web_client_list_* + client_list_api_*.json."""
    from gyeongri.web import GyeongriWeb, headless_session
    if headless_session():
        print(_no_screen("gyeongri sync --probe-clients"))
        return 1
    web = GyeongriWeb()
    try:
        res = web.open()
        if res.ok:
            res = web.ensure_logged_in()
        if not res.ok:
            print(f"실패 [{res.data.get('step', '')}] {res.note} {res.screenshot}")
            return 1
        res = web.probe_client_list()
    finally:
        web.detach()
    print(("성공 " if res.ok else "실패 ") + res.note + f" {res.screenshot}")
    return 0 if res.ok else 1


# ---------------------------------------------------------------- status
def uploads_today(con: sqlite3.Connection, today: date | None = None) -> tuple[int, int]:
    """오늘 업로드한 (파일 수, 명세표 수)."""
    day = (today or date.today()).isoformat()
    try:
        rows = con.execute("SELECT statement_nos FROM issue_files WHERE substr(uploaded_at, 1, 10)=?", (day,)).fetchall()
    except sqlite3.OperationalError:
        return 0, 0
    return len(rows), sum(len(json.loads(r[0] or "[]")) for r in rows)


def cmd_status() -> int:
    from gyeongri.web import GyeongriWeb, load_config, login_state, profile_prefs_ok
    cfg = load_config()
    web = GyeongriWeb(cfg)
    port = int(cfg["cdp_port"])
    with socket.socket() as s:
        s.settimeout(0.5)
        alive = s.connect_ex(("127.0.0.1", port)) == 0
    print(f"크롬(전용 프로필, 포트 {port}): {'살아 있음' if alive else '꺼져 있음'}")
    print(f"비밀번호 저장 제안 끄기: {'적용됨' if profile_prefs_ok(web.profile_dir()) else '미적용 (다음 열기 때 적용)'}")
    if alive:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:   # 붙어서 주소만 본다 — 이동·로그인 안 함
            b = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            states = []
            for pg in (b.contexts[0].pages if b.contexts else []):
                st = login_state(pg.url, cfg["main_url"], cfg["login_url"], False)
                if st == "unknown" and "serp.co.kr" in pg.url and "wserp_0001_01" in pg.url:
                    st = "logged_in"
                states.append((st, pg.url))
        word = {"logged_in": "로그인됨", "login": "로그인 화면(풀림)", "unknown": "알 수 없음"}
        best = next((s for s in states if s[0] == "logged_in"), states[0] if states else ("unknown", "(창 없음)"))
        print(f"로그인: {word[best[0]]}  ({best[1][:80]})")
    files, stmts = uploads_today(_db())
    print(f"오늘 업로드: 파일 {files}개 · 명세표 {stmts}장")
    return 0


# ---------------------------------------------------------------- login-test
_JS_DEEP_TEXT = r"""() => { const out = [];
  const walk = n => { if (!n) return; if (n.nodeType === 3) out.push(n.textContent);
    if (n.shadowRoot) walk(n.shadowRoot); for (const c of n.childNodes || []) walk(c); };
  walk(document.body); return out.join(' ').replace(/\s+/g, ' '); }"""


def policy_status(web) -> str:
    """chrome://policy 에서 로컬 네트워크 허용 정책이 크롬에 적용됐는지 (이름별 '적용'/'모름'/'없음')."""
    from gyeongri.web import LOCAL_NETWORK_POLICIES
    page = web.context.new_page()
    try:
        page.goto("chrome://policy", timeout=15000)
        try:   # '정책 새로고침' — 레지스트리 바꾼 직후 반영
            page.evaluate("() => chrome.send && chrome.send('reloadPolicies')")
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(1500)
        page.reload()
        page.wait_for_timeout(1500)
        text = page.evaluate(_JS_DEEP_TEXT)
    finally:
        page.close()
    out = []
    for n in LOCAL_NETWORK_POLICIES:
        i = text.find(n)
        if i < 0:
            out.append(f"{n}: 없음")
            continue
        seg = text[i:i + 300]
        bad = any(k in seg for k in ("Unknown policy", "알 수 없는 정책", "Ignored", "무시됨", "Error", "오류"))
        out.append(f"{n}: {'모름/무시(이 크롬 버전에 없는 이름)' if bad else '적용'}")
    return " | ".join(out)


def cmd_login_test(restart: bool = False, logout: bool = True, grant: bool = True) -> int:
    """경리나라 로그인 실제 시험 (데스크톱 세션): 정책 확인 → (restart면 전용 크롬 완전 종료 후 다시 띄움) → 로그인 →
    (logout이면 로그아웃 후 스스로 다시 로그인). 로그인 뒤 확인창(중복 로그인 등) 처리 내역·JS 대화상자 출력.
    grant=False: CDP 임시 로컬 네트워크 권한을 주지 않음 → 프로필 사이트 허용만으로 풍선 없이 되는지 확인."""
    import time

    from gyeongri.web import GyeongriWeb, ensure_chrome_policy, headless_session, read_chrome_policies
    if headless_session():
        print(_no_screen("gyeongri login-test"))
        return 1
    from gyeongri.web import SERP_ORIGIN, prefs_path
    added = ensure_chrome_policy()
    pol = read_chrome_policies()
    print("크롬 정책:", ("추가 " + ", ".join(added)) if added else
          ("있음 " + str({k: v for k, v in pol.items() if v})) if any(pol.values()) else
          "없음 (레지스트리 쓰기에 관리자 권한 필요 — scripts/chrome_policy.ps1, 선택)")
    web = GyeongriWeb()
    ok_all = True
    try:
        if restart and web._port_open():
            closed = web._close_running_chrome()
            print(f"전용 크롬 완전 종료: {'성공' if closed else '실패'}")
            web.detach()
            web = GyeongriWeb()
        if not grant:
            web._grant_local_network = lambda: ["(시험: CDP 권한 안 줌)"]
            print("CDP 임시 권한: 안 줌 (프로필 허용만)")
        t0 = time.monotonic()
        res = web.open()
        print(f"열기: {res.note}")
        if not res.ok:
            return 1
        if any(pol.values()):
            print("정책 적용(chrome://policy):", policy_status(web))
        try:
            ex = json.loads(prefs_path(web.profile_dir()).read_text(encoding="utf-8"))["profile"]["content_settings"][
                "exceptions"]
            print("프로필 사이트 허용(로컬 네트워크):", {k: ex[k][SERP_ORIGIN].get("setting") for k in ex
                                               if isinstance(ex[k], dict) and SERP_ORIGIN in ex[k]
                                               and "network" in k})
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(f"프로필 사이트 허용 읽기 실패: {e}")
        steps = [("로그인", web.ensure_logged_in)]
        if logout:
            steps += [("로그아웃", web.logout), ("다시 로그인", web.ensure_logged_in)]
        for name, fn in steps:
            n_dialogs = len(web.dialogs)
            t = time.monotonic()
            r = fn()
            ok_all &= r.ok
            print(f"{name}: {'성공' if r.ok else '실패'} — {r.note} ({time.monotonic() - t:.1f}초)"
                  + (f" 스크린샷 {r.screenshot}" if r.screenshot else ""))
            for d in web.dialogs[n_dialogs:]:
                print(f"   대화상자 [{d['type']}] {d['message'][:120]} → {d['action']}")
            if not r.ok:
                break
        dup = [h for h in (web.dialogs or []) if "로그인" in h["message"] and "중복" in h["message"]]
        print(f"중복 로그인 확인창: {'있었음 — 같은 계정의 다른 접속이 끊겼을 수 있음 (전용 계정 필요)' if dup else '없음'}")
        print(f"전체 {time.monotonic() - t0:.1f}초")
    finally:
        web.detach()
    return 0 if ok_all else 1


# ---------------------------------------------------------------- print-test
STAMP_TEST_NAME = "거래처명시험"


def cmd_stamp_sample(pdf: str | None = None, name: str | None = None) -> int:
    """인쇄 없이 스탬프 확인: 받은 PDF(기본 data/printed 에서 가장 최근, _인쇄 사본 제외)에 스탬프 → <원본명>_인쇄.pdf
    → data/probe/stamp_sample.png. 이름은 --name, 없으면 DB(명세표번호 → 묶음 거래처), 그래도 없으면 파일명의 거래처."""
    from gyeongri import web as gw
    from gyeongri.stamp import SUFFIX, StampError, render_png, stamp_name, stamp_pdf
    cfg = gw.load_config()
    base = Path(cfg["print"].get("pdf_dir") or "data/printed")
    base = base if base.is_absolute() else ROOT / base
    if pdf:
        src = Path(pdf)
    else:
        cands = sorted((p for p in base.rglob("*.pdf") if not p.stem.endswith(SUFFIX)), key=lambda p: p.stat().st_mtime)
        if not cands:
            print(f"{base} 에 PDF 없음")
            return 1
        src = cands[-1]
    name = name or _client_for_pdf(src)
    try:
        out = stamp_pdf(src, name, cfg.get("stamp"))
    except StampError as e:
        print(f"스탬프 실패: {e}")
        return 1
    png = render_png(out, PROBE_DIR / "stamp_sample.png")
    print(f"원본 {src}\n스탬프 '{stamp_name(name)}' → {out}\n확인용 그림 {png} (인쇄 안 함)")
    return 0


def _client_for_pdf(pdf: Path) -> str:
    """PDF 파일명 <명세표번호>_<거래처>_<금액>.pdf → DB 묶음 거래처(정식명), 없으면 파일명의 거래처 부분."""
    no, _, rest = pdf.stem.partition("_")
    try:
        import sqlite3

        from config.settings import settings
        con = sqlite3.connect(settings.DB_PATH)
        try:
            r = con.execute("SELECT client FROM issue_file_blocks WHERE statement_no=? AND client IS NOT NULL"
                            " ORDER BY rowid DESC LIMIT 1", (no,)).fetchone()
        finally:
            con.close()
        if r and r[0]:
            return r[0]
    except Exception:  # noqa: BLE001
        pass
    return rest.rpartition("_")[0].replace("_", " ").strip()


def cmd_print_test() -> int:
    """여백 눈금 시험지 1장을 기본 프린터로 (gyeongri.print_margin_mm 적용) — 대기열 확인까지. 화면 필요(SumatraPDF)."""
    from gyeongri import web as gw
    from gyeongri.printer import PrinterQueue, SumatraSender, apply_margin, margin_offset, margin_test_pdf
    if gw.headless_session():
        print(_no_screen("gyeongri print-test"))
        return 1
    from gyeongri.stamp import stamp_for_print
    cfg = gw.load_config()
    margin = cfg.get("print_margin_mm") or {}
    dx, dy = margin_offset(margin)
    pdf = margin_test_pdf(PROBE_DIR / f"margin_test_{datetime.now():%Y%m%d_%H%M%S}.pdf")
    stamped = stamp_for_print(pdf, STAMP_TEST_NAME, cfg.get("stamp"), log=print)   # 실제 인쇄와 같은 스탬프
    if stamped != pdf:
        print(f"거래처명 스탬프 '{STAMP_TEST_NAME}' → {stamped} (gyeongri.stamp {cfg.get('stamp')})")
    to_print = apply_margin(stamped, margin, ROOT / "data" / "print_tmp")
    print(f"시험지 {pdf} · 여백 {margin} → 평행이동 오른쪽 {dx:+.1f}mm 위 {dy:+.1f}mm" + ("" if to_print == pdf else f" ({to_print})"))
    queue = PrinterQueue(str(cfg["print"].get("statement_printer") or "").strip() or None)
    ready = queue.check_ready()
    if ready:
        print(f"프린터 {ready} — 인쇄 안 함")
        return 1
    sender = SumatraSender(printer=queue.name)
    before = queue.job_ids()
    proc = sender.start(to_print)
    w = queue.watch(before, timeout=60, appear_timeout=30)
    rc, err = sender.finish(proc)
    print(f"인쇄 {'성공' if w.ok else '실패(' + w.reason + (' / ' + err if err else '') + ')'} — {w.summary()}")
    print("종이 네 가장자리에 처음 보이는 숫자 = 그쪽이 잘린 mm. 내용을 옮기려면 sheets.yaml gyeongri.print_margin_mm")
    return 0 if w.ok else 1


# ---------------------------------------------------------------- 견적서 (읽기 전용)
DETAIL_MAX = 100        # 한 번 sync 에 상세(보기 팝업) 최대 건수 — 나머지는 다음 sync (품목 없는 번호만 다시 고름)
DETAIL_GAP_SEC = 1.0    # 견적서 사이 대기
DETAIL_MAX_FAIL = 3     # 상세 실패가 이만큼이면 중단 (첫 건 실패면 바로)


def cmd_quotes_sync(months: int = 6, client: str | None = None, dry_run: bool = False) -> int:
    """경리나라 거래처 → 견적서 목록(최근 months달)을 읽어 quotes·quote_items 에 (견적서는 읽기만 — 만들기·수정·삭제·
    복사·인쇄 없음). 화면 글자 logs/web_quote_list_<시각>.txt · 응답 logs/quote_list_api_<시각>.json.
    목록 구조를 못 알아보면(견적번호 줄 0) DB 를 바꾸지 않고 종료 코드 1. dry_run: DB 사본에만 해 보고 숫자만."""
    from gyeongri import quotes_sync as qs
    from gyeongri.web import GyeongriWeb, StepResult, headless_session

    if headless_session():
        print(_no_screen("gyeongri quotes sync"))
        return 1
    cfg = _cfg()
    qcfg = (cfg.get("gyeongri") or {}).get("quote_list") or {}
    start, end = qs.since_of(months=months), date.today().isoformat()
    web = GyeongriWeb()
    details: dict[str, list[dict]] = {}
    try:
        res = web.open()
        if res.ok:
            res = web.ensure_logged_in()
        if not res.ok:
            print(f"실패 [{res.data.get('step', '')}] {res.note} {res.screenshot}")
            return 1
        got = web.read_quote_list(start, end, qs.LOG_DIR)
        if isinstance(got, StepResult):
            print(f"실패 [{got.data.get('step', '')}] {got.note}")
            return 1
        print(f"견적서 화면 기록 {got['dump']}")
        print(f"받은 응답 {len(got['responses'])}개 → {got['api']}")
        print(f"기간: {got['period']} · 목록 프레임: {got['frame'].url if got['frame'] is not None else '(못 찾음)'}")
        parsed = qs.parse_list(got["rows"], got["responses"], qcfg.get("fields"), qcfg.get("item_fields"))
        if not parsed["quotes"]:
            print("견적번호(예 20261214-D001) 줄을 못 찾음 — 화면 구조 확인 필요. DB 안 바꿈 (위 화면 기록·응답 파일 확인)")
            return 1
        print("목록 칸 (추정 — sheets.yaml gyeongri.quote_list.fields 로 고정 가능): "
              + ", ".join(f"{k}={v or '-'}" for k, v in parsed["keys"].items()))
        dopt = qcfg.get("detail_open") or {}
        if got["frame"] is not None and dopt.get("enabled", True) is not False:
            con0 = _db()
            have = qs.quotes_with_items(con0)          # 품목 이미 있는 견적번호는 다시 안 읽음 (새 번호만)
            if client:
                reg0 = qs.resolve_reg(con0, client)
                keys0 = qs.client_names(con0, client, reg0)
            todo, skip = [], 0
            for no in parsed["raw"]:
                q = parsed["quotes"][no]
                if q["quote_date"] < start or (client and not qs.same_client(q, reg0, keys0)):
                    continue
                if no in have:
                    skip += 1
                else:
                    todo.append(no)
            limit = int(dopt.get("max") or DETAIL_MAX)
            st_d = {"read": 0, "empty": 0, "fail": 0}
            hows: list[str] = []                         # 실제로 연 방법 (함수 / 줄 클릭 — 함수가 막히면 클릭으로 바뀜)
            shown_calls = False
            for i, no in enumerate(todo[:limit]):
                if i:
                    time.sleep(DETAIL_GAP_SEC)          # 견적서 사이 1초
                _progress_safe("견적서 상세")
                try:
                    r = web.read_quote_detail(got["frame"], no, parsed["raw"][no], dopt)
                except Exception as e:  # noqa: BLE001
                    r = {"ok": False, "note": f"{type(e).__name__}: {str(e)[:160]}", "calls": []}
                if r.get("calls") and not shown_calls:  # 줄 클릭 때 팝업을 연 함수 (detail_open.fn 후보)
                    shown_calls = True
                    cands = qs.opener_candidates(None, r["calls"])
                    if cands:
                        print("팝업을 연 목록 화면 함수 후보 (sheets.yaml quote_list.detail_open.fn): "
                              + ", ".join(c["fn"] for c in cands[:5]))
                if not r.get("ok"):
                    st_d["fail"] += 1
                    print(f"상세 {no} 실패: {r.get('note', '')}" + (f" ({r['closed']})" if r.get("closed") else ""))
                    if st_d["read"] == 0 or st_d["fail"] >= DETAIL_MAX_FAIL:
                        print("상세 중단 — 견적 줄만 저장" + ("" if st_d["read"] else
                              " ('agent.py gyeongri quotes capture' 를 다시 돌려 팝업을 여는 함수를 확인)"))
                        break
                    continue
                its = qs.items_from_text(r["html"], qcfg.get("item_fields"))
                if not its:
                    st_d["empty"] += 1
                    if st_d["read"] == 0:              # 첫 상세부터 품목 표 없음 → 화면 꼴이 다름. 더 열지 않음
                        print(f"상세 {no} 팝업에 품목 표 없음 — 상세 중단, 견적 줄만 저장")
                        break
                    continue
                st_d["read"] += 1
                details[no] = its
                if r.get("how") and r["how"] not in hows:
                    hows.append(r["how"])
            how_txt = "·".join({"fn": f"함수 {dopt.get('fn')}", "click": "줄 클릭"}.get(h, h) for h in hows) or "-"
            print(f"상세 읽음 {st_d['read']}건 ({how_txt}) · 품목 이미 있어 건너뜀 {skip}건"
                  f" · 품목 없음 {st_d['empty']}건 · 실패 {st_d['fail']}건"
                  + (f" · 다음 sync 로 미룸 {len(todo) - limit}건 (한 번에 {limit}건)" if len(todo) > limit else ""))
        elif not parsed["items"]:
            print("품목(품목·규격·수량·단가·비고)은 목록 응답에 없음 — 상세는 열지 않음"
                  + ("(목록 프레임 못 찾음)" if got["frame"] is None else "(sheets.yaml quote_list.detail_open.enabled: false)"))
    finally:
        web.detach()
    con = _db()
    target = con
    if dry_run:
        target = sqlite3.connect(":memory:")
        con.backup(target)
    st = qs.merge(target, parsed, details, months=months, client=client,
                  complete=bool(got["period_ok"]) and not client)
    print(qs.summary_line(st, dry_run))
    for no, q in list(parsed["quotes"].items())[:5]:
        its = details.get(no) or parsed["items"].get(no) or []
        print(f"  예) {no} {q['quote_date']} {q['client']} {q['reg_no']} 합계 {q['total'] or 0:,} 품목 {len(its)}줄"
              + (f" — {its[0]['item']} {its[0]['spec']} {its[0]['unit_price'] or 0:,}" if its else ""))
    return 0


def cmd_quotes_capture(timeout_s: int = 300, wait_done=None) -> int:
    """견적서 상세가 어떻게 열리는지 기록 (읽기 전용 — 에이전트는 메뉴·기간 칸 말고 아무것도 누르지 않음).
    목록(기간 오늘 하루)을 연 뒤 응답 기록을 켠 채, 사람이 견적서 한 줄을 눌러 상세 팝업을 열고 터미널에서 Enter
    (최대 timeout_s초) → 그 사이 응답 logs/quote_detail_api_<시각>.json · 화면 글자 logs/web_quote_detail_<시각>.txt.
    목록 화면 스크립트 소스·window 전역 이름·줄 클릭 처리기 + 사람이 누를 때 window.open·form.submit 호출 스택
    → logs/quote_list_scripts_<시각>.json, 팝업을 여는 함수 후보(detail_open.fn)와 품목 표를 출력 (설정은 사람이 확인 후 적음)."""
    import threading

    from gyeongri import quotes_sync as qs
    from gyeongri.web import GyeongriWeb, StepResult, headless_session

    if headless_session():
        print(_no_screen("gyeongri quotes capture"))
        return 1
    qcfg = ((_cfg().get("gyeongri") or {}).get("quote_list") or {})
    if wait_done is None:
        ev = threading.Event()
        started: list[bool] = []

        def wait_done() -> bool:
            if not started:
                started.append(True)
                print(f"\n견적서 목록이 열렸습니다. 경리나라 창에서 견적서 한 줄을 눌러 상세 팝업을 연 뒤, "
                      f"팝업을 연 채로 여기서 Enter (최대 {timeout_s // 60}분). 에이전트는 아무것도 누르지 않습니다.", flush=True)

                def _read():
                    try:
                        input()
                    except (EOFError, OSError):
                        return
                    ev.set()
                threading.Thread(target=_read, daemon=True).start()
            return ev.is_set()

    web = GyeongriWeb()
    try:
        res = web.open()
        if res.ok:
            res = web.ensure_logged_in()
        if not res.ok:
            print(f"실패 [{res.data.get('step', '')}] {res.note} {res.screenshot}")
            return 1
        got = web.capture_quote_detail(qs.LOG_DIR, wait_done, timeout_s)
        if isinstance(got, StepResult):
            print(f"실패 [{got.data.get('step', '')}] {got.note}")
            return 1
    finally:
        web.detach()
    print(("시간 초과 — Enter 없이 " if got["timed_out"] else "") + f"기록 저장 (기간: {got['period']})")
    print(f"  응답 {len(got['responses'])}개 → {got['api']}")
    print(f"  화면 글자 → {got['dump']}")
    if got.get("scripts"):
        print(f"  목록 화면 스크립트·전역 변수·줄 클릭 처리기·팝업 호출 스택 → {got['scripts']}")
    cands = qs.opener_candidates(got.get("page_scripts"), got.get("open_calls"))
    if cands:
        print("보기 팝업을 여는 목록 화면 함수 후보 (sheets.yaml gyeongri.quote_list.detail_open.fn — 확인 후 적음):")
        for c in cands[:6]:
            print(f"    {c['fn']}   ← {c['from']} {c['note']}")
    elif got.get("scripts"):
        print("보기 팝업을 여는 함수 후보 없음 — 비워 두면 sync 가 줄(.popupcall)을 눌러 팝업을 엶")
    an = qs.analyze_capture(got["responses"], got["list_rows"], got["tables"], item_fields=qcfg.get("item_fields"))
    for line in format_capture(an):
        print(line)
    return 0 if an["kind"] != "none" else 1


def format_capture(an: dict) -> list[str]:
    """analyze_capture 결과 → 출력 줄 (품목 · 어디서 왔는지 · sheets.yaml 에 적을 값)."""
    kinds = {"api": "JSON 응답", "html_api": "HTML 조각 응답", "screen": "팝업 화면 표(응답엔 없음)", "none": "못 찾음"}
    out = [f"상세 품목 출처: {kinds.get(an['kind'], an['kind'])}" + (f" — {an['api']}" if an["api"] else "")]
    for c in an["candidates"][1:4]:
        out.append(f"  (다른 후보 {c['api']} {c['kind']} 품목 {c['n']}줄{' · 표식 있음' if c['has_marker'] else ''})")
    for i, it in enumerate(an["items"][:10], 1):
        q = it["qty"]
        out.append(f"  {i}. {it['item']} / {it['spec']} / {'' if q is None else (int(q) if q == int(q) else q)}"
                   f" / {it['unit_price'] or 0:,} / {it['remark']}")
    if an["kind"] != "none":
        out.append(f"  비고 '5개인 경우' {'있음' if an['has_marker'] else '없음'}")
    if an["kind"] in ("api", "html_api"):        # 참고만 — sync 는 이 요청을 직접 만들지 않고 보기 팝업을 엶
        out.append(f"  팝업 요청 {an['api']} 값: " + json.dumps(an["detail_query"], ensure_ascii=False)
                   + (f" (목록 줄 {an['matched_row']} 값으로 맞춤)" if an["matched_row"] else ""))
    if an["note"]:
        out.append(f"※ {an['note']}")
    return out


def cmd_quotes_find(client: str, query: str = "") -> int:
    """그 거래처(정식명·별칭·사업자번호)의 6개월 내 견적 품목·단가·일자 (DB 만 — 경리나라 안 엶)."""
    from gyeongri import quotes_sync as qs
    con = _db()
    rows = qs.find_items(con, client, query)
    if not rows:
        print(f"'{client}' 6개월 내 견적 품목 없음" + (f" (검색어 '{query}')" if query else ""))
        return 0
    for line in qs.format_items(rows):
        print(line)
    print(f"{len(rows)}줄")
    return 0


def _progress_safe(what: str) -> None:
    try:
        import hangwatch
        hangwatch.progress(what)
    except Exception:  # noqa: BLE001
        pass
