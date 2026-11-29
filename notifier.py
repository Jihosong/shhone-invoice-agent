"""문자 알림 — 네이버클라우드 SENS SMS API v2.

알림 4종 (config/sheets.yaml notify: 에서 켜고 끔·시각):
  1. 파일 생성 (즉시)      issuer/outbox.py가 outbox에 .xls를 만든 직후 → file_created()
  2. 확인 필요 (묶음)      SheetWriter가 시트 상태 칸에 CHECK_STATUSES 중 하나를 쓴 직후 → status_written()
                          당월 탭만 — 임가공 '견적' 탭 행은 사람이 직접 쓰고 결과를 바로 보므로 알리지 않음(check=False).
                          큐에 쌓고, 가장 오래된 건이 check_batch_min(10분) 지나면 한 통으로. 같은 행·같은 상태는
                          한 번만 (DB notified). 다른 상태로 바뀌면 기록을 지워 다시 들어오면 다시 알림.
                          보내기 전 이미 다른 상태로 바뀐 행은 뺌.
  3. 일일 요약             매일(주말 포함) summary_time(17:30) 넘은 첫 tick() 한 번 (DB notify_daily — 재시작해도 한 번)
  4. 오류 (즉시)           당월 탭 중복·없음, 대량 재견적 가드, 시트 읽기 3회 연속 실패, 치명적 예외로 run 종료 → error()/fatal()

제한: 1·2번은 하루 daily_limit(30)통까지 (3·4번·test는 제외). 조용 시간(quiet_start~quiet_end, 기본 19:00~07:30)에는
1·2번을 큐에 두었다가 quiet_end 뒤 첫 tick()에 한 통으로. 주말도 평일과 똑같이 보냄. holidays(기본 빈 목록)에 날짜를
넣은 날만 그날 하루 1·2번을 모아 두고 요약을 건너뜀. 4번은 항상 즉시. notify test는 한도·조용 시간과 무관하게 즉시.

설정(.env): NCP_ACCESS_KEY, NCP_SECRET_KEY, NCP_SERVICE_ID, SMS_FROM, SMS_TO(쉼표로 여러 명).
하나라도 없으면 보내지 않고 로그 '[SMS-미설정] 본문'만. 전송 실패는 경고 로그만 — 에이전트를 멈추지 않는다.
모든 전송 결과는 DB sms_log (성공/실패·종류·본문·수신자 수).

setup() 전(테스트·다른 명령)에는 모든 함수가 기록만 하고 보내지 않는다.
DB는 watcher와 같은 연결을 쓴다 (sqlite 쓰기 잠금 충돌 방지). sms_log는 메모리에 모았다가 tick()/fatal()에서 저장·commit
— 대량 재견적 가드가 바퀴를 rollback해도 오류 문자 기록이 사라지지 않게.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import sqlite3
import time
from collections import Counter
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path

from loguru import logger

ROOT = Path(__file__).resolve().parent
SENS_HOST = "https://sens.apigw.ntruss.com"
PREFIX = "[삼화AI]"
LMS_SUBJECT = "삼화AI"
SMS_MAX_BYTES = 80        # EUC-KR 기준. 넘으면 LMS
LMS_MAX_BYTES = 2000
CRED_KEYS = ("NCP_ACCESS_KEY", "NCP_SECRET_KEY", "NCP_SERVICE_ID", "SMS_FROM", "SMS_TO")

# 2번 '확인 필요' 대상 상태 (메시지에도 이 순서로)
CHECK_STATUSES = ("견적확인필요", "보류-미등록", "동명확인", "보류-동명", "발행후수정-확인", "기존건-확인필요",
                  "사람처리-명세표중복확인")
QUOTE_STATUSES = {"견적완료": "자동", "견적완료(사람확인)": "확인", "견적완료(사람수정)": "수정"}
LIMITED_KINDS = {"file", "check"}   # 하루 한도에 드는 종류

DEFAULTS = {
    "enabled": True,
    "file_created": True,
    "check_needed": True,
    "check_batch_min": 10,
    "daily_summary": True,
    "summary_time": "17:30",
    "errors": True,
    "daily_limit": 30,
    "quiet_start": "19:00",
    "quiet_end": "07:30",
    "holidays": [],
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS sms_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, kind TEXT, ok INTEGER, n_to INTEGER, type TEXT,
  body TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS notified(row_id TEXT, status TEXT, at TEXT, PRIMARY KEY(row_id, status));
CREATE TABLE IF NOT EXISTS notify_queue(
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, kind TEXT, ref TEXT, status TEXT, text TEXT);
CREATE TABLE IF NOT EXISTS notify_daily(day TEXT PRIMARY KEY, summary_at TEXT);
CREATE TABLE IF NOT EXISTS status_events(at TEXT, row_id TEXT, status TEXT);
"""

