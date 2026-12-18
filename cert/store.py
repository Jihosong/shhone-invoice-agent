"""DB certs — 만든 성적서 기록."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

SCHEMA = """
CREATE TABLE IF NOT EXISTS certs(
  report_no TEXT PRIMARY KEY, kind TEXT, client TEXT, cert_date TEXT, source_path TEXT, result_path TEXT,
  review_path TEXT, values_json TEXT, n_check INTEGER, checks TEXT, row_id TEXT, pages INTEGER, created_at TEXT);
CREATE TABLE IF NOT EXISTS cert_holds(
  at TEXT, source TEXT, reason TEXT, notice TEXT);
"""
# cert_holds: 확인필요 폴더로 간 스캔 (보고서가 없음) — notice = 안내문 인쇄 결과 ('' 성공, 아니면 사유)
COLS = ("report_no", "kind", "client", "cert_date", "source_path", "result_path", "review_path", "values_json",
        "n_check", "checks", "row_id", "pages", "created_at")
EXTRA = {"printed_at": "TEXT", "print_error": "TEXT"}     # 마지막 인쇄 시각 / 마지막 인쇄 실패 사유 (성공하면 비움)
ALL = COLS + tuple(EXTRA)


def ensure_tables(con: sqlite3.Connection) -> None:
    import dbmigrate
    dbmigrate.before_migration(con, SCHEMA, {"certs": EXTRA})
    con.executescript(SCHEMA)
    have = {r[1] for r in con.execute("PRAGMA table_info(certs)")}
    for name, typ in EXTRA.items():
        if name not in have:
            con.execute(f"ALTER TABLE certs ADD COLUMN {name} {typ}")


def exists(con: sqlite3.Connection, report_no: str) -> bool:
    """그 번호나 그 번호의 묶음(-1, -2 …)이 이미 있음."""
    return con.execute("SELECT 1 FROM certs WHERE report_no=? OR substr(report_no, 1, ?)=?",
                       (report_no, len(report_no) + 1, report_no + "-")).fetchone() is not None


def add(con: sqlite3.Connection, r, source, pdf, jpg, now: datetime | None = None, arrived: float = 0) -> None:
    """r = reader.Report. commit 은 부른 쪽이."""
    body = {"pages": r.pages, "checks": [{"칸": t.label, "값": t.value, "이유": t.reason} for t in r.tiles if t.reason],
            "mismatch": r.mismatch, "bundle": r.key, "arrived": arrived}
    con.execute(f"INSERT INTO certs({', '.join(COLS)}) VALUES({', '.join('?' * len(COLS))})",
                (r.report_no, r.kind, r.client, r.day.isoformat(), str(source), str(pdf), str(jpg),
                 json.dumps(body, ensure_ascii=False), len(r.checks), ", ".join(r.checks), r.row_id, len(r.pages),
                 (now or datetime.now()).isoformat(timespec="seconds")))


def split_no(report_no: str) -> tuple[str, int]:
    """'SH-T-20261217-AB12CD-2' → ('AB12CD', 2). 꼬리가 없으면 0."""
    p = report_no.split("-")
    return (p[3] if len(p) > 3 else report_no), int(p[4]) if len(p) > 4 and p[4].isdigit() else 0


def bundle(con: sqlite3.Connection, r, arrived: float, within: float) -> list[dict]:
    """r 과 한 묶음인 기록들 (같은 거래처·Tolerance, 들어온 간격이 within 초 안인 것의 묶음). 번호 순."""
    if not r.key:
        return []
    rows = con.execute(f"SELECT {', '.join(COLS)} FROM certs WHERE kind=? AND client=? ORDER BY rowid DESC LIMIT 200",
                       (r.kind, r.client)).fetchall()
    same = []
    for rec in (dict(zip(COLS, x)) for x in rows):
        body = json.loads(rec["values_json"] or "{}")
        if body.get("bundle") == r.key and body.get("arrived"):
            same.append((rec, body["arrived"]))
    near = next((rec for rec, t in same if abs(t - arrived) <= within), None)
    if near is None:
        return []
    stem = split_no(near["report_no"])[0]
    return sorted((rec for rec, _ in same if split_no(rec["report_no"])[0] == stem),
                  key=lambda rec: split_no(rec["report_no"])[1])


def rename(con: sqlite3.Connection, old: str, new: str, pdf, jpg) -> None:
    con.execute("UPDATE certs SET report_no=?, result_path=?, review_path=? WHERE report_no=?",
                (new, str(pdf), str(jpg), old))


def find(con: sqlite3.Connection, query: str, limit: int = 30) -> list[dict]:
    """ReportNo(부분) 또는 거래처(부분, 공백 무시) — 최근순."""
    q = "".join(query.split())
    rows = con.execute(f"SELECT {', '.join(ALL)} FROM certs WHERE instr(upper(report_no), upper(?)) "
                       "OR instr(replace(client, ' ', ''), ?) ORDER BY created_at DESC, report_no LIMIT ?",
                       (q, q, limit)).fetchall()
    return [dict(zip(ALL, r)) for r in rows]


def get(con: sqlite3.Connection, report_no: str) -> dict | None:
    """없으면 묶음 첫 장(-1) — 처음에는 꼬리 없이 나갔다가 둘째 장이 들어와 바뀐 번호."""
    no = report_no.strip().upper()
    r = con.execute(f"SELECT {', '.join(ALL)} FROM certs WHERE upper(report_no) IN (?, ?) ORDER BY length(report_no)",
                    (no, no + "-1")).fetchone()
    return dict(zip(ALL, r)) if r else None


def today_counts(con: sqlite3.Connection, day: str) -> tuple[int, int]:
    """(그날 만든 수, 그중 확인 칸 있는 수)."""
    n, k = con.execute("SELECT COUNT(*), COALESCE(SUM(n_check > 0), 0) FROM certs WHERE created_at LIKE ?",
                       (day + "%",)).fetchone()
    return n, k


def print_counts(con: sqlite3.Connection, day: str) -> tuple[int, int]:
    """(그날 인쇄한 성적서 수, 그날 보류 수 = 확인 칸 있는 성적서 + 확인필요 폴더로 간 스캔)."""
    p, = con.execute("SELECT COUNT(*) FROM certs WHERE printed_at LIKE ?", (day + "%",)).fetchone()
    k = today_counts(con, day)[1]
    h, = con.execute("SELECT COUNT(*) FROM cert_holds WHERE at LIKE ?", (day + "%",)).fetchone()
    return p, k + h


def mark_printed(con: sqlite3.Connection, report_no: str, at: datetime | None = None, error: str = "") -> None:
    """인쇄 결과. 성공이면 printed_at + print_error 비움, 실패면 print_error 만 (printed_at 그대로). commit 은 부른 쪽이."""
    if error:
        con.execute("UPDATE certs SET print_error=? WHERE report_no=?", (error, report_no))
    else:
        con.execute("UPDATE certs SET printed_at=?, print_error=NULL WHERE report_no=?",
                    ((at or datetime.now()).isoformat(timespec="seconds"), report_no))


def add_hold(con: sqlite3.Connection, source, reason: str, notice: str, at: datetime | None = None) -> None:
    con.execute("INSERT INTO cert_holds(at, source, reason, notice) VALUES(?, ?, ?, ?)",
                ((at or datetime.now()).isoformat(timespec="seconds"), str(source), reason, notice))
