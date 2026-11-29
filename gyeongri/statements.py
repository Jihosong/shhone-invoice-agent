"""경리나라 웹 업로드·목록 — 순수 판별 로직 (브라우저 없음, 테스트 대상).

- read_xls_statements: 우리 엑셀일괄등록 파일(.xls) → 명세표 목록(날짜·거래처·사업자번호·품목 수·공급가액·세액·합계)
- grid_statements: 엑셀일괄등록 화면에 읽힌 표(줄마다 칸 글자·오류 title) → 같은 형식 + 오류 목록
- compare_upload: 우리 파일 ↔ 화면 대조 (거래처·합계가 다르면 등록하지 않음)
- interpret_save_result: 저장 뒤 알림 글자 → 성공/실패/불명 + 건수·오류
- match_row / row_summary / find_duplicates: 목록 줄 데이터(JSON)로 날짜·거래처·합계 찾기, 중복 판단
- color_code / color_label: 색 이름(노랑·노란색·yellow …) ↔ 경리나라 메모 색 코드(blue/green/yellow/orange/red/white)
"""
from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path

# 엑셀일괄등록 20열 (issuer/excel_upload.HEADERS와 같음 — 화면 표도 이 순서)
HEADERS = ["거래일자", "구분", "거래처명", "사업자번호", "부가세구분", "프로젝트/현장", "창고", "품목월일", "품목코드",
           "품목명", "규격", "수량", "단위", "단가", "공급가액", "세액", "품목비고", "입금액", "인수자", "공통메모"]
C = {h: i for i, h in enumerate(HEADERS)}

# 경리나라 메모 색 코드 (매출거래명세표 목록 줄 끝 메모 아이콘 → ul#memo_bg li.color_<코드>)
COLOR_CODES = ("blue", "green", "yellow", "orange", "red", "white")
DEFAULT_COLOR_NAMES = {
    "파랑": "blue", "파란색": "blue", "파랑색": "blue",
    "초록": "green", "초록색": "green", "녹색": "green",
    "노랑": "yellow", "노란색": "yellow", "노랑색": "yellow",
    "주황": "orange", "주황색": "orange",
    "빨강": "red", "빨간색": "red", "빨강색": "red",
    "하양": "white", "하얀색": "white", "흰색": "white", "없음": "white",
}
COLOR_LABELS = {"blue": "파랑", "green": "초록", "yellow": "노랑", "orange": "주황", "red": "빨강", "white": "하양"}


def color_code(name: str, names: dict | None = None) -> str:
    """색 이름 → 코드. 영문 코드도 그대로 받음. 모르면 ValueError."""
    key = re.sub(r"\s+", "", str(name or "")).lower()
    if key in COLOR_CODES:
        return key
    table = {**DEFAULT_COLOR_NAMES, **{re.sub(r"\s+", "", str(k)).lower(): v for k, v in (names or {}).items()}}
    code = table.get(key)
    if code not in COLOR_CODES:
        raise ValueError(f"모르는 색 {name!r} — 가능: {', '.join(sorted(set(COLOR_LABELS.values())))} "
                         f"(sheets.yaml gyeongri.colors)")
    return code


def color_label(code: str) -> str:
    return COLOR_LABELS.get(code or "", code or "")


def icon_color(cls: str) -> str:
    """메모 아이콘 class 'ico_memo color_yellow' → 'yellow' (없으면 '')."""
    m = re.search(r"color_([a-z]+)", cls or "")
    return m.group(1) if m else ""


# ---------------------------------------------------------------- 값 정리
def to_int(v) -> int:
    """'478,000' / 478000.0 / '' → 정수 (빈칸 0)."""
    if v is None:
        return 0
    if isinstance(v, (int, float)):
        return int(round(v))
    s = re.sub(r"[,\s원₩]", "", str(v))
    if not s:
        return 0
    try:
        return int(round(float(s)))
    except ValueError:
        raise ValueError(f"숫자 아님: {v!r}") from None


def norm_date(v) -> str:
    """'2026-11-27' / '20261127' / '2026.11.27' / date → 'YYYY-MM-DD'."""
    if isinstance(v, (date, datetime)):
        return v.strftime("%Y-%m-%d")
    d = re.sub(r"\D", "", str(v or ""))
    if len(d) != 8:
        raise ValueError(f"날짜 아님: {v!r}")
    return f"{d[:4]}-{d[4:6]}-{d[6:]}"


