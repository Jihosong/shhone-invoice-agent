"""DB certs — 만든 성적서 기록."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

SCHEMA = """
CREATE TABLE IF NOT EXISTS certs(
  report_no TEXT PRIMARY KEY, kind TEXT, client TEXT, cert_date TEXT, source_path TEXT, result_path TEXT,
  review_path TEXT, values_json TEXT, n_check INTEGER, checks TEXT, row_id TEXT, pages INTEGER, created_at TEXT);
"""
COLS = ("report_no", "kind", "client", "cert_date", "source_path", "result_path", "review_path", "values_json",
        "n_check", "checks", "row_id", "pages", "created_at")


def ensure_tables(con: sqlite3.Connection) -> None:
    import dbmigrate
    dbmigrate.before_migration(con, SCHEMA)
    con.executescript(SCHEMA)


def exists(con: sqlite3.Connection, report_no: str) -> bool:
    return con.execute("SELECT 1 FROM certs WHERE report_no=?", (report_no,)).fetchone() is not None


def add(con: sqlite3.Connection, r, source, pdf, jpg, now: datetime | None = None) -> None:
    """r = reader.Report. commit 은 부른 쪽이."""
    body = {"pages": r.pages, "checks": [{"칸": t.label, "값": t.value, "이유": t.reason} for t in r.tiles if t.reason],
            "mismatch": r.mismatch}
    con.execute(f"INSERT INTO certs({', '.join(COLS)}) VALUES({', '.join('?' * len(COLS))})",
                (r.report_no, r.kind, r.client, r.day.isoformat(), str(source), str(pdf), str(jpg),
                 json.dumps(body, ensure_ascii=False), len(r.checks), ", ".join(r.checks), r.row_id, len(r.pages),
                 (now or datetime.now()).isoformat(timespec="seconds")))


def find(con: sqlite3.Connection, query: str, limit: int = 30) -> list[dict]:
    """ReportNo(부분) 또는 거래처(부분, 공백 무시) — 최근순."""
    q = "".join(query.split())
    rows = con.execute(f"SELECT {', '.join(COLS)} FROM certs WHERE instr(upper(report_no), upper(?)) "
                       "OR instr(replace(client, ' ', ''), ?) ORDER BY created_at DESC, report_no LIMIT ?",
                       (q, q, limit)).fetchall()
    return [dict(zip(COLS, r)) for r in rows]


def get(con: sqlite3.Connection, report_no: str) -> dict | None:
    r = con.execute(f"SELECT {', '.join(COLS)} FROM certs WHERE upper(report_no)=upper(?)",
                    (report_no.strip(),)).fetchone()
    return dict(zip(COLS, r)) if r else None


def today_counts(con: sqlite3.Connection, day: str) -> tuple[int, int]:
    """(그날 만든 수, 그중 확인 칸 있는 수)."""
    n, k = con.execute("SELECT COUNT(*), COALESCE(SUM(n_check > 0), 0) FROM certs WHERE created_at LIKE ?",
                       (day + "%",)).fetchone()
    return n, k
