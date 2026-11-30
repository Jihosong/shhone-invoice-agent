"""멈춤 방지: 외부 호출 시간 제한(Claude 45초·재시도 2, Sheets 30초, 경리나라 단계 90초·업로드 3분),
AI 3회 연속 실패 표시, 무응답 감시견(4분 → 스택·문자·종료 코드 1), status '마지막 바퀴 완료', agent.py ai test."""
import socket
import subprocess
import sys
import textwrap
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import anthropic
import httpx2
import pytest
from loguru import logger

import aitest
import hangwatch
import ops
import pricer
import pricer_ai
from gyeongri import web as gweb
from pricer_job import Quote
from tests.test_human_quote_status import CALIBER_E
from tests.test_issuer_web_mode import FakeUploader, _clean, auto, go  # noqa: F401  (_clean: autouse fixture)
from tests import test_issuer as ti
from tests.test_pricer_ai import FakeWriter, sheet_row
from tests.test_sheet_lines import env as _env  # noqa: F401  (fixture 재사용)
from tests.test_sheet_lines import row_snap
from watcher import ST_PENDING

ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------- 공통: 연결은 받고 응답은 안 하는 서버
@pytest.fixture
def silent_server():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    conns = []
    stop = threading.Event()

    def accept():
        srv.settimeout(0.1)
        while not stop.is_set():
            try:
                conns.append(srv.accept()[0])   # 받기만 하고 아무 답도 안 함
            except OSError:
                continue

    t = threading.Thread(target=accept, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.getsockname()[1]}"
    stop.set()
    t.join(1)
    for c in conns:
        c.close()
    srv.close()


@pytest.fixture
def logs():
    out = []
    hid = logger.add(lambda m: out.append(m.record), level="DEBUG")
    yield out
    logger.remove(hid)


def msgs(logs, level=None):
    return [r["message"] for r in logs if level is None or r["level"].name == level]


# ================================================================= 1. Claude 시간 제한
def test_client_timeout_and_retries():
    c = pricer_ai.make_client(api_key="sk-test")
    assert (c.timeout, c.max_retries) == (45.0, 2) == (pricer_ai.API_TIMEOUT, pricer_ai.API_RETRIES)
    assert pricer_ai.AiPricer(client=None, rules="r", daily_limit=None).client.timeout == 45.0


def test_silent_api_times_out(silent_server, tmp_path):
    client = anthropic.Anthropic(api_key="sk-test", base_url=silent_server, timeout=0.5, max_retries=0)
    ai = pricer_ai.AiPricer(client=client, rules="r", daily_limit=None, log_path=tmp_path / "calls.jsonl")
    t0 = time.monotonic()
    with pytest.raises(pricer_ai.AiError, match="시간 초과") as ei:
        ai._call("ping", "태그", "가사", pricer_ai.parse_answer)
    assert time.monotonic() - t0 < 5
    assert ei.value.transient
    assert '"error": "timeout' in (tmp_path / "calls.jsonl").read_text(encoding="utf-8")


def _status_error(code):
    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return anthropic.APIStatusError("x", response=httpx2.Response(code, request=req), body=None)


class RaisingMessages:
    def __init__(self, exc):
        self.exc = exc

    def create(self, **kw):
        raise self.exc


@pytest.mark.parametrize("exc, transient", [
    (_status_error(529), True), (_status_error(500), True), (_status_error(429), True),
    (_status_error(400), False), (_status_error(401), False),
    (anthropic.APIConnectionError(request=httpx2.Request("POST", "https://x")), True),
])
def test_error_transient_classification(tmp_path, exc, transient):
    client = type("C", (), {"messages": RaisingMessages(exc)})()
    ai = pricer_ai.AiPricer(client=client, rules="r", daily_limit=None, log_path=tmp_path / "c.jsonl")
    with pytest.raises(pricer_ai.AiError) as ei:
        ai._call("ping", "t", "c", pricer_ai.parse_answer)
    assert ei.value.transient is transient


# ---------------------------------------------------------------- pricer: 건너뜀 → 3회 → 표시 → 계속 시도
class FlakyAi:
    """fail 횟수만큼 AI 일시 장애, 그다음 성공."""

    def __init__(self, fail):
        self.fail, self.calls = fail, 0

    def quote(self, inp, index, cutoff, hint="", tag="", max_conf=None, **kw):
        self.calls += 1
        if self.calls <= self.fail:
            raise pricer_ai.AiError("AI 응답 시간 초과", transient=True)
        return Quote("AI-유사품", 20000, "low", "이력 없음")


