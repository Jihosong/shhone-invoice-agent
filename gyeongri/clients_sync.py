"""경리나라 거래처조회(등록 목록) → clients 보강 (gyeongri sync 가 부름).

- 명세표가 없는 신규 거래처도 들어온다 (source='list', 명세표 0건) — 이름·사업자번호·대표자·주소·전화.
- 기존 행은 덮지 않는다: 사업자번호가 같은 행의 비어 있는 칸(대표자명·주소·전화)만 채움.
- 이름 변경: 사업자번호가 같은데 이름이 다르면(공백·㈜/(주) 차이는 같은 것) 경리나라 이름으로 바꾸고
  옛 이름은 client_name_aliases 에 남김 → 마스터가 별칭으로 써서 시트에 옛 이름이 와도 찾음.
  경리나라에 같은 사업자번호 줄이 둘 이상이면 바꾸지 않고 '확인 필요'로만.
- 삭제 없음. 사업자번호 없는 줄(개인 등)은 건너뜀 (거래처 목록 import 와 같은 규칙).
"""
from __future__ import annotations

import re
import sqlite3
import unicodedata
from datetime import datetime

from loguru import logger

from feedback import format_reg_no, norm_text


def same_name(a: str | None, b: str | None) -> bool:
    """이름 같음: NFKC(㈜ → (주))·공백 무시."""
    k = (lambda v: re.sub(r"\s+", "", unicodedata.normalize("NFKC", v or "")))
    return k(a) == k(b)


def format_phone(v: str | None) -> str:
    """'0319016874' → '031-901-6874', '01088959354' → '010-8895-9354', '0212345678' → '02-1234-5678'.
    숫자만이 아니거나 모르는 길이면 다듬기만."""
    s = (v or "").strip()
    d = re.sub(r"\D", "", s)
    if not d or not re.fullmatch(r"[\d\-\s().]+", s):
        return " ".join(s.split())
    if d.startswith("02") and len(d) in (9, 10):
        return f"02-{d[2:-4]}-{d[-4:]}"
    if d.startswith("0") and len(d) in (10, 11):
        return f"{d[:3]}-{d[3:-4]}-{d[-4:]}"
    if len(d) == 8 and d[:2] in ("15", "16", "18"):
        return f"{d[:4]}-{d[4:]}"
    return s


def address_of(r: dict) -> str:
    """사업장 주소 = 기본주소 + 상세주소 (우편 주소 칸은 쓰지 않음 — 비어 있으면 사업장 주소가 우편 주소)."""
    base = " ".join(str(r.get("TRCO_RPRS_BSUN_POST_ADRS") or "").split())
    dtl = " ".join(str(r.get("TRCO_RPRS_BSUN_DTL_ADRS") or "").split())
    if dtl and dtl not in base:
        return f"{base} {dtl}".strip()
    return base


def entry_of(r: dict) -> dict | None:
    """목록 원본 줄 → {name, reg_no, ceo, address, phone}. 이름·사업자번호 없으면 None."""
    name = norm_text(r.get("TRCO_CMNM") or r.get("TRCO_BSNN_NM") or "")
    reg = format_reg_no(r.get("TRCO_BSNN_NO") or "")
    if not name or not re.fullmatch(r"\d{3}-\d{2}-\d{5}", reg or ""):
        return None
    phone = format_phone(r.get("TRCO_RPRS_TLPH")) or format_phone(r.get("TRCO_RPRS_CELL"))
    return {"name": name, "reg_no": reg, "ceo": norm_text(r.get("TRCO_RPPR_NM") or ""),
            "address": address_of(r), "phone": phone}


FILL = (("ceo_name", "ceo"), ("address", "address"), ("phone", "phone"))


def merge(con: sqlite3.Connection, raw_rows: list[dict]) -> dict:
    """목록 줄들 → clients 보강. 반환 {seen, skipped, added, filled_address, filled_phone, filled_ceo,
    new_address_regs, new_phone_regs(사업자번호 기준 새로 생긴 수), renamed[(옛, 새, 번호)], check[(번호, [이름들], 지금 이름)]}.
    칸 덮어쓰기·삭제 없음 (이름만 경리나라 기준으로 바꿈 — 옛 이름은 별칭)."""
    import feedback
    feedback.require_columns(con)
    st = {"seen": 0, "skipped": 0, "added": 0, "filled_address": 0, "filled_phone": 0, "filled_ceo": 0,
          "new_address_regs": 0, "new_phone_regs": 0, "renamed": [], "check": []}
    before_addr = {r for (r,) in con.execute("SELECT DISTINCT reg_no FROM clients WHERE COALESCE(address,'') != ''")}
    before_tel = {r for (r,) in con.execute("SELECT DISTINCT reg_no FROM clients WHERE COALESCE(phone,'') != ''")}
    entries = [entry_of(raw) for raw in raw_rows]
    names_by_reg: dict[str, list[str]] = {}
    for e in entries:
        if e is not None:
            names_by_reg.setdefault(e["reg_no"], []).append(e["name"])
    seen_regs: set[str] = set()
    for e in entries:
        st["seen"] += 1
        if e is None or e["reg_no"] in seen_regs:
            st["skipped"] += 1
            continue
        seen_regs.add(e["reg_no"])
        have = con.execute("SELECT rowid, ceo_name, address, phone FROM clients WHERE reg_no=?", (e["reg_no"],)).fetchall()
        if not have:
            con.execute("INSERT INTO clients(name, reg_no, n_statements, first_date, last_date, source, ceo_name,"
                        " address, phone) VALUES(?,?,0,NULL,NULL,'list',?,?,?)",
                        (e["name"], e["reg_no"], e["ceo"] or None, e["address"] or None, e["phone"] or None))
            st["added"] += 1
            continue
        for rowid, *cur in have:
            for (col, key), old in zip(FILL, cur):
                if e[key] and not (old or "").strip():
                    con.execute(f"UPDATE clients SET {col}=? WHERE rowid=?", (e[key], rowid))
                    st["filled_" + {"ceo_name": "ceo", "address": "address", "phone": "phone"}[col]] += 1
        _rename(con, e["reg_no"], names_by_reg[e["reg_no"]], st)
    con.commit()
    after_addr = {r for (r,) in con.execute("SELECT DISTINCT reg_no FROM clients WHERE COALESCE(address,'') != ''")}
    after_tel = {r for (r,) in con.execute("SELECT DISTINCT reg_no FROM clients WHERE COALESCE(phone,'') != ''")}
    st["new_address_regs"] = len(after_addr - before_addr)
    st["new_phone_regs"] = len(after_tel - before_tel)
    return st


