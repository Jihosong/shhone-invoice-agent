"""경리나라 크롬 탭 크래시('앗, 이런!' STATUS_ACCESS_VIOLATION) 감지·새 탭 복구·집계 — 크래시 화면 mock."""
from datetime import date, datetime

import pytest

from gyeongri import web as gw

CRASH_SCREEN = ("앗, 이런!\n이 웹페이지를 표시하는 도중 문제가 발생했습니다.\n"
                "오류 코드: STATUS_ACCESS_VIOLATION\n새로고침\n자세히 알아보기")
MAIN_SCREEN = "매출거래명세표\n거래처\n조회\n" + "\n".join(f"명세표 {i}" for i in range(80))


class FakePage:
    def __init__(self, text=MAIN_SCREEN, error=None, url="https://x/main"):
        self.text, self.error, self.url = text, error, url
        self.closed = False
        self.gotos = []
        self.handlers = {}

    def evaluate(self, js, *a):
        if self.error is not None:
            raise self.error
        return self.text

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True

    def on(self, ev, fn):
        self.handlers[ev] = fn

    def goto(self, url, timeout=None):
        self.gotos.append(url)
        self.url = url


class FakeContext:
    """new_page 는 queue 에서 차례로 (없으면 about:blank). pages = 열린 탭 (existing + 만든 것 + 지금 작업 탭)."""
    web = None   # fixture 가 묶음 — 테스트가 web.page 로 넣은 탭도 열린 탭으로 침

    def __init__(self, queue=(), existing=()):
        self.queue = list(queue)
        self.existing = list(existing)
        self.made = []

    def new_page(self):
        p = self.queue.pop(0) if self.queue else FakePage(url="about:blank")
        self.made.append(p)
        return p

    @property
    def pages(self):
        cur = [self.web.page] if self.web is not None and self.web.page is not None else []
        out = []
        for p in self.existing + cur + self.made:
            if not p.closed and p not in out:
                out.append(p)
        return out


@pytest.fixture
def web():
    w = gw.GyeongriWeb(cfg={"main_url": "https://x/main", "login_url": "https://x/login", "menu": {}})
    w.context = FakeContext([])
    FakeContext.web = w
    w._maximize = lambda page=None: None
    w._settle = lambda page=None, ms=0: None
    w.logins = []
    w.ensure_logged_in = lambda: (w.logins.append(w.page), gw.StepResult(True, "로그인 완료"))[1]
    return w


@pytest.fixture
def alerts(monkeypatch):
    import notifier
    got = []
    monkeypatch.setattr(notifier, "daily_alert", lambda text, cfg=None: got.append(text) or True)
    return got


# ---------------------------------------------------------------- 판별
def test_crash_text():
    assert gw.is_crash_text(CRASH_SCREEN)
    assert gw.is_crash_text("오류 코드: RESULT_CODE_HUNG")                    # 짧은 크롬 오류 화면
    assert gw.is_crash_text("Aw, Snap! Error code: STATUS_BREAKPOINT")
    assert not gw.is_crash_text(MAIN_SCREEN)
    assert not gw.is_crash_text(MAIN_SCREEN + "\n처리 중 문제가 있습니다 (오류 코드: 1001)")   # 긴 경리나라 화면 안내문
    assert not gw.is_crash_text("")


def test_crash_error():
    assert gw.is_crash_error(Exception("Page.evaluate: Target crashed"))
    assert gw.is_crash_error(Exception("Target page, context or browser has been closed"))
    assert gw.is_crash_error(gw.TabCrashed("login"))
    assert not gw.is_crash_error(Exception("Timeout 5000ms exceeded"))
    assert not gw.is_crash_error(None)


def test_crash_reason_sources(web, monkeypatch):
    monkeypatch.setattr(gw.time, "sleep", lambda s: None)
    web.page = FakePage()
    assert web.crash_reason() == ""
    web.page = FakePage(CRASH_SCREEN)
    assert web.crash_reason().startswith("크롬 오류 화면: 앗, 이런!")
    web.page = FakePage(error=Exception("Target crashed"))
    assert web.crash_reason().startswith("page.evaluate 실패")
    p = FakePage()
    p._gy_crashed = True
    web.page = p
    assert web.crash_reason() == "crash 이벤트"
    p = FakePage()
    p.closed = True
    web.page = p
    assert web.crash_reason() == "탭 닫힘"


