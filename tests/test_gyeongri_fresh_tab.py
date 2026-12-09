"""경리나라 작업마다 새 탭: 시작 때 경리나라 탭 전부 닫고 새 탭 → login_url, 끝나면 그 탭 닫기(크롬은 둠).
크롬을 새로 띄울 때 로컬 네트워크 권한(프로필 허용 + CDP 권한) 사전 설정."""
import pytest

from gyeongri import web as gw

MAIN = "https://ai.serp.co.kr/wserp_0001_01.act"
LOGIN = "https://ai.serp.co.kr/wserp_0002_01.act"


class Page:
    def __init__(self, url="about:blank", crashed=False):
        self.url = url
        self.closed = False
        self.gotos = []
        if crashed:
            self._gy_crashed = True

    def is_closed(self):
        return self.closed

    def close(self):
        self.closed = True

    def on(self, *a):
        pass

    def goto(self, url, timeout=None):
        self.gotos.append(url)
        self.url = url


class Context:
    def __init__(self, pages=()):
        self.all = list(pages)

    @property
    def pages(self):
        return [p for p in self.all if not p.closed]

    def new_page(self):
        p = Page()
        self.all.append(p)
        return p

    def set_default_timeout(self, ms):
        pass

    set_default_navigation_timeout = set_default_timeout

    def on(self, *a):
        pass


@pytest.fixture
def web():
    w = gw.GyeongriWeb(cfg={"main_url": MAIN, "login_url": LOGIN, "menu": {}})
    w._maximize = lambda page=None: None
    w._settle = lambda page=None, ms=0: None
    return w


def test_is_gyeongri_url(web):
    assert web.is_gyeongri_url(MAIN) and web.is_gyeongri_url(LOGIN + "?x=1")
    assert web.is_gyeongri_url("https://wls.serp.co.kr:38301/x")        # 같은 serp.co.kr (경리스퀘어·뷰어)
    assert web.is_gyeongri_url("chrome-error://chromewebdata/")          # 크롬 오류 화면
    assert not web.is_gyeongri_url("about:blank")
    assert not web.is_gyeongri_url("https://www.google.com/")
    assert not web.is_gyeongri_url("https://evilserp.co.kr/")
    assert not web.is_gyeongri_url("")


def test_fresh_tab_closes_all_gyeongri_tabs_and_opens_login(web):
    stale = Page(MAIN)                                   # (a) 오래 둔 탭 — 세션 끊긴 화면
    crashed = Page(MAIN, crashed=True)                   # (c) 크래시 탭
    viewer = Page("https://ai.serp.co.kr/oz/viewer")
    other = Page("https://www.google.com/")
    blank = Page()
    web.context = Context([blank, stale, crashed, viewer, other])
    web.page = stale
    assert web.fresh_tab() == 3
    assert stale.closed and crashed.closed and viewer.closed
    assert not other.closed and not blank.closed
    assert web.page not in (stale, crashed, viewer) and web.page.gotos == [LOGIN]


def test_fresh_tab_with_no_tabs(web):
    web.context = Context([])                            # (b) 경리나라 탭 없음
    assert web.fresh_tab() == 0
    assert web.page.gotos == [LOGIN] and web.context.pages == [web.page]


def test_close_task_tabs_keeps_chrome_alive(web):
    web.context = Context([])
    web.fresh_tab()
    task = web.page
    viewer = Page("https://ai.serp.co.kr/oz/viewer")
    web.context.all.append(viewer)
    assert web.close_task_tabs() == 2
    left = web.context.pages
    assert task.closed and viewer.closed
    assert len(left) == 1 and left[0].url == "about:blank"   # 마지막 탭을 닫으면 크롬이 꺼지므로 빈 탭 하나 남김


def test_close_task_tabs_leaves_other_tabs(web):
    other = Page("https://www.google.com/")
    web.context = Context([other])
    web.fresh_tab()
    web.close_task_tabs()
    assert web.context.pages == [other]


def test_detach_closes_task_tab_unless_kept(web):
    web.context = Context([])
    web.fresh_tab()
    task = web.page
    web.detach(keep_tab=True)
    assert not task.closed
    web.context = Context([task])
    web.page = task
    web.detach()
    assert task.closed and web.context is None and web.page is None


