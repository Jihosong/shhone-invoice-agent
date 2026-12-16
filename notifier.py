"""문자 알림 — 네이버클라우드 SENS SMS API v2.

알림 4종 (config/sheets.yaml notify: 에서 켜고 끔·시각):
  1. 파일 생성 (즉시)      issuer/outbox.py가 outbox에 .xls를 만든 직후 → file_created()
  2. 확인 필요 (묶음)      SheetWriter가 시트 상태 칸에 CHECK_STATUSES 중 하나를 쓴 직후 → status_written()
                          당월 탭만 — 임가공 '견적' 탭 행은 사람이 직접 쓰고 결과를 바로 보므로 알리지 않음(check=False).
                          큐에 쌓고, 가장 오래된 건이 check_batch_min(10분) 지나면 한 통으로. 같은 행·같은 상태는
                          한 번만 (DB notified). 다른 상태로 바뀌면 기록을 지워 다시 들어오면 다시 알림.
                          보내기 전 이미 다른 상태로 바뀐 행은 뺌.
  3. 일일 요약             매일(주말 포함) summary_time(17:30) 넘은 첫 tick() 한 번 (DB notify_daily — 재시작해도 한 번)
  5. 재고 경고 (stock.py)  호닝파이프 재고 줄이 최소재고 아래로 처음 내려갈 때 — 1번과 같은 한도·조용 시간 규칙
  4. 오류 (즉시)           당월 탭 중복·없음, 대량 재견적 가드, 시트 읽기 3회 연속 실패, 치명적 예외로 run 종료 → error()/fatal()

제한: 1·2번은 하루 daily_limit(30)통까지 (3·4번·test는 제외). 조용 시간(quiet_start~quiet_end, 기본 19:00~07:30)에는
1·2번을 큐에 두었다가 quiet_end 뒤 첫 tick()에 한 통으로. 주말도 평일과 똑같이 보냄. holidays(기본 빈 목록)에 날짜를
넣은 날만 그날 하루 1·2번을 모아 두고 요약을 건너뜀. 4번은 항상 즉시. notify test는 한도·조용 시간과 무관하게 즉시.

설정(.env): NCP_ACCESS_KEY, NCP_SECRET_KEY, NCP_SERVICE_ID, SMS_FROM, SMS_TO(쉼표로 여러 명).
하나라도 없으면 보내지 않고 로그 '[SMS-미설정] 본문'만. 전송 실패는 경고 로그만 — 에이전트를 멈추지 않는다.
모든 전송 결과는 DB sms_log (성공/실패·종류·본문·수신자 수).

시간 제한: HTTP 연결 5초·응답 15초, 실패(연결·시간 초과·429·5xx)면 1회 재시도. 큐에서 나간 묶음(1·2번)이 실패하면
큐에 남겨 tries+1 — check_batch_min 뒤(또는 그 전에 다른 문자가 나가면 그 문자에 합쳐) 다시, 3회 실패하면 버리고 WARNING.
전송 스레드(run 에서 background=True): 메인 루프는 보낼 문구만 만들어 넘기고 HTTP는 별도 스레드가 한다. 결과(sms_log·
큐 정리)는 다음 tick()에 메인 스레드가 반영 (sqlite 연결은 메인 스레드 전용). 한 통이 60초 넘게 안 끝나면 그 통은 실패로
보고 새 전송 스레드로 갈아탐 — 문자가 느려도 시트 감시는 계속.

setup() 전(테스트·다른 명령)에는 모든 함수가 기록만 하고 보내지 않는다.
DB는 watcher와 같은 연결을 쓴다 (sqlite 쓰기 잠금 충돌 방지). sms_log는 메모리에 모았다가 tick()/fatal()에서 저장·commit
— 대량 재견적 가드가 바퀴를 rollback해도 오류 문자 기록이 사라지지 않게.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import queue as _queue
import re
import sqlite3
import threading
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
                  "사람처리-명세표중복확인", "출고후-명세표확인")
# 상태가 확인 필요가 아니어도 이 안내가 붙으면 확인 필요 문자(즉시) — Y열 품목명 조각 수 ≠ 품목 수 (발행 보류)
CHECK_NOTES = ("품목 수 불일치 — Y열 확인",)
# 상태 칸 끝 에이전트 안내 '[…]' (watcher.split_status와 같은 모양) — 안내가 붙은 확인 필요는 10분 묶음 없이 즉시
_NOTE_RE = re.compile(r"^(.*?\S)\s*\[([^\[\]]*)\]\s*$")


def status_base(text: str) -> tuple[str, str]:
    m = _NOTE_RE.match((text or "").strip())
    return (m.group(1).strip(), m.group(2).strip()) if m else ((text or "").strip(), "")


QUOTE_STATUSES = {"견적완료": "자동", "견적완료(사람확인)": "확인", "견적완료(사람수정)": "수정"}
LIMITED_KINDS = {"file", "check"}   # 하루 한도에 드는 종류 (dispatch 종류 — check_now도 'check'로 보냄)
CHECK_KINDS = ("check", "check_now")   # notify_queue 종류 — check_now = 묶음 없이 즉시
HTTP_TIMEOUT = (5, 15)              # (연결, 응답) 초 — requests
HTTP_TRIES = 2                      # 첫 시도 + 재시도 1회
MAX_TRIES = 3                       # 큐 묶음 전송 시도 최대 횟수 (넘으면 버림)
STUCK_SEC = 60                      # 전송 스레드 한 통이 이만큼 안 끝나면 실패로 보고 새 스레드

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
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, kind TEXT, ref TEXT, status TEXT, text TEXT,
  tries INTEGER DEFAULT 0, retry_at TEXT);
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


def combined_message(files: list[str], checks: list[tuple[str, str]], webs: list[str] = (),
                     header: str = "근무 외 시간 알림") -> str:
    """조용 시간(·holidays)에 모인 1·2번 → quiet_end 뒤 한 통. webs = web 모드 등록 문구(접두 없이).
    전송 실패로 남은 묶음을 다시 보낼 때도 같은 모양 (header '알림(재전송)')."""
    out = [f"{PREFIX} {header}"]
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
        web_txt = f" / 자동 등록 {web['ok']}건 / 실패 {web['fail']}건 / 미업로드 인계 {web.get('handoff', 0)}건"
        web_txt += f" / 인쇄 {web.get('printed', 0)}건 / 인쇄 대기(노랑) {yellow}건 / 봉투 {web.get('envelopes', 0)}장"
    old = st.get("old_pending") or []
    old_txt = ""
    if old:   # 24시간 넘은 명세표발행대기·파일은 있는데 미업로드
        names = list(dict.fromkeys(old))
        old_txt = f" / 오래된 발행대기 {len(old)}건({', '.join(names[:3])}{' 외' if len(names) > 3 else ''})"
    return (f"{PREFIX} {day.month}/{day.day} 요약: 견적 {q['자동'] + q['확인'] + q['수정']}"
            f"(자동 {q['자동']}·확인 {q['확인']}·수정 {q['수정']}) / 명세표 파일 {st['files']}개 {st['sheets']}장"
            f"{web_txt}{old_txt} / {pend_txt} / AI {st['ai_calls']}회 ${st['ai_cost']:.2f} / {err}"
            + "".join(f" / {n}" for n in st.get("notes") or []))


AUTO_FAIL_STATES = ("실패", "불명", "중복 의심", "보류")


def web_stats(con: sqlite3.Connection | None, day: date) -> dict:
    """web 모드 자동 업로드 집계: 성공 명세표 장 수, 실패(실패·불명·중복 의심·보류) 파일 수, 인쇄 확인 장 수.
    '사람 업로드'(agent.py outbox archive) 같은 다른 표시는 세지 않는다."""
    out = {"ok": 0, "fail": 0, "printed": 0, "handoff": 0, "envelopes": 0}
    if con is None:
        return out
    import envelope
    out["envelopes"] = envelope.count_today(con, day)   # 택배 봉투 출력 장 수
    from issuer import handoff
    out["handoff"] = handoff.count_pending(con)   # 지금 드롭박스 미업로드 폴더에 남은 파일 (날짜 무관)
    try:   # 인쇄 확인된 명세표 장 수 (gyeongri print·자동 인쇄)
        out["printed"] = con.execute("SELECT COUNT(*) FROM issue_file_blocks WHERE printed_at LIKE ?",
                                     (day.isoformat() + "%",)).fetchone()[0]
    except sqlite3.OperationalError:
        pass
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


QUEUE_COLUMNS = {"notify_queue": {"tries": "INTEGER DEFAULT 0", "retry_at": "TEXT"}}


def ensure_tables(con: sqlite3.Connection) -> None:
    import dbmigrate
    dbmigrate.before_migration(con, SCHEMA, QUEUE_COLUMNS)   # 새 표·칸이 생기면 먼저 백업
    con.executescript(SCHEMA)
    for table, cols in QUEUE_COLUMNS.items():
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for c, decl in cols.items():
            if c not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {c} {decl}")


def require_tables(con: sqlite3.Connection) -> None:
    """런타임 확인만 — 모자라면 dbmigrate.SchemaNotReady."""
    import dbmigrate
    dbmigrate.require(con, SCHEMA, QUEUE_COLUMNS, "notifier")


# ---------------------------------------------------------------- 발송기
class Notifier:
    def __init__(self, cfg: dict | None, con: sqlite3.Connection | None, creds: dict | None = None,
                 now=datetime.now, post=None, log_dir: Path | None = None, ai_log: Path | None = None,
                 background: bool = False, retry_wait: float = 1.0):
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
        self.retry_wait = retry_wait      # HTTP 재시도 전 쉬는 초
        self.background = background      # True면 HTTP는 전송 스레드에서 (run)
        self._inflight: set[int] = set()  # 전송 스레드에 넘겼고 결과를 아직 못 받은 큐 id
        self._jobs: _queue.Queue | None = None
        self._results: _queue.Queue = _queue.Queue()
        self._worker: threading.Thread | None = None
        self._gen = 0                     # 전송 스레드 세대 (무응답 스레드를 버리면 +1, 늦게 온 결과는 무시)
        self._busy: dict | None = None    # 지금 전송 중인 일 {job, since(monotonic), gen}
        self._lock = threading.Lock()
        self.notes: dict[str, list[str]] = {}   # 날짜(iso) → 일일 요약에 붙일 한 줄 (머리글 변경 등, 같은 글은 한 번)
        if con is not None:
            require_tables(con)   # 마이그레이션은 시작 때 schema.migrate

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
            return self._post(url, headers=headers, json=payload, timeout=HTTP_TIMEOUT)
        import requests

        return requests.post(url, headers=headers, json=payload, timeout=HTTP_TIMEOUT)

    def sent_today(self) -> int:
        day = self.now().date().isoformat()
        n = sum(1 for r in self._unsaved if r[0].startswith(day) and r[1] in LIMITED_KINDS and r[2])
        if self.con is not None:
            n += self.con.execute(
                f"SELECT COUNT(*) FROM sms_log WHERE ok=1 AND at LIKE ? AND kind IN "
                f"({','.join('?' * len(LIMITED_KINDS))})", (day + "%", *sorted(LIMITED_KINDS))).fetchone()[0]
        return n

    def send(self, kind: str, body: str) -> bool:
        """한 통 지금 이 스레드에서 보내기 (최악 약 2×20초). 어떤 실패도 예외로 올리지 않음 (경고 로그 + sms_log)."""
        try:
            job = self._prepare(kind, body)
            if job is None:
                return False
            ok, detail = self._deliver(job)
            self._finish(job, ok, detail)
            return ok
        except Exception as e:  # noqa: BLE001 — 알림 때문에 에이전트가 멈추면 안 됨
            logger.warning("SMS 처리 오류 ({}): {} / {}", kind, e, body)
            return False

    def _prepare(self, kind: str, body: str, ids=()) -> dict | None:
        """보낼 수 있으면 요청 내용(dict). 미설정·한도 초과면 sms_log에 기록하고 None."""
        body = clip(with_prefix(body.strip()))
        mtype = message_type(body)
        tos = phone_list(self.creds.get("SMS_TO", ""))
        if self.missing():
            logger.info("[SMS-미설정] {}", body)
            self._record(kind, False, len(tos), mtype, body, "미설정: " + ",".join(self.missing()))
            return None
        limit = int(self.opts.get("daily_limit") or 0)
        if kind in LIMITED_KINDS and limit and self.sent_today() >= limit:
            logger.warning("[SMS-한도초과 {}통] {}", limit, body)
            self._record(kind, False, len(tos), mtype, body, f"일일 한도 {limit}통 초과")
            return None
        payload = {"type": mtype, "contentType": "COMM", "countryCode": "82",
                   "from": re.sub(r"\D", "", self.creds["SMS_FROM"]), "content": body,
                   "messages": [{"to": t} for t in tos]}
        if mtype == "LMS":
            payload["subject"] = LMS_SUBJECT
        return {"kind": kind, "body": body, "mtype": mtype, "n_to": len(tos), "payload": payload, "ids": list(ids)}

    def _deliver(self, job: dict) -> tuple[bool, str]:
        """HTTP 전송만 (DB·공유 상태 안 만짐 — 전송 스레드에서도 부름). 연결·시간 초과·429·5xx면 1회 재시도."""
        path = f"/sms/v2/services/{self.creds['NCP_SERVICE_ID'].strip()}/messages"
        access = self.creds["NCP_ACCESS_KEY"].strip()
        ok, detail, attempt = False, "", 0
        for attempt in range(HTTP_TRIES):
            if attempt:
                logger.warning("SMS 재시도 {} ({})", job["kind"], detail)
                time.sleep(self.retry_wait)
            ts = str(int(time.time() * 1000))
            headers = {
                "Content-Type": "application/json; charset=utf-8",
                "x-ncp-apigw-timestamp": ts,
                "x-ncp-iam-access-key": access,
                "x-ncp-apigw-signature-v2": make_signature("POST", path, ts, access,
                                                           self.creds["NCP_SECRET_KEY"].strip()),
            }
            try:
                resp = self.http_post(SENS_HOST + path, headers, job["payload"])
                code = resp.status_code
                ok = code in (200, 202)
                detail = f"{code} {(resp.text or '')[:200]}"
                if ok or not (code == 429 or code >= 500):
                    break   # 성공, 또는 4xx(키·형식 오류)는 다시 해도 같음
            except Exception as e:  # noqa: BLE001
                ok, detail = False, f"{type(e).__name__}: {e}"[:200]
        if attempt:
            detail = f"{detail} (시도 {attempt + 1}회)"
        return ok, detail

    def _finish(self, job: dict, ok: bool, detail: str) -> None:
        if ok:
            logger.info("SMS 전송 {} {} {}명: {}", job["kind"], job["mtype"], job["n_to"], job["body"])
        else:
            logger.warning("SMS 전송 실패 {} ({}): {}", job["kind"], detail, job["body"])
        self._record(job["kind"], ok, job["n_to"], job["mtype"], job["body"], detail)

    # ------------------------------------------------------------ 전송 스레드
    def dispatch(self, kind: str, body: str, ids=()) -> None:
        """한 통 내보내기 — background면 전송 스레드에 넘기고 바로 돌아옴, 아니면 지금 보냄.
        ids = 이 문자에 담긴 notify_queue id (성공하면 지우고, 실패하면 tries+1)."""
        try:
            job = self._prepare(kind, body, ids)
        except Exception as e:  # noqa: BLE001
            logger.warning("SMS 처리 오류 ({}): {} / {}", kind, e, body)
            job = None
        if job is None:   # 미설정·한도 초과 — 다시 해도 같으므로 큐에서 뺌 (sms_log에 남음)
            self._settle(ids, True)
            return
        if not self.background:
            try:
                ok, detail = self._deliver(job)
            except Exception as e:  # noqa: BLE001
                ok, detail = False, f"{type(e).__name__}: {e}"[:200]
            self._finish(job, ok, detail)
            self._settle(ids, ok)
            return
        self._inflight.update(job["ids"])
        with self._lock:
            self._ensure_worker()
            self._jobs.put(job)

    def _ensure_worker(self) -> None:
        """(잠금 안에서) 전송 스레드가 없으면 띄움."""
        if self._jobs is None:
            self._jobs = _queue.Queue()
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = threading.Thread(target=self._work, args=(self._jobs, self._gen),
                                        name=f"sms-sender-{self._gen}", daemon=True)
        self._worker.start()

    def _work(self, jobs: _queue.Queue, gen: int) -> None:
        while True:
            job = jobs.get()
            if job is None:
                return
            with self._lock:
                if gen != self._gen:   # 버려진 스레드 — 일은 새 큐로 돌려줌
                    self._jobs.put(job)
                    return
                self._busy = {"job": job, "since": time.monotonic()}
            try:
                ok, detail = self._deliver(job)
            except Exception as e:  # noqa: BLE001
                ok, detail = False, f"{type(e).__name__}: {e}"[:200]
            with self._lock:
                if gen != self._gen:
                    return             # 무응답으로 이미 실패 처리됨 — 늦은 결과는 버림
                self._busy = None
                self._results.put((job, ok, detail))

    def _collect(self) -> None:
        """전송 스레드 결과 반영 (메인 스레드). STUCK_SEC 넘게 안 끝난 한 통은 실패로 보고 새 스레드로 갈아탐."""
        if not self.background:
            return
        with self._lock:
            busy = self._busy
            if busy is not None and time.monotonic() - busy["since"] > STUCK_SEC:
                self._gen += 1
                self._busy = None
                old, self._jobs = self._jobs, _queue.Queue()
                while True:   # 남은 일은 새 큐로
                    try:
                        j = old.get_nowait()
                    except _queue.Empty:
                        break
                    if j is not None:
                        self._jobs.put(j)
                old.put(None)
                self._worker = None
                logger.warning("SMS 전송 스레드 {}초 무응답 → 그 문자는 실패 처리, 새 스레드", STUCK_SEC)
                self._results.put((busy["job"], False, f"전송 {STUCK_SEC}초 무응답"))
            if self._jobs is not None and not self._jobs.empty():
                self._ensure_worker()
        while True:
            try:
                job, ok, detail = self._results.get_nowait()
            except _queue.Empty:
                break
            self._inflight.difference_update(job["ids"])
            self._finish(job, ok, detail)
            self._settle(job["ids"], ok)

    def pending(self) -> int:
        """전송 스레드에 넘겼고 아직 반영 안 된 통 수."""
        n = self._results.qsize() + (self._jobs.qsize() if self._jobs is not None else 0)
        return n + (1 if self._busy is not None else 0)

    def close(self, wait: float = 20.0) -> None:
        """종료 전: 전송 스레드가 비길 최대 wait초 기다렸다가 결과 반영·저장."""
        if self.background:
            end = time.monotonic() + wait
            while self.pending() and time.monotonic() < end:
                self._collect()
                time.sleep(0.05)
            self._collect()
            if self.pending():
                logger.warning("종료: 문자 {}통 전송 못 끝냄 (큐에 남은 것은 다음 실행에 다시)", self.pending())
        self.save()

    def _settle(self, ids, ok: bool) -> None:
        """큐 묶음 결과: 성공 → 지움, 실패 → tries+1·retry_at (MAX_TRIES번째 실패면 버림)."""
        ids = list(ids)
        if not ids or self.con is None:
            return
        if ok:
            self._dequeue([(i,) for i in ids])
            return
        retry_at = (self.now() + timedelta(minutes=float(self.opts["check_batch_min"]))).isoformat(timespec="seconds")
        marks = ",".join("?" * len(ids))
        self.con.execute(f"UPDATE notify_queue SET tries=COALESCE(tries,0)+1, retry_at=? WHERE id IN ({marks})",
                         (retry_at, *ids))
        dead = self.con.execute(f"SELECT id, kind, text FROM notify_queue WHERE id IN ({marks}) AND tries>=?",
                                (*ids, MAX_TRIES)).fetchall()
        if dead:
            logger.warning("문자 {}회 전송 실패 → 버림: {}", MAX_TRIES, " / ".join(f"{k}:{t}" for _, k, t in dead))
            self._dequeue(dead)
        if len(dead) < len(ids):
            logger.warning("문자 전송 실패 → 큐에 남김: {} 이후(또는 그 전 다음 문자에 합쳐) 다시", retry_at[11:16])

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

    def stock_alert(self, text: str) -> None:
        """재고 경고 (stock.py — 줄이 최소재고 아래로 처음 내려갈 때). 파일 생성 문자와 같은 한도·조용 시간 규칙."""
        if not self.on("stock_alert") or self.con is None:
            return
        self.con.execute("INSERT INTO notify_queue(at, kind, ref, status, text) VALUES(?,?,?,?,?)",
                         (self.now().isoformat(timespec="seconds"), "stock", "", "", with_prefix(text)))
        self.tick(summary=False)

    def unreg_alert(self, text: str) -> None:
        """보류-미등록 행이 거래처 sync 2회 연속 '신규 0곳' (unreg_sync.py). 파일 생성 문자와 같은 한도·조용 시간 규칙."""
        if not self.on("unreg_alert") or self.con is None:
            return
        self.con.execute("INSERT INTO notify_queue(at, kind, ref, status, text) VALUES(?,?,?,?,?)",
                         (self.now().isoformat(timespec="seconds"), "unreg", "", "", with_prefix(text)))
        self.tick(summary=False)

    def cert_alert(self, text: str) -> None:
        """성적서 처리 결과 (cert/watch.py — 스캔 한 파일에 한 통). 파일 생성 문자와 같은 한도·조용 시간 규칙."""
        if not self.on("cert_alert") or self.con is None:
            return
        self.con.execute("INSERT INTO notify_queue(at, kind, ref, status, text) VALUES(?,?,?,?,?)",
                         (self.now().isoformat(timespec="seconds"), "cert", "", "", with_prefix(text)))
        self.tick(summary=False)

    def upload_failed(self, text: str) -> None:
        """web 모드 자동 업로드 실패·보류 — 4번 오류처럼 즉시 (한도·조용 시간 무시). 접두 포함 완성 문구."""
        if self.on("errors"):
            self.dispatch("error", text)

    # ------------------------------------------------------------ 2. 확인 필요
    def status_written(self, row_id: str, status: str, client: str = "", detail: str = "",
                       check: bool = True) -> None:
        """시트 상태 칸에 status를 쓴 직후. client/detail은 시트 행에서 (표시용: '선기산업 Ø160').
        check=False(임가공 '견적' 탭)면 일일 요약용 기록만 — 2번 확인 필요 알림 없음."""
        if self.con is None or not row_id:
            return
        at = self.now().isoformat(timespec="seconds")
        base, note = status_base(status)
        self.con.execute("INSERT INTO status_events(at, row_id, status) VALUES(?,?,?)", (at, row_id, base))
        if not check:
            return
        if base not in CHECK_STATUSES and note not in CHECK_NOTES:
            self.con.execute("DELETE FROM notified WHERE row_id=?", (row_id,))
            return
        got = self.con.execute("SELECT status FROM notified WHERE row_id=?", (row_id,)).fetchone()
        if got:
            old_base, old_note = status_base(got[0])
            # 같은 상태·같은 안내는 다시 안 보냄. 안내만 빠진 같은 상태(다른 쓰기가 안내 없이 덮음)도 이미 알린 것 —
            # 안 그러면 '견적확인필요' ↔ '견적확인필요 [검수완료 — …]'가 오갈 때마다 문자가 감
            if got[0] == status or (old_base == base and (not note or old_note == note)):
                return
        self.con.execute("DELETE FROM notified WHERE row_id=?", (row_id,))
        self.con.execute("INSERT INTO notified(row_id, status, at) VALUES(?,?,?)", (row_id, status, at))
        if self.on("check_needed"):   # 안내 붙은 것('… [검수완료 — 단가 확인 필요]')은 즉시(check_now)
            self.con.execute("INSERT INTO notify_queue(at, kind, ref, status, text) VALUES(?,?,?,?,?)",
                             (at, "check_now" if note else "check", row_id, status,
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
            self._collect()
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
        items = [i for i in self.con.execute("SELECT id, at, kind, ref, status, text, COALESCE(tries,0), retry_at"
                                             " FROM notify_queue ORDER BY id").fetchall()
                 if i[0] not in self._inflight]   # 전송 스레드에 넘긴 것은 결과 올 때까지 그대로
        if not items:
            return
        stale = [i for i in items if i[2] in CHECK_KINDS and (cur := self._current_status(i[3])) is not None
                 and cur != status_base(i[4])[0]]  # 보내기 전에 이미 다른 상태 → 뺌
        if stale:
            self._dequeue(stale)
            items = [i for i in items if i not in stale]
        retry = [i for i in items if i[6] > 0]       # 전송 실패로 남은 것
        fresh = [i for i in items if i[6] == 0]
        if any(self.off_hours(datetime.fromisoformat(i[1])) for i in fresh):  # 근무 외에 쌓인 것 → 한 통
            self._send_group(items, "근무 외 시간 알림")
            return
        out: list[tuple[str, str, list]] = []   # (종류, 본문, 담긴 큐 항목)
        for i in fresh:
            if i[2] == "file":
                out.append(("file", file_message(i[5]), [i]))
            elif i[2] in ("web", "stock", "unreg", "cert"):   # 등록 성공·재고 경고·미등록 거래처·성적서 — 완성 문구 그대로
                out.append(("file", i[5], [i]))
        checks = [i for i in fresh if i[2] in CHECK_KINDS]
        if checks:
            oldest = min(datetime.fromisoformat(i[1]) for i in checks)
            batch = timedelta(minutes=float(self.opts["check_batch_min"]))
            if any(i[2] == "check_now" for i in checks) or now - oldest >= batch:
                out.append(("check", check_message([(i[4], i[5]) for i in checks]), checks))
        due_retry = any(not i[7] or datetime.fromisoformat(i[7]) <= now for i in retry)
        if retry and (due_retry or out):   # 실패분은 다음 묶음에 합쳐 한 통
            self._send_group(retry + [i for _, _, grp in out for i in grp], "알림(재전송)")
            return
        for kind, body, grp in out:
            self.dispatch(kind, body, [i[0] for i in grp])

    def _send_group(self, items, header: str) -> None:
        files = [i for i in items if i[2] == "file"]
        webs = [i for i in items if i[2] in ("web", "stock", "unreg", "cert")]
        checks = [i for i in items if i[2] in CHECK_KINDS]
        self.dispatch("file" if (files or webs) and not checks else "check",
                      combined_message([i[5] for i in files], [(i[4], i[5]) for i in checks], [i[5] for i in webs],
                                       header=header),
                      [i[0] for i in items])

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
        self.dispatch("summary", self.summary())
        self.con.execute("INSERT OR REPLACE INTO notify_daily(day, summary_at) VALUES(?,?)",
                         (day, now.isoformat(timespec="seconds")))

    def summary_note(self, text: str) -> None:
        """오늘 일일 요약 끝에 붙일 한 줄 (같은 글은 하루 한 번). 메모리만 — 재시작하면 watcher가 다시 넣음."""
        notes = self.notes.setdefault(self.now().date().isoformat(), [])
        if text not in notes:
            notes.append(text)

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
        if con is not None:
            try:
                from issuer.outbox import old_pending
                st["old_pending"] = old_pending(con)
            except Exception as e:  # noqa: BLE001
                logger.warning("오래된 발행대기 세기 실패: {}", e)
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
        st["notes"] = list(self.notes.get(iso, []))
        if con is not None:   # 호닝파이프 재고 경고 중인 줄 (stock.py)
            import stock
            line = stock.summary_line(con)
            if line:
                st["notes"].append(line)
        try:   # 경리나라 크롬 탭 크래시 (gyeongri/web.py — 파일에 날짜별, 다른 프로세스 것도)
            from gyeongri.web import crash_count
            n = crash_count(day)
            if n:
                st["notes"].append(f"크롬 탭 크래시 {n}회")
        except Exception as e:  # noqa: BLE001
            logger.warning("크롬 탭 크래시 횟수 읽기 실패: {}", e)
        return st

    # ------------------------------------------------------------ 4. 오류
    def error(self, msg: str, plain: bool = False) -> None:
        """plain=True면 '오류:' 없이 문구 그대로 (머리 [삼화AI]만 붙음)."""
        if self.on("errors"):
            # 기록은 다음 tick/fatal에서 저장 (지금 commit하면 watcher 바퀴 중간 기록까지 확정되므로)
            self.dispatch("error", msg if plain else f"{PREFIX} 오류: {msg}")

    def fatal(self, reason: str) -> None:
        self.close(wait=10)   # 전송 스레드에 남은 것 먼저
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


def summary_note(text: str) -> None:
    """일일 요약에 한 줄 (예: "머리글 변경됨: K열 '거래명세표 출력'") — 문자 따로 없음. setup() 전엔 기록만."""
    if _inst is not None:
        _inst.summary_note(text)
    else:
        logger.debug("요약 메모(설정 전): {}", text)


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


def stock_alert(text: str) -> None:
    """재고 경고 문자 (조용 시간·일일 한도 규칙). setup() 전엔 기록만."""
    sent.append(text)
    if _inst is not None:
        try:
            _inst.stock_alert(text)
        except Exception as e:  # noqa: BLE001
            logger.warning("재고 경고 알림 실패: {}", e)
    else:
        logger.info("재고 경고(notifier 미설정): {}", text)


def unreg_alert(text: str) -> None:
    """보류-미등록 거래처 문자 (조용 시간·일일 한도 규칙). setup() 전엔 기록만."""
    sent.append(text)
    if _inst is not None:
        try:
            _inst.unreg_alert(text)
        except Exception as e:  # noqa: BLE001
            logger.warning("미등록 거래처 알림 실패: {}", e)
    else:
        logger.info("미등록 거래처 알림(notifier 미설정): {}", text)


def cert_alert(text: str) -> None:
    """성적서 처리 결과 문자 (조용 시간·일일 한도 규칙). setup() 전엔 기록만."""
    sent.append(text)
    if _inst is not None:
        try:
            _inst.cert_alert(text)
        except Exception as e:  # noqa: BLE001
            logger.warning("성적서 알림 실패: {}", e)
    else:
        logger.info("성적서 알림(notifier 미설정): {}", text)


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


def close(wait: float = 20.0) -> None:
    """run 끝: 전송 스레드 비우고 저장."""
    if _inst is not None:
        try:
            _inst.close(wait)
        except Exception as e:  # noqa: BLE001
            logger.warning("문자 전송 스레드 정리 실패: {}", e)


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


_daily_sent: dict[str, str] = {}


def daily_alert(text: str, cfg: dict | None = None) -> bool:
    """오류성 문자 text(접두 포함 완성 문구)를 하루 1회만 즉시 (sms_log에 오늘 같은 본문이 있으면 안 보냄). 보냈으면 True."""
    sent.append(text)
    today = date.today().isoformat()
    if _daily_sent.get(text) == today:   # 이 프로세스에서 오늘 이미 (sms_log 저장 전이어도)
        return False
    try:
        inst = _inst or _standalone(cfg)
        if inst.con is not None:
            require_tables(inst.con)
            if inst.con.execute("SELECT 1 FROM sms_log WHERE at LIKE ? AND body=? AND ok=1",
                                (date.today().isoformat() + "%", text)).fetchone():
                logger.info("오늘 이미 보낸 문자 — 생략: {}", text)
                return False
        _daily_sent[text] = today
        inst.error(text, plain=True)
        if inst is not _inst:
            inst.close(wait=15)
        inst.save()
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("문자 실패: {}", e)
        return False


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
    require_tables(con)
    q = "SELECT at, kind, ok, n_to, type, body, detail FROM sms_log"
    args: tuple = ()
    if today_only:
        q += " WHERE at LIKE ?"
        args = (date.today().isoformat() + "%",)
    rows = con.execute(q + " ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
    out = [f"{at}  {kind:<7} {'성공' if ok else '실패'} {mtype} {n}명  {body}" + ("" if ok else f"  ({detail})")
           for at, kind, ok, n, mtype, body, detail in reversed(rows)]
    return out or ["sms_log 없음"]