def test_crash_reason_navigation_is_not_crash(web, monkeypatch):
    monkeypatch.setattr(gw.time, "sleep", lambda s: None)
    p = FakePage()
    errors = [Exception("Execution context was destroyed, most likely because of a navigation")]

    def ev(js, *a):
        if errors:
            raise errors.pop()
        return MAIN_SCREEN
    p.evaluate = ev
    web.page = p
    assert web.crash_reason() == ""


def test_crash_event_marks_page(web):
    p = FakePage()
    web._watch_page(p)
    p.handlers["crash"](p)
    assert p._gy_crashed and web.crash_reason(p) == "crash 이벤트"


# ---------------------------------------------------------------- 복구: 새 탭 → login_url → 로그인 → 같은 단계 1회 재시도
def test_guard_recovers_with_new_tab_and_retries_once(web):
    dead = FakePage()
    web.page = dead
    fresh = FakePage(url="about:blank")
    web.context = FakeContext([fresh])
    calls = []

    def step():
        calls.append(web.page)
        if len(calls) == 1:
            dead.text = CRASH_SCREEN   # 단계 도중 탭이 죽음
            return gw.StepResult(False, "목록 화면의 날짜 칸이 안 보임")
        return [{"no": "1"}]
    assert web.guard("find", step) == [{"no": "1"}]
    assert calls == [dead, fresh] and dead.closed
    assert fresh.gotos == ["https://x/login"] and web.logins == [fresh] and web.page is fresh
    assert gw.crash_count() == 1


def test_guard_checks_before_step(web):
    dead = FakePage(CRASH_SCREEN)
    fresh = FakePage()
    web.page, web.context = dead, FakeContext([fresh])
    seen = []
    assert web.guard("set_color", lambda: seen.append(web.page) or []) == []
    assert seen == [fresh] and dead.closed and gw.crash_count() == 1


def test_guard_crash_exception_recovers(web):
    web.page, web.context = FakePage(), FakeContext([FakePage()])
    n = []

    def step():
        n.append(1)
        if len(n) == 1:
            raise RuntimeError("Locator.click: Target crashed")
        return gw.StepResult(True, "화면에 2줄 읽힘")
    assert web.guard("upload", step).ok and len(n) == 2 and gw.crash_count() == 1


def test_guard_non_crash_failure_untouched(web):
    web.page = FakePage()
    res = web.guard("find", lambda: gw.StepResult(False, "메뉴 못 찾음"))
    assert not res.ok and res.note == "메뉴 못 찾음" and web.context.made == [] and gw.crash_count() == 0
    with pytest.raises(ValueError):
        web.guard("find", lambda: (_ for _ in ()).throw(ValueError("버그")))


def test_guard_second_crash_gives_crash_failure(web):
    web.page = FakePage(CRASH_SCREEN)
    web.context = FakeContext([FakePage(CRASH_SCREEN), FakePage(CRASH_SCREEN)])
    res = web.guard("find", lambda: gw.StepResult(False, "x"))
    # 시작 전 크래시 → 복구(1), 실패 뒤 다시 크래시 → 복구(2), 재시도도 크래시 → 기록(3) 후 실패
    assert not res.ok and res.data == {"step": "find", "crash": True}
    assert gw.crash_count() == 3


def test_guard_recovery_login_fails(web):
    web.page, web.context = FakePage(CRASH_SCREEN), FakeContext([FakePage()])
    web.ensure_logged_in = lambda: gw.StepResult(False, "2회 시도 실패")
    res = web.guard("login", lambda: gw.StepResult(True, "x"))
    assert not res.ok and res.data["crash"] and "복구 실패: 2회 시도 실패" in res.note


def test_nested_guard_retries_only_outer(web):
    web.page, web.context = FakePage(), FakeContext([FakePage()])
    inner = []

    def outer():
        return web.guard("find", lambda: inner.append(1) or gw.StepResult(len(inner) > 1, "x"))
    web.page.text = MAIN_SCREEN
    orig = web.crash_reason
    web.crash_reason = lambda page=None: "crash 이벤트" if len(inner) == 1 else ""
    assert web.guard("set_color", outer).ok and len(inner) == 2
    web.crash_reason = orig