sent: list[str] = []  # 테스트·점검용: 이 프로세스에서 notify()/error()로 들어온 문구


# ---------------------------------------------------------------- 순수 함수
def make_signature(method: str, url_path: str, timestamp: str, access_key: str, secret_key: str) -> str:
    """SENS v2 서명: base64(HMAC-SHA256(secret, "METHOD url_path\\ntimestamp\\naccessKey"))."""
    msg = f"{method} {url_path}\n{timestamp}\n{access_key}"
    return base64.b64encode(hmac.new(secret_key.encode(), msg.encode(), hashlib.sha256).digest()).decode()


def euckr_len(text: str) -> int:
    """EUC-KR 바이트 수 (EUC-KR에 없는 글자는 2바이트로 셈)."""
    n = 0
    for ch in text:
        try:
            n += len(ch.encode("euc-kr"))
        except UnicodeEncodeError:
            n += 2
    return n


def message_type(body: str) -> str:
    return "LMS" if euckr_len(body) > SMS_MAX_BYTES else "SMS"


def clip(body: str, limit: int = LMS_MAX_BYTES) -> str:
    if euckr_len(body) <= limit:
        return body
    while body and euckr_len(body + "…") > limit:
        body = body[:-1]
    return body + "…"


def phone_list(text: str) -> list[str]:
    return [re.sub(r"\D", "", p) for p in re.split(r"[,;\s]+", text or "") if re.sub(r"\D", "", p)]


def with_prefix(body: str) -> str:
    return body if body.startswith(PREFIX) else f"{PREFIX} {body}"


def won(n) -> str:
    return f"{int(n):,}"


def file_line(name: str, statements) -> str:
    """'20261129_0912.xls / 현진기공 800,000 외 1장' (첫 명세표 거래처·합계)."""
    if not statements:
        return name
    s = statements[0]
    first = f"{s.client} {won(s.supply + s.tax)}"
    more = f" 외 {len(statements) - 1}장" if len(statements) > 1 else ""
    return f"{name} / {first}{more}"


def file_message(line: str) -> str:
    return f"{PREFIX} 명세표 파일: {line} → 업로드·인쇄 후 작성자 AI"


def check_parts(items: list[tuple[str, str]]) -> tuple[int, str]:
    """[(상태, 표시)] → (건수, '견적확인필요 2(선기산업 Ø160, 한승) · 보류-미등록 1(ABC정밀)')."""
    groups: dict[str, list[str]] = {}
    for st, label in items:
        groups.setdefault(st, []).append(label)
    order = sorted(groups, key=lambda s: CHECK_STATUSES.index(s) if s in CHECK_STATUSES else 99)
    parts = []
    for st in order:
        labels = list(dict.fromkeys(lb for lb in groups[st] if lb))
        shown = ", ".join(labels[:3]) + (" 외" if len(labels) > 3 else "")
        parts.append(f"{st} {len(groups[st])}" + (f"({shown})" if shown else ""))
    return len(items), " · ".join(parts)


def check_message(items: list[tuple[str, str]]) -> str:
    n, parts = check_parts(items)
    return f"{PREFIX} 확인 {n}건: {parts} — 시트 상태 칸 확인"


