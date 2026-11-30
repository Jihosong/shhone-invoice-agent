"""시트 확정 단가 즉시 학습 — lines(source='sheet').

사람이 임가공 시트에서 단가를 확정(가견적 행 상태 칸 비움 / 견적확인필요 행 단가 수정 → 견적완료)하거나
묶음이 명세표발행완료(AI)으로 마감되면, 그 행을 발행 줄과 같은 방식(issuer.excel_upload.job_lines)으로 줄로 만들어
lines에 source='sheet', row_id=시트 행 id로 넣는다. 다음 견적부터 동일품·유사품 검색(cases.load_job_lines)에 쓰인다.
  - 같은 row_id의 sheet 줄은 지우고 다시 넣는다 (사람 확정 뒤 명세표발행완료(AI) 마감 = 같은 줄 갱신, 중복 없음).
  - 한 행에 품목이 여럿('+' 다품목)이면 품목마다 한 줄 — row_id 같음, seq 1·2·3 (품목 순서).
  - 월간 import(feedback.main) 뒤 replace_by_official: 같은 거래처(사업자번호, 없으면 이름)·같은 날짜·
    같은 구경(±0.3mm, 구경 없는 줄은 둘 다 없을 때)의 공식 줄(source='export')이 있으면 sheet 줄은 지운다.
    다품목 행(같은 row_id 줄 여럿)은 품목마다 따로: 공식 줄 하나는 그 행의 한 품목에만 짝지어지고,
    양쪽에 기장이 있으면 ±5% 안이어야 짝 (Ø63.5 432L/534L/711L → 공식 줄도 셋 있어야 셋 다 지움).
  - 날짜(명세표 일자)로부터 UNMATCHED_DAYS(90일)가 지나도 공식 줄이 안 온 sheet 줄은 lines.unmatched에 표시만
    ('미대조' — 경리나라에서 지워졌거나 금액·구경이 달라짐). 지우지 않고 견적에도 계속 쓴다. import 요약에 건수.
  - 백테스트는 공식 줄만 본다 (load_job_lines(official_only=True)) — 시트에서 온 답이 섞이지 않게.
  - 미등록 거래처(보류-미등록) 행에 사람이 단가를 고치거나 '확인'하면 사업자번호 없이 거래처 표기(정규화)로
    저장한다 (lines.unreg = 그 표기, reg_no NULL, 비고 '시트 확정(미등록 거래처)'). 연결 전에는 일반 색인(동일품·
    유사품·같은 거래처)에 안 들어가고 AI 프롬프트 '유사 사례(미등록 거래처)'에만 쓴다.
    link_unreg_lines: 그 표기가 등록되면(clients add·거래처 목록/월간 import·별칭) 정규화 이름 전체 일치 또는
    별칭 일치(ClientMaster.resolve_exact)로 정식명·사업자번호를 채우고 unreg를 비운다 — 매 pricer 바퀴·clients add·
    import 때 실행.
"""
from __future__ import annotations

import sqlite3
from datetime import date, timedelta

SOURCE = "sheet"
DIA_TOL = 0.3   # pricer_job.SAME_DIA_TOL과 같음
LEN_TOL = 0.05  # pricer_job.SAME_LEN_TOL과 같음 (다품목 행 품목 짝짓기)
UNMATCHED_DAYS = 90


UNREG_NOTE = "시트 확정(미등록 거래처)"