def test_begin_step_recovers_crashed_tab(web):
    dead, fresh = FakePage(CRASH_SCREEN), FakePage()
    web.page, web.context = dead, FakeContext([fresh])
    with web.limit(180):
        web.begin_step("login")
    assert web.page is fresh and dead.closed and gw.crash_count() == 1


def test_wait_for_raises_on_crashed_tab(web):
    p = FakePage()
    p._gy_crashed = True
    web.page = p
    with pytest.raises(gw.TabCrashed):
        web.wait_for(lambda: 1 / 0, timeout=5)


def test_upload_crash_before_save_is_retryable_failure(web):
    from issuer import web_mode

    def boom(path, dry_run=False, known_nos=()):
        web._step = "compare"
        raise gw.TabCrashed("compare")
    web._upload_file = boom
    res = web.upload_file("x.xls")
    assert res["status"] == "실패" and res["step"] == "crash" and web_mode.pre_save_failure(res)
    assert web_mode.step_label("crash") == "크롬 탭 크래시" and gw.crash_count() == 1


def test_upload_crash_after_save_is_unknown(web):
    def boom(path, dry_run=False, known_nos=()):
        web._saved = True
        raise RuntimeError("Target crashed")
    web._upload_file = boom
    res = web.upload_file("x.xls")
    assert res["status"] == "불명" and "저장은 누름" in res["note"]


def test_upload_other_exception_propagates(web):
    web._upload_file = lambda path, dry_run=False, known_nos=(): (_ for _ in ()).throw(KeyError("x"))
    with pytest.raises(KeyError):
        web.upload_file("x.xls")


# ---------------------------------------------------------------- 집계·문자
def test_record_crash_counts_per_day_and_alerts_over_three(alerts, tmp_path):
    path = tmp_path / "c.json"
    d = date(2026, 11, 30)
    assert [gw.record_crash("find", "x", path=path, today=d) for _ in range(3)] == [1, 2, 3]
    assert alerts == []
    assert gw.record_crash("find", "x", path=path, today=d) == 4
    assert alerts == [gw.CRASH_ALERT] == ["[삼화AI] 크롬 탭 크래시 잦음 — 크롬 업데이트·경리스퀘어 확인"]
    assert gw.record_crash("find", "x", path=path, today=date(2026, 12, 1)) == 1
    assert gw.crash_count(d, path) == 4 and gw.crash_count(date(2026, 12, 1), path) == 1
    gw.record_crash("find", "x", path=path, today=date(2026, 12, 20))   # 14일 지난 날은 지움
    assert gw.crash_count(d, path) == 0


def test_daily_summary_has_crash_count(tmp_path):
    import sqlite3

    import notifier
    import schema
    con = sqlite3.connect(":memory:")
    schema.migrate(con)
    n = notifier.Notifier({"notify": {}}, con, creds={}, now=lambda: datetime(2026, 11, 30, 18, 0), log_dir=tmp_path)
    assert "크롬 탭 크래시" not in n.summary()
    gw.record_crash("find", "x", today=date(2026, 11, 30))
    gw.record_crash("login", "x", today=date(2026, 11, 30))
    assert n.summary().endswith(" / 크롬 탭 크래시 2회")


# ---------------------------------------------------------------- 크롬 버전
def test_chrome_outdated():
    today = date(2026, 11, 30)   # 142 + 398일//28 = 156 예상 → 154 미만이면 오래됨
    assert gw.chrome_major("142.0.7444.60") == 142 and gw.chrome_major("") is None
    assert gw.chrome_outdated("142.0.7444.60", today) == 154
    assert gw.chrome_outdated("155.0.1.2", today) is None
    assert gw.chrome_outdated("150.0.1.2", today, min_major=148) is None
    assert gw.chrome_outdated("?", today) is None


def test_no_renderer_code_integrity_flag():
    import inspect
    assert "RendererCodeIntegrity" not in inspect.getsource(gw.GyeongriWeb._launch_chrome)