def combined_message(files: list[str], checks: list[tuple[str, str]], webs: list[str] = ()) -> str:
    """조용 시간(·holidays)에 모인 1·2번 → quiet_end 뒤 한 통. webs = web 모드 등록 문구(접두 없이)."""
    out = [f"{PREFIX} 근무 외 시간 알림"]
    if files:
        out.append(f"명세표 파일 {len(files)}개: " + ", ".join(files) + " → 업로드·인쇄 후 작성자 AI")
    for w in webs:
        out.append(w.replace(PREFIX, "").strip())
    if checks:
        n, parts = check_parts(checks)
        out.append(f"확인 {n}건: {parts} — 시트 상태 칸 확인")
    return " / ".join(out)


def summary_text(day: date, st: dict) -> str:
    q = st["quotes"]
    pend = st["pending"]
    pend_txt = f"미처리 확인 {sum(pend.values())}건"
    if pend:
        pend_txt += "(" + "·".join(f"{k} {v}" for k, v in pend.items()) + ")"
    err = f"오류 {st['errors']}" + (f"·경고 {st['warnings']}" if st.get("warnings") else "")
    web = st.get("web")
    web_txt = ""
    if web is not None:  # issue.mode: web
        yellow = "?" if web.get("yellow") is None else web["yellow"]
        web_txt = f" / 자동 등록 {web['ok']}건 / 실패 {web['fail']}건 / 인쇄 대기(노랑) {yellow}건"
    return (f"{PREFIX} {day.month}/{day.day} 요약: 견적 {q['자동'] + q['확인'] + q['수정']}"
            f"(자동 {q['자동']}·확인 {q['확인']}·수정 {q['수정']}) / 명세표 파일 {st['files']}개 {st['sheets']}장"
            f"{web_txt} / {pend_txt} / AI {st['ai_calls']}회 ${st['ai_cost']:.2f} / {err}")


AUTO_FAIL_STATES = ("실패", "불명", "중복 의심", "보류")


def web_stats(con: sqlite3.Connection | None, day: date) -> dict:
    """web 모드 자동 업로드 집계: 성공 명세표 장 수, 실패(실패·불명·중복 의심·보류) 파일 수.
    '사람 업로드'(agent.py outbox archive) 같은 다른 표시는 세지 않는다."""
    out = {"ok": 0, "fail": 0}
    if con is None:
        return out
    try:
        for status, nos in con.execute("SELECT auto_status, statement_nos FROM issue_files WHERE auto_at LIKE ?",
                                       (day.isoformat() + "%",)):
            if status == "성공":
                try:
                    out["ok"] += len(json.loads(nos or "[]")) or 1
                except ValueError:
                    out["ok"] += 1
            elif status in AUTO_FAIL_STATES:
                out["fail"] += 1
    except sqlite3.OperationalError:  # 컬럼 없음 (web 모드 전 DB)
        pass
    return out


def _hm(text) -> dtime:
    if isinstance(text, int):  # yaml이 17:30을 60진수(1050)로 읽은 경우
        return dtime(text // 60, text % 60)
    h, m = str(text).strip().split(":")
    return dtime(int(h), int(m))


def _day(v) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v).strip())
    except ValueError:
        logger.warning("notify.holidays 날짜 형식 아님: {!r} (YYYY-MM-DD)", v)
        return None


def load_creds() -> dict:
    from config.settings import settings

    return {k: getattr(settings, k, "") or "" for k in CRED_KEYS}


def ensure_tables(con: sqlite3.Connection) -> None:
    import dbmigrate
    dbmigrate.before_migration(con, SCHEMA)   # 새 표가 생기면 먼저 백업
    con.executescript(SCHEMA)