def norm_reg(v) -> str:
    return re.sub(r"\D", "", str(v or ""))


def norm_name(v) -> str:
    """거래처 이름 비교용: 공백·(주)/㈜/주식회사·괄호 기호 제거, 소문자."""
    s = str(v or "")
    s = re.sub(r"\(주\)|㈜|주식회사|\(유\)|유한회사|\(사\)", "", s)
    return re.sub(r"[\s()\[\]·.,]", "", s).lower()


def _stmt(day, client, reg, items: list[tuple[int, int]]) -> dict:
    supply = sum(s for s, _ in items)
    tax = sum(t for _, t in items)
    return {"date": day, "client": client, "reg_no": reg, "n_items": len(items), "supply": supply, "tax": tax,
            "total": supply + tax}


def _group(rows: list[list], get) -> list[dict]:
    """첫 줄(거래일자 있음) = 새 명세표, 이어지는 줄 = 품목. get(row, 헤더) → 값."""
    out, cur = [], None
    for r in rows:
        if str(get(r, "거래일자") or "").strip():
            cur = {"date": norm_date(get(r, "거래일자")), "client": str(get(r, "거래처명") or "").strip(),
                   "reg_no": str(get(r, "사업자번호") or "").strip(), "items": []}
            out.append(cur)
        elif cur is None:
            continue
        if any(str(get(r, h) or "").strip() for h in ("품목명", "공급가액", "수량")):
            cur["items"].append((to_int(get(r, "공급가액")), to_int(get(r, "세액"))))
    return [_stmt(s["date"], s["client"], s["reg_no"], s["items"]) for s in out]


def read_xls_statements(path: str | Path) -> list[dict]:
    """우리 엑셀일괄등록 파일 → 명세표 목록. 헤더가 기대와 다르면 ValueError."""
    import xlrd
    book = xlrd.open_workbook(str(path))
    sh = book.sheet_by_index(0)
    head = [str(v).strip() for v in sh.row_values(0)]
    idx = {h: head.index(h) for h in HEADERS if h in head}
    missing = [h for h in ("거래일자", "거래처명", "사업자번호", "품목명", "공급가액", "세액") if h not in idx]
    if missing:
        raise ValueError(f"엑셀일괄등록 헤더 아님 (없는 열: {', '.join(missing)})")
    rows = [sh.row_values(i) for i in range(1, sh.nrows)]
    return _group(rows, lambda r, h: r[idx[h]] if h in idx and idx[h] < len(r) else "")


def grid_statements(cells: list[list[dict]]) -> tuple[list[dict], list[str]]:
    """화면 표: 줄마다 [{'t': 글자, 'e': 오류 title}, …] (HEADERS 순서 20칸) → (명세표 목록, 오류 글자 목록)."""
    errors = []
    for i, row in enumerate(cells, 1):
        for j, c in enumerate(row):
            if c.get("e"):
                errors.append(f"{i}줄 {HEADERS[j] if j < len(HEADERS) else j + 1}: {c['e']}")
    rows = [[c.get("t", "") for c in row] for row in cells if row]
    stmts = _group(rows, lambda r, h: r[C[h]] if C[h] < len(r) else "")
    return stmts, errors


def _key(s: dict) -> tuple:
    return (s["date"], norm_reg(s["reg_no"]) or norm_name(s["client"]))


def compare_upload(ours: list[dict], grid: list[dict], grid_errors: list[str] = ()) -> list[str]:
    """우리 파일 ↔ 화면에 읽힌 내용. 문제 목록(비면 일치). 순서 무관, 날짜+사업자번호(없으면 이름)로 짝."""
    problems = [f"화면 오류 표시: {e}" for e in grid_errors]
    if len(ours) != len(grid):
        problems.append(f"명세표 수 다름: 파일 {len(ours)} / 화면 {len(grid)}")
    left = list(grid)
    for s in ours:
        hit = next((g for g in left if _key(g) == _key(s)), None)
        if hit is None:
            hit = next((g for g in left if g["date"] == s["date"] and norm_name(g["client"]) == norm_name(s["client"])),
                       None)
        if hit is None:
            problems.append(f"화면에 없음: {s['date']} {s['client']} ({s['reg_no']}) 합계 {s['total']:,}")
            continue
        left.remove(hit)
        if norm_name(hit["client"]) != norm_name(s["client"]) and norm_reg(hit["reg_no"]) != norm_reg(s["reg_no"]):
            problems.append(f"거래처 다름: 파일 {s['client']} / 화면 {hit['client']}")
        if hit["total"] != s["total"]:
            problems.append(f"합계 다름 {s['client']}: 파일 {s['total']:,} / 화면 {hit['total']:,}")
        if hit["n_items"] != s["n_items"]:
            problems.append(f"품목 수 다름 {s['client']}: 파일 {s['n_items']} / 화면 {hit['n_items']}")
    for g in left:
        problems.append(f"파일에 없는 줄이 화면에: {g['date']} {g['client']} 합계 {g['total']:,}")
    return problems