def _rename(con: sqlite3.Connection, reg: str, listed: list[str], st: dict) -> None:
    """사업자번호 reg 의 clients 이름을 경리나라 이름(listed)으로. 이미 같은 이름 행이 있으면 그대로.
    행이 여럿이면 명세표 많은 행 하나만 바꿈 (나머지 이름은 그대로 마스터에 있음). 옛 이름 → client_name_aliases."""
    rows = con.execute("SELECT rowid, name FROM clients WHERE reg_no=? ORDER BY COALESCE(n_statements, 0) DESC, rowid",
                       (reg,)).fetchall()
    if len(listed) > 1:
        if any(not same_name(n, name) for n in listed for _, name in rows):
            st["check"].append((reg, list(listed), rows[0][1]))
            logger.warning(f"거래처 이름 확인 필요: {reg} 경리나라에 {len(listed)}줄 ({', '.join(listed)}) — "
                           f"clients '{rows[0][1]}' 그대로")
        return
    new = listed[0]
    if any(same_name(name, new) for _, name in rows):
        return
    rowid, old = rows[0]
    con.execute("UPDATE clients SET name=? WHERE rowid=?", (new, rowid))
    now = datetime.now().isoformat(timespec="seconds")
    con.execute("INSERT INTO client_name_aliases(alias, reg_no, new_name, created_at) VALUES(?,?,?,?)"
                " ON CONFLICT(alias, reg_no) DO UPDATE SET new_name=excluded.new_name, created_at=excluded.created_at",
                (old, reg, new, now))
    # 새 이름이 예전 별칭이었으면(이름을 되돌림) 그 별칭은 지움 — 지금 이름이 됐으니
    con.execute("UPDATE client_name_aliases SET new_name=? WHERE reg_no=?", (new, reg))
    con.execute("DELETE FROM client_name_aliases WHERE reg_no=? AND alias=?", (reg, new))
    st["renamed"].append((old, new, reg))
    logger.info(f"거래처 이름 변경 {reg}: '{old}' → '{new}' (옛 이름은 별칭으로 남김)")


def coverage(con: sqlite3.Connection) -> dict:
    """clients 주소·전화 채움 정도 (행 기준)."""
    n, a, p = con.execute("SELECT COUNT(*), SUM(COALESCE(address,'') != ''), SUM(COALESCE(phone,'') != '')"
                          " FROM clients").fetchone()
    return {"rows": n or 0, "address": a or 0, "phone": p or 0}


def summary_line(st: dict, cov: dict) -> str:
    pct = (lambda k: f"{100 * cov[k] / cov['rows']:.0f}%" if cov["rows"] else "-")
    return (f"거래처 목록 {st['seen']}줄: 신규 {st['added']}곳, 주소 새로 {st['new_address_regs']}곳·전화 새로 "
            f"{st['new_phone_regs']}곳 (빈 칸 채움 주소 {st['filled_address']}·전화 {st['filled_phone']}·대표자 "
            f"{st['filled_ceo']}행, 건너뜀 {st['skipped']}) → clients {cov['rows']}행 중 주소 {cov['address']}"
            f"({pct('address')})·전화 {cov['phone']}({pct('phone')})")


def rename_lines(st: dict) -> list[str]:
    """sync 출력 덧줄: '이름 변경 N곳 (옛 → 새, …)' · '확인 필요 N곳 …' (없으면 빈 목록)."""
    out = []
    if st.get("renamed"):
        out.append(f"이름 변경 {len(st['renamed'])}곳 (" + ", ".join(f"{o} → {n}" for o, n, _ in st["renamed"]) + ")")
    for reg, names, cur in st.get("check") or []:
        out.append(f"확인 필요: {reg} 경리나라에 {len(names)}줄 ({' / '.join(names)}) — 이름 '{cur}' 그대로 둠")
    return out