# ---------------------------------------------------------------- 발송기
class Notifier:
    def __init__(self, cfg: dict | None, con: sqlite3.Connection | None, creds: dict | None = None,
                 now=datetime.now, post=None, log_dir: Path | None = None, ai_log: Path | None = None):
        self.opts = {**DEFAULTS, **((cfg or {}).get("notify") or {})}
        self.con = con
        self.creds = load_creds() if creds is None else creds
        self.now = now
        self._post = post
        self.log_dir = log_dir or ROOT / "logs"
        self.ai_log = ai_log or self.log_dir / "ai_calls.jsonl"
        self.quiet_start = _hm(self.opts["quiet_start"])
        self.quiet_end = _hm(self.opts["quiet_end"])
        self.summary_at = _hm(self.opts["summary_time"])
        self.holidays = {d for d in map(_day, self.opts.get("holidays") or []) if d}
        self._unsaved: list[tuple] = []   # 아직 DB에 안 쓴 sms_log
        self.web_mode = str(((cfg or {}).get("issue") or {}).get("mode") or "file").lower() == "web"
        self.print_wait_counter = None    # web 모드: 인쇄 대기(노랑) 수를 세는 함수 (agent.py run 이 넣음)
        if con is not None:
            ensure_tables(con)
            con.commit()

    # ------------------------------------------------------------ 설정·시간
    def missing(self) -> list[str]:
        return [k for k in CRED_KEYS if not str(self.creds.get(k) or "").strip()]

    def on(self, key: str) -> bool:
        return bool(self.opts.get("enabled", True)) and bool(self.opts.get(key, True))

    def workday(self, d: date) -> bool:
        """주말 구분 없음 — holidays에 적은 날만 쉬는 날."""
        return d not in self.holidays

    def off_hours(self, dt: datetime) -> bool:
        """조용 시간(또는 holidays에 적은 날) → 1·2번은 모아 둠."""
        if not self.workday(dt.date()):
            return True
        t, qs, qe = dt.time(), self.quiet_start, self.quiet_end
        return (t >= qs or t < qe) if qs > qe else (qs <= t < qe)

    # ------------------------------------------------------------ 전송
    def http_post(self, url, headers, payload):
        if self._post is not None:
            return self._post(url, headers=headers, json=payload, timeout=10)
        import requests

        return requests.post(url, headers=headers, json=payload, timeout=10)

    def sent_today(self) -> int:
        day = self.now().date().isoformat()
        n = sum(1 for r in self._unsaved if r[0].startswith(day) and r[1] in LIMITED_KINDS and r[2])
        if self.con is not None:
            n += self.con.execute(
                f"SELECT COUNT(*) FROM sms_log WHERE ok=1 AND at LIKE ? AND kind IN "
                f"({','.join('?' * len(LIMITED_KINDS))})", (day + "%", *sorted(LIMITED_KINDS))).fetchone()[0]
        return n

    def send(self, kind: str, body: str) -> bool:
        """한 통 보내기. 어떤 실패도 예외로 올리지 않음 (경고 로그 + sms_log)."""
        try:
            return self._send(kind, body)
        except Exception as e:  # noqa: BLE001 — 알림 때문에 에이전트가 멈추면 안 됨
            logger.warning("SMS 처리 오류 ({}): {} / {}", kind, e, body)
            return False

    def _send(self, kind: str, body: str) -> bool:
        body = clip(with_prefix(body.strip()))
        mtype = message_type(body)
        tos = phone_list(self.creds.get("SMS_TO", ""))
        if self.missing():
            logger.info("[SMS-미설정] {}", body)
            self._record(kind, False, len(tos), mtype, body, "미설정: " + ",".join(self.missing()))
            return False
        limit = int(self.opts.get("daily_limit") or 0)
        if kind in LIMITED_KINDS and limit and self.sent_today() >= limit:
            logger.warning("[SMS-한도초과 {}통] {}", limit, body)
            self._record(kind, False, len(tos), mtype, body, f"일일 한도 {limit}통 초과")
            return False
        path = f"/sms/v2/services/{self.creds['NCP_SERVICE_ID'].strip()}/messages"
        ts = str(int(time.time() * 1000))
        access = self.creds["NCP_ACCESS_KEY"].strip()
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "x-ncp-apigw-timestamp": ts,
            "x-ncp-iam-access-key": access,
            "x-ncp-apigw-signature-v2": make_signature("POST", path, ts, access, self.creds["NCP_SECRET_KEY"].strip()),
        }
        payload = {"type": mtype, "contentType": "COMM", "countryCode": "82",
                   "from": re.sub(r"\D", "", self.creds["SMS_FROM"]), "content": body,
                   "messages": [{"to": t} for t in tos]}
        if mtype == "LMS":
            payload["subject"] = LMS_SUBJECT
        try:
            resp = self.http_post(SENS_HOST + path, headers, payload)
            ok = resp.status_code in (200, 202)
            detail = f"{resp.status_code} {(resp.text or '')[:200]}"
        except Exception as e:  # noqa: BLE001
            ok, detail = False, f"{type(e).__name__}: {e}"[:200]
        if ok:
            logger.info("SMS 전송 {} {} {}명: {}", kind, mtype, len(tos), body)
        else:
            logger.warning("SMS 전송 실패 {} ({}): {}", kind, detail, body)
        self._record(kind, ok, len(tos), mtype, body, detail)
        return ok

    def _record(self, kind, ok, n_to, mtype, body, detail) -> None:
        self._unsaved.append((self.now().isoformat(timespec="seconds"), kind, 1 if ok else 0, n_to, mtype, body,
                              detail))

    def save(self) -> None:
        """모아 둔 sms_log 저장 + commit (tick·fatal 끝에서)."""
        if self.con is None:
            self._unsaved.clear()
            return
        try:
            if self._unsaved:
                self.con.executemany("INSERT INTO sms_log(at, kind, ok, n_to, type, body, detail)"
                                     " VALUES(?,?,?,?,?,?,?)", self._unsaved)
            self.con.commit()
            self._unsaved.clear()
        except Exception as e:  # noqa: BLE001
            logger.warning("sms_log 저장 실패: {}", e)

    # ------------------------------------------------------------ 1. 파일 생성
    def file_created(self, name: str, statements) -> None:
        if not self.on("file_created") or self.con is None:
            return
        self.con.execute("INSERT INTO notify_queue(at, kind, ref, status, text) VALUES(?,?,?,?,?)",
                         (self.now().isoformat(timespec="seconds"), "file", name, "", file_line(name, statements)))
        self.tick(summary=False)

    def uploaded(self, text: str) -> None:
        """web 모드 등록 성공 문자(1번 자리) — 접두 포함 완성 문구. 파일 생성 문자와 같은 한도·조용 시간 규칙."""
        if not self.on("file_created") or self.con is None:
            return
        self.con.execute("INSERT INTO notify_queue(at, kind, ref, status, text) VALUES(?,?,?,?,?)",
                         (self.now().isoformat(timespec="seconds"), "web", "", "", text))
        self.tick(summary=False)

    def upload_failed(self, text: str) -> None:
        """web 모드 자동 업로드 실패·보류 — 4번 오류처럼 즉시 (한도·조용 시간 무시). 접두 포함 완성 문구."""
        if self.on("errors"):
            self.send("error", text)

    # ------------------------------------------------------------ 2. 확인 필요
    def status_written(self, row_id: str, status: str, client: str = "", detail: str = "",
                       check: bool = True) -> None:
        """시트 상태 칸에 status를 쓴 직후. client/detail은 시트 행에서 (표시용: '선기산업 Ø160').
        check=False(임가공 '견적' 탭)면 일일 요약용 기록만 — 2번 확인 필요 알림 없음."""
        if self.con is None or not row_id:
            return
        at = self.now().isoformat(timespec="seconds")
        self.con.execute("INSERT INTO status_events(at, row_id, status) VALUES(?,?,?)", (at, row_id, status))
        if not check:
            return
        if status not in CHECK_STATUSES:
            self.con.execute("DELETE FROM notified WHERE row_id=?", (row_id,))
            return
        if self.con.execute("SELECT 1 FROM notified WHERE row_id=? AND status=?", (row_id, status)).fetchone():
            return
        self.con.execute("DELETE FROM notified WHERE row_id=?", (row_id,))
        self.con.execute("INSERT INTO notified(row_id, status, at) VALUES(?,?,?)", (row_id, status, at))
        if self.on("check_needed"):
            self.con.execute("INSERT INTO notify_queue(at, kind, ref, status, text) VALUES(?,?,?,?,?)",
                             (at, "check", row_id, status,
                              " ".join(p for p in (self._client_of(row_id) or client, detail) if p)))

    def _client_of(self, row_id: str) -> str:
        try:
            r = self.con.execute("SELECT client_resolved FROM rows WHERE row_id=?", (row_id,)).fetchone()
        except sqlite3.OperationalError:
            return ""
        return (r[0] or "") if r else ""

    def _current_status(self, row_id: str) -> str | None:
        try:
            r = self.con.execute("SELECT status FROM rows WHERE row_id=?", (row_id,)).fetchone()
        except sqlite3.OperationalError:
            return None
        return r[0] if r else None

    # ------------------------------------------------------------ 주기 처리
    def tick(self, summary: bool = True) -> None:
        """run 루프마다: 큐 내보내기(즉시 파일·10분 묶음·근무 외 이월) + 일일 요약. 실패해도 예외 없음."""
        try:
            self._flush_queue()
            if summary:
                self._maybe_summary()
        except Exception as e:  # noqa: BLE001
            logger.warning("알림 처리 오류: {}", e)
        self.save()

    def _flush_queue(self) -> None:
        if self.con is None:
            return
        now = self.now()
        if self.off_hours(now):
            return
        items = self.con.execute("SELECT id, at, kind, ref, status, text FROM notify_queue ORDER BY id").fetchall()
        if not items:
            return
        stale = [i for i in items if i[2] == "check" and (cur := self._current_status(i[3])) is not None
                 and cur != i[4]]  # 보내기 전에 이미 다른 상태 → 뺌
        if stale:
            self._dequeue(stale)
            items = [i for i in items if i not in stale]
        files = [i for i in items if i[2] == "file"]
        webs = [i for i in items if i[2] == "web"]
        checks = [i for i in items if i[2] == "check"]
        if any(self.off_hours(datetime.fromisoformat(i[1])) for i in items):  # 근무 외에 쌓인 것 → 한 통
            self.send("file" if (files or webs) and not checks else "check",
                      combined_message([i[5] for i in files], [(i[4], i[5]) for i in checks], [i[5] for i in webs]))
            self._dequeue(items)
            return
        for i in files:
            self.send("file", file_message(i[5]))
            self._dequeue([i])
        for i in webs:
            self.send("file", i[5])
            self._dequeue([i])
        if checks:
            oldest = min(datetime.fromisoformat(i[1]) for i in checks)
            if now - oldest >= timedelta(minutes=float(self.opts["check_batch_min"])):
                self.send("check", check_message([(i[4], i[5]) for i in checks]))
                self._dequeue(checks)

    def _dequeue(self, items) -> None:
        self.con.executemany("DELETE FROM notify_queue WHERE id=?", [(i[0],) for i in items])

    # ------------------------------------------------------------ 3. 일일 요약
    def _maybe_summary(self) -> None:
        if not self.on("daily_summary") or self.con is None:
            return
        now = self.now()
        if not self.workday(now.date()) or now.time() < self.summary_at:
            return
        day = now.date().isoformat()
        if self.con.execute("SELECT 1 FROM notify_daily WHERE day=? AND summary_at IS NOT NULL", (day,)).fetchone():
            return
        self.send("summary", self.summary())
        self.con.execute("INSERT OR REPLACE INTO notify_daily(day, summary_at) VALUES(?,?)",
                         (day, now.isoformat(timespec="seconds")))

    def summary(self, day: date | None = None) -> str:
        day = day or self.now().date()
        return summary_text(day, self.stats(day))

    def stats(self, day: date) -> dict:
        iso = day.isoformat()
        st = {"quotes": Counter({"자동": 0, "확인": 0, "수정": 0}), "files": 0, "sheets": 0, "pending": {},
              "ai_calls": 0, "ai_cost": 0.0, "errors": 0, "warnings": 0}
        con = self.con
        if con is not None:
            last: dict[str, str] = {}
            for rid, status in con.execute("SELECT row_id, status FROM status_events WHERE at LIKE ? ORDER BY at, rowid",
                                           (iso + "%",)):
                if status in QUOTE_STATUSES:
                    last[rid] = status
            for status in last.values():
                st["quotes"][QUOTE_STATUSES[status]] += 1
            try:
                n, sheets = con.execute("SELECT COUNT(*), COALESCE(SUM(n_blocks), 0) FROM issue_files"
                                        " WHERE created_at LIKE ?", (iso + "%",)).fetchone()
                st["files"], st["sheets"] = n, sheets
            except sqlite3.OperationalError:
                pass
            try:
                have = {r[1] for r in con.execute("PRAGMA table_info(rows)")}
                alive = " AND deleted_at IS NULL" if "deleted_at" in have else ""
                cnt = dict(con.execute(f"SELECT status, COUNT(*) FROM rows WHERE status IN "
                                       f"({','.join('?' * len(CHECK_STATUSES))}){alive} GROUP BY status",
                                       CHECK_STATUSES).fetchall())
                st["pending"] = {s: cnt[s] for s in CHECK_STATUSES if cnt.get(s)}
            except sqlite3.OperationalError:
                pass
        if self.web_mode:
            st["web"] = web_stats(con, day)
            st["web"]["yellow"] = None
            if self.print_wait_counter is not None:
                try:
                    st["web"]["yellow"] = self.print_wait_counter()
                except Exception as e:  # noqa: BLE001
                    logger.warning("인쇄 대기(노랑) 세기 실패: {}", e)
        st["ai_calls"], st["ai_cost"] = ai_usage(self.ai_log, day)
        st["warnings"], st["errors"] = log_counts(self.log_dir, day)
        return st

    # ------------------------------------------------------------ 4. 오류
    def error(self, msg: str, plain: bool = False) -> None:
        """plain=True면 '오류:' 없이 문구 그대로 (머리 [삼화AI]만 붙음)."""
        if self.on("errors"):
            # 기록은 다음 tick/fatal에서 저장 (지금 commit하면 watcher 바퀴 중간 기록까지 확정되므로)
            self.send("error", msg if plain else f"{PREFIX} 오류: {msg}")

    def fatal(self, reason: str) -> None:
        self.send("error", f"{PREFIX} 오류: 에이전트 종료 — {reason}")
        self.save()