class TargetBrowser:
    """CDP 대상 목록: playwright 에 안 보이는 탭(hidden)도 있음."""
    def __init__(self, ctx, hidden):
        self.ctx, self.hidden, self.closed = ctx, list(hidden), []

    def new_browser_cdp_session(self):
        b = self

        class S:
            def send(self, method, params=None):
                if method == "Target.getTargets":
                    infos = [{"type": "page", "targetId": f"pw{i}", "url": p.url} for i, p in enumerate(b.ctx.pages)]
                    infos += [{"type": "page", "targetId": tid, "url": u} for tid, u in b.hidden]
                    infos.append({"type": "browser_ui", "targetId": "ui", "url": "chrome://omnibox-popup.top-chrome/"})
                    return {"targetInfos": infos}
                if method == "Target.closeTarget":
                    tid = params["targetId"]
                    b.closed.append(tid)
                    b.hidden = [h for h in b.hidden if h[0] != tid]
                    return {"success": True}
                raise AssertionError(method)
        return S()


def test_fresh_tab_closes_tab_invisible_to_playwright(web):
    # 2026-11-30 실제: 아침부터 둔 경리나라 탭이 크롬엔 있는데 playwright context.pages 엔 안 보임 (그 탭 하나뿐)
    web.context = Context([])
    web.browser = TargetBrowser(web.context, [("old", MAIN + "?MENU_ID=m1000")])
    assert web.fresh_tab() == 1
    assert web.browser.closed == ["old"] and web.page.gotos == [LOGIN]
    web.close_task_tabs()                         # 끝: 작업 탭 닫고 빈 탭 하나로 크롬 유지
    assert [p.url for p in web.context.pages] == ["about:blank"]


def test_crash_recovery_uses_fresh_tab_procedure(web):
    stale = Page(MAIN, crashed=True)
    other_old = Page(MAIN)
    web.context = Context([stale, other_old])
    web.page = stale
    web.ensure_logged_in = lambda: gw.StepResult(True, "이미 로그인됨")
    res = web.recover_crash("find", "crash 이벤트")
    assert res.ok and stale.closed and other_old.closed and web.page.gotos == [LOGIN]
    assert gw.crash_count() == 1


# ---------------------------------------------------------------- 크롬 새로 띄우기: 로컬 네트워크 권한 사전 설정
class CDP:
    def __init__(self, log):
        self.log = log

    def send(self, method, params=None):
        self.log.append((method, params))
        return {}


class Browser:
    version = "160.0.1.2"

    def __init__(self, ctx, log):
        self.contexts = [ctx]
        self.log = log

    def is_connected(self):
        return True

    def new_browser_cdp_session(self):
        return CDP(self.log)


@pytest.mark.real_gyeongri_open
def test_open_launches_chrome_with_local_network_presets(web, monkeypatch, tmp_path):
    import playwright.sync_api as sapi
    ctx, log, launched = Context([Page()]), [], []
    web.cfg.update(profile_dir=str(tmp_path / "prof"), cdp_port=9999)
    monkeypatch.setattr(gw, "ensure_chrome_policy", lambda urls=gw.LOCAL_NETWORK_URLS: [])
    monkeypatch.setattr(gw, "headless_session", lambda *a, **k: False)
    port = {"open": False}
    monkeypatch.setattr(web, "_port_open", lambda: port["open"])
    monkeypatch.setattr(web, "_chrome_path", lambda: "chrome.exe")

    def popen(args, **kw):
        launched.append(args)
        port["open"] = True
    monkeypatch.setattr(gw.subprocess, "Popen", popen)

    class PW:
        class chromium:
            @staticmethod
            def connect_over_cdp(url, timeout=None):
                return Browser(ctx, log)

        def stop(self):
            pass
    monkeypatch.setattr(sapi, "sync_playwright", lambda: type("S", (), {"start": lambda self: PW()})())
    res = web.open()
    assert res.ok and "크롬 새로 띄움" in res.note and "권한 부여 실패" not in res.note
    assert launched and not any("RendererCodeIntegrity" in a for a in launched[0])
    assert gw.profile_prefs_ok(tmp_path / "prof")                     # 프로필에 경리나라 로컬 네트워크 허용
    perms = [p["permission"]["name"] for m, p in log if m == "Browser.setPermission"]
    assert set(perms) == set(gw.GyeongriWeb.LOCAL_NETWORK_PERMS)       # CDP 권한도 줌
    assert all(p["origin"] == "https://ai.serp.co.kr" for m, p in log if m == "Browser.setPermission")
    assert web.page.gotos == [LOGIN]