def add_sheet_lines(con: sqlite3.Connection, row_id: str, client: str, reg_no: str, day: date,
                    lines: list, note: str = "", unreg: bool = False) -> int:
    """시트 행 하나의 줄들(issuer.excel_upload.Line)을 lines(source='sheet')로 (품목 순번 seq 1부터).
    같은 row_id 이전 줄은 교체. unreg=True: 미등록 거래처 — client(표기)를 lines.unreg에도, reg_no 없음.
    반환 넣은 줄 수."""
    import feedback

    feedback.require_columns(con)   # 마이그레이션·백업은 시작 때만 (런타임 백업 = 멈춤 원인)
    con.execute("DELETE FROM lines WHERE source=? AND row_id=?", (SOURCE, row_id))
    if unreg:
        client, reg_no = feedback.norm_text(client) or "", ""
    rows = []
    for seq, ln in enumerate(lines, 1):
        spec = feedback.norm_text(ln.spec) or ""
        item = feedback.norm_text(ln.name) or ""
        p = feedback.parse_spec(spec, item)
        kind = p["kind"] or "job"
        rows.append((day.isoformat(), client, item, spec, float(ln.qty), int(ln.unit_price),
                     int(ln.unit_price) * int(ln.qty), note or None, kind, p["dia"], p["tol_lo"], p["tol_hi"],
                     p["length"], p["pipe_id"], p["pipe_od"], SOURCE, reg_no or None,
                     feedback.normalize_spec(spec), feedback.category_of(item, kind), row_id, seq,
                     client if unreg else None))
    con.executemany("INSERT INTO lines(date,client,item,spec,qty,unit_price,supply,note,kind,dia,tol_lo,tol_hi,length,"
                    "pipe_id,pipe_od,source,reg_no,spec_norm,category,row_id,seq,unreg)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


def link_unreg_lines(con: sqlite3.Connection, master) -> list[tuple[str, str, str, int]]:
    """연결 전 미등록 거래처 줄(lines.unreg) → 표기가 등록명(정규화 전체 일치)·별칭과 맞으면 정식명·사업자번호로.
    반환 [(표기, 정식명, 사업자번호, 연결한 줄 수)]."""
    try:
        names = [n for (n,) in con.execute("SELECT DISTINCT unreg FROM lines WHERE unreg IS NOT NULL")]
    except sqlite3.OperationalError:   # 칸 없는 DB
        return []
    out = []
    today = date.today().isoformat()
    for name in names:
        hit = master.resolve_exact(name)
        if not hit:
            continue
        client, reg = hit
        cur = con.execute("UPDATE lines SET client=?, reg_no=?, unreg=NULL,"
                          " note=COALESCE(note, '') || ? WHERE unreg=?",
                          (client, reg, f" → 등록 연결 {today} ({name})", name))
        out.append((name, client, reg, cur.rowcount))
    return out


def link_unreg_report(con: sqlite3.Connection, alias_path=None, log=None) -> int:
    """거래처 마스터(DB clients + client_aliases.yaml)로 link_unreg_lines → 연결한 줄 수 (건별 로그)."""
    if not con.execute("SELECT 1 FROM pragma_table_info('lines') WHERE name='unreg'").fetchone() or             not con.execute("SELECT 1 FROM lines WHERE unreg IS NOT NULL LIMIT 1").fetchone():
        return 0
    import watcher

    master = watcher.load_client_master(con, rules=watcher.load_client_rules(alias_path or watcher.ALIASES_YAML))
    linked = link_unreg_lines(con, master)
    if log is None:
        from loguru import logger
        log = logger.info
    for name, client, reg, n in linked:
        log(f"미등록 거래처 학습 줄 연결: {name!r} → {client} {reg} ({n}줄)")
    return sum(n for *_, n in linked)


def count_unreg(con: sqlite3.Connection) -> int:
    """아직 연결 안 된 미등록 거래처 학습 줄 수."""
    return con.execute("SELECT COUNT(*) FROM lines WHERE unreg IS NOT NULL").fetchone()[0]


def statement_day_by_row(con: sqlite3.Connection) -> dict[str, str]:
    """row_id → 그 행이 담긴 묶음의 명세표 일자 (issue_file_blocks, 뺀 묶음 제외)."""
    import json
    out: dict[str, str] = {}
    try:
        rows = con.execute("SELECT row_ids, block_date FROM issue_file_blocks WHERE removed_at IS NULL").fetchall()
    except sqlite3.OperationalError:
        return out
    for ids, d in rows:
        try:
            for rid in json.loads(ids or "[]"):
                if d:
                    out[rid] = d
        except ValueError:
            continue
    return out


def replace_by_official(con: sqlite3.Connection) -> int:
    """공식 줄로 대체된 sheet 줄 삭제. 반환 지운 줄 수."""
    import feedback

    feedback.require_columns(con)   # 마이그레이션·백업은 시작 때만 (런타임 백업 = 멈춤 원인)
    sheet = con.execute("SELECT id, date, client, reg_no, dia, length, row_id FROM lines WHERE source=?"
                        " ORDER BY row_id, seq, id", (SOURCE,)).fetchall()
    if not sheet:
        return 0
    # 파일에 담겨 발행된 행은 그 묶음의 명세표 일자(issue_file_blocks.block_date — 발행일)로 공식 줄과 맞춘다
    # (시트 행 ↔ 명세표 연결은 row_id·issue_files 로 — 입고일로 맞추지 않음)
    stmt_day = statement_day_by_row(con)
    sheet = [(lid, stmt_day.get(rid, d), client, reg, dia, length, rid)
             for lid, d, client, reg, dia, length, rid in sheet]
    official: dict[str, list[tuple]] = {}
    dates = sorted({ln[1] for ln in sheet})
    q = ",".join("?" * len(dates))
    for oid, d, client, reg, dia, length in con.execute(
            f"SELECT id, date, client, reg_no, dia, length FROM lines WHERE source='export' AND COALESCE(aggregate, 0)=0"
            f" AND date IN ({q})", dates):   # 합계 줄('외 N건')은 시트 줄을 대체하는 공식 줄로 치지 않음
        official.setdefault(d, []).append((oid, client, reg or "", dia, length))

    def same_client(reg, client, o_client, o_reg):
        if reg and o_reg and not o_reg.startswith("동명:"):
            return reg == o_reg
        return client == o_client

    def same_dia(dia, odia):
        return (dia is None and odia is None) or (
            dia is not None and odia is not None and abs(dia - odia) <= DIA_TOL + 1e-9)

    def len_off(length, olen):
        return bool(length and olen) and abs(olen - length) > LEN_TOL * length + 1e-9

    by_row: dict[str, list[tuple]] = {}
    for ln in sheet:
        by_row.setdefault(ln[6] or f"#{ln[0]}", []).append(ln)
    gone = []
    for lns in by_row.values():
        multi, used = len(lns) > 1, set()
        for lid, d, client, reg, dia, length, _ in lns:
            cands = [o for o in official.get(d, [])
                     if same_client(reg, client, o[1], o[2]) and same_dia(dia, o[3])
                     and not (multi and (o[0] in used or len_off(length, o[4])))]
            if cands:
                best = min(cands, key=lambda o: (abs((o[4] or 0) - (length or 0)), o[0]))
                used.add(best[0])
                gone.append(lid)
    con.executemany("DELETE FROM lines WHERE id=?", [(i,) for i in gone])
    return len(gone)


def mark_unmatched(con: sqlite3.Connection, today: date | None = None, days: int = UNMATCHED_DAYS) -> int:
    """replace_by_official 뒤에도 남은 sheet 줄 중 날짜(파일에 담긴 행은 묶음 명세표 일자)가 days일 넘은 것 → unmatched=오늘
    (이미 표시된 줄은 그대로). 삭제 안 함. 반환 새로 표시한 줄 수."""
    import feedback

    feedback.require_columns(con)   # 마이그레이션·백업은 시작 때만 (런타임 백업 = 멈춤 원인)
    today = today or date.today()
    cut = (today - timedelta(days=days)).isoformat()
    stmt_day = statement_day_by_row(con)
    ids = [lid for lid, d, rid in con.execute(
        "SELECT id, date, row_id FROM lines WHERE source=? AND unmatched IS NULL", (SOURCE,))
        if (stmt_day.get(rid) or d or "9999") < cut]
    con.executemany("UPDATE lines SET unmatched=? WHERE id=?", [(today.isoformat(), i) for i in ids])
    return len(ids)


def count_unmatched(con: sqlite3.Connection) -> int:
    return con.execute("SELECT COUNT(*) FROM lines WHERE source=? AND unmatched IS NOT NULL", (SOURCE,)).fetchone()[0]