@pytest.fixture
def env(_env):
    p, scfg, con = _env
    return p, scfg, con


def cycle(p, scfg, row, status):
    p._ai_down = None   # run_once가 바퀴마다 하는 것
    p.process_job("imgagong", scfg, row_snap((5, "R1", row, status)))
    return FakeWriter.last.writes


def test_ai_timeout_skips_row_then_marks_after_three_then_retries(env, logs):
    p, scfg, con = env
    p._ai = FlakyAi(fail=4)
    row = sheet_row(e=CALIBER_E)
    # 1·2회: 이번 바퀴 건너뜀 — 시트 쓰기 없음, 상태 그대로, WARNING
    for n in (1, 2):
        assert cycle(p, scfg, row, "확정") == {}
        assert f"AI 응답 없음 ({n}회 연속)" in msgs(logs, "WARNING")[-1]
    assert con.execute("SELECT COUNT(*) FROM job_quotes").fetchone()[0] == 0
    # 3회: 견적확인필요 + '[AI 응답 없음 — 재시도 중]', 단가 빈칸
    w = cycle(p, scfg, row, "확정")
    assert w[(5, "status")] == pricer.ST_CHECK and w[(5, "unit_price")] == ""
    assert w[(5, "basis")].startswith(pricer.AI_RETRY_TAG)
    assert "3회 연속" in msgs(logs, "WARNING")[-1]
    # 다음 바퀴: 시트에 그 표시가 있는 견적확인필요 행 → 다시 AI (4회째도 실패 → 쓰기 없이 건너뜀)
    marked = sheet_row(e=CALIBER_E, status=pricer.ST_CHECK, price="", basis=w[(5, "basis")])
    assert cycle(p, scfg, marked, pricer.ST_CHECK) == {} and p._ai.calls == 4
    # 5회째 성공 → 보통 견적으로 덮어씀, 연속 실패 수 초기화
    w = cycle(p, scfg, marked, pricer.ST_CHECK)
    assert p._ai.calls == 5
    assert (w[(5, "unit_price")], w[(5, "status")]) == (20000, pricer.ST_CHECK)
    assert w[(5, "basis")].startswith("[가견적-low] AI-유사품") and pricer.AI_RETRY_TAG not in w[(5, "basis")]
    assert p._ai_fails == {}


def test_marked_row_with_human_price_is_human_edit_not_retry(env):
    p, scfg, con = env
    p._ai = FlakyAi(fail=3)
    row = sheet_row(e=CALIBER_E)
    for _ in range(3):
        w = cycle(p, scfg, row, "확정")
    # 사람이 단가를 적음 → AI 다시 안 부르고 견적완료(사람수정)
    marked = sheet_row(e=CALIBER_E, status=pricer.ST_CHECK, price="15000", basis=w[(5, "basis")])
    w = cycle(p, scfg, marked, pricer.ST_CHECK)
    assert w[(5, "status")] == pricer.ST_QUOTED_EDIT and p._ai.calls == 3


def test_non_transient_ai_error_still_check_immediately(env):
    p, scfg, con = env

    class Bad(FlakyAi):
        def quote(self, *a, **kw):
            raise pricer_ai.AiError("AI 응답 JSON 아님")
    p._ai = Bad(0)
    w = cycle(p, scfg, sheet_row(e=CALIBER_E), "확정")
    assert w[(5, "status")] == pricer.ST_CHECK and "AI 응답 JSON 아님" in w[(5, "basis")]


def test_one_outage_per_round_skips_remaining_ai_rows(env, logs):
    """한 바퀴에 일시 장애 한 번 → 나머지 AI 행은 부르지 않음 (행마다 ~140초씩 쌓여 감시견을 넘지 않게)."""
    p, scfg, con = env
    p._ai = FlakyAi(fail=99)
    p._ai_down = None
    p.process_job("imgagong", scfg, row_snap((5, "R1", sheet_row(e=CALIBER_E), "확정"),
                                             (6, "R2", sheet_row(e=CALIBER_E.replace("6.03", "7.03")), "확정")))
    assert p._ai.calls == 1 and FakeWriter.last.writes == {}
    assert p._ai_fails == {"R1": 1}   # 부르지도 않은 R2는 셈 안 함
    assert any("AI건너뜀=2" in m for m in msgs(logs, "INFO"))