# ---------------------------------------------------------------- 저장 결과
_OK = re.compile(r"(\d+)\s*건[^.\n]*?(등록|저장|발행|처리)[^.\n]*?(완료|되었|됐|성공)")
_OK_PLAIN = re.compile(r"(등록|저장|처리)\s*(이|가)?\s*(완료|되었|됐|성공)")
_FAIL = re.compile(r"오류|실패|에러|error|없습니다|확인해\s*주세요|확인하세요|불가|중복", re.I)


def interpret_save_result(messages: list[str]) -> dict:
    """저장 뒤 알림·화면 글자 → {'status': 성공|실패|불명, 'count': n|None, 'errors': [...], 'messages': [...]}
    실패 글자가 하나라도 있으면 실패. 'n건 … 완료/되었' → 성공(n). '등록되었습니다'만 → 성공(건수 모름).
    아무 글자도 없거나 판단 못 하면 불명."""
    msgs = [re.sub(r"\s+", " ", m or "").strip() for m in messages if (m or "").strip()]
    errors = [m for m in msgs if _FAIL.search(m)]
    if errors:
        return {"status": "실패", "count": None, "errors": errors, "messages": msgs}
    for m in msgs:
        hit = _OK.search(m)
        if hit:
            return {"status": "성공", "count": int(hit.group(1)), "errors": [], "messages": msgs}
    if any(_OK_PLAIN.search(m) for m in msgs):
        return {"status": "성공", "count": None, "errors": [], "messages": msgs}
    return {"status": "불명", "count": None, "errors": [], "messages": msgs}


def final_upload_status(msg: dict, expected: int, found_new: int) -> str:
    """알림 해석 + 목록 재조회(새로 생긴 명세표 수)를 합친 최종 판정.
    목록에서 전부 확인되면 성공. 알림이 실패면 실패. 그 밖(일부만 보임·알림 불명)은 불명 — 재시도하지 않는다."""
    if expected and found_new == expected and msg["status"] != "실패":
        return "성공"
    if msg["status"] == "실패" and found_new == 0:
        return "실패"
    return "불명"


# ---------------------------------------------------------------- 목록 줄
def row_summary(row: dict, icon_cls: str = "") -> dict:
    """목록 줄 숨은 데이터(JSON) → 요약. no = TRANS_STAT_SEQ (경리나라 명세표 고유번호, 24자리)."""
    code = icon_color(icon_cls)
    return {
        "no": str(row.get("TRANS_STAT_SEQ") or "").strip(),
        "date": norm_date(row.get("REGS_DATE")) if row.get("REGS_DATE") else "",
        "client": str(row.get("BUYR_CORP_NM") or "").strip(),
        "reg_no": str(row.get("BUYR_CORP_NO") or "").strip(),
        "supply": to_int(row.get("CHRG_AMT")),
        "tax": to_int(row.get("TAX_AMT")),
        "total": to_int(row.get("SUM_AMT")),
        "item": str(row.get("ITEM_NM_INFM") or "").strip(),
        "n_items": to_int(row.get("DTL_CNT")) if str(row.get("DTL_CNT") or "").strip() else None,
        "color": code,
        "color_label": color_label(code),
        "color_nm": str(row.get("COLOR_NM") or "").strip(),
        "manager": str(row.get("SELR_CHRG_NM") or "").strip(),
        "memo": str(row.get("MEMO") or "").strip(),
    }


def client_matches(summary: dict, client: str | None) -> bool:
    """client: 사업자번호(숫자 10자리) 또는 이름(정규화 후 포함 관계)."""
    if not client:
        return True
    reg = norm_reg(client)
    if len(reg) == 10:
        return norm_reg(summary.get("reg_no")) == reg
    a, b = norm_name(summary.get("client")), norm_name(client)
    return bool(b) and (b in a or a in b)