def ai_usage(path: Path, day: date) -> tuple[int, float]:
    """logs/ai_calls.jsonl 운영(source=ops) 그날 호출 수·비용."""
    if not path.exists():
        return 0, 0.0
    iso, n, cost = day.isoformat(), 0, 0.0
    with open(path, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if str(r.get("ts", "")).startswith(iso) and r.get("source", "ops") == "ops":
                n += 1
                cost += float(r.get("cost_usd") or 0)
    return n, cost


LOG_LEVEL_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) [\d:.]+ \| (WARNING|ERROR|CRITICAL)\s*\|")


def log_counts(log_dir: Path, day: date) -> tuple[int, int]:
    """logs/agent*.log에서 그날 (경고, 오류) 줄 수 — 재시작해도 하루치."""
    iso, warn, err = day.isoformat(), 0, 0
    if not log_dir.exists():
        return 0, 0
    for p in log_dir.glob("agent*.log"):
        try:
            if date.fromtimestamp(p.stat().st_mtime) < day:
                continue
            with open(p, encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = LOG_LEVEL_RE.match(line)
                    if m and m.group(1) == iso:
                        if m.group(2) == "WARNING":
                            warn += 1
                        else:
                            err += 1
        except OSError:
            continue
    return warn, err


# ---------------------------------------------------------------- 모듈 단위 API (setup 전에는 기록만)
_inst: Notifier | None = None


def setup(cfg: dict | None, con: sqlite3.Connection | None, **kw) -> Notifier:
    global _inst
    _inst = Notifier(cfg, con, **kw)
    if _inst.missing():
        logger.warning("SMS 알림 미설정 ({} 없음) → 문자 없이 로그 '[SMS-미설정]'만", ", ".join(_inst.missing()))
    return _inst


def reset() -> None:
    global _inst
    _inst = None


def current() -> Notifier | None:
    return _inst


def notify(msg: str) -> None:
    """경고성 알림 (직전 달 탭 감시·당월 탭 갱신 필요 등) — 문자는 보내지 않고 기록만."""
    sent.append(msg)
    logger.debug("알림(문자 대상 아님): {}", msg)


def error(msg: str, plain: bool = False) -> None:
    """4번 오류 — 즉시 문자 (한도·조용 시간 무시). plain=True면 문구 그대로 ('오류:' 없이)."""
    sent.append(msg)
    if _inst is not None:
        _inst.error(msg, plain=plain)
    else:
        logger.debug("오류 알림(notifier 미설정): {}", msg)


def file_created(name: str, statements) -> None:
    if _inst is not None:
        try:
            _inst.file_created(name, statements)
        except Exception as e:  # noqa: BLE001
            logger.warning("파일 생성 알림 실패: {}", e)


def uploaded(text: str) -> None:
    sent.append(text)
    if _inst is not None:
        try:
            _inst.uploaded(text)
        except Exception as e:  # noqa: BLE001
            logger.warning("등록 알림 실패: {}", e)
    else:
        logger.info("등록 알림(notifier 미설정): {}", text)


def upload_failed(text: str) -> None:
    sent.append(text)
    if _inst is not None:
        _inst.upload_failed(text)
    else:
        logger.info("업로드 실패 알림(notifier 미설정): {}", text)


def status_written(row_id: str, status: str, client: str = "", detail: str = "", check: bool = True) -> None:
    if _inst is not None:
        try:
            _inst.status_written(row_id, status, client, detail, check)
        except Exception as e:  # noqa: BLE001
            logger.warning("상태 알림 기록 실패: {}", e)


def tick(summary: bool = True) -> None:
    if _inst is not None:
        _inst.tick(summary)


def _standalone(cfg: dict | None) -> Notifier:
    """setup 전(시작 직후·치명적 종료)에 쓸 임시 Notifier — DB가 안 열려도 문자는 보냄."""
    con = None
    try:
        from config.settings import settings

        con = sqlite3.connect(settings.DB_PATH, timeout=10)
    except Exception:  # noqa: BLE001
        pass
    if cfg is None:
        try:
            import watcher

            cfg = watcher.load_config()
        except Exception:  # noqa: BLE001
            cfg = {}
    return Notifier(cfg, con)


def fatal(reason: str, cfg: dict | None = None) -> None:
    """치명적 예외로 run 종료 — 마지막 문자를 보내고 끝냄. setup 전이면 임시로 만들어서라도 보냄."""
    try:
        (_inst or _standalone(cfg)).fatal(reason[:300])
    except Exception as e:  # noqa: BLE001
        logger.warning("종료 문자 실패: {}", e)


def alert(msg: str, cfg: dict | None = None) -> None:
    """4번 오류 문자 즉시 1통 + 저장 (setup 전에도 — 재시작 반복 감지용)."""
    sent.append(msg)
    try:
        inst = _inst or _standalone(cfg)
        inst.error(msg)
        inst.save()
    except Exception as e:  # noqa: BLE001
        logger.warning("오류 문자 실패: {}", e)


def row_label(row: list[str], cols: dict) -> tuple[str, str]:
    """시트 행 → ('선기산업', 'Ø160') (거래처 칸, 사양의 Ø 구경 또는 파이프 규격)."""
    def cell(name):
        i = cols.get(name)
        return str(row[i - 1]).strip() if i and i - 1 < len(row) and row[i - 1] is not None else ""

    client = re.sub(r"\s+", " ", cell("client"))[:12]
    m = re.search(r"[ØøΦφ∅]\s*\d+(?:\.\d+)?", cell("spec_qty") + " " + cell("main_msg"))
    dia = re.sub(r"\s+", "", m.group(0)).replace("ø", "Ø").replace("Φ", "Ø").replace("φ", "Ø").replace("∅", "Ø") \
        if m else ""
    if not dia and cell("size"):
        dia = cell("size")[:10]
    return client, dia


def format_log(con: sqlite3.Connection, today_only: bool = False, limit: int = 50) -> list[str]:
    ensure_tables(con)
    q = "SELECT at, kind, ok, n_to, type, body, detail FROM sms_log"
    args: tuple = ()
    if today_only:
        q += " WHERE at LIKE ?"
        args = (date.today().isoformat() + "%",)
    rows = con.execute(q + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
    out = [f"{at}  {kind:<7} {'성공' if ok else '실패'} {mtype} {n}명  {body}" + ("" if ok else f"  ({detail})")
           for at, kind, ok, n, mtype, body, detail in reversed(rows)]
    return out or ["sms_log 없음"]