# ================================================================= 2. Sheets 시간 제한
def test_sheets_client_timeout(monkeypatch, silent_server):
    import gspread
    import requests
    from google.auth.credentials import AnonymousCredentials

    import watcher

    monkeypatch.setattr(gspread, "service_account", lambda filename: gspread.Client(auth=AnonymousCredentials()))
    gc = watcher.sheets_client("creds.json")
    assert gc.http_client.timeout == watcher.SHEETS_TIMEOUT == 30
    assert gc.http_client.session._refresh_timeout == 30
    gc = watcher.sheets_client("creds.json", timeout=0.5)
    t0 = time.monotonic()
    with pytest.raises(requests.exceptions.ReadTimeout):
        gc.http_client.request("get", silent_server + "/v4/spreadsheets/x")
    assert time.monotonic() - t0 < 5


def test_watcher_read_timeout_skips_sheet_and_counts(monkeypatch):
    """읽기 시간 초과 → 그 시트만 이번 바퀴 건너뜀, 연속 3회째 오류 문자 (기존 규칙 그대로)."""
    import requests

    import notifier
    import watcher

    sent = []
    monkeypatch.setattr(notifier, "error", lambda m: sent.append(m))
    w = watcher.Watcher.__new__(watcher.Watcher)
    w.cfg = {"sheets": {"imgagong": {"label": "임가공"}}}
    w.dry_run = True
    w.con = type("Con", (), {"rollback": lambda s: None, "commit": lambda s: None})()

    def boom(key, scfg):
        raise requests.exceptions.ReadTimeout("read timeout=30")
    w.process_sheet = boom
    for _ in range(3):
        w.run_once()
    assert len(sent) == 1 and "3회 연속 실패: ReadTimeout" in sent[0]


# ================================================================= 3. 경리나라 웹 시간 제한
def web(monkeypatch, step=0.3, total=0.8):
    monkeypatch.setattr(gweb, "STEP_SEC", step)
    monkeypatch.setattr(gweb, "UPLOAD_SEC", total)
    g = gweb.GyeongriWeb(cfg={})
    monkeypatch.setattr(g, "screenshot", lambda name, page=None: "")
    return g


def test_step_limit_raises_in_wait_for(monkeypatch):
    g = web(monkeypatch)
    with g.limit(5):
        g.begin_step("login")
        t0 = time.monotonic()
        with pytest.raises(gweb.StepTimeout) as ei:
            g.wait_for(lambda: False, timeout=10)
    assert 0.25 < time.monotonic() - t0 < 2 and ei.value.step == "login" and "90" not in ei.value.what
    assert g._limit_end is None   # 밖에서는 상한 없음
    assert g.wait_for(lambda: False, timeout=0.2) is None


def test_upload_total_limit_is_failure_timeout(monkeypatch):
    g = web(monkeypatch, step=10, total=0.5)

    def slow(path, dry_run=False, known_nos=()):
        for step in ("open", "login", "duplicate", "upload"):
            g.begin_step(step)
            g.wait_for(lambda: False, timeout=0.2)
        raise AssertionError("상한 안 걸림")
    monkeypatch.setattr(g, "_upload_file", slow)
    t0 = time.monotonic()
    res = g.upload_file("x.xls")
    assert time.monotonic() - t0 < 2
    assert (res["status"], res["step"]) == ("실패", "timeout") and "전체 시간 초과" in res["note"]


def test_upload_timeout_after_save_is_unknown(monkeypatch):
    g = web(monkeypatch, step=0.3, total=5)

    def saved_then_hang(path, dry_run=False, known_nos=()):
        g.begin_step("save")
        g._saved = True
        g.begin_step("verify")
        g.wait_for(lambda: False, timeout=10)
    monkeypatch.setattr(g, "_upload_file", saved_then_hang)
    res = g.upload_file("x.xls")
    assert (res["status"], res["step"]) == ("불명", "timeout") and "verify" in res["note"]


@pytest.mark.parametrize("status, label", [("실패", "시간 초과"), ("불명", "시간 초과 — 결과 불명")])
def test_upload_timeout_backs_off_to_stage_one(tmp_path, status, label):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader(status, "timeout"))
    if status == "실패":   # 저장 전 시간 초과 → 5분 뒤 한 번 더, 그것도 시간 초과면 그때 실패 처리
        from tests.test_issuer_web_mode import _age
        assert auto(rig, path.name)[0] == "재시도 대기"
        _age(rig, path.name, 6)
        rig.cycle()
    assert path.exists() and rig.col("status") == [ST_PENDING]   # 파일·상태 그대로
    assert rig.col("basis")[0].endswith(f"[자동업로드 실패: {label}]")
    assert auto(rig, path.name)[:2] == (status, label)
    import notifier
    from tests.test_issuer_web_mode import HANDOFF
    assert notifier.sent == [f"[삼화AI] 자동 업로드 실패({label}) — 직접 업로드 필요: {path.name}" + HANDOFF]