def match_row(summary: dict, day: str | None = None, client: str | None = None, total: int | None = None) -> bool:
    if day and summary.get("date") != norm_date(day):
        return False
    if total is not None and summary.get("total") != int(total):
        return False
    return client_matches(summary, client)


def find_duplicates(ours: list[dict], listed: list[dict], exclude_nos=()) -> list[tuple[dict, dict]]:
    """우리 명세표 ↔ 목록 줄 짝 → [(우리 것, 목록 줄)]. 같은 날짜·사업자번호(없으면 이름)·합계.
    목록 줄 하나는 한 번만 짝지음(같은 날 같은 거래처·같은 합계 명세표가 둘일 수 있음).
    exclude_nos: 우리가 이미 올려 기록한 명세표번호(issue_files) — 중복 판정에서 뺀다."""
    skip = {str(n) for n in exclude_nos}
    pool = [r for r in listed if str(r.get("no")) not in skip]
    out = []
    for s in ours:
        key = s["reg_no"] if len(norm_reg(s["reg_no"])) == 10 else s["client"]
        for r in pool:
            if match_row(r, s["date"], key, s["total"]):
                out.append((s, r))
                pool.remove(r)
                break
    return out


def seq_day(no: str):
    """명세표번호 앞 8자리 = 경리나라에 등록한 날(TRANS_STAT_SEQ 'YYYYMMDDhhmmss…'). 형식 아니면 None.
    거래일과 달리 사람이 바꿀 수 없다."""
    from datetime import date as _d
    s = str(no or "")
    if len(s) < 8 or not s[:8].isdigit():
        return None
    try:
        return _d(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except ValueError:
        return None


def locate_ranges(nos: list[str], hints: dict[str, str], today=None, back_days: int = 92, ahead_days: int = 31):
    """번호로 찾을 때 조회할 기간들, 좁은 것부터 → [(시작, 끝, [번호…])].
    ① 힌트 날짜(우리 기록의 명세표 일자) 하루 ② 등록일(번호 앞 8자리) 하루 ③ 넓게: 가장 이른 등록일 back_days 전 ~
    max(오늘, 가장 늦은 등록일) + ahead_days (사람이 거래일을 앞뒤로 바꾼 경우)."""
    from datetime import date as _d, timedelta
    today = today or _d.today()
    out: list[tuple[str, str, list[str]]] = []

    def add(a, b, n):
        for i, (x, y, g) in enumerate(out):
            if (x, y) == (a, b):
                if n not in g:
                    g.append(n)
                return
        out.append((a, b, [n]))

    regs = []
    for n in nos:
        h = hints.get(n)
        if h:
            add(norm_date(h), norm_date(h), n)
    for n in nos:
        r = seq_day(n)
        if r:
            regs.append(r)
            add(r.isoformat(), r.isoformat(), n)
    lo = (min(regs) if regs else today) - timedelta(days=back_days)
    hi = max([today] + regs) + timedelta(days=ahead_days)
    for n in nos:
        add(lo.isoformat(), hi.isoformat(), n)
    return out


def known_statement_nos(con) -> set[str]:
    """우리가 올려 issue_files / issue_file_blocks 에 기록한 명세표번호 전부 (중복 판정 제외용)."""
    import json
    nos: set[str] = set()
    for sql in ("SELECT statement_nos FROM issue_files WHERE statement_nos IS NOT NULL",
                "SELECT statement_no FROM issue_file_blocks WHERE statement_no IS NOT NULL"):
        try:
            for (v,) in con.execute(sql):
                try:
                    vals = json.loads(v) if str(v).startswith("[") else [v]
                except ValueError:
                    vals = [v]
                nos.update(str(x) for x in vals if x)
        except Exception:  # noqa: BLE001 — 칸 없음(옛 DB)
            continue
    return nos


def manager_available(name: str, users: list[str]) -> bool:
    """담당자 이름이 경리나라 사용자 목록에 있는지 ('송홍조 (나)' 같은 꼬리 무시)."""
    want = re.sub(r"\s+", "", name or "")
    return any(re.sub(r"\s*\(.*?\)\s*", "", u).replace(" ", "") == want for u in users)