# ================================================================= 4. 감시견
def test_watchdog_fires_dumps_stacks_alerts_and_exits(tmp_path, logs):
    alerts, exits = [], []
    done = threading.Event()

    def exit_fn(code):
        exits.append(code)
        done.set()
    dog = hangwatch.Watchdog(limit=0.3, poll=0.05, log_dir=tmp_path, alert=alerts.append, exit_fn=exit_fn,
                             backstop=False).start()
    assert done.wait(5)
    dog.stop()
    assert exits == [1] and alerts == [hangwatch.ALERT_MSG] == ["에이전트 4분 무응답 — 재시작"]
    files = list(tmp_path.glob("hang_*.txt"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "[메인]" in text and "test_watchdog_fires_dumps_stacks_alerts_and_exits" in text   # 메인 스레드 멈춘 곳
    assert "watchdog" in text and "=== faulthandler ===" in text
    assert any("무응답" in m for m in msgs(logs, "ERROR"))


def test_watchdog_quiet_while_beating(tmp_path):
    exits = []
    dog = hangwatch.Watchdog(limit=0.3, poll=0.05, log_dir=tmp_path, alert=None, exit_fn=exits.append,
                             backstop=False).start()
    for i in range(10):
        time.sleep(0.1)
        dog.round_done() if i % 2 else dog.progress("업로드")
    dog.stop()
    assert exits == [] and dog.rounds == 5 and not list(tmp_path.glob("hang_*"))


def test_watchdog_writes_heartbeat(tmp_path):
    hb = tmp_path / "hb.json"
    dog = hangwatch.Watchdog(limit=60, alert=None, backstop=False,
                             heartbeat=lambda n: ops.write_heartbeat(n, path=hb))
    dog.round_done()
    dog.round_done()
    assert '"rounds": 2' in hb.read_text(encoding="utf-8")


def _run_child(tmp_path, body, timeout=30):
    script = tmp_path / "child.py"
    script.write_text(textwrap.dedent(f"""
        import sys, time
        sys.path.insert(0, {str(ROOT)!r})
        from pathlib import Path
        import hangwatch
        log_dir = Path({str(tmp_path)!r})
    """) + textwrap.dedent(body), encoding="utf-8")
    return subprocess.run([sys.executable, str(script)], capture_output=True, timeout=timeout, cwd=tmp_path)


def test_watchdog_real_process_exit_code_1(tmp_path):
    r = _run_child(tmp_path, """
        hangwatch.start(limit=0.5, poll=0.1, log_dir=log_dir, alert=None, backstop=False)
        time.sleep(30)   # 멈춤 흉내
    """)
    assert r.returncode == 1
    text = next(tmp_path.glob("hang_*.txt")).read_text(encoding="utf-8")
    assert "time.sleep(30)" in text


def test_backstop_c_level_exit_and_next_start_reports(tmp_path):
    """파이썬 감시 스레드가 못 돌 때(여기선 poll을 길게) faulthandler 비상 정지 → 종료 코드 1 + hang_backstop.txt."""
    r = _run_child(tmp_path, """
        hangwatch.BACKSTOP_EXTRA_SEC = 0.5
        hangwatch.start(limit=0.5, poll=1000, log_dir=log_dir, alert=None, backstop=True)
        time.sleep(30)
    """)
    assert r.returncode == 1
    bs = tmp_path / hangwatch.BACKSTOP_NAME
    assert bs.stat().st_size > 0 and "File" in bs.read_text(encoding="utf-8")
    alerts = []
    dest = hangwatch.check_backstop(tmp_path, alert=alerts.append, now=datetime(2026, 11, 29, 13, 10, 56))
    assert dest.name == "hang_20261129_131056_backstop.txt" and not bs.exists()
    assert alerts and "C 수준" in alerts[0]


def test_backstop_empty_file_removed_on_clean_stop(tmp_path):
    dog = hangwatch.Watchdog(limit=60, log_dir=tmp_path, alert=None).start()
    dog.round_done()
    dog.stop()
    assert not (tmp_path / hangwatch.BACKSTOP_NAME).exists()
    assert hangwatch.check_backstop(tmp_path, alert=None) is None


# ================================================================= 5. status 마지막 바퀴
def test_heartbeat_line(tmp_path):
    hb = tmp_path / "hb.json"
    assert ops.heartbeat_line(123, path=hb) == "마지막 바퀴 완료: 기록 없음"
    t = datetime(2026, 11, 29, 13, 0, 0)
    ops.write_heartbeat(7, path=hb, now=t, pid=123)
    assert ops.heartbeat_line(123, path=hb, now=t + timedelta(seconds=12)) == "마지막 바퀴 완료: 12초 전 (바퀴 7)"
    assert "4분 넘음" in ops.heartbeat_line(123, path=hb, now=t + timedelta(seconds=300))
    assert "지난 실행(PID 123)" in ops.heartbeat_line(999, path=hb, now=t)


def test_ctl_status_prints_heartbeat(monkeypatch, capsys):
    monkeypatch.setattr(ops, "_schtasks", lambda *a: (1, ""))
    monkeypatch.setattr(ops.RunLock, "holder", lambda self: 4242)
    monkeypatch.setattr(ops, "heartbeat_line", lambda pid: f"마지막 바퀴 완료: 3초 전 (pid {pid})")
    ops.ctl_status()
    assert "마지막 바퀴 완료: 3초 전 (pid 4242)" in capsys.readouterr().out


# ================================================================= 6. agent.py ai test
class FakeResp:
    model = "claude-sonnet-5-5"
    stop_reason = "end_turn"
    _request_id = "req_test"
    usage = type("U", (), {"input_tokens": 30, "output_tokens": 2, "cache_creation_input_tokens": 0,
                           "cache_read_input_tokens": 0})()
    content = [type("B", (), {"type": "text", "text": "ok"})()]


@pytest.fixture
def ai_test_env(monkeypatch, tmp_path):
    monkeypatch.setattr(aitest, "tcp_check", lambda host, port=443, timeout=10: "DNS 1ms / TCP 443 연결 5ms")
    monkeypatch.setattr(pricer_ai, "CALL_LOG", tmp_path / "ai_calls.jsonl")
    calls = {}

    def client(exc=None):
        class M:
            def create(self, **kw):
                calls.update(kw)
                if exc:
                    raise exc
                return FakeResp()
        return type("C", (), {"messages": M()})()
    return client, calls, tmp_path / "ai_calls.jsonl"


def test_ai_test_success(monkeypatch, ai_test_env):
    client, calls, log = ai_test_env
    monkeypatch.setattr(pricer_ai, "make_client", lambda **kw: client())
    out = []
    assert aitest.main(out=out.append) == 0
    text = "\n".join(out)
    assert "결과: 성공" in text and "응답 모델 claude-sonnet-5-5" in text and "req_test" in text
    assert calls["model"] == pricer_ai.MODEL and calls["max_tokens"] == 16
    assert '"source": "aitest"' in log.read_text(encoding="utf-8")
    assert "aitest 1" in text   # 오늘 기록 요약


@pytest.mark.parametrize("exc, hint", [
    (_status_error(401), "인증 실패"), (_status_error(429), "요청 한도"), (_status_error(529), "Anthropic 쪽 일시 장애"),
    (anthropic.APITimeoutError(request=httpx2.Request("POST", "https://x")), "시간 초과"),
    (anthropic.APIConnectionError(request=httpx2.Request("POST", "https://x")), "연결 실패"),
])
def test_ai_test_failure_diagnosis(monkeypatch, ai_test_env, exc, hint):
    client, _, log = ai_test_env
    monkeypatch.setattr(pricer_ai, "make_client", lambda **kw: client(exc))
    out = []
    assert aitest.main(out=out.append) == 1
    text = "\n".join(out)
    assert "결과: 실패" in text and f"원인 추정: {hint}" in text
    assert '"error"' in log.read_text(encoding="utf-8")


def test_ai_test_real_silent_server_times_out(monkeypatch, ai_test_env, silent_server):
    _, _, _ = ai_test_env
    monkeypatch.setenv("ANTHROPIC_BASE_URL", silent_server)
    out = []
    t0 = time.monotonic()
    assert aitest.main(timeout=0.5, out=out.append) == 1
    assert time.monotonic() - t0 < 5
    assert any("원인 추정: 시간 초과" in line for line in out)


def test_mask_key_hides_middle():
    k = "sk-ant-api03-" + "x" * 80 + "ABCD"
    assert aitest.mask_key(k) == f"sk-ant-…ABCD ({len(k)}자)" and "x" * 10 not in aitest.mask_key(k)
