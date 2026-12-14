"""경리나라 웹 버전(ai.serp.co.kr) 크롬 자동화 기반.

브라우저: NUC에 설치된 크롬을 전용 프로필(config/sheets.yaml gyeongri.profile_dir, 기본 data/chrome-profile)로
원격 디버깅 포트(gyeongri.cdp_port, 127.0.0.1)를 열어 띄우고 playwright가 CDP로 붙는다. 이렇게 하면
- 프로필(쿠키·로그인)이 그대로 남는 persistent 프로필이고, 사람이 쓰는 크롬 프로필과 섞이지 않는다.
- 파이썬이 끝나도 크롬은 열린 채로 남고, 다음 실행의 open()이 같은 크롬에 다시 붙는다(이미 열려 있으면 재사용).

공개 동작: open() · ensure_logged_in() · close_popups() · goto_excel_upload() · goto_statement_list() · dump(name)
각 동작은 StepResult(ok, note, screenshot)를 돌려준다(예외 대신). 비밀번호는 로그·파일 어디에도 남기지 않는다.

순수 판별 함수(테스트 대상): login_state · close_score · security_skip_score · dialog_action · rank_candidates ·
format_dump · summarize_dump · describe_print_result
"""
from __future__ import annotations

import json
import os
import random
import re
import socket
import subprocess
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from loguru import logger

ROOT = Path(__file__).resolve().parent.parent
SHEETS_YAML = ROOT / "config" / "sheets.yaml"
PROBE_DIR = ROOT / "data" / "probe"
STEP_SEC = 90      # 단계 하나(열기·로그인·중복 확인·파일 넣기·대조·저장·확인·색) 상한, playwright 기본 timeout도 이 값
UPLOAD_SEC = 180   # 업로드 전체(upload_file) 상한 — 넘으면 '실패(시간 초과)' (저장 누른 뒤면 '불명')
LOGIN_FORM_SEC = 40    # 로그인 폼(비번 칸)이 늦게 뜨는 경우 최대 대기
LOGIN_WAIT_SEC = 40    # 로그인 제출 뒤 메인 화면(main_url) 최대 대기
LOGIN_RETRY_GAP = 20   # 로그인 실패 뒤 다시 시도까지 (총 2회)
LOGIN_MAX_SEC = 2 * (30 + 30 + LOGIN_FORM_SEC + 30 + LOGIN_WAIT_SEC) + LOGIN_RETRY_GAP   # 로그인 중 limit() 상한 대신
FAIL_TEXT_LINES = 30   # 실패 때 fail_<시각>.txt 에 남길 보이는 글자 줄 수


def _progress(what: str) -> None:
    """감시견(hangwatch)에 소식 — 로그인 대기·재시도가 길어도 멈춤으로 오인하지 않게. 감시견 없으면 아무것도 안 함."""
    try:
        import hangwatch
        hangwatch.progress(what)
    except Exception:  # noqa: BLE001
        pass


class StepTimeout(Exception):
    """단계·전체 시간 상한 넘음 (GyeongriWeb.limit 안에서만)."""

    def __init__(self, step: str, what: str):
        super().__init__(f"{step} {what}")
        self.step = step
        self.what = what


class TabCrashed(Exception):
    """작업 탭 렌더러가 죽음 (crash 이벤트) — wait_for 가 시간 상한까지 헛돌지 않고 바로 알림."""

    def __init__(self, step: str = ""):
        super().__init__(f"크롬 탭 크래시 ({step or '-'})")
        self.step = step

DEFAULTS = {
    "login_url": "https://ai.serp.co.kr/wserp_0002_01.act",
    "main_url": "https://ai.serp.co.kr/wserp_0001_01.act",
    "profile_dir": "data/chrome-profile",
    "cdp_port": 9333,
    "chrome_path": "",
    "menu": {
        "excel_upload": [["거래처", "매출거래명세표", "거래명세표 등록", "엑셀일괄등록"]],
        "statement_list": [["거래처", "매출거래명세표"]],
        "client_list": [["거래처", "거래처조회"], ["거래처"]],   # '거래처'만 눌러도 거래처조회가 첫 화면
    },
    "print": {
        "path": [["기능버튼", "인쇄", "거래명세표 인쇄", "전체@#layer_print_1"]],
        "row_checkbox": "tr#dataOneRow input[type=checkbox]",
        "viewer_url": "trgm_print.jsp",                 # 새 창 = OZ HTML5 리포트 뷰어
        "save_button": "input.btnSAVEAS",               # 뷰어 툴바 맨 왼쪽 저장(디스크) → OZ '저장' 대화상자
        "save_dialog": ".ui-dialog:visible",            # 파일 형식 select(PDF·XLS·JPG) + 확인 → requestServerExport 다운로드
        "pdf_dir": "data/printed",                      # 받은 PDF 보관: <pdf_dir>/YYYYMM/<번호>_<거래처>_<금액>.pdf
        "queue_wait_sec": 60,                           # 대기열에 들어왔다가 빠지길 기다리는 최대 초
        "statement_printer": "",                        # 명세표 프린터 큐 (비면 윈도우 기본 프린터)
        "envelope_printer": "SHHONE-봉투",              # 택배 봉투 프린터 큐 (envelope.py)
    },
    "list": {
        "row_data": "tr#dataOneRow input#data",
        "row": "tr#dataOneRow",
        "start": "#txtSrcStartDt",
        "end": "#txtSrcEndDt",
        "period_combo": "a.btn_combo",
        "direct": "직접입력",
        "search": "#btnSrc",
        "search_api": "trgm_0000_01_r001",
    },
    "upload": {
        "file_open": "#file_open",
        "file_input": "#ATTFILE",
        "confirm": "#confirmBtn",
        "grid_rows": "#scrollTable tbody tr",
        "clear": "#file_delete",
        "save": "a.btn_style1_b",
    },
    "color": {
        "icon": "a.ico_memo",
        "box": "#memo_bg",
        "option": "#memo_bg li.color_{code}",
        "save": "#memoSetBtn",
        "memo_input": "#memo_update",
        "memo_text": "#memo_text",
    },
    "colors": {},
    "users": {"path": [["기초정보", "사용자관리"]]},
    "pace": [0.4, 1.5],
    # 인쇄용 PDF 오른쪽 위 거래처명 스탬프 (gyeongri/stamp.py) — 사본 <원본명>_인쇄.pdf 를 인쇄, 실패면 원본
    "stamp": {"enabled": True, "font_pt": 22, "right_mm": 7, "top_mm": 10},
}

# 전용 프로필 Preferences 에 넣을 값 (크롬이 꺼져 있을 때만 쓸 수 있음 — 켜져 있으면 크롬이 덮어씀)
# 로컬 네트워크 허용: 로그인 화면이 부르는 로컬 '경리스퀘어'(127.0.0.1) 접근을 사이트 설정으로 영구 허용 — 사람이 풍선에서
# '허용'을 누른 것과 같은 기록(2026-11-30 확인: content_settings.exceptions.loopback_network
# "https://ai.serp.co.kr:443,*" setting 1). CDP Browser.setPermission 은 연결이 끊기면 사라져서, 연결 없는 동안 세션
# 만료로 로그인 화면이 저절로 열리면 풍선이 다시 떴다 (2026-11-29 20:23 실패 원인).
SERP_ORIGIN = "https://ai.serp.co.kr:443,*"
LOCAL_NETWORK_SETTINGS = ("loopback_network", "local_network", "local_network_access")   # 버전별 이름
PROFILE_PREFS = {"credentials_enable_service": False,
                 "profile": {"password_manager_enabled": False,
                             "content_settings": {"exceptions": {"loopback_network": {SERP_ORIGIN: {"setting": 1}}}}}}
# 확인(profile_prefs_ok)에는 안 넣고 같이만 써 두는 값 — 크롬 버전에 따라 없는 이름이면 크롬이 지울 수 있어서
# (확인에 넣으면 매번 '설정 빠짐 → 크롬 재시작'이 될 수 있음)
EXTRA_PREFS = {"profile": {"content_settings": {"exceptions": {
    n: {SERP_ORIGIN: {"setting": 1}, "https://[*.]serp.co.kr:443,*": {"setting": 1}} for n in LOCAL_NETWORK_SETTINGS}}}}


def _merge(dst: dict, src: dict) -> bool:
    changed = False
    for k, v in src.items():
        if isinstance(v, dict):
            if not isinstance(dst.get(k), dict):
                dst[k] = {}
                changed = True
            changed = _merge(dst[k], v) or changed
        elif dst.get(k) != v:
            dst[k] = v
            changed = True
    return changed


def headless_session(env=None, session_id=None) -> bool:
    """SSH 세션(환경 변수 SSH_CONNECTION/SSH_CLIENT) 또는 Windows 세션 0 이면 True."""
    env = os.environ if env is None else env
    if env.get("SSH_CONNECTION") or env.get("SSH_CLIENT"):
        return True
    if session_id is None:
        try:
            import ctypes
            sid = ctypes.c_ulong()
            if ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(sid)):
                session_id = sid.value
        except Exception:  # noqa: BLE001 — 윈도가 아니면 판단 안 함
            session_id = None
    return session_id == 0


def prefs_path(profile_dir) -> Path:
    return Path(profile_dir) / "Default" / "Preferences"


def profile_prefs_ok(profile_dir) -> bool:
    """비밀번호 저장 제안 끄기·로컬 네트워크 허용이 프로필에 들어 있나."""
    try:
        data = json.loads(prefs_path(profile_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    probe = json.loads(json.dumps(data))
    return not _merge(probe, PROFILE_PREFS)


def apply_profile_prefs(profile_dir) -> bool:
    """Preferences 에 PROFILE_PREFS 를 합쳐 씀(다른 값은 그대로). 바꿨으면 True. 크롬이 꺼진 상태에서만 부를 것."""
    path = prefs_path(profile_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except ValueError:
        data = {}
    changed = _merge(data, PROFILE_PREFS)
    changed = _merge(data, EXTRA_PREFS) or changed   # 크롬이 꺼진 때(띄우기 직전)만 불리므로 매번 다시 넣어도 됨
    # 풍선을 여러 번 무시한 기록(3번이면 크롬이 자동 차단) 지움
    auto = (((data.get("profile") or {}).get("content_settings") or {}).get("exceptions") or {}).get(
        "permission_autoblocking_data")
    if isinstance(auto, dict):
        for origin in [o for o in auto if "serp.co.kr" in o]:
            auto.pop(origin, None)
            changed = True
    if not changed:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return True

# 크롬 정책 (HKCU\Software\Policies\Google\Chrome\<이름>\1,2,…) — 로그인 화면이 부르는 로컬 '경리스퀘어'(127.0.0.1)
# 접근을 사이트별로 영구 허용 → 크롬을 다시 띄워도 '이 기기(로컬 네트워크) 접근 허용?' 풍선이 안 뜸.
# 이름이 버전마다 바뀌어 셋 다 넣음: 루프백(127.0.0.1)=LoopbackNetworkAllowedForUrls(146+), 사설망=LocalNetworkAllowedForUrls(146+),
# 옛 이름 LocalNetworkAccessAllowedForUrls(139~145). 크롬은 모르는 이름을 무시한다.
CHROME_POLICY_KEY = r"Software\Policies\Google\Chrome"
LOCAL_NETWORK_POLICIES = ("LoopbackNetworkAllowedForUrls", "LocalNetworkAllowedForUrls",
                          "LocalNetworkAccessAllowedForUrls")
LOCAL_NETWORK_URLS = ("https://ai.serp.co.kr", "https://[*.]serp.co.kr")


def policy_plan(current: dict[str, list[str]], urls=LOCAL_NETWORK_URLS,
                names=LOCAL_NETWORK_POLICIES) -> dict[str, list[str]]:
    """정책 이름별 지금 값 목록 → 더 넣어야 할 값 (빠진 URL만, 다른 값은 그대로 둠). 다 있으면 {}."""
    return {n: [u for u in urls if u not in current.get(n, [])] for n in names
            if any(u not in current.get(n, []) for u in urls)}


def read_chrome_policies(names=LOCAL_NETWORK_POLICIES) -> dict[str, list[str]]:
    """정책 이름별 값 (HKLM + HKCU 합침)."""
    import winreg
    out = {}
    for n in names:
        vals = []
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            vals += [v for v in _reg_values(winreg, hive, CHROME_POLICY_KEY + "\\" + n) if v not in vals]
        out[n] = vals
    return out


def _reg_values(winreg, hive, path: str) -> list[str]:
    vals = []
    try:
        with winreg.OpenKey(hive, path) as k:
            i = 0
            while True:
                try:
                    _, v, _ = winreg.EnumValue(k, i)
                except OSError:
                    break
                vals.append(str(v))
                i += 1
    except OSError:
        pass
    return vals


_policy_warned = False


def warn_policy_once() -> None:
    global _policy_warned
    if not _policy_warned:
        _policy_warned = True
        logger.info("크롬 정책 레지스트리 쓰기 권한 없음(관리자 필요) → 프로필 사이트 허용만 사용. "
                    "정책까지 넣으려면 관리자 PowerShell에서 scripts/chrome_policy.ps1")


def ensure_chrome_policy(urls=LOCAL_NETWORK_URLS) -> list[str]:
    """빠진 로컬 네트워크 허용 정책을 HKCU에 더함 (HKLM·HKCU에 이미 있으면 그대로). → 더한 '이름=URL' 목록.
    Policies 키는 보통 관리자만 쓸 수 있음 → 권한 없으면 안내 한 번만 남기고 [] (프로필 사이트 허용이 기본 해결책).
    크롬은 정책 레지스트리 변경을 실행 중에도 다시 읽는다 (chrome://policy 에서 확인)."""
    try:
        import winreg
    except ImportError:   # 윈도가 아님
        return []
    added = []
    current = read_chrome_policies()
    for name, missing in policy_plan(current, urls).items():
        try:
            key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, CHROME_POLICY_KEY + "\\" + name)
        except PermissionError:   # Policies 키는 관리자만 — 프로필 허용(PROFILE_PREFS)으로 충분, 정책은 선택
            warn_policy_once()
            return added
        with key as k:
            nums = []
            i = 0
            while True:
                try:
                    vn, _, _ = winreg.EnumValue(k, i)
                except OSError:
                    break
                if str(vn).isdigit():
                    nums.append(int(vn))
                i += 1
            nxt = max(nums, default=0) + 1
            for u in missing:
                winreg.SetValueEx(k, str(nxt), 0, winreg.REG_SZ, u)
                nxt += 1
                added.append(f"{name}={u}")
    if added:
        logger.info("크롬 정책(HKCU) 로컬 네트워크 허용 추가: {}", ", ".join(added))
    return added


CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
]


def load_config(path: Path = SHEETS_YAML) -> dict:
    """sheets.yaml gyeongri: 절 + 기본값."""
    data = {}
    if Path(path).exists():
        with open(path, encoding="utf-8") as f:
            data = (yaml.safe_load(f) or {}).get("gyeongri") or {}
    cfg = {**DEFAULTS, **data}
    for k in ("menu", "print", "list", "upload", "color", "users", "stamp"):
        cfg[k] = {**DEFAULTS[k], **(data.get(k) or {})}
    return cfg


# ====================================================================== 순수 판별
def norm(s: str | None) -> str:
    """비교용: 공백 전부 제거 + 소문자."""
    return re.sub(r"\s+", "", s or "").lower()


def _url_key(url: str) -> tuple[str, str]:
    p = urlsplit(url or "")
    return p.netloc.lower(), p.path.rstrip("/").lower()


def login_state(url: str, main_url: str, login_url: str, has_password: bool) -> str:
    """'logged_in'(주소가 main_url — 쿼리 무시 — 이고 비번 칸 없음) / 'login'(비번 칸 보임 또는 login_url) / 'unknown'.
    경리나라는 로그아웃·세션 만료 뒤 로그인 화면을 main_url 주소 그대로 보여 주기도 함(2026-11-30 확인) → 비번 칸이 우선."""
    key = _url_key(url)
    if key[1] and key == _url_key(main_url) and not has_password:
        return "logged_in"
    if has_password or (key[1] and key == _url_key(login_url)):
        return "login"
    return "unknown"


# 팝업 닫기 글자 (공백 무시). 숫자가 클수록 먼저 누른다: '오늘 하루 보지 않기'류가 다시 안 뜨게 하므로 먼저.
_DONT_SHOW = ["오늘하루보지않기", "오늘하루열지않기", "오늘하루그만보기", "오늘은그만보기", "하루동안보지않기",
              "24시간동안보지않기", "다시보지않기", "다시보지않음", "다시열지않기", "7일간보지않기", "일주일간보지않기"]
_CLOSE_EXACT = ["닫기", "창닫기", "close", "x", "×", "✕", "✖", "╳"]


def close_score(text: str = "", aria: str = "", cls: str = "", title: str = "") -> int:
    """팝업 닫기 후보 점수 (0 = 아님). 3 다시 보지 않기류 · 2 '닫기/X' 글자·aria·title · 1 class/id에 close(작은 요소만 호출)."""
    t = norm(text)
    labels = [norm(aria), norm(title)]
    if t and len(t) <= 20 and any(k in t for k in _DONT_SHOW):
        return 3
    if t in _CLOSE_EXACT or any(lb in _CLOSE_EXACT or lb.startswith("닫기") for lb in labels if lb):
        return 2
    if not t or t in ("x", "×"):
        c = norm(cls)
        if re.search(r"(^|[-_ ]|btn|pop|layer|modal)close|close([-_ ]|btn|$)", c) or c == "close":
            return 1
    return 0


_SECURITY = ["보안프로그램", "보안모듈", "키보드보안", "보안솔루션", "보안프로그램설치", "통합설치", "설치안내"]
_SKIP = [("설치하지않고계속", 4), ("설치하지않고진행", 4), ("설치없이계속", 4), ("설치없이진행", 4), ("나중에설치", 3),
         ("다음에설치", 3), ("나중에", 3), ("다음에", 2), ("닫기", 2), ("건너뛰기", 2), ("취소", 1)]


def is_security_text(text: str) -> bool:
    t = norm(text)
    return any(k in t for k in _SECURITY)


def security_skip_score(text: str) -> int:
    """보안프로그램 설치 안내에서 '설치 안 하고 진행'에 해당하는 글자 점수 (0 = 아님). 긴 글자 덩어리는 제외."""
    t = norm(text)
    if not t or len(t) > 15:
        return 0
    for k, sc in _SKIP:
        if k in t:
            return sc
    return 0


def dialog_action(kind: str, message: str) -> str:
    """JS 대화상자: 'accept' / 'dismiss'. alert·beforeunload는 확인. confirm은 기본 취소(설치·삭제 등 막기),
    단 '이미 로그인 중… 기존 접속 끊고 계속?'류만 확인. prompt는 취소."""
    if kind in ("alert", "beforeunload"):
        return "accept"
    if kind == "confirm":
        m = norm(message)
        if "설치" in m or "삭제" in m or "인쇄" in m:
            return "dismiss"
        if "로그인" in m and any(k in m for k in ("중복", "종료", "끊", "계속", "다른", "접속")):
            return "accept"
        if "로그아웃" in m:   # '로그아웃 하시겠습니까?' (시험용 logout)
            return "accept"
    return "dismiss"


# 로그인 뒤 중복 로그인 확인 버튼 (공백 무시 — 버튼 글자가 짧을 때만)
_DUP_LOGIN = ("기존접속종료후로그인", "기존접속종료", "기존접속끊고", "기존사용자로그아웃", "강제로그인", "로그인계속",
              "계속로그인")
# 비밀번호 오류 문구 (alert·화면 글자, 공백 무시)
_PW_ERRORS = ("비밀번호가일치하지", "비밀번호가올바르지", "비밀번호가틀", "비밀번호를잘못", "비밀번호오류",
              "아이디또는비밀번호", "아이디나비밀번호", "로그인정보가일치하지", "로그인정보가올바르지", "비밀번호를다시확인")


def dup_login_score(text: str) -> bool:
    t = norm(text)
    return bool(t) and len(t) <= 20 and any(k in t for k in _DUP_LOGIN)


def is_password_error(text: str) -> bool:
    t = norm(text)
    return any(k in t for k in _PW_ERRORS)


PASSWORD_ALERT = "[삼화AI] 경리나라 로그인 실패 — 비밀번호 확인 필요"


def notifier_password_alert() -> None:
    """비밀번호 오류 문자 — 하루 1회 (notifier.daily_alert)."""
    try:
        import notifier
        notifier.daily_alert(PASSWORD_ALERT)
    except Exception as e:  # noqa: BLE001
        logger.warning("비밀번호 오류 문자 실패: {}", e)


# ---------------------------------------------------------------- 크롬 탭 크래시
# 경리나라 탭 렌더러가 죽는 경우: "앗, 이런! 이 웹페이지를 표시하는 도중 문제가 발생했습니다. 오류 코드: STATUS_ACCESS_VIOLATION".
# 감지: playwright page 'crash' 이벤트 · 본문 글자 · page.evaluate 실패. 복구: 그 탭을 닫고 새 탭 → login_url → 로그인 확인 →
# 같은 단계 1회 재시도(GyeongriWeb.guard). 횟수는 CRASH_LOG(날짜별)에 — 일일 요약 "크롬 탭 크래시 N회", 하루 3회 넘으면 문자 1통.
# (--disable-features=RendererCodeIntegrity 로 크래시를 피하는 방법은 크롬 보안 기능을 끄는 것이라 쓰지 않는다.)
CRASH_LOG = ROOT / "data" / "chrome_crashes.json"
CRASH_ALERT_OVER = 3   # 하루 이 횟수를 넘으면 문자
CRASH_ALERT = "[삼화AI] 크롬 탭 크래시 잦음 — 크롬 업데이트·경리스퀘어 확인"
CRASH_KEEP_DAYS = 14
_CRASH_STATUS = re.compile(r"STATUS_[A-Z0-9_]{3,}")
# playwright 예외 글자 — 렌더러가 죽었거나 탭이 닫혀 더 못 씀
_CRASH_ERRORS = ("target crashed", "page crashed", "target closed", "target page, context or browser has been closed",
                 "page has been closed", "renderer")
# 주소 이동 중 잠깐 생기는 evaluate 실패 — 크래시 아님 (한 번 더 확인)
_NAV_ERRORS = ("execution context was destroyed", "navigat", "cannot find context", "frame was detached")


def is_crash_text(text: str) -> bool:
    """크롬 오류 화면 글자인가: '앗, 이런' · 'STATUS_…' · (짧은 화면의) '오류 코드'.
    '오류 코드'는 경리나라 화면 안내문에도 나올 수 있어 크롬 오류 화면처럼 글자가 짧을 때만."""
    t = text or ""
    if "앗, 이런" in t or "Aw, Snap" in t or _CRASH_STATUS.search(t):
        return True
    return "오류 코드" in t and len(" ".join(t.split())) < 400


def is_crash_error(e: BaseException | None) -> bool:
    if e is None:
        return False
    if isinstance(e, TabCrashed):
        return True
    m = str(e).lower()
    return any(k in m for k in _CRASH_ERRORS)


def _crash_data(path: Path | None = None) -> dict:
    try:
        d = json.loads(Path(path or CRASH_LOG).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def crash_count(day=None, path: Path | None = None) -> int:
    """그날 크롬 탭 크래시 횟수 (일일 요약용)."""
    from datetime import date as _date
    day = (day or _date.today()).isoformat()
    try:
        return int(_crash_data(path).get(day) or 0)
    except (TypeError, ValueError):
        return 0


def record_crash(step: str, reason: str, path: Path | None = None, today=None, alert=None) -> int:
    """크래시 1회 기록 → 오늘 횟수. 하루 CRASH_ALERT_OVER 회를 넘으면 문자 CRASH_ALERT (notifier.daily_alert — 하루 1통)."""
    from datetime import date as _date, timedelta
    p = Path(path or CRASH_LOG)
    today = today or _date.today()
    d = _crash_data(p)
    key = today.isoformat()
    try:
        n = int(d.get(key) or 0) + 1
    except (TypeError, ValueError):
        n = 1
    d[key] = n
    old = (today - timedelta(days=CRASH_KEEP_DAYS)).isoformat()
    d = {k: v for k, v in d.items() if k >= old}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(d, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    except OSError as e:
        logger.warning("크롬 탭 크래시 횟수 저장 실패: {}", e)
    logger.warning("크롬 탭 크래시 {}회(오늘) — 단계 {}: {}", n, step or "-", reason)
    if n > CRASH_ALERT_OVER:
        try:
            if alert is not None:
                alert(CRASH_ALERT)
            else:
                import notifier
                notifier.daily_alert(CRASH_ALERT)
        except Exception as e:  # noqa: BLE001
            logger.warning("크롬 탭 크래시 문자 실패: {}", e)
    return n


# 크롬 버전: 4주마다 새 주 버전 — 기준(142 = 2025-10-28 정식)에서 날짜로 지금 예상 버전을 셈, 2단계 넘게 뒤처지면 경고
CHROME_REF = (142, "2025-10-28")
CHROME_RELEASE_DAYS = 28
CHROME_STALE_MAJORS = 2


def chrome_major(version: str) -> int | None:
    m = re.search(r"(\d+)\.\d+", version or "")
    return int(m.group(1)) if m else None


def chrome_outdated(version: str, today=None, min_major: int | None = None) -> int | None:
    """오래된 크롬이면 기대 최소 주 버전, 아니면(또는 버전 모름) None. min_major(sheets.yaml gyeongri.chrome_min_major)를
    주면 그것 기준."""
    from datetime import date as _date
    major = chrome_major(version)
    if major is None:
        return None
    if not min_major:
        today = today or _date.today()
        ref_major, ref_day = CHROME_REF
        expect = ref_major + max(0, (today - _date.fromisoformat(ref_day)).days) // CHROME_RELEASE_DAYS
        min_major = expect - CHROME_STALE_MAJORS
    return int(min_major) if major < int(min_major) else None


_chrome_version_logged = False


def parse_step(step: str) -> tuple[str, str | None]:
    """메뉴 경로 한 칸: '글자' 또는 '글자@CSS' (CSS 안에서만 찾음 — 같은 글자가 여러 곳에 있을 때)."""
    text, sep, scope = str(step).partition("@")
    return text.strip(), ((scope.strip() or None) if sep else None)


ROW_FIELDS = {"COLOR_NM": "색", "SELR_CHRG_NM": "공급자 담당자", "BUYR_CHRG_NM1": "공급받는자 담당자"}


def summarize_rows(rows: list[dict], top: int = 5) -> dict:
    """목록 줄 숨은 데이터(JSON) → {'n', 'keys', 'fields': {키: [(값, 건수)…]}} (색·담당자 분포)."""
    from collections import Counter
    keys = sorted({k for r in rows for k in r})
    fields = {}
    for k in ROW_FIELDS:
        if any(k in r for r in rows):
            fields[k] = Counter(str(r.get(k) or "(빈칸)") for r in rows).most_common(top)
    return {"n": len(rows), "keys": keys, "fields": fields}


def format_rows_summary(s: dict) -> str:
    if not s.get("n"):
        return "줄 데이터 없음"
    parts = [f"{s['n']}줄"]
    for k, vals in s["fields"].items():
        parts.append(f"{ROW_FIELDS[k]}({k}) " + ", ".join(f"{v} {n}" for v, n in vals))
    return " · ".join(parts)


_CLICKABLE = {"a", "button", "input", "li", "label", "option"}


def rank_candidates(cands: list[dict], targets: list[str]) -> list[dict]:
    """글자로 찾은 요소 후보 → 좋은 순. 후보: {text, tag, area, clickable(bool), visible}.
    정확히 같음 > 시작 > 포함(목표+6글자 이내) → 누를 수 있는 태그 → 작은 면적. 맞지 않는 후보는 뺀다."""
    tnorm = [norm(t) for t in targets if norm(t)]
    out = []
    for c in cands:
        if not c.get("visible", True):
            continue
        t = norm(c.get("text"))
        best = 0
        for tg in tnorm:
            if t == tg:
                best = max(best, 3)
            elif t.startswith(tg) and len(t) <= len(tg) + 6:
                best = max(best, 2)
            elif tg in t and len(t) <= len(tg) + 6:
                best = max(best, 1)
        if best:
            click = 1 if (c.get("clickable") or c.get("tag") in _CLICKABLE) else 0
            out.append((best, click, -(c.get("area") or 0), c))
    out.sort(key=lambda x: x[:3], reverse=True)
    return [x[3] for x in out]


# ---------------------------------------------------------------------- dump
DUMP_KINDS = ["file", "button", "link", "menu", "input", "header", "clickable", "iframe"]
KEYWORDS = {
    "인쇄": ["인쇄", "출력", "print"],
    "색/플래그": ["색상", "색깔", "컬러", "color", "플래그", "flag", "깃발", "표시색", "라벨", "label", "중요표시", "별표"],
    "작성자": ["작성자", "담당자", "등록자", "작성인", "입력자"],
    "업로드": ["업로드", "upload", "파일선택", "파일열기", "찾아보기", "불러오기", "엑셀등록", "일괄등록", "양식파일"],
}


def _clean(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def format_element(e: dict) -> str:
    """요소 한 줄: [kind] text=… tag=… id=… name=… type=… cls=… rect=(x,y,w,h) vis=1|0"""
    r = e.get("rect") or ()
    parts = [f"[{e.get('kind', '?')}]", f"text={_clean(e.get('text'))[:80]}", f"tag={e.get('tag', '')}"]
    for k in ("id", "name", "type", "aria", "title", "cls"):
        if e.get(k):
            parts.append(f"{k}={_clean(e[k])[:60]}")
    if e.get("onclick"):
        parts.append("onclick=1")
    parts.append("rect=(" + ",".join(str(int(v)) for v in r) + ")")
    parts.append(f"vis={1 if e.get('visible', True) else 0}")
    return "\t".join(parts)


def summarize_dump(snap: dict) -> dict:
    """{'counts': {kind: n}, 'file_inputs': n, 'keywords': {그룹: [글자…]}, 'pages': n, 'frames': n}"""
    counts = {k: 0 for k in DUMP_KINDS}
    hits: dict[str, list[str]] = {g: [] for g in KEYWORDS}
    frames = 0
    for pg in snap.get("pages", []):
        for fr in pg.get("frames", []):
            frames += 1
            for e in fr.get("elements", []):
                counts[e.get("kind")] = counts.get(e.get("kind"), 0) + 1
                hay = norm(" ".join(str(e.get(k) or "") for k in ("text", "aria", "title", "cls", "id", "name")))
                label = _clean(e.get("text") or e.get("aria") or e.get("title") or e.get("id") or e.get("cls"))[:30]
                for g, kws in KEYWORDS.items():
                    if any(norm(k) in hay for k in kws) and label and label not in hits[g]:
                        hits[g].append(label)
    return {"counts": counts, "file_inputs": counts.get("file", 0), "keywords": hits,
            "pages": len(snap.get("pages", [])), "frames": frames}


def format_dump(snap: dict) -> str:
    """dump 스냅샷 → 텍스트. 머리: 이름·시각·요약, 이어서 창 → 프레임 → 요소 줄."""
    s = summarize_dump(snap)
    out = [f"# web dump {snap.get('name', '')} {snap.get('time', '')}",
           f"# 창 {s['pages']} · 프레임 {s['frames']} · " + " · ".join(f"{k} {v}" for k, v in s["counts"].items()),
           f"# 파일 input {s['file_inputs']}"]
    for g, labels in s["keywords"].items():
        out.append(f"# 키워드 {g}: " + (", ".join(labels[:15]) if labels else "(없음)"))
    for d in snap.get("dialogs", []):
        out.append(f"# 대화상자 [{d.get('type')}] {_clean(d.get('message'))[:120]} → {d.get('action')}")
    for pg in snap.get("pages", []):
        out.append("")
        out.append(f"## 창 {pg.get('index')}{' (작업 중)' if pg.get('active') else ''}\ttitle={_clean(pg.get('title'))}"
                   f"\turl={pg.get('url', '')}")
        for fr in pg.get("frames", []):
            out.append(f"### 프레임 {fr.get('index')} depth={fr.get('depth', 0)}\tname={fr.get('name', '')}"
                       f"\turl={fr.get('url', '')}" + (f"\terror={fr['error']}" if fr.get("error") else ""))
            if fr.get("body_text"):
                out.append(f"#   본문 앞부분: {_clean(fr['body_text'])[:300]}")
            for e in fr.get("elements", []):
                out.append("  " + format_element(e))
    return "\n".join(out) + "\n"


def describe_print_result(new_pages: list[str], downloads: list[str], pdf_responses: list[str],
                          print_calls: int, dialogs: list[str], viewer_buttons: list[str] | None = None) -> str:
    """인쇄 버튼 누른 뒤 관찰 → 한 줄 설명. viewer_buttons = 새 창 안 인쇄·저장류 버튼 글자(누르지 않음)."""
    parts = []
    if new_pages:
        parts.append("새 창 " + ", ".join(new_pages[:3]))
    if viewer_buttons:
        parts.append("새 창 버튼 " + "·".join(viewer_buttons[:6]) + "(안 누름)")
    if pdf_responses:
        parts.append("PDF 응답 " + ", ".join(pdf_responses[:3]))
    if downloads:
        parts.append("다운로드 " + ", ".join(downloads[:3]))
    if print_calls:
        parts.append(f"브라우저 인쇄 대화상자 호출(window.print {print_calls}회 — 막아 둠)")
    if dialogs:
        parts.append("알림창 " + " / ".join(_clean(d)[:60] for d in dialogs[:3]))
    return " + ".join(parts) if parts else "눈에 띄는 반응 없음"


# ====================================================================== 브라우저 쪽
@dataclass
class StepResult:
    ok: bool
    note: str = ""
    screenshot: str = ""
    data: dict = field(default_factory=dict)


def decode_body(b: bytes) -> str:
    """경리나라 .jct 응답은 EUC-KR(cp949)인 것이 있음 — utf-8 먼저, 안 되면 cp949."""
    for enc in ("utf-8", "cp949"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("cp949", errors="replace")


def _ts() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _safe_name(name: str) -> str:
    return re.sub(r"[^0-9A-Za-z_가-힣-]+", "_", name)[:40] or "x"


def _fill_tmpl(v, raw: dict) -> str:
    """'{KEY}' → 목록 줄 숨은 값(앞뒤 공백 정리), 그 밖의 글자는 그대로. 줄에 없는 KEY 는 KeyError."""
    s = str(v)
    m = re.fullmatch(r"\{(\w+)\}", s.strip())
    if not m:
        return s
    if m.group(1) not in raw:
        raise KeyError(m.group(1))
    return str(raw[m.group(1)] if raw[m.group(1)] is not None else "").strip()


# 요소 목록 (값은 읽지 않는다 — 입력칸은 placeholder/title/aria만)
_JS_COLLECT = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(); if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el); return s.visibility !== 'hidden' && s.display !== 'none' && parseFloat(s.opacity || '1') > 0; };
  const isInput = el => (el.tagName === 'INPUT' && !['button','submit','reset','image'].includes((el.type||'').toLowerCase()))
                        || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT';
  const label = el => {
    if (isInput(el)) return el.getAttribute('placeholder') || '';
    let t = (el.tagName === 'INPUT' ? el.getAttribute('value') : el.innerText) || '';
    if (!t.trim()) { const img = el.querySelector && el.querySelector('img'); if (img) t = img.getAttribute('alt') || ''; }
    return t.replace(/\s+/g, ' ').trim().slice(0, 100);
  };
  const out = []; const seen = new Set();
  const add = (el, kind) => {
    if (seen.has(el)) return;
    if (el.tagName === 'INPUT' && (el.type || '').toLowerCase() === 'hidden') return;
    const v = vis(el);
    if (!v && kind !== 'file' && kind !== 'iframe') return;
    seen.add(el);
    const r = el.getBoundingClientRect();
    out.push({kind, tag: el.tagName.toLowerCase(), text: label(el), id: el.id || '', name: el.getAttribute('name') || '',
      type: (el.getAttribute('type') || '').toLowerCase(), cls: (el.getAttribute('class') || '').slice(0, 80),
      aria: el.getAttribute('aria-label') || '', title: el.getAttribute('title') || '', onclick: el.hasAttribute('onclick'),
      visible: v, rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]});
  };
  const q = (sel, kind) => document.querySelectorAll(sel).forEach(e => { if (out.length < 1500) add(e, kind); });
  q('input[type=file]', 'file');
  q('iframe,frame', 'iframe');
  q('button,input[type=button],input[type=submit],input[type=image],input[type=reset],[role=button]', 'button');
  q('a', 'link');
  q('[role=menuitem],[role=tab],[role=treeitem]', 'menu');
  q('input,textarea,select', 'input');
  q('th,[role=columnheader]', 'header');
  q('[onclick]', 'clickable');
  const body = document.body ? (document.body.innerText || '') : '';
  return {elements: out, body_text: body.slice(0, 600)};
}
"""

# 글자 후보: 정규화 글자 40자 이하인 보이는 요소에 data-gy-cand 번호 붙이고 목록 반환
_JS_CANDS = r"""
([targets, scope]) => {
  document.querySelectorAll('[data-gy-cand]').forEach(e => e.removeAttribute('data-gy-cand'));
  let root = document;
  if (scope) { try { root = document.querySelector(scope); } catch (e) { root = null; } if (!root) return []; }
  const norm = s => (s || '').replace(/\s+/g, '').toLowerCase();
  const tn = targets.map(norm).filter(Boolean);
  const vis = el => { const r = el.getBoundingClientRect(); if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el); return s.visibility !== 'hidden' && s.display !== 'none'; };
  const out = []; let n = 0;
  for (const el of root.querySelectorAll(scope ? '*' : 'body *')) {
    if (['SCRIPT','STYLE','NOSCRIPT','HTML','BODY'].includes(el.tagName)) continue;
    let t = '';
    if (el.tagName === 'INPUT') { const ty = (el.type||'').toLowerCase();
      if (['button','submit','image','reset'].includes(ty)) t = el.getAttribute('value') || el.getAttribute('alt') || '';
      else if (ty === 'checkbox') { const lb = el.id && document.querySelector('label[for="'+el.id+'"]'); t = lb ? lb.innerText : ''; }
      else continue; }
    else t = el.innerText || '';
    let nt = norm(t);
    if (!nt) nt = norm(el.getAttribute('title') || el.getAttribute('aria-label') || '');
    if (!nt && el.tagName === 'IMG') nt = norm(el.getAttribute('alt'));
    if (!nt || nt.length > 40) continue;
    if (!tn.some(x => nt.includes(x))) continue;
    if (!vis(el)) continue;
    const r = el.getBoundingClientRect();
    el.setAttribute('data-gy-cand', String(n));
    const tag = el.tagName.toLowerCase();
    out.push({idx: n, text: nt, tag, area: Math.round(r.width * r.height), visible: true,
      clickable: el.hasAttribute('onclick') || ['a','button','input','li','label'].includes(tag) || !!el.getAttribute('role')
                 || getComputedStyle(el).cursor === 'pointer'});
    n++;
  }
  return out;
}
"""

# 팝업 닫기 후보: 글자·aria·title·class 정보를 모아 파이썬 close_score로 고른다
_JS_CLOSE_CANDS = r"""
() => {
  document.querySelectorAll('[data-gy-close]').forEach(e => e.removeAttribute('data-gy-close'));
  const vis = el => { const r = el.getBoundingClientRect(); if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el); return s.visibility !== 'hidden' && s.display !== 'none' && parseFloat(s.opacity || '1') > 0; };
  const out = []; let n = 0;
  for (const el of document.querySelectorAll('a,button,input[type=button],input[type=image],input[type=checkbox],img,span,label,div,[role=button]')) {
    let t = '';
    if (el.tagName === 'INPUT') { t = (el.type === 'checkbox')
        ? ((el.id && document.querySelector('label[for="'+el.id+'"]') || {}).innerText || (el.parentElement ? el.parentElement.innerText : ''))
        : (el.getAttribute('value') || el.getAttribute('alt') || ''); }
    else if (el.tagName === 'IMG') t = el.getAttribute('alt') || '';
    else t = el.innerText || '';
    t = t.replace(/\s+/g, ' ').trim();
    if (t.length > 30) continue;
    const cls = ((el.getAttribute('class') || '') + ' ' + (el.id || '')).trim();
    const aria = el.getAttribute('aria-label') || '', title = el.getAttribute('title') || '';
    if (!t && !cls && !aria && !title) continue;
    if (!vis(el)) continue;
    const r = el.getBoundingClientRect();
    if (!t && (r.width > 80 || r.height > 80)) continue;
    el.setAttribute('data-gy-close', String(n));
    out.push({idx: n, text: t, cls, aria, title, tag: el.tagName.toLowerCase(), area: Math.round(r.width * r.height)});
    n++;
  }
  return out;
}
"""

# 인쇄 결과 새 창의 인쇄·저장·PDF류 버튼 글자(title/value/글자). 경리나라 = OZ 리포트 HTML5 뷰어(oz_ui_layout btnPRINT …)
_JS_VIEWER_BUTTONS = r"""
() => [...document.querySelectorAll('button,input[type=button],input[type=image],a,[role=button]')]
  .map(e => (e.getAttribute('title') || e.getAttribute('value') || e.innerText || '').replace(/\s+/g, ' ').trim()
            + ((e.className || '').toString().includes('oz_') ? '(OZ)' : ''))
  .filter(t => /인쇄|출력|저장|pdf|print|save/i.test(t)).slice(0, 10)
"""

# window.print 막기 (호출 횟수만 센다) — 인쇄 확인용
_JS_PRINT_HOOK = r"""
(() => { try { if (window.__gyPrintHooked) return; window.__gyPrintHooked = true; window.__gyPrintCalls = 0;
  window.print = function () { window.__gyPrintCalls = (window.__gyPrintCalls || 0) + 1; }; } catch (e) {} })();
"""


class GyeongriWeb:
    _fresh_pending = False   # fresh_tab 뒤 아직 팝업 정리 안 함
    _in_guard = False   # __init__ 없이 만든 객체(테스트)도 guard·begin_step 이 돌게
    page = context = None

    def __init__(self, cfg: dict | None = None, user_id: str | None = None, password: str | None = None,
                 out_dir: Path = PROBE_DIR):
        self.cfg = cfg or load_config()
        self._uid = user_id
        self._pw = password
        self.out_dir = Path(out_dir)
        self._pw_api = None
        self.browser = None
        self.context = None
        self.page = None        # 작업 중인 창
        self.dialogs: list[dict] = []
        self.print_hook = False
        self.print_progress = None   # print_statements 장마다 부를 함수(글자) — hangwatch.progress
        self._limit_end: float | None = None   # 전체 상한 (time.monotonic), limit() 안에서만
        self._step_end: float | None = None    # 지금 단계 상한
        self._step = ""
        self._in_guard = False   # guard() 안 (겹친 guard 는 그냥 실행 — 재시도는 바깥 한 번만)
        pace = self.cfg.get("pace") or (0, 0)
        self.pace = (float(pace[0]), float(pace[1]))

    def pause(self) -> None:
        """사람 속도: 클릭·입력 사이 pace(기본 0.4~1.5초) 무작위."""
        lo, hi = self.pace
        if hi > 0:
            time.sleep(random.uniform(lo, hi))

    def profile_dir(self) -> Path:
        prof = Path(self.cfg["profile_dir"])
        return prof if prof.is_absolute() else ROOT / prof

    # ------------------------------------------------------------------ 열기
    def _creds(self) -> tuple[str, str]:
        if self._uid is None or self._pw is None:
            from config.settings import settings
            self._uid = self._uid if self._uid is not None else settings.GYEONGRI_ID
            self._pw = self._pw if self._pw is not None else settings.GYEONGRI_PW
        return self._uid or "", self._pw or ""

    def _port_open(self) -> bool:
        with socket.socket() as s:
            s.settimeout(0.5)
            return s.connect_ex(("127.0.0.1", int(self.cfg["cdp_port"]))) == 0

    def _chrome_path(self) -> str:
        for p in [self.cfg.get("chrome_path")] + CHROME_CANDIDATES:
            if p and Path(p).exists():
                return p
        raise FileNotFoundError("chrome.exe 없음 (sheets.yaml gyeongri.chrome_path)")

    @staticmethod
    def remote_session() -> bool:
        """화면 없는 세션인가 (SSH, 또는 Windows 세션 0 = 서비스). 여기서 띄운 크롬은 데스크톱에 안 보이고
        화면이 1024×768 로 작다 → 크롬을 띄우지 않고, 에이전트 web 모드는 업로드를 보류한다."""
        return headless_session()

    def _launch_chrome(self) -> None:
        if self.remote_session():
            import desktop_run
            raise RuntimeError("SSH 세션에서는 크롬을 띄우지 않음 — " + desktop_run.hint())
        prof = self.profile_dir()
        prof.mkdir(parents=True, exist_ok=True)
        if apply_profile_prefs(prof):
            logger.info("크롬 전용 프로필: 비밀번호 저장 제안 끔·경리나라 로컬 네트워크 접근 허용")
        args = [self._chrome_path(), f"--remote-debugging-port={int(self.cfg['cdp_port'])}",
                "--remote-debugging-address=127.0.0.1", f"--user-data-dir={prof}", "--start-maximized",
                "--window-size=1920,1080", "--no-first-run", "--no-default-browser-check",
                "--disable-popup-blocking", "about:blank"]
        flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP — 파이썬이 끝나도 크롬은 남김
        try:
            subprocess.Popen(args, creationflags=flags | 0x01000000, close_fds=True)  # + BREAKAWAY_FROM_JOB
        except OSError:
            subprocess.Popen(args, creationflags=flags, close_fds=True)
        for _ in range(60):
            if self._port_open():
                return
            time.sleep(0.5)
        raise TimeoutError(f"크롬 디버깅 포트 {self.cfg['cdp_port']} 응답 없음")

    def open(self) -> StepResult:
        """작업 시작: 크롬에 붙는다(포트가 열려 있으면 이미 띄운 크롬 재사용, 아니면 띄움) → 경리나라 탭을 전부 닫고(크래시 탭
        포함) 새 탭 하나에서 login_url 을 연다(fresh_tab). 로그인은 다음 ensure_logged_in — 세션 쿠키는 탭을 닫아도 남으므로
        로그인이 살아 있으면 재로그인 없이 지나간다. 작업이 끝나면 detach() 가 그 탭을 닫는다(크롬은 둠).
        이 객체가 이미 붙어 있으면(같은 작업 안) 그대로."""
        if self.context is not None and self.browser is not None and self.browser.is_connected():
            return StepResult(True, "이미 열림(재사용)")
        try:   # 크롬 실행 때마다 확인 (빠졌으면 다시 넣음)
            ensure_chrome_policy()
        except Exception as e:  # noqa: BLE001
            logger.warning("크롬 정책(로컬 네트워크 허용) 쓰기 실패: {}", e)
        reused = self._port_open()
        restarted = False
        if reused and not profile_prefs_ok(self.profile_dir()) and not self.remote_session():
            restarted = self._close_running_chrome()   # 비번 저장 제안 끄기는 크롬이 꺼져야 적용됨
            reused = not restarted and self._port_open()
        try:
            if not reused:
                self._launch_chrome()
            from playwright.sync_api import sync_playwright
            if self._pw_api is None:
                self._pw_api = sync_playwright().start()
            self.browser = self._pw_api.chromium.connect_over_cdp(f"http://127.0.0.1:{int(self.cfg['cdp_port'])}",
                                                                  timeout=STEP_SEC * 1000)
        except Exception as e:  # noqa: BLE001
            return StepResult(False, f"크롬 열기 실패: {type(e).__name__}: {e}")
        self.context = self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()
        try:   # timeout을 따로 안 준 playwright 동작도 단계 상한 안에서 끝나게 (기본 30초·탐색 무제한 아님)
            self.context.set_default_timeout(STEP_SEC * 1000)
            self.context.set_default_navigation_timeout(STEP_SEC * 1000)
        except Exception:  # noqa: BLE001
            pass
        self._log_chrome_version()
        granted = self._grant_local_network()
        self.context.on("page", self._watch_page)
        for p in self.context.pages:
            self._watch_page(p)
        try:
            closed = self.fresh_tab()
        except Exception as e:  # noqa: BLE001
            return StepResult(False, f"새 탭 열기 실패: {type(e).__name__}: {str(e)[:100]}", data={"step": "open"})
        return StepResult(True, ("기존 크롬 재사용" if reused else "크롬 새로 띄움")
                          + (" (프로필 설정 넣으려고 재시작)" if restarted else "")
                          + (f" · 이전 경리나라 탭 {closed}개 닫고 새 탭" if closed else " · 새 탭")
                          + ("" if granted else " (로컬 네트워크 권한 부여 실패)"))

    # ------------------------------------------------------------------ 작업 탭 (작업마다 새 탭, 끝나면 닫기)
    def is_gyeongri_url(self, url: str) -> bool:
        """경리나라(serp.co.kr) 탭이거나 크롬 오류 화면 — 작업 시작·끝에 닫을 탭."""
        url = url or ""
        if url.startswith("chrome-error://"):
            return True
        host = (urlsplit(url).hostname or "").lower()
        if not host:
            return False
        mine = {(urlsplit(self.cfg[k]).hostname or "").lower() for k in ("main_url", "login_url")} - {""}
        bases = {h.split(".", 1)[1] for h in mine if h.count(".") >= 2}
        return host in mine or any(host == b or host.endswith("." + b) for b in bases)

    def _page_targets(self) -> list[dict]:
        """크롬의 탭(CDP page 대상) 전부 — playwright context.pages 에 안 잡히는 탭(오래 둬 잠든·버려진·죽은 탭)까지.
        2026-11-30 확인: 아침부터 둔 경리나라 탭이 /json/list 엔 있는데 playwright 엔 안 보였음. 못 읽으면 []."""
        try:
            infos = self.browser.new_browser_cdp_session().send("Target.getTargets")["targetInfos"]
        except Exception:  # noqa: BLE001
            return []
        return [t for t in infos if t.get("type") == "page"]

    def _close_tabs(self, pages) -> int:
        """playwright 탭들 + playwright 에 안 보이는 경리나라 탭(CDP Target.closeTarget)을 닫는다 → 닫은 수.
        크롬 창에 탭이 하나도 안 남으면 크롬이 꺼지므로, 남는 탭이 없으면 빈 탭(about:blank)을 먼저 연다."""
        pages = [p for p in pages if not p.is_closed()]
        targets = self._page_targets()
        keep_pw = [p for p in self.context.pages if p not in pages and not p.is_closed()]
        keep_cdp = sum(1 for t in targets if not self.is_gyeongri_url(t.get("url", "")))
        closing_plain = sum(1 for p in pages if not self.is_gyeongri_url(p.url))   # 닫을 탭 중 경리나라 주소 아닌 것
        if not keep_pw and keep_cdp <= closing_plain and (pages or any(self.is_gyeongri_url(t.get("url", ""))
                                                                       for t in targets)):
            self.context.new_page()   # about:blank — 크롬 유지
        n = 0
        for p in pages:
            try:
                p.close()
                n += 1
            except Exception as e:  # noqa: BLE001
                logger.warning("탭 닫기 실패 {}: {}", getattr(p, "url", ""), e)
        if targets:   # playwright 에 안 잡힌 경리나라 탭
            try:
                cdp = self.browser.new_browser_cdp_session()
            except Exception as e:  # noqa: BLE001
                logger.warning("CDP 세션 실패 — 안 보이는 탭 못 닫음: {}", e)
                return n
            for t in self._page_targets():
                if not self.is_gyeongri_url(t.get("url", "")):
                    continue
                try:
                    if cdp.send("Target.closeTarget", {"targetId": t["targetId"]}).get("success", True):
                        logger.info("playwright 에 안 보이던 경리나라 탭 닫음: {}", t.get("url", "")[:80])
                        n += 1
                except Exception as e:  # noqa: BLE001 — 막 닫힌 탭 등
                    logger.debug("탭 닫기(CDP) 건너뜀 {}: {}", t.get("url", "")[:60], e)
        return n

    def fresh_tab(self) -> int:
        """새 탭 → 경리나라 탭 전부 닫기(크래시·세션 끊긴 화면·권한 풍선 남은 탭 포함) → 새 탭에서 login_url.
        → 닫은 탭 수. (새 탭을 먼저 열어 크롬 창이 비지 않게)"""
        old = [p for p in self.context.pages if self.is_gyeongri_url(p.url) or p is self.page
               or getattr(p, "_gy_crashed", False)]
        page = self.context.new_page()
        self._watch_page(page)
        closed = self._close_tabs([p for p in old if p is not page])
        self.page = page
        self._fresh_pending = True   # 로그인 뒤 팝업 정리 한 번
        self._maximize()
        page.goto(self.cfg["login_url"], timeout=30000)
        self._settle()
        if closed:
            logger.info("경리나라 탭 {}개 닫고 새 탭에서 시작", closed)
        return closed

    def close_task_tabs(self) -> int:
        """작업 끝: 경리나라 탭(작업 탭·뷰어 등)을 닫는다 — 작업 사이엔 경리나라 탭을 열어 두지 않음(세션 유지 핑 없음)."""
        if self.context is None:
            return 0
        try:
            pages = [p for p in self.context.pages if p is self.page or self.is_gyeongri_url(p.url)]
            return self._close_tabs(pages)
        except Exception as e:  # noqa: BLE001
            logger.warning("작업 탭 닫기 실패: {}", e)
            return 0

    def _close_running_chrome(self) -> bool:
        """이미 떠 있는 전용 크롬을 CDP로 닫는다(프로필 설정 적용용). 닫혔으면 True."""
        try:
            from playwright.sync_api import sync_playwright
            if self._pw_api is None:
                self._pw_api = sync_playwright().start()
            b = self._pw_api.chromium.connect_over_cdp(f"http://127.0.0.1:{int(self.cfg['cdp_port'])}")
            b.new_browser_cdp_session().send("Browser.close")
        except Exception as e:  # noqa: BLE001
            logger.warning("크롬 닫기 실패(프로필 설정 적용 못 함): {}", e)
            return False
        for _ in range(40):
            if not self._port_open():
                time.sleep(1.0)   # 프로세스가 Preferences 를 다 쓰고 끝날 때까지
                return True
            time.sleep(0.25)
        return False

    def _maximize(self, page=None) -> None:
        """작업 창을 앞으로 + 최대화 (CDP Browser.setWindowBounds). 창이 작으면 화면 요소가 가려진다."""
        page = page or self.page
        try:
            page.bring_to_front()
            cdp = self.context.new_cdp_session(page)
            win = cdp.send("Browser.getWindowForTarget")
            if win["bounds"].get("windowState") != "maximized":
                cdp.send("Browser.setWindowBounds", {"windowId": win["windowId"], "bounds": {"windowState": "normal"}})
                cdp.send("Browser.setWindowBounds", {"windowId": win["windowId"],
                                                     "bounds": {"windowState": "maximized"}})
            cdp.detach()
            vp = page.evaluate("() => [screen.width, screen.height, outerWidth]")
            if vp[0] < 1600:
                logger.warning("화면이 작음 {}×{} — 크롬이 데스크톱이 아닌 세션에 떠 있을 수 있음", vp[0], vp[1])
        except Exception as e:  # noqa: BLE001
            logger.warning("최대화 실패: {}", e)

    # 로그인 화면이 로컬 '경리스퀘어' 서비스(https://wls.serp.co.kr:38301 → 127.0.0.1)를 부른다. 크롬 142+는 공개 사이트 →
    # 로컬 호출에 '로컬 네트워크 접근' 권한 프롬프트를 띄우고, 답할 때까지 요청이 멈춰 로딩 표시(jex-indicator)가
    # 안 걷힌다(전용 새 프로필이라 허용 이력이 없음). 그래서 열 때마다 사이트 권한을 CDP로 미리 준다(이름은 버전별로 달라 모두 시도).
    LOCAL_NETWORK_PERMS = ("local-network-access", "local-network", "loopback-network")

    def _grant_local_network(self) -> list[str]:
        origin = "{0.scheme}://{0.netloc}".format(urlsplit(self.cfg["login_url"]))
        ok = []
        try:
            cdp = self.browser.new_browser_cdp_session()
        except Exception as e:  # noqa: BLE001
            logger.warning("CDP 세션 실패 — 로컬 네트워크 권한 못 줌: {}", e)
            return ok
        for name in self.LOCAL_NETWORK_PERMS:
            try:
                cdp.send("Browser.setPermission", {"permission": {"name": name}, "setting": "granted", "origin": origin})
                ok.append(name)
            except Exception:  # noqa: BLE001
                pass
        logger.info("로컬 네트워크 권한 {}: {}", origin, ok or "없음")
        return ok

    def detach(self, keep_tab: bool = False) -> None:
        """작업 끝: 경리나라 탭을 닫고(keep_tab=False) playwright 연결을 끊는다 — 크롬 자체는 그대로."""
        if not keep_tab:
            self.close_task_tabs()
        if self._pw_api is not None:
            try:
                self._pw_api.stop()
            except Exception:  # noqa: BLE001
                pass
        self._pw_api = self.browser = self.context = self.page = None

    def _watch_page(self, page) -> None:
        if getattr(page, "_gy_watched", False):
            return
        page._gy_watched = True
        page.on("dialog", self._on_dialog)
        page.on("crash", lambda *_a, p=page: self._on_crash(p))

    def _on_crash(self, page) -> None:
        page._gy_crashed = True
        logger.error("크롬 탭 크래시(crash 이벤트): {}", getattr(page, "url", ""))

    def _log_chrome_version(self) -> None:
        """크롬 버전을 로그에 (프로세스당 한 번) — 오래된 버전이면 경고 (탭 크래시가 잦을 때 먼저 볼 것)."""
        global _chrome_version_logged
        if _chrome_version_logged:
            return
        _chrome_version_logged = True
        try:
            ver = self.browser.version
        except Exception as e:  # noqa: BLE001
            logger.warning("크롬 버전 못 읽음: {}", e)
            return
        want = chrome_outdated(ver, min_major=self.cfg.get("chrome_min_major"))
        if want:
            logger.warning("크롬 버전 {} — 오래됨({} 이상 권장): 크롬 업데이트 필요 (탭 크래시 원인일 수 있음)", ver, want)
        else:
            logger.info("크롬 버전 {}", ver)

    # ------------------------------------------------------------------ 탭 크래시 감지·복구
    def crash_reason(self, page=None) -> str:
        """작업 탭이 죽었으면 사유, 멀쩡하면 ''. crash 이벤트 · 탭 닫힘 · 본문 크롬 오류 글자 · evaluate 실패."""
        page = page or self.page
        if page is None:
            return ""
        if getattr(page, "_gy_crashed", False):
            return "crash 이벤트"
        try:
            if page.is_closed():
                return "탭 닫힘"
        except Exception:  # noqa: BLE001
            pass
        err = None
        for i in range(2):
            try:
                txt = page.evaluate("() => document.body ? document.body.innerText.slice(0, 3000) : ''") or ""
            except Exception as e:  # noqa: BLE001
                err = e
                if i or is_crash_error(e) or not any(k in str(e).lower() for k in _NAV_ERRORS):
                    break
                time.sleep(0.5)   # 주소 이동 중 — 한 번 더
                continue
            return ("크롬 오류 화면: " + " ".join(txt.split())[:80]) if is_crash_text(txt) else ""
        return f"page.evaluate 실패: {type(err).__name__}: {str(err)[:80]}"

    def recover_crash(self, step: str, reason: str) -> StepResult:
        """크래시 복구 = 작업 시작과 같은 절차: 횟수 기록 → 경리나라 탭 전부 닫고 새 탭 → login_url → 로그인 확인(필요하면
        재로그인). 시간 상한은 로그인처럼 멈춤."""
        record_crash(step, reason)
        _progress("크롬 탭 크래시 복구")
        with self._login_clock():
            try:
                self.fresh_tab()
            except Exception as e:  # noqa: BLE001
                return StepResult(False, f"새 탭 열기 실패: {type(e).__name__}: {str(e)[:80]}", data={"step": step})
            res = self.ensure_logged_in()
        if res.ok:
            logger.info("크롬 탭 크래시 복구: 새 탭 {} ({})", res.note, step)
        return res

    def check_crash(self, step: str) -> StepResult | None:
        """단계 시작 전: 작업 탭이 죽었으면 복구 → 복구 결과, 멀쩡하면 None."""
        if self.page is None or self.context is None:
            return None
        why = self.crash_reason()
        if not why:
            return None
        logger.warning("{} 단계 시작 전 크롬 탭 크래시({}) → 새 탭으로 복구", step, why)
        return self.recover_crash(step, why)

    @staticmethod
    def _failed(res) -> bool:
        if res is None:
            return True
        if isinstance(res, StepResult):
            return not res.ok
        if isinstance(res, tuple):
            return bool(res) and res[0] is None
        if isinstance(res, list):
            return any(isinstance(r, dict) and r.get("ok") is False for r in res)
        return False

    def guard(self, step: str, fn):
        """단계 fn() 을 크래시 감시 아래 실행: 시작 전 탭 확인(죽었으면 복구), 실패·예외면 탭 확인 → 크래시면 새 탭 복구 후
        fn() 한 번 더. 복구도 실패하거나 다시 크래시면 StepResult(실패, data step·crash) — 발행기의 5분 재시도 규칙으로.
        크래시가 아닌 실패는 그대로(예외는 다시 던짐). 등록(저장)·인쇄 명령처럼 되돌릴 수 없는 동작엔 쓰지 않는다."""
        if self._in_guard:
            return fn()
        self._in_guard = True
        try:
            pre = self.check_crash(step)
            if pre is not None and not pre.ok:
                return StepResult(False, f"크롬 탭 크래시 — 복구 실패: {pre.note}", pre.screenshot,
                                  data={"step": step, "crash": True})
            try:
                res, err = fn(), None
            except StepTimeout:
                raise
            except Exception as e:  # noqa: BLE001
                res, err = None, e
            if err is None and not self._failed(res):
                return res
            why = self.crash_reason() or (f"{type(err).__name__}: {str(err)[:80]}" if is_crash_error(err) else "")
            if not why:
                if err is not None:
                    raise err
                return res
            logger.warning("{} 단계 중 크롬 탭 크래시({}) → 새 탭으로 복구 후 한 번 더", step, why)
            rec = self.recover_crash(step, why)
            if not rec.ok:
                return StepResult(False, f"크롬 탭 크래시({why}) — 복구 실패: {rec.note}", rec.screenshot,
                                  data={"step": step, "crash": True})
            try:
                res = fn()
            except StepTimeout:
                raise
            except Exception as e:  # noqa: BLE001
                if not is_crash_error(e) and not self.crash_reason():
                    raise
                res = None
            if res is None or (self._failed(res) and self.crash_reason()):
                record_crash(step, "복구 뒤 다시 크래시")
                return StepResult(False, "크롬 탭 크래시 — 새 탭으로 다시 해도 크래시", data={"step": step, "crash": True})
            return res
        finally:
            self._in_guard = False

    def _on_dialog(self, dialog) -> None:
        act = dialog_action(dialog.type, dialog.message)
        self.dialogs.append({"type": dialog.type, "message": dialog.message, "action": act, "time": _ts()})
        logger.info("대화상자 [{}] {} → {}", dialog.type, _clean(dialog.message)[:100], act)
        try:
            dialog.accept() if act == "accept" else dialog.dismiss()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ 공통 도우미
    def _frames(self, page=None):
        page = page or self.page
        return list(page.frames) if page else []

    def _settle(self, page=None, ms: int = 0) -> None:
        """화면 전환 대기: 문서 로드 + 로딩 표시(jex-indicator 등)가 걷힐 때까지만 (고정 대기 없음)."""
        page = page or self.page
        try:
            page.wait_for_load_state("domcontentloaded", timeout=10000)
        except Exception:  # noqa: BLE001
            pass
        self._wait_idle(page)
        if ms:
            page.wait_for_timeout(ms)

    _JS_BUSY = r"""() => [...document.querySelectorAll('.jex-indicator.active, .loading, #loading, .blockUI')]
        .some(e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
                     return r.width > 0 && r.height > 0 && s.display !== 'none' && s.visibility !== 'hidden'; })"""

    def _wait_idle(self, page=None, timeout: float = 15) -> bool:
        page = page or self.page
        end = time.time() + timeout
        while time.time() < end:
            busy = False
            for fr in list(page.frames):
                try:
                    if fr.evaluate(self._JS_BUSY):
                        busy = True
                        break
                except Exception:  # noqa: BLE001
                    continue
            if not busy:
                return True
            time.sleep(0.15)
        return False

    def wait_for(self, pred, timeout: float = 10, step: float = 0.15):
        """pred() 가 참(값)이 될 때까지 짧게 반복 — 요소가 나타나면 바로 진행. 시간 넘으면 None.
        limit() 안이면 단계·전체 상한을 넘는 순간 StepTimeout."""
        end = time.time() + timeout
        while True:
            try:
                v = pred()
            except Exception:  # noqa: BLE001
                v = None
                if self.page is not None and getattr(self.page, "_gy_crashed", False):
                    raise TabCrashed(self._step)   # 죽은 탭에서 시간 상한까지 헛돌지 않게
            if v:
                return v
            self.check_time()
            if time.time() >= end:
                return None
            self._pump(step)

    def _pump(self, sec: float) -> None:
        """sec 초 쉬되 playwright 이벤트(새 창·프레임 이동)를 처리하며 — sync playwright 는 time.sleep 동안 이벤트를 안 받아
        context.pages·frame.url 만 보는 조건은 영영 안 바뀐다 (2026-12-14 견적서 보기 팝업 15초 못 찾음의 원인)."""
        t0 = time.time()
        pg = self.page
        if pg is not None and not getattr(pg, "_gy_crashed", False):
            try:
                pg.wait_for_timeout(sec * 1000)
            except Exception:  # noqa: BLE001
                pass
        rest = sec - (time.time() - t0)
        if rest > sec / 2:          # 창이 닫혔거나 가짜(테스트) — 그냥 쉼
            time.sleep(rest)

    # ------------------------------------------------------------------ 시간 상한
    def limit(self, total_sec: float):
        """with web.limit(180): 안에서 begin_step(이름)마다 STEP_SEC, 전체 total_sec 상한 (check_time·wait_for가 확인)."""
        import contextlib

        @contextlib.contextmanager
        def cm():
            self._limit_end = time.monotonic() + total_sec
            try:
                yield self
            finally:
                self._limit_end = self._step_end = None
                self._step = ""
        return cm()

    def begin_step(self, step: str) -> None:
        """단계 시작: 전체 상한을 이미 넘었으면 StepTimeout, 아니면 이 단계 상한 = min(지금+STEP_SEC, 전체 상한)."""
        if not self._in_guard and self.page is not None:   # 단계 시작 전 탭 확인 (죽었으면 새 탭으로 복구)
            pre = self.check_crash(step)
            if pre is not None and not pre.ok:
                logger.warning("{} 단계 전 크롬 탭 크래시 복구 실패: {}", step, pre.note)
        if self._limit_end is None:
            return
        self._step = step
        now = time.monotonic()
        if now >= self._limit_end:
            raise StepTimeout(step, "전체 시간 초과")
        self._step_end = min(now + STEP_SEC, self._limit_end)

    def check_time(self) -> None:
        if self._limit_end is None:
            return
        now = time.monotonic()
        if now >= self._limit_end:
            raise StepTimeout(self._step, "전체 시간 초과")
        if self._step_end is not None and now >= self._step_end:
            raise StepTimeout(self._step, f"단계 {STEP_SEC}초 초과")

    def screenshot(self, name: str, page=None) -> str:
        page = page or self.page
        self.out_dir.mkdir(parents=True, exist_ok=True)
        stem = "fail" if name == "fail" else f"web_{_safe_name(name)}"   # 실패 = data/probe/fail_<시각>.png
        path = self.out_dir / f"{stem}_{_ts()}.png"
        try:
            page.bring_to_front()   # 뒤에 가려진 창은 그리기를 멈춰 스크린샷이 시간 초과된다
        except Exception:  # noqa: BLE001
            pass
        try:
            page.screenshot(path=str(path), full_page=True, timeout=15000)
        except Exception:  # noqa: BLE001
            try:
                page.screenshot(path=str(path), timeout=15000)
            except Exception as e:  # noqa: BLE001
                logger.warning("스크린샷 실패 {}: {}", name, e)
                return ""
        return str(path)

    def _fail(self, name: str, reason: str) -> StepResult:
        """실패 공통: 단계 이름·스크린샷(data/probe/fail_<시각>.png — 비번 없음)·사유. 경리나라에서 아무것도 안 고침."""
        shot = ""
        if self.page is not None:
            try:
                shot = self.screenshot("fail")
            except Exception:  # noqa: BLE001
                shot = ""
            if shot:
                try:
                    self._write_fail_text(Path(shot).with_suffix(".txt"), name, reason)
                except Exception as e:  # noqa: BLE001
                    logger.debug("실패 글자 기록 못 함: {}", e)
        logger.warning("{} 실패: {} {}", name, reason, shot)
        return StepResult(False, reason, shot, data={"step": name})

    def visible_lines(self, limit: int = FAIL_TEXT_LINES, page=None) -> list[str]:
        """작업 창(모든 프레임)의 보이는 글자 줄 — 빈 줄 빼고 위에서 limit 줄. 입력칸 값(비번)은 innerText에 안 나옴."""
        out: list[str] = []
        for fr in self._frames(page):
            try:
                txt = fr.evaluate("() => document.body ? document.body.innerText : ''") or ""
            except Exception:  # noqa: BLE001
                continue
            for ln in txt.splitlines():
                ln = " ".join(ln.split())
                if ln:
                    out.append(ln)
                    if len(out) >= limit:
                        return out
        return out

    def _write_fail_text(self, path: Path, name: str, reason: str) -> None:
        """fail_<시각>.png 옆 fail_<시각>.txt: 단계·사유·주소·제목·알림·보이는 글자 상위 FAIL_TEXT_LINES 줄."""
        try:
            title = self.page.title()
        except Exception:  # noqa: BLE001
            title = ""
        head = [f"단계: {name}", f"사유: {reason}", f"주소: {self.page.url}", f"제목: {title}",
                f"비번 칸 보임: {'예' if self._visible_password() is not None else '아니오'}"]
        msgs = [d.get("message", "") for d in self.dialogs[-3:]]
        if msgs:
            head.append("최근 알림: " + " / ".join(_clean(m)[:80] for m in msgs))
        body = self.visible_lines()
        path.write_text("\n".join(head + [f"--- 보이는 글자 상위 {len(body)}줄 ---"] + body) + "\n", encoding="utf-8")

    def _visible_password(self):
        """보이는 비번 칸이 있는 (frame, locator) 또는 None."""
        for fr in self._frames():
            try:
                loc = fr.locator("input[type=password]:visible")
                if loc.count():
                    return fr, loc.first
            except Exception:  # noqa: BLE001
                continue
        return None

    def find_text(self, targets: list[str], page=None, scope: str | None = None):
        """작업 중인 창의 모든 프레임에서 글자 후보 → 가장 좋은 (frame, locator, cand) 또는 None. scope = CSS 안에서만."""
        best = None
        for fr in self._frames(page):
            try:
                cands = fr.evaluate(_JS_CANDS, [targets, scope])
            except Exception:  # noqa: BLE001
                continue
            ranked = rank_candidates(cands, targets)
            if ranked:
                c = ranked[0]
                key = rank_candidates([c, best[2]], targets)[0] is c if best else True
                if key:
                    best = (fr, fr.locator(f'[data-gy-cand="{c["idx"]}"]').first, c)
        return best

    def click_text(self, targets: list[str], page=None, hover: bool = True,
                   scope: str | None = None, wait_s: float = 0, tries: int = 3) -> tuple[bool, str]:
        """글자로 찾아 누름 → (눌렀나, 누른 글자). wait_s 동안 나타나길 기다림. 새 창이 뜨면 작업 창을 그 창으로.
        찾은 뒤 화면(iframe)이 다시 로드돼 요소가 사라지면 클릭이 빨리 실패하고, 다시 찾아 tries 번까지 누른다."""
        why = ""
        for _ in range(max(1, tries)):
            hit = self.find_text(targets, page, scope) if not wait_s else                 self.wait_for(lambda: self.find_text(targets, page, scope), timeout=wait_s)
            if not hit:
                return False, why
            fr, loc, cand = hit
            before = set(id(p) for p in self.context.pages)
            try:
                if hover:
                    loc.hover(timeout=2000)
                self.pause()
                loc.click(timeout=2500)
            except Exception as e:  # noqa: BLE001 — 사라졌거나 가려짐 → 화면 안정 후 다시 찾기
                why = f"{cand['text']} (클릭 실패: {type(e).__name__})"
                self._settle()
                wait_s = wait_s or 3
                continue
            new = [p for p in self.context.pages if id(p) not in before]
            if new:
                self.page = new[-1]
            self._settle()
            return True, cand["text"]
        return False, why

    # ------------------------------------------------------------------ 로그인
    def state(self) -> str:
        return login_state(self.page.url, self.cfg["main_url"], self.cfg["login_url"],
                           self._visible_password() is not None)

    def _main_page(self):
        """로그인된 메인 창 (주소가 main_url이고 비밀번호 칸이 안 보임) 또는 None."""
        for p in self.context.pages:
            if login_state(p.url, self.cfg["main_url"], self.cfg["login_url"], False) == "logged_in"                     and not self._has_password(p):
                return p
        return None

    @staticmethod
    def _has_password(page) -> bool:
        for fr in list(page.frames):
            try:
                if fr.locator("input[type=password]:visible").count():
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def _page_text_has(self, pred) -> bool:
        for fr in self._frames():
            try:
                if pred(fr.evaluate("() => document.body ? document.body.innerText.slice(0, 5000) : ''")):
                    return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def dismiss_security(self) -> StepResult | None:
        """보안프로그램 설치 안내가 보이면 '나중에/닫기/설치하지 않고 계속'류를 누른다. 안내 없음 → None."""
        for _ in range(3):
            if not self._page_text_has(is_security_text):
                return None
            best = None
            for fr in self._frames():
                try:
                    cands = fr.evaluate(_JS_CANDS, [[k for k, _ in _SKIP], None])
                except Exception:  # noqa: BLE001
                    continue
                for c in cands:
                    sc = security_skip_score(c["text"])
                    if sc and (best is None or sc > best[0]):
                        best = (sc, fr, c)
            if not best:
                return self._fail("security", "보안프로그램 설치 안내를 닫을 버튼('나중에/닫기/설치하지 않고 계속')을 못 찾음")
            _, fr, c = best
            try:
                fr.locator(f'[data-gy-cand="{c["idx"]}"]').first.click(timeout=5000)
            except Exception as e:  # noqa: BLE001
                return self._fail("security", f"보안 안내 '{c['text']}' 클릭 실패: {type(e).__name__}")
            logger.info("보안프로그램 안내 닫음: {}", c["text"])
            self._settle(ms=800)
        if self._page_text_has(is_security_text) and self.state() != "logged_in":
            return self._fail("security", "보안프로그램 설치 안내가 계속 남음")
        return StepResult(True, "보안 안내 닫음")

    def _login_clock(self):
        """로그인(대기·재시도 포함 최대 LOGIN_MAX_SEC) 동안 limit()의 단계·전체 상한을 멈춘다 — 로그인에 쓴 시간만큼
        전체 상한을 뒤로 미룸 (로그인은 등록 전이라 오래 걸려도 위험 없음)."""
        import contextlib

        @contextlib.contextmanager
        def cm():
            if self._limit_end is None:
                yield
                return
            t0 = time.monotonic()
            lim, st = self._limit_end, self._step_end
            self._limit_end = self._step_end = t0 + LOGIN_MAX_SEC
            try:
                yield
            finally:
                spent = time.monotonic() - t0
                self._limit_end = lim + spent
                self._step_end = None if st is None else min(st + spent, self._limit_end)
        return cm()

    def ensure_logged_in(self, timeout_s: int = LOGIN_WAIT_SEC, retry_gap: float = LOGIN_RETRY_GAP) -> StepResult:
        """로그인 확인·로그인. 폼 대기 최대 LOGIN_FORM_SEC, 제출 뒤 main_url 대기 최대 timeout_s,
        실패하면 retry_gap초 뒤 한 번 더(총 2회) — 비밀번호 오류·계정 비어 있음은 재시도 안 함(잠김 방지).
        새 작업 탭(fresh_tab)이면 로그인 뒤 한 번 공지·팝업 정리(close_popups — 실패해도 작업은 계속)."""
        res = self._ensure_logged_in(timeout_s, retry_gap)
        if res.ok and self._fresh_pending:
            self._fresh_pending = False
            try:
                pop = self.close_popups()
                if pop.data.get("closed") or not pop.ok:
                    logger.info("새 탭 로그인 뒤 팝업 정리: {}", pop.note)
            except Exception as e:  # noqa: BLE001
                logger.warning("새 탭 로그인 뒤 팝업 정리 실패(계속): {}", e)
        return res

    def _ensure_logged_in(self, timeout_s: int = LOGIN_WAIT_SEC, retry_gap: float = LOGIN_RETRY_GAP) -> StepResult:
        main = self._main_page()
        if main is not None:
            self.page = main
            return StepResult(True, "이미 로그인됨")
        with self._login_clock():
            _progress("로그인")
            first = self._login_once(timeout_s)
            if first.ok or first.data.get("no_retry"):
                return first
            logger.warning("로그인 1차 실패 → {}초 뒤 한 번 더: {}", retry_gap, first.note)
            _progress("로그인 재시도 대기")
            time.sleep(retry_gap)
            _progress("로그인 재시도")
            second = self._login_once(timeout_s, reload=True)
            if second.ok:
                second.note += " (2번째 시도)"
            else:
                second.note = f"2회 시도 실패 — {second.note} (1차: {first.note})"
            return second

    def _login_once(self, timeout_s: int = LOGIN_WAIT_SEC, reload: bool = False) -> StepResult:
        main = self._main_page()
        if main is not None:
            self.page = main
            return StepResult(True, "이미 로그인됨")
        st = "reload" if reload else self.state()
        if st != "login":
            try:
                self.page.goto(self.cfg["main_url"], timeout=30000)
            except Exception as e:  # noqa: BLE001
                return self._fail("login", f"주소 열기 실패: {type(e).__name__}")
            self._settle()
            if self.state() == "logged_in":
                return StepResult(True, "이미 로그인됨(세션 유지)")
            if self.state() != "login":
                try:
                    self.page.goto(self.cfg["login_url"], timeout=30000)
                except Exception as e:  # noqa: BLE001
                    return self._fail("login", f"로그인 주소 열기 실패: {type(e).__name__}")
                self._settle()
        sec = self.dismiss_security()
        if sec is not None and not sec.ok:
            return sec
        uid, pw = self._creds()
        if not uid or not pw:
            res = self._fail("login", ".env GYEONGRI_ID / GYEONGRI_PW 비어 있음")
            res.data["no_retry"] = True
            return res
        # 로그인 폼이 늦게 뜨는 경우 — 비번 칸(또는 그 사이 세션이 살아 메인 화면)을 최대 LOGIN_FORM_SEC 기다림
        got = self.wait_for(lambda: self._visible_password() or self._main_page(), timeout=LOGIN_FORM_SEC, step=0.5)
        if got is not None and not isinstance(got, tuple):
            self.page = got
            return StepResult(True, "이미 로그인됨(늦게 뜸)")
        found = got
        if not found:
            return self._fail("login", f"로그인 화면인데 비밀번호 칸이 {LOGIN_FORM_SEC}초 안에 안 뜸 (주소 {self.page.url})")
        fr, pw_loc = found
        id_loc = self._id_field(fr)
        if id_loc is None:
            return self._fail("login", "아이디 칸 못 찾음")
        n_dialogs = len(self.dialogs)
        if not self._wait_clear(pw_loc):
            # 흔한 원인: 로그인 화면이 (연결 없을 때 세션 만료로) 저절로 열리며 로컬 네트워크 권한 풍선이 떠 요청이 멈춤.
            # 정책·권한을 다시 넣고 로그인 화면을 새로 열어 한 번 더 기다림
            logger.warning("로그인 화면 로딩 덮개가 안 걷힘 → 로컬 네트워크 권한 다시 주고 새로 고침")
            try:
                ensure_chrome_policy()
            except Exception:  # noqa: BLE001
                pass
            self._grant_local_network()
            try:
                self.page.goto(self.cfg["login_url"], timeout=30000)
            except Exception as e:  # noqa: BLE001
                return self._fail("login", f"로그인 화면 다시 열기 실패: {type(e).__name__}")
            self._settle()
            found = self._visible_password()
            if not found:
                return self._fail("login", f"새로 고친 로그인 화면에 비밀번호 칸 없음 (주소 {self.page.url})")
            fr, pw_loc = found
            id_loc = self._id_field(fr)
            if id_loc is None or not self._wait_clear(pw_loc):
                return self._fail("login", "로딩 덮개(스피너)가 새로 고친 뒤에도 15초 넘게 안 걷힘 "
                                           "(크롬 '로컬 네트워크 접근 허용' 풍선이 떠 있는지 확인)")
        try:
            self.pause()
            id_loc.fill(uid, timeout=5000)
            self.pause()
            pw_loc.fill(pw, timeout=5000)
            if not pw_loc.evaluate("e => e.value.length"):  # 키보드 보안 등으로 fill이 막힘 → 한 글자씩
                pw_loc.press_sequentially(pw, delay=60)
            filled = pw_loc.evaluate("e => e.value.length") > 0
        except Exception as e:  # noqa: BLE001
            return self._fail("login", f"아이디·비번 입력 실패: {type(e).__name__}")
        if not filled:
            return self._fail("login", "비밀번호 칸에 입력이 안 됨(키보드 보안 프로그램 의심)")
        self._wait_clear(pw_loc, 5)
        clicked, _ = self.click_text(["로그인", "login"], hover=False)
        if not clicked:
            pw_loc.press("Enter")
        deadline = time.time() + timeout_s
        handled: list[str] = []
        while time.time() < deadline:
            time.sleep(0.3)
            main = self._main_page()
            if main is not None:
                self.page = main
                self._settle()
                return StepResult(True, "로그인 완료" + (f" ({', '.join(handled)})" if handled else ""),
                                  data={"handled": handled})
            # 비밀번호 오류 → 다시 시도하지 않음 (잠김 방지) + 문자 하루 1회
            msgs = [d["message"] for d in self.dialogs[n_dialogs:]]
            if any(is_password_error(m) for m in msgs) or self._page_text_has(is_password_error):
                why = next((m for m in msgs if is_password_error(m)), "화면 문구")
                notifier_password_alert()
                res = self._fail("login", f"비밀번호 오류 — 재시도 안 함 ({_clean(why)[:80]})")
                res.data["password"] = True
                res.data["no_retry"] = True
                return res
            got = self.login_confirm()   # 중복 로그인 '기존 접속 종료 후 로그인' / 보안 '나중에' / 공지 '닫기'
            if got:
                handled.append(got)
                logger.info("로그인 뒤 확인창 처리: {}", got)
                continue
            sec = self.dismiss_security()
            if sec is not None and not sec.ok:
                return sec
        msgs = [d["message"] for d in self.dialogs[n_dialogs:]]
        why = ("알림: " + " / ".join(_clean(m)[:80] for m in msgs)) if msgs else f"주소 {self.page.url}"
        return self._fail("login", f"{timeout_s}초 안에 메인 화면(main_url) 도달 못 함 — {why}")

    def login_confirm(self) -> str:
        """로그인 버튼을 누른 뒤 뜨는 화면 안 확인창을 글자로 처리 → 누른 것 설명('' = 없음).
        ① 중복 로그인 '기존 접속 종료 후 로그인'류 (다른 PC 접속이 끊김 — 결과에 남김) ② 공지 '닫기/오늘 하루 보지 않기'.
        보안프로그램 '나중에'는 dismiss_security. (JS confirm 중복 로그인은 dialog_action이 확인)"""
        for fr in self._frames():
            try:
                cands = fr.evaluate(_JS_CANDS, [list(_DUP_LOGIN), None])
            except Exception:  # noqa: BLE001
                continue
            for c in cands:
                if dup_login_score(c["text"]):
                    try:
                        fr.locator(f'[data-gy-cand="{c["idx"]}"]').first.click(timeout=5000)
                    except Exception:  # noqa: BLE001
                        continue
                    self._settle()
                    logger.warning("경리나라 중복 로그인 확인창 → '{}' 누름 (같은 계정의 다른 접속이 끊김)", c["text"])
                    return f"중복 로그인: {c['text']}"
        if self.state() == "login":   # 로그인 화면 자체의 버튼은 건드리지 않음
            return ""
        hit = self._best_close(self.page, min_score=2)
        if hit:
            _, fr, c = hit
            try:
                fr.locator(f'[data-gy-close="{c["idx"]}"]').first.click(timeout=3000)
                return f"공지 닫기: {c['text'] or c['aria'] or c['title']}"
            except Exception:  # noqa: BLE001
                return ""
        return ""

    def logout(self) -> StepResult:
        """시험용: 화면의 '로그아웃'을 눌러 로그아웃 (확인창은 dialog_action이 처리)."""
        if self._main_page() is not None:
            self.page = self._main_page()
        ok, txt = self.click_text(["로그아웃", "logout"], hover=False, wait_s=2)
        if not ok:   # 글자 없는 전원(⏻) 아이콘 — title·alt·aria·class·id·onclick·href 로 찾음
            js = r"""() => { const hit = [...document.querySelectorAll('a,button,img,span,i,li')].find(e => {
                const s = [e.title, e.alt, e.getAttribute('aria-label'), e.className, e.id, e.getAttribute('onclick'),
                           e.getAttribute('href')].join(' ').toLowerCase(); const r = e.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && (s.includes('logout') || s.includes('로그아웃')); });
              if (!hit) return ''; hit.setAttribute('data-gy-logout', '1'); return hit.outerHTML.slice(0, 80); }"""
            for fr in self._frames():
                try:
                    html = fr.evaluate(js)
                except Exception:  # noqa: BLE001
                    continue
                if html:
                    try:
                        fr.locator('[data-gy-logout="1"]').first.click(timeout=5000)
                        ok, txt = True, html
                        self._settle()
                        break
                    except Exception:  # noqa: BLE001
                        continue
        if not ok:
            return self._fail("logout", "로그아웃 버튼 못 찾음")
        if not self.wait_for(lambda: self._main_page() is None, timeout=4):
            self.screenshot("logout_after_click")
            # 화면 안 확인창 'AI 경리나라를 종료하시겠습니까?' [로그아웃] [취소] — 글자가 정확히 '로그아웃'/'확인'인 버튼
            js2 = r"""() => { const bs = [...document.querySelectorAll('a,button,input[type=button],span')].filter(e => {
                const t = (e.innerText || e.value || '').replace(/\s+/g, ''); const r = e.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && ['로그아웃', '확인'].includes(t)
                       && !String(e.className).includes('btn_logout'); });
              const b = bs.pop(); if (!b) return false; b.setAttribute('data-gy-logout2', '1'); return true; }"""
            for fr in self._frames():
                try:
                    if fr.evaluate(js2):
                        fr.locator('[data-gy-logout2="1"]').first.click(timeout=5000)
                        txt += " → 확인창 '로그아웃'"
                        break
                except Exception:  # noqa: BLE001
                    continue
        if not self.wait_for(lambda: self._main_page() is None, timeout=15):
            return self._fail("logout", f"로그아웃 눌렀는데 메인 화면 그대로 ({txt[:60]})")
        return StepResult(True, f"로그아웃 → 주소 {self.page.url}")

    @staticmethod
    def _wait_clear(loc, secs: float = 15) -> bool:
        """요소 가운데가 덮개(로딩 스피너·딤)에 가려지지 않을 때까지 기다림."""
        js = """e => { const r = e.getBoundingClientRect();
          const t = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
          return !!t && (t === e || e.contains(t) || t.contains(e)); }"""
        end = time.time() + secs
        while time.time() < end:
            try:
                if loc.evaluate(js):
                    return True
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.5)
        return False

    def _id_field(self, fr):
        idx = fr.evaluate(r"""() => {
          const ins = [...document.querySelectorAll('input')].filter(e => {
            const t = (e.type || 'text').toLowerCase(); const r = e.getBoundingClientRect();
            return ['text','email','tel',''].includes(t) && r.width > 0 && r.height > 0; });
          const pw = document.querySelector('input[type=password]');
          let pick = ins.find(e => /(^|_)(id|user|login|usr|mem)/i.test((e.id || '') + ' ' + (e.name || '')));
          if (!pick && pw) pick = ins.filter(e => e.compareDocumentPosition(pw) & Node.DOCUMENT_POSITION_FOLLOWING).pop();
          if (!pick) pick = ins[0];
          if (!pick) return -1;
          document.querySelectorAll('[data-gy-id]').forEach(e => e.removeAttribute('data-gy-id'));
          pick.setAttribute('data-gy-id', '1'); return 1; }""")
        return fr.locator('[data-gy-id="1"]').first if idx == 1 else None

    # ------------------------------------------------------------------ 팝업
    def close_popups(self, max_n: int = 5) -> StepResult:
        """메인 위 공지·프로모션 팝업(새 창 포함)을 최대 max_n개 닫는다."""
        closed: list[str] = []
        tried: set[tuple] = set()
        main = self.page
        for _ in range(max_n * 2):
            if len(closed) >= max_n:
                break
            # ① 새 창 팝업 (작업 창 말고 다른 창)
            others = [p for p in self.context.pages if p is not main and not p.url.startswith("devtools://")
                      and p.url != "about:blank"]
            if others:
                p = others[0]
                label = f"새 창 {_clean(p.title() if not p.is_closed() else '')[:20] or p.url[:40]}"
                for want in (3, 2):
                    if p.is_closed():
                        break
                    self._click_close_in(p, min_score=want, exact=want)
                if not p.is_closed():
                    try:
                        p.close()
                    except Exception:  # noqa: BLE001
                        pass
                closed.append(label)
                continue
            # ② 화면 안 레이어 팝업
            hit = self._best_close(main)
            if not hit:
                break
            sc, fr, c = hit
            sig = (fr.url, c["text"], c["cls"], c["tag"])
            if sig in tried:
                return self._fail("popups", f"팝업 '{c['text'] or c['cls']}' 닫기를 눌러도 그대로 (닫은 것: {closed})")
            tried.add(sig)
            try:
                fr.locator(f'[data-gy-close="{c["idx"]}"]').first.click(timeout=4000)
            except Exception as e:  # noqa: BLE001
                return self._fail("popups", f"팝업 닫기 '{c['text'] or c['cls']}' 클릭 실패: {type(e).__name__}")
            self.wait_for(lambda: not fr.locator(f'[data-gy-close="{c["idx"]}"]:visible').count(), timeout=3)
            closed.append(c["text"] or c["aria"] or c["title"] or c["cls"][:20])
        left = self._best_close(main)
        if left and len(closed) >= max_n:
            return self._fail("popups", f"{max_n}개 닫았는데 팝업이 더 있음 (닫은 것: {closed})")
        return StepResult(True, f"{len(closed)}개 닫음" + (f": {', '.join(closed)}" if closed else ""),
                          data={"closed": closed})

    def _best_close(self, page, min_score: int = 1):
        best = None
        for fr in self._frames(page):
            try:
                cands = fr.evaluate(_JS_CLOSE_CANDS)
            except Exception:  # noqa: BLE001
                continue
            for c in cands:
                sc = close_score(c["text"], c["aria"], c["cls"], c["title"])
                if sc >= min_score and (best is None or sc > best[0]):
                    best = (sc, fr, c)
        return best

    def _click_close_in(self, page, min_score: int, exact: int | None = None) -> bool:
        hit = self._best_close(page, min_score)
        if not hit or (exact is not None and hit[0] != exact):
            return False
        _, fr, c = hit
        try:
            fr.locator(f'[data-gy-close="{c["idx"]}"]').first.click(timeout=3000)
            self.wait_for(lambda: page.is_closed() or not fr.locator(f'[data-gy-close="{c["idx"]}"]:visible').count(),
                          timeout=3)
            return True
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ 메뉴 이동
    def goto_menu(self, key: str) -> StepResult:
        """sheets.yaml gyeongri.menu.<key> 의 경로들(글자 목록)을 차례로 시도 — 경로의 글자를 순서대로 눌러 들어간다."""
        res = self.run_paths(self.cfg["menu"].get(key) or [])
        if not res.ok and self.state() == "login":
            # 세션이 서버에서 끊겼는데 크롬 탭엔 예전 메인 화면이 남아 '이미 로그인됨'으로 보인 경우 — 메뉴를 누르면
            # 로그인 화면으로 넘어감(2026-11-30 12:46). 다시 로그인하고 한 번 더.
            logger.warning("메뉴 '{}' 누르는 중 로그인 화면으로 넘어감(세션 끊김) → 다시 로그인 후 한 번 더", key)
            login = self.ensure_logged_in()
            if not login.ok:
                return StepResult(False, "메뉴 중 세션 끊김 → 다시 로그인 실패: " + login.note, login.screenshot,
                                  data={"step": "login"})
            res = self.run_paths(self.cfg["menu"].get(key) or [])
        return res if res.ok else self._fail(key, "메뉴 못 찾음: " + res.note)

    def run_paths(self, paths: list[list[str]]) -> StepResult:
        """경로들(각 경로 = 글자 칸 목록, '글자@CSS' 가능)을 차례로 시도. 처음 끝까지 눌린 경로로 성공."""
        tried = []
        start = self.page
        for path in paths:
            self.page = start
            done = []
            for step in path:
                text, scope = parse_step(step)
                ok, txt = self.click_text([text], scope=scope, wait_s=10)
                if not ok:
                    break
                done.append(txt)
            if len(done) == len(path):
                return StepResult(True, " → ".join(done), data={"path": done})
            tried.append(" → ".join(parse_step(x)[0] for x in path) + (f" ('{done[-1]}'까지)" if done else ""))
        return StepResult(False, " | ".join(tried))

    def list_rows(self) -> list[dict]:
        """목록 화면 줄마다 숨은 데이터(sheets.yaml gyeongri.list.row_data — URL 인코딩 JSON) → dict 목록."""
        import json
        from urllib.parse import unquote
        sel = self.cfg["list"].get("row_data")
        rows = []
        for fr in self._frames():
            try:
                vals = fr.evaluate("(s) => [...document.querySelectorAll(s)].map(e => e.value)", sel)
            except Exception:  # noqa: BLE001
                continue
            for v in vals:
                try:
                    rows.append(json.loads(unquote(v)))
                except ValueError:
                    pass
        return rows

    def goto_excel_upload(self) -> StepResult:
        return self.goto_menu("excel_upload")

    def goto_statement_list(self) -> StepResult:
        return self.goto_menu("statement_list")

    # ------------------------------------------------------------------ dump
    def snapshot(self, name: str) -> dict:
        pages = []
        for i, p in enumerate(self.context.pages):
            if p.url.startswith("devtools://"):
                continue
            frames = []
            for j, fr in enumerate(p.frames):
                depth, par = 0, fr.parent_frame
                while par is not None:
                    depth, par = depth + 1, par.parent_frame
                info = {"index": j, "depth": depth, "name": fr.name, "url": fr.url, "elements": []}
                try:
                    got = fr.evaluate(_JS_COLLECT)
                    info["elements"], info["body_text"] = got["elements"], got["body_text"]
                except Exception as e:  # noqa: BLE001
                    info["error"] = type(e).__name__
                frames.append(info)
            try:
                title = p.title()
            except Exception:  # noqa: BLE001
                title = ""
            pages.append({"index": i, "url": p.url, "title": title, "active": p is self.page, "frames": frames})
        return {"name": name, "time": _ts(), "pages": pages, "dialogs": list(self.dialogs)}

    def dump(self, name: str) -> StepResult:
        snap = self.snapshot(name)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        path = self.out_dir / f"web_{_safe_name(name)}_{snap['time']}.txt"
        path.write_text(format_dump(snap), encoding="utf-8")
        shot = self.screenshot(name)
        s = summarize_dump(snap)
        return StepResult(True, f"{path.name}", shot, data={"summary": s, "path": str(path)})

    # ------------------------------------------------------------------ 파일 선택창
    def probe_file_chooser(self, targets=("파일열기", "파일선택", "찾아보기", "파일 찾기"), wait_s: float = 8) -> StepResult:
        """업로드 화면의 '파일열기'를 눌러 파일 input이 어디에 생기는지 본다(새 창·프레임 포함). 파일은 넣지 않는다.
        경리나라: 새 창 fileupload_0001_04.act 에 input#ATTFILE + '확인'(부모창 콜백). 확인 후 그 새 창은 닫는다.
        input 없이 브라우저 파일 선택창만 뜨는 방식이면 그것도 가로채 본다."""
        work = self.page
        before = set(id(p) for p in self.context.pages)
        chooser = []
        def handler(fc):
            chooser.append(fc)
        work.on("filechooser", handler)
        try:
            ok, txt = self.click_text(list(targets), hover=False)
            if not ok:
                return self._fail("file_chooser", "파일열기 버튼 못 찾음" + (f" ({txt})" if txt else ""))
            found, end = [], time.time() + wait_s
            while time.time() < end and not found and not chooser:
                for pg in self.context.pages:
                    for fr in pg.frames:
                        try:
                            n = fr.locator("input[type=file]").count()
                        except Exception:  # noqa: BLE001
                            continue
                        if n:
                            found.append((pg, fr.url))
                time.sleep(0.5)
        finally:
            try:
                work.remove_listener("filechooser", handler)
            except Exception:  # noqa: BLE001
                pass
        new = [p for p in self.context.pages if id(p) not in before]
        shot = self.screenshot("file_popup", page=new[-1]) if new else ""
        for p in new:
            try:
                p.close()
            except Exception:  # noqa: BLE001
                pass
        self.page = work
        if found:
            pg, url = found[0]
            where = "새 창" if id(pg) not in before else "같은 창"
            return StepResult(True, f"'{txt}' → {where} {url.split('?')[0].rsplit('/', 1)[-1]} 에 파일 input "
                              "(set_input_files로 넣을 수 있음, 이번엔 안 넣음 · 창 닫음)", shot, data={"url": url})
        if chooser:
            return StepResult(True, f"'{txt}' → 브라우저 파일 선택창 가로챔 (파일은 안 넣음)", shot)
        return self._fail("file_chooser", f"'{txt}' 눌렀는데 파일 input도 파일 선택창도 없음 — 로컬 프로그램 창일 수 있음")

    # ------------------------------------------------------------------ 인쇄 확인
    def install_print_hook(self) -> None:
        """window.print 를 '횟수만 세기'로 바꾼다(지금 열린 모든 프레임 + 이후 열리는 문서)."""
        if not self.print_hook:
            self.context.add_init_script(_JS_PRINT_HOOK)
            self.print_hook = True
        for p in self.context.pages:
            for fr in p.frames:
                try:
                    fr.evaluate(_JS_PRINT_HOOK)
                except Exception:  # noqa: BLE001
                    pass

    def _print_calls(self) -> int:
        n = 0
        for p in self.context.pages:
            for fr in p.frames:
                try:
                    n += int(fr.evaluate("() => window.__gyPrintCalls || 0") or 0)
                except Exception:  # noqa: BLE001
                    pass
        return n

    def _row_checkbox(self):
        sel = self.cfg["print"].get("row_checkbox")
        for fr in self._frames():
            try:
                loc = fr.locator(f"{sel}:visible")
                if loc.count():
                    return loc.first
            except Exception:  # noqa: BLE001
                continue
        return None

    def probe_print(self, wait_ms: int = 6000) -> StepResult:
        """인쇄 메뉴(sheets.yaml gyeongri.print.path)를 눌러 무엇이 뜨는지만 본다(window.print 막음).
        선택 없이 먼저 → 반응이 알림뿐이거나 없으면 첫 줄만 체크하고 한 번 더(끝나면 체크 해제).
        새 창은 dump·스크린샷 후 닫는다."""
        work = self.page
        first = self._probe_print_once(wait_ms, "선택 없음")
        d = first.data
        if not first.ok or d.get("new_pages") or d.get("print_calls") or d.get("pdf") or d.get("downloads"):
            return first
        self.page = work
        try:
            work.keyboard.press("Escape")
        except Exception:  # noqa: BLE001
            pass
        box = self._row_checkbox()
        if box is None:
            return StepResult(True, first.note + " | 줄 체크칸 못 찾아 재시도 안 함", first.screenshot, first.data)
        try:
            box.check(timeout=3000)
        except Exception as e:  # noqa: BLE001
            return StepResult(True, first.note + f" | 첫 줄 체크 실패 {type(e).__name__}", first.screenshot, first.data)
        second = self._probe_print_once(wait_ms, "첫 줄 체크")
        second.note = first.note + " | " + second.note
        second.data["first"] = first.data
        box = self._row_checkbox()
        try:
            if box is not None and box.is_checked():
                box.uncheck(timeout=3000)
        except Exception:  # noqa: BLE001
            pass
        return second

    def _probe_print_once(self, wait_ms: int, label: str) -> StepResult:
        self.install_print_hook()
        base = self._print_calls()
        new_pages, downloads, pdfs = [], [], []
        n_dialogs = len(self.dialogs)

        def on_page(p):
            new_pages.append(p)
            p.on("download", lambda d: downloads.append(d.suggested_filename))

        def on_resp(r):
            try:
                if "pdf" in (r.headers.get("content-type") or "").lower():
                    pdfs.append(r.url[:100])
            except Exception:  # noqa: BLE001
                pass

        for p in self.context.pages:
            p.on("download", lambda d: downloads.append(d.suggested_filename))
        self.context.on("page", on_page)
        self.context.on("response", on_resp)
        work = self.page
        try:
            res = self.run_paths(self.cfg["print"].get("path") or [])
            if not res.ok:
                return self._fail("print", "인쇄 메뉴 못 찾음: " + res.note)
            txt = res.note
            # 반응(새 창·알림·window.print·PDF·다운로드)이 보이면 바로, 없으면 wait_ms 까지
            self.wait_for(lambda: new_pages or downloads or pdfs or len(self.dialogs) > n_dialogs
                          or self._print_calls() > base, timeout=wait_ms / 1000)
        finally:
            for ev, fn in (("page", on_page), ("response", on_resp)):
                try:
                    self.context.remove_listener(ev, fn)
                except Exception:  # noqa: BLE001
                    pass
        calls = self._print_calls() - base
        urls = []
        for p in new_pages:
            try:
                p.wait_for_load_state("domcontentloaded", timeout=8000)
            except Exception:  # noqa: BLE001
                pass
            urls.append(p.url[:100])
            if "pdf" in p.url.lower():
                pdfs.append(p.url[:100])
        msgs = [d["message"] for d in self.dialogs[n_dialogs:]]
        viewer = []
        for p in new_pages:
            for fr in ([] if p.is_closed() else p.frames):
                try:
                    viewer += fr.evaluate(_JS_VIEWER_BUTTONS)
                except Exception:  # noqa: BLE001
                    pass
        viewer = list(dict.fromkeys(viewer))
        desc = describe_print_result(urls, downloads, pdfs, calls, msgs, viewer)
        shots = []
        snap_res = self.dump(f"print_result_{label}")
        for k, p in enumerate(new_pages):
            if not p.is_closed():
                shots.append(self.screenshot(f"print_window{k}", page=p))
        for p in new_pages:
            if not p.is_closed():
                try:
                    p.close()
                except Exception:  # noqa: BLE001
                    pass
        self.page = work if not work.is_closed() else (self._main_page() or self.context.pages[0])
        return StepResult(True, f"[{label}] {txt} → {desc}", snap_res.screenshot,
                          data={"new_pages": urls, "downloads": downloads, "pdf": pdfs, "print_calls": calls,
                                "viewer_buttons": viewer,
                                "dialogs": msgs, "dump": snap_res.data.get("path"), "window_shots": shots})

    # ================================================================== 인쇄 (명세표번호로)
    def _viewer_pages(self) -> list:
        url = self.cfg["print"]["viewer_url"]
        out = []
        for p in self.context.pages:
            try:
                if not p.is_closed() and (url in p.url or url in p.main_frame.url or p.url.startswith("chrome://print")):
                    out.append(p)
            except Exception:  # noqa: BLE001
                continue
        return out

    def close_viewers(self) -> int:
        """남아 있는 OZ 뷰어 창 닫기 (같은 이름 창이면 사이트가 새 창 대신 재사용해 버림)."""
        n = 0
        for p in self._viewer_pages():
            try:
                p.close()
                n += 1
            except Exception:  # noqa: BLE001
                pass
        return n

    def _uncheck_rows(self, fr) -> None:
        boxes = fr.locator(f"{self.cfg['print']['row_checkbox']}:checked")
        for _ in range(boxes.count()):
            try:
                boxes.first.uncheck(timeout=3000)
            except Exception:  # noqa: BLE001
                break

    def pdf_path(self, no: str, client: str, total: int, day: datetime | None = None) -> Path:
        """보관 경로 data/printed/YYYYMM/<명세표번호>_<거래처>_<금액>.pdf."""
        base = Path(self.cfg["print"].get("pdf_dir") or "data/printed")
        base = base if base.is_absolute() else ROOT / base
        return base / f"{(day or datetime.now()):%Y%m}" / f"{no}_{_safe_name(client)}_{int(total)}.pdf"

    def print_statements(self, nos: list[str], dates: dict[str, str] | None = None,
                         queue=None, sender=None, clients: dict[str, str] | None = None) -> list[dict] | StepResult:
        """명세표번호마다 한 장씩: 목록에서 그 줄만 체크 → ☰ 인쇄 → 거래명세표 인쇄 → 전체 → 새 창 OZ 뷰어 →
        툴바 저장(디스크) → OZ '저장' 대화상자 파일 형식 PDF → 확인 → 다운로드(PDF, data/printed/ 에 보관) →
        SumatraPDF 로 기본 프린터에 조용히 인쇄 → 대기열에 작업이 생겼다 빠지거나 스풀러 인쇄 수가 늘면 성공.
        clients: 명세표번호 → 우리 DB 정식명 (오른쪽 위 거래처명 스탬프, 없으면 경리나라 목록 거래처).
        → [{no, ok, reason, seconds, pdf, pages, queue}] / 화면·프린터 준비 실패면 StepResult."""
        from gyeongri.printer import PrinterQueue, SumatraSender
        pc = self.cfg["print"]
        try:
            queue = queue or PrinterQueue(str(pc.get("statement_printer") or "").strip() or None)
            ready = queue.check_ready()
            sender = sender or SumatraSender(printer=getattr(queue, "name", None))   # -print-to "<큐>" (비면 기본 프린터 이름)
        except Exception as e:  # noqa: BLE001
            return StepResult(False, f"프린터 준비 실패: {type(e).__name__}: {e}"[:120], data={"step": "printer"})
        if ready:
            return StepResult(False, f"프린터 {ready}", data={"step": "printer"})
        found = self.locate([str(n) for n in nos], dates)
        if isinstance(found, StepResult):
            return found
        out = []
        for no in map(str, nos):
            if no not in found:
                out.append({"no": no, "ok": False, "reason": "목록에서 못 찾음", "seconds": 0.0})
                continue
            ready = queue.check_ready()
            if ready:
                out.append({"no": no, "ok": False, "reason": f"프린터 {ready}", "seconds": 0.0})
                continue
            if self.print_progress is not None:   # 감시견(hangwatch)에 장마다 소식
                try:
                    self.print_progress(f"인쇄 {no}")
                except Exception:  # noqa: BLE001
                    pass
            try:
                out.append(self._print_one(no, found[no], queue, sender, float(pc.get("queue_wait_sec") or 60),
                                            dates, (clients or {}).get(no)))
            except Exception as e:  # noqa: BLE001 — 한 장 실패가 나머지를 막지 않게
                logger.exception("인쇄 예외 {}", no)
                out.append({"no": no, "ok": False, "reason": f"예외 {type(e).__name__}", "seconds": 0.0})
                self.close_viewers()
        return out

    def download_pdf(self, no: str, row: dict, dates: dict[str, str] | None = None) -> tuple[Path | None, str]:
        """목록 줄 → OZ 뷰어 → 저장 → PDF 다운로드 → 보관 경로. (경로, '') 또는 (None, 실패 사유)."""
        pc = self.cfg["print"]
        fr, idx = self.show_row(no, dates)
        if fr is None:
            return None, "목록 화면 아님"
        if idx < 0:
            return None, "목록 줄 위치 못 찾음"
        self._uncheck_rows(fr)   # 그 한 줄만
        box = fr.locator(self.cfg["list"]["row"]).nth(idx).locator("input[type=checkbox]").first
        self.pause()
        box.check(timeout=4000)
        new_pages: list = []

        def on_page(p):
            new_pages.append(p)

        self.context.on("page", on_page)
        try:
            res = self.run_paths(pc.get("path") or [])
            if not res.ok:
                return None, "인쇄 메뉴 못 찾음: " + res.note
            viewer = self.wait_for(lambda: (new_pages or self._viewer_pages() or [None])[0], timeout=20)
            if viewer is None:
                return None, "인쇄 뷰어 창이 안 뜸"
            btn = viewer.locator(pc["save_button"])
            if not self.wait_for(lambda: btn.count() > 0 and btn.first.is_visible(), timeout=45):
                return None, "뷰어 저장 버튼이 안 보임"
            self._settle(viewer, 1000)
            self.pause()
            btn.first.click(timeout=5000)
            dlg = viewer.locator(pc["save_dialog"])
            if not self.wait_for(lambda: dlg.count() > 0, timeout=15):
                return None, "OZ 저장 대화상자가 안 뜸"
            sel = dlg.first.locator("select")
            if sel.count():
                labels = sel.first.locator("option").all_inner_texts()
                pdf = next((t for t in labels if "pdf" in t.lower()), None)
                if pdf is None:
                    return None, "저장 형식에 PDF 없음"
                sel.first.select_option(label=pdf)
            self.pause()
            with viewer.expect_download(timeout=60000) as d:
                dlg.first.locator("button", has_text="확인").first.click(timeout=5000)
            dest = self.pdf_path(no, row.get("client") or "", int(row.get("total") or 0))
            dest.parent.mkdir(parents=True, exist_ok=True)
            d.value.save_as(str(dest))
            return dest, ""
        finally:
            try:
                self.context.remove_listener("page", on_page)
            except Exception:  # noqa: BLE001
                pass

    def _print_one(self, no: str, row: dict, queue, sender, wait_sec: float,
                   dates: dict[str, str] | None = None, client: str | None = None) -> dict:
        from gyeongri.printer import pdf_pages
        t0 = time.monotonic()
        out = {"no": no, "ok": False, "reason": "", "seconds": 0.0}

        def download():
            work = self.page
            self.close_viewers()
            try:
                return self.download_pdf(no, row, dates)
            finally:
                self.close_viewers()
                self.page = work if work is not None and not work.is_closed() else (self._main_page() or self.page)
                try:
                    fr = self._list_frame()
                    if fr is not None:
                        self._uncheck_rows(fr)
                except Exception:  # noqa: BLE001
                    pass
        # PDF 받기(브라우저)만 크래시 감시·1회 재시도 — 프린터로 보내는 건 그 뒤라 중복 인쇄 없음
        got = self.guard("print", download)
        pdf, why = (None, got.note) if isinstance(got, StepResult) else got
        if pdf is None:
            r = self._fail("print", f"{no} {why}")
            out.update(reason=why, screenshot=r.screenshot, seconds=round(time.monotonic() - t0, 1))
            return out
        pages = pdf_pages(pdf)
        out.update(pdf=str(pdf), pages=pages, download_sec=round(time.monotonic() - t0, 1))
        if pages == 0:
            out.update(reason="받은 PDF가 비었거나 깨짐", seconds=round(time.monotonic() - t0, 1))
            return out
        if pages != 1:
            logger.warning("인쇄 {} PDF {}쪽 (1쪽 예상) — 그대로 인쇄", no, pages)
        # 오른쪽 위 거래처명 스탬프: 사본 <원본명>_인쇄.pdf (원본은 보관 그대로), 실패면 원본 + WARNING
        from gyeongri.stamp import stamp_for_print
        to_print = stamp_for_print(pdf, client or row.get("client") or "", self.cfg.get("stamp"))
        out["stamped"] = str(to_print) if to_print != pdf else ""
        margin = self.cfg.get("print_margin_mm")
        try:   # gyeongri.print_margin_mm 이 0이 아니면 평행이동한 사본을 인쇄 (보관 PDF는 원본 그대로)
            from gyeongri.printer import apply_margin
            to_print = apply_margin(to_print, margin, ROOT / "data" / "print_tmp")
        except Exception as e:  # noqa: BLE001
            logger.warning("인쇄 여백 적용 실패 — 원본 그대로 인쇄: {}", e)
        before = queue.job_ids()              # 인쇄 명령 전: 대기열·스풀러 인쇄 수
        proc = sender.start(to_print)
        w = queue.watch(before, timeout=wait_sec, appear_timeout=min(30.0, wait_sec))
        rc, err = sender.finish(proc)
        out["queue"] = w.summary()
        out.update(ok=w.ok, reason=w.reason, job=w.job)
        if not w.ok and err:
            out["reason"] = f"{w.reason} / {err}"
        out["seconds"] = round(time.monotonic() - t0, 1)
        logger.info("인쇄 {} → {} ({}초) PDF {} {}쪽, {}", no, "성공" if out["ok"] else f"실패({out['reason']})",
                    out["seconds"], pdf, pages, out["queue"])
        return out

    # ================================================================== 목록 조회
    def _list_frame(self):
        for fr in self._frames():
            if fr.locator(self.cfg["list"]["start"]).count():
                return fr
        return None

    def open_statement_list(self) -> StepResult:
        """매출거래명세표 목록 화면 (이미 있으면 그대로)."""
        if self._list_frame() is not None:
            return StepResult(True, "목록 화면")
        res = self.goto_statement_list()
        if not res.ok:
            return res
        if self.wait_for(self._list_frame, timeout=15) is None:
            return self._fail("list", "목록 화면의 날짜 칸이 안 보임")
        return StepResult(True, res.note)

    def _close_datepicker(self, fr) -> None:
        btn = fr.locator("#ui-datepicker-div button:visible", has_text="닫기")
        if btn.count():
            self.pause()
            btn.first.click(timeout=3000)

    def _type_date(self, fr, sel: str, value: str) -> None:
        loc = fr.locator(sel)
        self.pause()
        loc.click(timeout=5000)
        loc.press("Control+a")
        loc.type(value, delay=40)
        self._close_datepicker(fr)

    def set_list_dates(self, start: str, end: str) -> StepResult:
        """목록 기간을 '직접입력'으로 start~end (YYYY-MM-DD). 끝 날짜를 넣고 달력을 닫으면 자동 조회된다
        (안 되면 검색 버튼). 조회 응답(list.search_api)이 오면 바로 진행."""
        lc = self.cfg["list"]
        fr = self._list_frame()
        if fr is None:
            return self._fail("list_dates", "목록 화면 아님")
        cur = fr.evaluate("([a, b]) => [document.querySelector(a).value, document.querySelector(b).value]",
                          [lc["start"], lc["end"]])
        if cur == [start, end]:
            return StepResult(True, f"기간 그대로 {start}~{end}")
        self._close_datepicker(fr)
        try:
            self.pause()
            fr.locator(lc["period_combo"]).first.click(timeout=5000)
            direct = self.wait_for(lambda: fr.locator("a:visible", has_text=lc["direct"]).first
                                   if fr.locator("a:visible", has_text=lc["direct"]).count() else None, timeout=5)
            if direct is None:
                return self._fail("list_dates", f"기간 선택에 '{lc['direct']}' 없음")
            self.pause()
            direct.click(timeout=3000)
            self._type_date(fr, lc["start"], start)
            with self.page.expect_response(lambda r: lc["search_api"] in r.url, timeout=8000):
                self._type_date(fr, lc["end"], end)
        except Exception as e:  # noqa: BLE001  — 자동 조회가 없으면 검색 버튼
            if "Timeout" not in type(e).__name__:
                return self._fail("list_dates", f"기간 입력 실패: {type(e).__name__}: {str(e)[:120]}")
            try:
                with self.page.expect_response(lambda r: lc["search_api"] in r.url, timeout=10000):
                    self.pause()
                    fr.locator(lc["search"]).click(timeout=5000)
            except Exception as e2:  # noqa: BLE001
                return self._fail("list_dates", f"조회 응답 없음: {type(e2).__name__}")
        self._settle()
        got = fr.evaluate("([a, b]) => [document.querySelector(a).value, document.querySelector(b).value]",
                          [lc["start"], lc["end"]])
        if got != [start, end]:
            return self._fail("list_dates", f"기간이 {got[0]}~{got[1]} 로 남음 (원하는 값 {start}~{end})")
        return StepResult(True, f"기간 {start}~{end}")

    _JS_ROWS = r"""([rowSel, dataSel, iconSel]) => [...document.querySelectorAll(rowSel)].map(tr => {
        const d = tr.querySelector(dataSel) || tr.querySelector('input#data');
        const ic = tr.querySelector(iconSel);
        return {data: d ? d.value : '', icon: ic ? (ic.className || '') : ''}; })"""

    def _row_data_inner(self) -> str:
        """list.row_data('tr#dataOneRow input#data')에서 줄 안쪽 부분('input#data')."""
        lc = self.cfg["list"]
        rd = lc["row_data"]
        return rd[len(lc["row"]):].strip() if rd.startswith(lc["row"]) else rd.split()[-1]

    def _list_total(self, fr) -> int | None:
        txt = fr.evaluate(r"() => (document.body.innerText.match(/총\s*([\d,]+)\s*건/) || ['', ''])[1]")
        return int(txt.replace(",", "")) if txt else None

    def read_list(self) -> list[dict]:
        """지금 목록에 뜬 줄 전부 → row_summary 목록. '총 n건'보다 적게 떠 있으면 표를 끝까지 내려 더 불러온다."""
        from urllib.parse import unquote

        from gyeongri.statements import row_summary
        lc, cc = self.cfg["list"], self.cfg["color"]
        fr = self._list_frame()
        if fr is None:
            return []
        total = self._list_total(fr)
        for _ in range(30):
            n = fr.locator(lc["row"]).count()
            if total is None or n >= total:
                break
            before = n
            fr.evaluate(r"""(sel) => { const tr = document.querySelector(sel); let p = tr && tr.parentElement;
                while (p && p.scrollHeight <= p.clientHeight + 2) p = p.parentElement;
                if (p) { p.scrollTop = p.scrollHeight; p.dispatchEvent(new Event('scroll')); } }""", lc["row"])
            if not self.wait_for(lambda: fr.locator(lc["row"]).count() > before, timeout=6):
                break
        out = []
        for r in fr.evaluate(self._JS_ROWS, [lc["row"], self._row_data_inner(), cc["icon"]]):
            try:
                data = json.loads(unquote(r["data"]))
            except ValueError:
                continue
            out.append(row_summary(data, r["icon"]))
        return out

    def find_statements(self, day: str, client: str | None = None, total: int | None = None,
                        end: str | None = None) -> list[dict] | StepResult:
        """매출거래명세표 목록에서 날짜(~end)·거래처(이름 또는 사업자번호)·합계로 찾기.
        → [{no(명세표번호=TRANS_STAT_SEQ), date, client, reg_no, total, color, color_label, manager, …}]
        실패하면 StepResult(ok=False). 크롬 탭 크래시면 새 탭으로 복구해 한 번 더(읽기만이라 안전)."""
        return self.guard("find", lambda: self._find_statements(day, client, total, end))

    def _find_statements(self, day: str, client: str | None = None, total: int | None = None,
                         end: str | None = None) -> list[dict] | StepResult:
        from gyeongri.statements import match_row, norm_date
        day = norm_date(day)
        end = norm_date(end) if end else day
        res = self.open_statement_list()
        if not res.ok:
            return res
        res = self.set_list_dates(day, end)
        if not res.ok:
            return res
        rows = self.read_list()
        return [r for r in rows if match_row(r, None, client, total) and day <= r["date"] <= end]

    def _row_index(self, fr, no: str) -> int:
        from urllib.parse import unquote
        lc = self.cfg["list"]
        vals = fr.evaluate(self._JS_ROWS, [lc["row"], self._row_data_inner(), self.cfg["color"]["icon"]])
        for i, r in enumerate(vals):
            try:
                if str(json.loads(unquote(r["data"])).get("TRANS_STAT_SEQ", "")).strip() == no:
                    return i
            except ValueError:
                continue
        return -1

    def _seen_range(self) -> dict[str, tuple[str, str]]:
        if not hasattr(self, "_ranges"):
            self._ranges: dict[str, tuple[str, str]] = {}
        return self._ranges

    def show_row(self, no: str, dates: dict[str, str] | None = None):
        """그 번호의 줄을 지금 목록에 띄우고 → (목록 frame, 줄 index). 지금 화면에 있으면 그대로, 없으면 조회 기간을
        넓혀 가며: locate 가 찾았던 기간 → locate_ranges(기록된 명세표 일자 → 번호 앞 8자리 등록일 → 92일 전~오늘+31일).
        날짜 하나만 보고 포기하지 않는다. 못 찾으면 (frame 또는 None, -1)."""
        from gyeongri.statements import locate_ranges
        no = str(no)
        fr = self._list_frame()
        if fr is not None:
            idx = self._row_index(fr, no)
            if idx >= 0:
                return fr, idx
        tried: list[tuple[str, str]] = []
        first = self._seen_range().get(no)
        for a, b in ([first] if first else []) + [(a, b) for a, b, _ in locate_ranges([no], dates or {})]:
            if (a, b) in tried:
                continue
            tried.append((a, b))
            rows = self.find_statements(a, end=b)   # 기간 설정 + 끝까지 불러오기(read_list)
            if isinstance(rows, StepResult):
                return self._list_frame(), -1
            if not any(r["no"] == no for r in rows):
                continue
            fr = self._list_frame()
            idx = self._row_index(fr, no) if fr is not None else -1
            if idx >= 0:
                self._seen_range()[no] = (a, b)
                return fr, idx
        logger.warning("명세표 {} 목록 줄 못 띄움 (기간 {})", no, ", ".join(f"{a}~{b}" for a, b in tried))
        return self._list_frame(), -1

    def locate(self, nos: list[str], dates: dict[str, str] | None = None) -> dict[str, dict] | StepResult:
        """명세표번호(TRANS_STAT_SEQ)로 목록 줄 찾기 — 날짜·거래처·합계로 맞추지 않는다. 사람이 거래일을 바꿔도 따라가도록
        조회 기간을 넓혀 가며(locate_ranges) 번호가 다 나올 때까지. → {번호: 줄 요약}. 못 찾은 번호는 빠질 뿐 오류 아님
        (지워졌거나 범위 밖). 화면 조작 자체가 실패하면 StepResult."""
        from gyeongri.statements import locate_ranges
        found: dict[str, dict] = {}
        pending = [str(n) for n in nos]
        for a, b, group in locate_ranges(pending, dates or {}):
            want = [n for n in group if n not in found]
            if not want:
                continue
            rows = self.find_statements(a, end=b)
            if isinstance(rows, StepResult):
                return rows
            for r in rows:
                if r["no"] in want:
                    found[r["no"]] = r
                    self._seen_range()[r["no"]] = (a, b)   # show_row 가 그 줄을 다시 띄울 때 먼저 쓰는 기간
            if all(n in found for n in pending):
                break
        missing = [n for n in pending if n not in found]
        if missing:
            logger.info("명세표번호 {}개 목록에서 못 찾음(지워졌거나 범위 밖): {}", len(missing), ", ".join(missing))
        return found

    # ================================================================== 거래처 목록 (거래처조회)
    # 거래처조회 화면(trco_m001_01)이 목록을 받는 요청 trco_0005_04_l001.jct (_JSON_ = URL 인코딩 두 번 한 JSON,
    # 줄마다 TRCO_CMNM·TRCO_BSNN_NO·TRCO_RPPR_NM·TRCO_RPRS_BSUN_POST_ADRS/DTL_ADRS·TRCO_RPRS_TLPH/CELL …).
    # 화면이 20줄씩 스크롤로 부르는 것을 같은 프레임 안에서 같은 요청으로 차례로 부른다 (읽기 전용).
    _JS_TRCO_PAGE = r"""async ([url, q]) => {
        const body = '_JSON_=' + encodeURIComponent(encodeURIComponent(JSON.stringify(q)));
        const r = await fetch(url, {method: 'POST', credentials: 'same-origin', body,
            headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
                      'X-Requested-With': 'XMLHttpRequest'}});
        const buf = await r.arrayBuffer();
        let t;
        try { t = new TextDecoder('utf-8', {fatal: true}).decode(buf); }
        catch (e) { t = new TextDecoder('euc-kr').decode(buf); }
        return {status: r.status, text: t}; }"""

    def _client_list_frame(self):
        for fr in self._frames():
            try:
                if "trco_m001_01" in fr.url or fr.locator("#trco_add").count():
                    return fr
            except Exception:  # noqa: BLE001
                continue
        return None

    def open_client_list(self) -> StepResult:
        """거래처 → 거래처조회 화면 (이미 있으면 그대로)."""
        if self._client_list_frame() is not None:
            return StepResult(True, "거래처조회 화면")
        res = self.run_paths(self.cfg["menu"].get("client_list") or [["거래처", "거래처조회"], ["거래처"]])
        fr = self.wait_for(self._client_list_frame, timeout=15)
        if fr is None:
            return self._fail("client_list", "거래처조회 화면이 안 보임: " + res.note)
        self._settle()
        return StepResult(True, res.note or "거래처조회")

    def read_client_list(self, page_size: int = 100, max_pages: int = 200) -> dict | StepResult:
        """거래처조회 목록 전부 → {'rows': [원본 줄 dict…], 'total': 화면 총 건수, 'dump': 화면 글자 기록 파일}.
        화면 글자 기록은 probe 와 같은 방식(web.dump → data/probe/web_client_list_*.txt + png)."""
        res = self.open_client_list()
        if not res.ok:
            return res
        self._settle(ms=1500)
        d = self.dump("client_list")
        fr = self._client_list_frame()
        if fr is None:
            return self._fail("client_list", "거래처조회 프레임 없음")
        url = "/" + self.cfg.get("client_list_api", "trco_0005_04_l001.jct").lstrip("/")
        rows: dict[str, dict] = {}
        total = None
        for page in range(1, max_pages + 1):
            q = {"PAGE_PER_CNT": page_size, "PAGE_NO": page, "INQY_DSNC": "1", "GRP_CD": "", "TRCO_CMNM": "",
                 "SRT_NM": "ACVT_DTTM", "SRT_COLOR": "", "LNP_WAY": "D", "TAB": ""}
            got, why = None, ""
            for _ in range(4):   # 메뉴를 막 눌렀으면 프레임이 다시 로드되며 실행 문맥이 사라질 수 있음 → 안정 후 다시
                try:
                    got = fr.evaluate(self._JS_TRCO_PAGE, [url, q])
                    break
                except Exception as e:  # noqa: BLE001
                    why = f"{type(e).__name__}: {str(e)[:100]}"
                    self._settle(ms=1500)
                    fr = self.wait_for(self._client_list_frame, timeout=10) or fr
            if got is None:
                return self._fail("client_list", f"목록 {page}쪽 요청 실패: {why}")
            if got.get("status") != 200:
                return self._fail("client_list", f"목록 요청 {page}쪽 응답 {got.get('status')}")
            try:
                data = json.loads(got["text"])
            except ValueError:
                return self._fail("client_list", f"목록 {page}쪽 응답이 JSON 아님: {got['text'][:80]!r}")
            if (data.get("COMMON_HEAD") or {}).get("ERROR"):
                return self._fail("client_list", f"목록 {page}쪽 오류: {(data.get('COMMON_HEAD') or {}).get('MESSAGE')}")
            total = int(data.get("TOTL_RSLT_CNT") or 0) if total is None else total
            lst = data.get("TRCO_LIST") or []
            for r in lst:
                rows[str(r.get("TRCO_KEY") or len(rows))] = r
            if not lst or len(rows) >= total:
                break
            self.pause()
        return {"rows": list(rows.values()), "total": total or 0, "dump": d.data.get("path", ""),
                "screenshot": d.screenshot}

    def probe_client_list(self) -> StepResult:
        """거래처조회 화면 조사만 (읽기 전용): 메뉴 → 조회 → 화면 덤프(web_client_list_*.txt + png) + 그동안 받은
        XHR 응답을 data/probe/client_list_api_<시각>.json 에 저장."""
        got: list[dict] = []

        def on_resp(r):
            try:
                ct = (r.headers or {}).get("content-type", "")
                if r.request.resource_type in ("xhr", "fetch") or "json" in ct:
                    got.append({"url": r.url, "status": r.status, "post": r.request.post_data,
                                "req_headers": r.request.headers, "ct": ct, "body": decode_body(r.body())[:400000]})
            except Exception as e:  # noqa: BLE001
                got.append({"url": getattr(r, "url", ""), "error": type(e).__name__})

        self.context.on("response", on_resp)
        try:
            res = self.open_client_list()
            fr = self._client_list_frame()
            if fr is not None and fr.locator("#searchBtn").count():
                self.pause()
                fr.locator("#searchBtn").first.click(timeout=5000)
                self._settle(ms=3000)
            d = self.dump("client_list")
        finally:
            try:
                self.context.remove_listener("response", on_resp)
            except Exception:  # noqa: BLE001
                pass
        self.out_dir.mkdir(parents=True, exist_ok=True)
        path = self.out_dir / f"client_list_api_{_ts()}.json"
        path.write_text(json.dumps(got, ensure_ascii=False, indent=1), encoding="utf-8")
        return StepResult(res.ok, f"{res.note} / {d.note} / 응답 {len(got)}개 → {path.name}", d.screenshot,
                          data={"api": str(path)})

    # ------------------------------------------------------------------ 견적서 목록 (읽기 전용)
    # 누르는 것: 메뉴 글자(거래처 → 견적서)와, 거래명세표 목록과 같은 기간 칸(#txtSrcStartDt …)이 있을 때만 기간 입력.
    # 줄·등록·수정·삭제·복사·인쇄 버튼은 누르지 않는다.
    _JS_FRAME_TEXT = r"""() => (document.body ? document.body.innerText || '' : '').slice(0, 20000)"""
    _JS_HIDDEN_ROWS = r"""(sel) => [...document.querySelectorAll(sel)].map(e => e.value)"""

    def _quote_list_frame(self):
        """견적서 목록이 뜬 프레임: 숨은 줄 JSON(quote_list.row_data)이 있거나 기간 칸이 있고 화면 글자에 '견적'."""
        qc = self.cfg.get("quote_list") or {}
        sel = qc.get("row_data") or self.cfg["list"]["row_data"]
        start = self.cfg["list"]["start"]
        for fr in self._frames():
            try:
                if fr.locator(sel).count() or (fr.locator(start).count()
                                               and "견적" in fr.evaluate("() => document.body.innerText.slice(0, 3000)")):
                    return fr
            except Exception:  # noqa: BLE001
                continue
        return None

    def _set_dates_in(self, fr, start: str, end: str) -> StepResult:
        """거래명세표 목록과 같은 기간 칸이 있을 때만 '직접입력' start~end (조회는 자동, 안 되면 검색 버튼)."""
        lc = self.cfg["list"]
        if not (fr.locator(lc["start"]).count() and fr.locator(lc["end"]).count()):
            return StepResult(False, "기간 칸 없음 — 화면 기본 기간만 읽음")
        try:
            cur = fr.evaluate("([a, b]) => [document.querySelector(a).value, document.querySelector(b).value]",
                              [lc["start"], lc["end"]])
            if cur == [start, end]:
                return StepResult(True, f"기간 그대로 {start}~{end}")
            self._close_datepicker(fr)
            if fr.locator(lc["period_combo"]).count():
                self.pause()
                fr.locator(lc["period_combo"]).first.click(timeout=5000)
                direct = self.wait_for(lambda: fr.locator("a:visible", has_text=lc["direct"]).first
                                       if fr.locator("a:visible", has_text=lc["direct"]).count() else None, timeout=5)
                if direct is not None:
                    self.pause()
                    direct.click(timeout=3000)
            self._type_date(fr, lc["start"], start)
            self._type_date(fr, lc["end"], end)
            self._settle(ms=1500)
            got = fr.evaluate("([a, b]) => [document.querySelector(a).value, document.querySelector(b).value]",
                              [lc["start"], lc["end"]])
            if got != [start, end] and fr.locator(lc["search"]).count():
                self.pause()
                fr.locator(lc["search"]).first.click(timeout=5000)
                self._settle(ms=1500)
                got = fr.evaluate("([a, b]) => [document.querySelector(a).value, document.querySelector(b).value]",
                                  [lc["start"], lc["end"]])
        except Exception as e:  # noqa: BLE001
            return StepResult(False, f"기간 입력 실패: {type(e).__name__}: {str(e)[:120]}")
        if got != [start, end]:
            return StepResult(False, f"기간이 {got[0]}~{got[1]} 로 남음 (원하는 값 {start}~{end})")
        return StepResult(True, f"기간 {start}~{end}")

    def _quote_rows(self, fr) -> list[dict]:
        """목록 줄 숨은 JSON 전부 ('총 n건'보다 적게 떠 있으면 표를 끝까지 내려 더 불러옴 — 스크롤만)."""
        from urllib.parse import unquote
        qc = self.cfg.get("quote_list") or {}
        sel = qc.get("row_data") or self.cfg["list"]["row_data"]
        row_sel = qc.get("row") or self.cfg["list"]["row"]
        total = self._list_total(fr)
        for _ in range(60):
            n = fr.locator(row_sel).count()
            if total is None or n >= total:
                break
            before = n
            fr.evaluate(r"""(sel) => { const tr = document.querySelector(sel); let p = tr && tr.parentElement;
                while (p && p.scrollHeight <= p.clientHeight + 2) p = p.parentElement;
                if (p) { p.scrollTop = p.scrollHeight; p.dispatchEvent(new Event('scroll')); } }""", row_sel)
            _progress("견적서 목록 더 불러오기")
            if not self.wait_for(lambda: fr.locator(row_sel).count() > before, timeout=6):
                break
        out = []
        for v in fr.evaluate(self._JS_HIDDEN_ROWS, sel):
            try:
                out.append(json.loads(unquote(v or "")))
            except ValueError:
                continue
        return out

    def write_screen_text(self, name: str, log_dir: Path, extra: list[str] | None = None) -> Path:
        """화면 덤프(요소 목록) + 프레임마다 보이는 글자 → log_dir/web_<name>_<시각>.txt (어디를 읽었는지 확인용)."""
        snap = self.snapshot(name)
        lines = [format_dump(snap), "", "# ---- 프레임별 화면 글자"]
        for fr in self._frames():
            try:
                lines += [f"## {fr.name or '-'} {fr.url}", fr.evaluate(self._JS_FRAME_TEXT), ""]
            except Exception as e:  # noqa: BLE001
                lines.append(f"## {fr.url} (읽기 실패 {type(e).__name__})")
        lines += extra or []
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / f"web_{_safe_name(name)}_{snap['time']}.txt"
        path.write_text("\n".join(lines), encoding="utf-8")
        return path

    def post_json(self, fr, url: str, q: dict) -> tuple[int, str]:
        """경리나라 읽기 API 한 번 (거래처조회와 같은 '_JSON_=' POST) → (상태, 본문)."""
        got = fr.evaluate(self._JS_TRCO_PAGE, ["/" + url.lstrip("/"), q])
        return int(got.get("status") or 0), got.get("text") or ""

    # ---- 견적서 상세 = 보기 팝업 (목록 화면 함수 호출 또는 줄 클릭) — 저장·수정·삭제·인쇄 버튼은 절대 안 누름
    DETAIL_BAD_TEXT = ("저장", "수정", "삭제", "인쇄", "복사", "PDF", "이메일", "팩스", "등록", "보내기", "발행", "메모")
    DETAIL_BAD_CLASS = {"mod", "delete", "copy", "print", "pdf", "email", "fax", "save", "btn_style1", "btn_style1_b",
                        "ico_memo", "btn_addfile"}
    DETAIL_BAD_ID = {"btnDel", "btnReg", "print", "pdf", "email", "fax", "btnSave"}

    @classmethod
    def unsafe_click(cls, info: dict) -> str:
        """누르려는 요소가 보기 말고 다른 동작 버튼이면 이유 (빈 글자 = 눌러도 됨)."""
        text = re.sub(r"\s+", "", str(info.get("text") or ""))
        classes = set(str(info.get("cls") or "").split())
        if text in cls.DETAIL_BAD_TEXT:
            return f"글자 '{text}'"
        if classes & cls.DETAIL_BAD_CLASS:
            return f"class {' '.join(sorted(classes & cls.DETAIL_BAD_CLASS))}"
        if str(info.get("id") or "") in cls.DETAIL_BAD_ID:
            return f"id {info.get('id')}"
        if str(info.get("tag") or "").upper() in ("BUTTON", "INPUT") and str(info.get("type") or "").lower() != "text":
            return "버튼"
        return ""

    _JS_OPEN_HOOK = r"""() => {
        // 보기 팝업이 어떻게 열리는지 기록만: window.open · form.submit 을 감싸 호출 스택을 남기고 원래 동작 그대로
        if (window.__qcapHooked) return true;
        window.__qcapHooked = true; window.__qcap = [];
        const note = (kind, extra) => { try {
            window.__qcap.push(Object.assign({kind, stack: String(new Error().stack || '').slice(0, 4000)}, extra));
        } catch (e) {} };
        const wo = window.open;
        window.open = function (url, name) {
            const rec = {url: String(url || ''), name: String(name || ''), blocked: false};
            note('window.open', rec);
            const w = wo.apply(this, arguments);
            rec.blocked = !w;          // null = 크롬 팝업 차단
            return w; };
        const fs = HTMLFormElement.prototype.submit;
        HTMLFormElement.prototype.submit = function () {
            const f = {};
            try { for (const el of this.elements) if (el.name) f[el.name] = String(el.value || '').slice(0, 80); } catch (e) {}
            note('form.submit', {action: String(this.action || ''), target: String(this.target || ''), fields: f});
            return fs.apply(this, arguments); };
        return true; }"""

    _JS_OPEN_CALLS = r"""() => (window.__qcap || []).slice(-20)"""

    _JS_PAGE_SCRIPTS = r"""async ([rowSel, clickSel]) => {
        // 목록 화면 스크립트 소스(인라인 + 같은 출처 외부 파일) · window 전역 이름 · 첫 줄 클릭 처리기 — 읽기만
        const out = {url: location.href, inline: [], external: [], functions: [], values: [], handlers: []};
        for (const s of document.scripts) {
            if (s.src) {
                const rec = {src: s.src, text: ''};
                try { if (new URL(s.src).origin === location.origin) {
                    const r = await fetch(s.src, {credentials: 'same-origin'}); rec.text = (await r.text()).slice(0, 400000); } }
                catch (e) { rec.error = String(e); }
                out.external.push(rec);
            } else if (s.textContent.trim()) out.inline.push(s.textContent.slice(0, 400000));
        }
        let base = new Set();
        try { const ifr = document.createElement('iframe'); ifr.style.display = 'none'; document.body.appendChild(ifr);
              base = new Set(Object.getOwnPropertyNames(ifr.contentWindow)); ifr.remove(); } catch (e) {}
        for (const k of Object.getOwnPropertyNames(window)) {
            if (base.has(k) || k.startsWith('__qcap')) continue;
            let t; try { t = typeof window[k]; } catch (e) { continue; }
            if (t === 'function') out.functions.push(k); else out.values.push(k + ' : ' + t);
        }
        const tr = document.querySelector(rowSel);
        const $ = window.jQuery;
        if (tr) for (const el of [tr, ...tr.querySelectorAll(clickSel + ', [onclick]')]) {
            const h = {tag: el.tagName, cls: String(el.className || ''), text: (el.innerText || '').trim().slice(0, 40),
                       onclick: el.getAttribute('onclick') || '', jq: []};
            if ($ && $._data) for (let n = el; n; n = n.parentNode) {
                let ev; try { ev = $._data(n, 'events'); } catch (e) { ev = null; }
                if (!ev) continue;
                for (const [type, list] of Object.entries(ev)) for (const x of list) {
                    let hit = n === el;
                    if (!hit && x.selector) { try { hit = el.matches(x.selector); } catch (e) { hit = false; } }
                    if (!hit) continue;
                    h.jq.push({type, on: n === el ? 'self' : (n.nodeName + (n.id ? '#' + n.id : '')),
                               selector: x.selector || '', src: String(x.handler).slice(0, 3000)});
                }
            }
            out.handlers.push(h);
        }
        return out; }"""

    def hook_open_calls(self, page=None) -> None:
        """작업 창 모든 프레임에 window.open·form.submit 기록 (원래 동작 그대로)."""
        for f in self._frames(page):
            try:
                f.evaluate(self._JS_OPEN_HOOK)
            except Exception:  # noqa: BLE001
                continue

    def open_calls(self, page=None) -> list[dict]:
        out: list[dict] = []
        for f in self._frames(page):
            try:
                out += [dict(c, frame=f.url) for c in (f.evaluate(self._JS_OPEN_CALLS) or [])]
            except Exception:  # noqa: BLE001
                continue
        return out

    def page_scripts(self, fr) -> dict:
        qc = self.cfg.get("quote_list") or {}
        row_sel = qc.get("row") or self.cfg["list"]["row"]
        click = str((qc.get("detail_open") or {}).get("click") or ".popupcall")
        try:
            return fr.evaluate(self._JS_PAGE_SCRIPTS, [row_sel, click])
        except Exception as e:  # noqa: BLE001
            return {"url": getattr(fr, "url", ""), "error": f"{type(e).__name__}: {str(e)[:200]}"}

    _JS_HAS_FN = r"""fn => typeof fn.split('.').reduce((o, k) => (o == null ? o : o[k]), window) === 'function'"""

    _JS_CALL_FN = r"""([fn, args]) => {
        const f = fn.split('.').reduce((o, k) => (o == null ? o : o[k]), window);
        if (typeof f !== 'function') return 'nofn';
        f(...args); return 'ok'; }"""

    _JS_ROW_INDEX = r"""([rowSel, dataSel, key, val]) => {
        const rows = [...document.querySelectorAll(rowSel)];
        for (const inp of document.querySelectorAll(dataSel)) {
            let o = null;
            try { o = JSON.parse(decodeURIComponent(inp.value || '')); }
            catch (e) { try { o = JSON.parse(inp.value || ''); } catch (e2) { continue; } }
            if (o && String(o[key] == null ? '' : o[key]).trim() === val) return rows.findIndex(r => r.contains(inp));
        }
        return -1; }"""

    _JS_EL_INFO = r"""e => ({text: (e.innerText || e.value || '').trim().slice(0, 40), cls: String(e.className || ''),
                              id: e.id || '', tag: e.tagName, type: e.type || ''})"""

    def _detail_frame(self, marker: str, before_urls: set[str]):
        """열린 지 얼마 안 된 상세 화면 (주소에 marker, 열기 전엔 없던 주소) → (창, 프레임) 또는 None."""
        for p in self.context.pages:
            try:
                frames = list(p.frames)
            except Exception:  # noqa: BLE001
                continue
            for f in frames:
                if marker in (f.url or "") and f.url not in before_urls:
                    return p, f
        return None

    def _close_detail(self, page, frame, opt: dict) -> str:
        """팝업 닫기: 새 창이면 창을 닫고, 작업 창 안 레이어면 닫기 단추(opt.close)만 — 다른 단추는 안 누름."""
        if page is not self.page:
            try:
                page.close()
                return "창 닫음"
            except Exception as e:  # noqa: BLE001
                return f"창 닫기 실패 {type(e).__name__}"
        sel = str(opt.get("close") or "a.btn_close, button.btn_close, a.close, button.close, .layer_close")
        for f in self._frames():
            try:
                loc = f.locator(sel)
                for i in range(loc.count()):
                    el = loc.nth(i)
                    if not el.is_visible():
                        continue
                    info = el.evaluate(self._JS_EL_INFO)
                    if info.get("text") not in ("", "닫기", "X", "x", "×") or self.unsafe_click(info):
                        continue
                    el.click(timeout=3000)
                    return "레이어 닫음"
            except Exception:  # noqa: BLE001
                continue
        return "레이어 닫기 단추 못 찾음"

    def _close_stale_detail(self, marker: str) -> int:
        """전에 남은 보기 팝업(주소에 marker) 창 닫기 — 같은 이름(trgm_srch_etc)으로 열리므로 남아 있으면 window.open 이
        그 창을 재사용해 새 창 이벤트가 안 온다. 작업 창은 안 닫음."""
        n = 0
        for p in list(self.context.pages):
            if p is self.page:
                continue
            try:
                if any(marker in (f.url or "") for f in p.frames):
                    p.close()
                    n += 1
            except Exception:  # noqa: BLE001
                continue
        return n

    @staticmethod
    def _why_no_popup(calls: list[dict], how: str) -> str:
        """새 창이 안 왔을 때 원인 (그 시도 동안 window.open 기록으로)."""
        opens = [c for c in calls if c.get("kind") == "window.open"]
        if not opens:
            return ("window.open 호출 없음 — " + ("함수가 설정 조회(getSetUp) 응답을 못 받았거나 화면이 바뀜"
                                                 if how == "fn" else "누른 요소가 보기 처리기(fn_PopupCall)에 안 닿음"))
        if any(c.get("blocked") for c in opens):
            return "팝업 차단(window.open 이 null) — 크롬을 --disable-popup-blocking 으로 띄웠는지·사이트 팝업 허용 확인"
        return f"window.open('{opens[-1].get('name', '')}') 은 불렸는데 새 창 없음 — 같은 이름 창 재사용?"

    def read_quote_detail(self, fr, no: str, raw: dict, opt: dict | None = None, timeout_s: float = 15) -> dict:
        """견적서 한 건 보기 팝업 → 품목 표 HTML (읽기만). opt = sheets.yaml quote_list.detail_open:
        fn 이 있으면 목록 화면 그 함수를 args({KEY}=목록 줄 값)로 부르고(fn_PopupCall(TRANS_STAT_SEQ)), 없거나 화면에 그
        함수가 없거나 팝업이 차단되면 그 줄의 click 요소(.popupcall)를 누름. 새 창은 context.expect_page 로 잡는다 —
        fn_PopupCall → setFormToTaxbill → getSetUp(AJAX) 응답 뒤에야 open_popup1 이 window.open('', 'trgm_srch_etc') 후
        폼 POST 하므로 창은 빈 주소로 먼저 뜨고 나중에 trgm_srch_etc.jsp 로 바뀐다. 팝업 글자에 견적번호가 있어야 성공.
        읽은 뒤 팝업을 닫음. → {'ok', 'how': fn|click, 'html', 'text', 'note', 'closed', 'calls'(window.open 스택)}"""
        opt = opt or {}
        qc = self.cfg.get("quote_list") or {}
        row_sel = qc.get("row") or self.cfg["list"]["row"]
        data_sel = qc.get("row_data") or self.cfg["list"]["row_data"]
        click_sel = str(opt.get("click") or ".popupcall")
        marker = str(opt.get("page") or "trgm_srch_etc")
        out = {"ok": False, "how": "", "html": "", "text": "", "note": "", "closed": "", "calls": []}
        stale = self._close_stale_detail(marker)
        if stale:
            out["note"] += f"남은 보기 팝업 {stale}개 닫음. "
        before_urls = {f.url for p in self.context.pages for f in p.frames}

        def click_target():
            seq = str(raw.get("TRANS_STAT_SEQ") or "").strip()
            idx = fr.evaluate(self._JS_ROW_INDEX, [row_sel, data_sel, "TRANS_STAT_SEQ", seq]) if seq else -1
            if idx is None or idx < 0:
                return None, f"목록에서 TRANS_STAT_SEQ {seq or '(없음)'} 줄 못 찾음"
            t = fr.locator(row_sel).nth(idx).locator(click_sel).first
            if not t.count():
                return None, f"줄 안에 누를 요소({click_sel}) 없음"
            bad = self.unsafe_click(t.evaluate(self._JS_EL_INFO))
            if bad:
                return None, f"누를 요소가 보기 말고 다른 단추({bad}) — 안 누름"
            return t, ""

        fn = str(opt.get("fn") or "").strip()
        tries = []
        if fn:
            if fr.evaluate(self._JS_HAS_FN, fn):
                tries.append("fn")
            else:
                out["note"] += f"목록 화면에 함수 {fn} 없음 — 줄 클릭으로. "
        tries.append("click")
        popup = None
        for how in tries:
            target = None
            if how == "click":
                target, why = click_target()
                if target is None:
                    out["note"] += why
                    return out
            self.hook_open_calls()
            n_calls = len(self.open_calls())
            out["how"] = how
            try:
                with self.context.expect_page(timeout=timeout_s * 1000) as pinfo:
                    if how == "fn":
                        args = [_fill_tmpl(a, raw) for a in (opt.get("args") or ["{TRANS_STAT_SEQ}"])]
                        fr.evaluate(self._JS_CALL_FN, [fn, args])
                    else:
                        target.scroll_into_view_if_needed(timeout=3000)
                        target.click(timeout=5000)
                popup = pinfo.value
            except Exception:  # noqa: BLE001  (시간 초과 — 아래에서 원인)
                popup = None
            calls = self.open_calls()[n_calls:]
            out["calls"] = calls
            if popup is not None:
                break
            why = self._why_no_popup(calls, how)
            if how == "fn" and "차단" in why:          # 함수 호출엔 사용자 동작이 없어 막힌 것 → 줄을 직접 눌러 봄
                out["note"] += "함수 호출 팝업 차단 — 줄 클릭으로. "
                continue
            found = self._detail_frame(marker, before_urls)  # 새 창 말고 작업 창 안 레이어·프레임으로 뜬 경우
            if found is None:
                out["note"] += f"{timeout_s:g}초 안에 상세 팝업({marker}) 안 열림: {why}"
                return out
            popup, frame = found
            break
        else:
            out["note"] += f"{timeout_s:g}초 안에 상세 팝업({marker}) 안 열림"
            return out
        if popup is not self.page and getattr(popup, "main_frame", None) is not None:
            frame = popup.main_frame
            try:   # 빈 창(about:blank)으로 먼저 뜨고 폼 POST 로 trgm_srch_etc.jsp 가 됨
                popup.wait_for_url(lambda u: marker in u, timeout=10000)
            except Exception:  # noqa: BLE001
                pass
            if marker not in (frame.url or ""):
                sub = next((f for f in popup.frames if marker in (f.url or "")), None)
                if sub is None:
                    out["closed"] = self._close_detail(popup, frame, opt)
                    out["note"] += f"새 창이 열렸는데 주소에 {marker} 없음 ({(frame.url or '')[:80]}) — 안 읽음"
                    return out
                frame = sub
        try:
            try:
                frame.wait_for_load_state("domcontentloaded", timeout=10000)
            except Exception:  # noqa: BLE001
                pass
            text_js = "() => document.body ? document.body.innerText : ''"
            self.wait_for(lambda: no in frame.evaluate(text_js), timeout=10)
            out["text"] = frame.evaluate(text_js)
            out["html"] = frame.content()
        finally:
            out["closed"] = self._close_detail(popup, frame, opt)
        if no not in out["text"]:
            out["note"] += f"팝업에 견적번호 {no} 없음 — 다른 견적서가 열림, 안 읽음"
            out["html"] = ""
            return out
        out["ok"] = True
        return out

    def read_quote_list(self, start: str, end: str, log_dir: Path) -> dict | StepResult:
        """거래처 → 견적서 목록 (읽기 전용) → {'rows': 숨은 줄 JSON, 'responses': 그동안 받은 XHR, 'dump': 화면 글자 파일,
        'api': 응답 파일, 'period': 기간 결과, 'period_ok', 'frame': 목록 프레임}. 메뉴를 못 찾으면 StepResult(실패)."""
        got: list[dict] = []

        def on_resp(r):
            try:
                ct = (r.headers or {}).get("content-type", "")
                if r.request.resource_type in ("xhr", "fetch") or "json" in ct:
                    got.append({"url": r.url, "status": r.status, "post": r.request.post_data, "ct": ct,
                                "body": decode_body(r.body())[:2000000]})
            except Exception as e:  # noqa: BLE001
                got.append({"url": getattr(r, "url", ""), "error": type(e).__name__})

        self.context.on("response", on_resp)
        fr = None
        period = StepResult(False, "목록 프레임 못 찾음")
        rows: list[dict] = []
        try:
            res = self.run_paths(self.cfg["menu"].get("quote_list") or [["거래처", "견적서"]])
            if not res.ok:
                path = self.write_screen_text("quote_list", log_dir, [f"# 메뉴 실패: {res.note}"])
                return StepResult(False, f"견적서 메뉴 못 찾음({res.note}) — 화면 기록 {path}", data={"step": "quote_menu"})
            _progress("견적서 메뉴")
            self._settle(ms=2500)
            fr = self.wait_for(self._quote_list_frame, timeout=10)
            if fr is not None:
                period = self._set_dates_in(fr, start, end)
                _progress("견적서 기간")
                rows = self._quote_rows(fr)
            self._settle(ms=1000)
            dump = self.write_screen_text("quote_list", log_dir, [
                f"# 메뉴: {res.note}", f"# 목록 프레임: {fr.url if fr is not None else '(못 찾음)'}",
                f"# 기간: {period.note}", f"# 숨은 줄 JSON {len(rows)}개, 응답 {len(got)}개"])
        finally:
            try:
                self.context.remove_listener("response", on_resp)
            except Exception:  # noqa: BLE001
                pass
        api = log_dir / f"quote_list_api_{_ts()}.json"
        api.write_text(json.dumps(got, ensure_ascii=False, indent=1), encoding="utf-8")
        return {"rows": rows, "responses": got, "dump": str(dump), "api": str(api), "period": period.note,
                "period_ok": period.ok, "frame": fr}

    # 모든 창·프레임의 보이는 표 → 칸 글자 (입력 칸 value · textarea · 선택된 option 포함). 견적서 상세 팝업 기록용
    _JS_TABLES = r"""() => {
        const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
        const cellText = c => {
            const parts = [];
            const walk = n => {
                if (n.nodeType === 3) { parts.push(n.textContent); return; }
                if (n.nodeType !== 1) return;
                const t = n.tagName;
                if (t === 'TABLE') return;
                if (t === 'INPUT') { const ty = (n.type || 'text').toLowerCase();
                    if (!['hidden','checkbox','radio','button','submit','image'].includes(ty)) parts.push(n.value || '');
                    return; }
                if (t === 'TEXTAREA') { parts.push(n.value || ''); return; }
                if (t === 'SELECT') { const o = n.options[n.selectedIndex]; parts.push(o ? o.text : ''); return; }
                if (t === 'SCRIPT' || t === 'STYLE') return;
                for (const k of n.childNodes) walk(k);
            };
            for (const k of c.childNodes) walk(k);
            return parts.join(' ').replace(/\s+/g, ' ').trim();
        };
        const out = [];
        for (const t of document.querySelectorAll('table')) {
            if (!vis(t)) continue;
            const rows = [];
            for (const tr of t.rows) { if (!vis(tr)) continue;
                const cells = [...tr.cells].map(cellText); if (cells.some(x => x)) rows.push(cells); }
            if (rows.length) out.push(rows);
            if (out.length >= 80) break;
        }
        return out; }"""

    def capture_quote_detail(self, log_dir: Path, wait_done, timeout_s: int = 300) -> dict | StepResult:
        """견적서 목록(기간 오늘 하루)을 연 뒤 응답 기록을 켠 채 사람이 상세 팝업을 여는 동안 기다림 — 에이전트는 메뉴·기간 칸
        말고 아무것도 누르지 않는다. wait_done() 이 True(사람이 Enter)거나 timeout_s 지나면 그 사이 받은 응답 전부
        → log_dir/quote_detail_api_<시각>.json, 모든 창 화면 글자 + 표 → log_dir/web_quote_detail_<시각>.txt.
        → {'responses', 'tables': [표…], 'list_rows', 'api', 'dump', 'timed_out', 'period'}"""
        got: list[dict] = []
        skip_types = ("image", "stylesheet", "font", "media", "script", "manifest", "other")

        def on_resp(r):
            try:
                if r.request.resource_type in skip_types:
                    return
                got.append({"url": r.url, "status": r.status, "type": r.request.resource_type,
                            "post": r.request.post_data, "ct": (r.headers or {}).get("content-type", ""),
                            "body": decode_body(r.body())[:2000000]})
            except Exception as e:  # noqa: BLE001
                got.append({"url": getattr(r, "url", ""), "error": type(e).__name__})

        res = self.run_paths(self.cfg["menu"].get("quote_list") or [["거래처", "견적서"]])
        if not res.ok:
            return StepResult(False, f"견적서 메뉴 못 찾음({res.note})", data={"step": "quote_menu"})
        self._settle(ms=1500)
        fr = self.wait_for(self._quote_list_frame, timeout=10)
        today = date.today().isoformat()
        self.context.on("response", on_resp)      # 목록 조회 응답도 함께 (상세 요청 값 ↔ 목록 줄 값 맞춤용)
        timed_out = True
        try:
            period = self._set_dates_in(fr, today, today) if fr is not None else StepResult(False, "목록 프레임 못 찾음")
            rows = self._quote_rows(fr) if fr is not None else []
            scripts = self.page_scripts(fr) if fr is not None else {"error": "목록 프레임 못 찾음"}
            self.hook_open_calls()                  # 사람이 줄을 누를 때 어떤 함수가 팝업을 여는지 (스택만 기록)
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if wait_done():
                    timed_out = False
                    break
                _progress("견적서 상세 기다림")
                try:
                    self.page.wait_for_timeout(400)   # 이 동안 응답 이벤트가 처리됨
                except Exception:  # noqa: BLE001
                    time.sleep(0.4)
            calls = self.open_calls()
            tables = []
            for p in self.context.pages:
                if p.url.startswith("devtools://"):
                    continue
                for f in p.frames:
                    try:
                        for t in f.evaluate(self._JS_TABLES):
                            tables.append({"page": p.url, "frame": f.url, "rows": t})
                    except Exception:  # noqa: BLE001
                        continue
            extra = [f"# 기간: {period.note}", f"# 응답 {len(got)}개 · 표 {len(tables)}개"
                     + (" · 시간 초과(Enter 없음)" if timed_out else ""), "", "# ---- 보이는 표 (입력 칸 값 포함)"]
            for i, t in enumerate(tables):
                extra.append(f"## 표 {i} {t['frame']}")
                extra += ["\t".join(c for c in r) for r in t["rows"]] + [""]
            dump = self.write_screen_text("quote_detail", log_dir, extra)
            for p in self.context.pages:            # 새 창(팝업)의 프레임 글자 — write_screen_text 는 작업 창만
                if p is self.page or p.url.startswith("devtools://"):
                    continue
                with dump.open("a", encoding="utf-8") as fh:
                    for f in p.frames:
                        try:
                            fh.write(f"\n## [다른 창] {f.url}\n{f.evaluate(self._JS_FRAME_TEXT)}\n")
                        except Exception as e:  # noqa: BLE001
                            fh.write(f"\n## [다른 창] {f.url} (읽기 실패 {type(e).__name__})\n")
        finally:
            try:
                self.context.remove_listener("response", on_resp)
            except Exception:  # noqa: BLE001
                pass
        ts = _ts()
        api = log_dir / f"quote_detail_api_{ts}.json"
        api.write_text(json.dumps(got, ensure_ascii=False, indent=1), encoding="utf-8")
        scripts["open_calls"] = calls
        sc = log_dir / f"quote_list_scripts_{ts}.json"
        sc.write_text(json.dumps(scripts, ensure_ascii=False, indent=1), encoding="utf-8")
        return {"responses": got, "tables": [t["rows"] for t in tables], "list_rows": rows, "api": str(api),
                "dump": str(dump), "timed_out": timed_out, "period": period.note, "scripts": str(sc),
                "page_scripts": scripts, "open_calls": calls}

    def lookup_numbers(self, nos: list[str], dates: dict[str, str] | None = None) -> dict[str, dict | None] | StepResult:
        """번호마다 지금 경리나라 목록 값(없으면 None)."""
        found = self.locate(nos, dates)
        if isinstance(found, StepResult):
            return found
        return {str(n): found.get(str(n)) for n in nos}

    # ================================================================== 색 (메모 색)
    def _open_memo(self, fr, idx: int):
        cc = self.cfg["color"]
        icon = fr.locator(self.cfg["list"]["row"]).nth(idx).locator(cc["icon"])
        self.pause()
        icon.click(timeout=5000)
        box = self.wait_for(lambda: fr.locator(f"{cc['box']}:visible").count() > 0, timeout=8)
        return bool(box)

    def _close_memo(self, fr) -> None:
        """저장하지 않고 메모 팝업 닫기 — 팝업 밖(목록 아래 빈 곳)을 누른다."""
        cc = self.cfg["color"]
        box = fr.locator(f"{cc['box']}:visible")
        if not box.count():
            return
        vp = self.page.viewport_size or {"width": 1900, "height": 900}
        self.page.mouse.click(int(vp["width"] * 0.45), int(vp["height"] * 0.9))
        self.wait_for(lambda: not fr.locator(f"{cc['box']}:visible").count(), timeout=3)

    def color_ui(self) -> StepResult:
        """색 지정 UI 탐색만: 목록 첫 줄 메모 아이콘 → 팝업의 색 선택지·현재 선택 읽고 저장 없이 닫음."""
        cc = self.cfg["color"]
        res = self.open_statement_list()
        if not res.ok:
            return res
        fr = self._list_frame()
        if not fr.locator(self.cfg["list"]["row"]).count():
            return self._fail("color_ui", "목록에 줄이 없음")
        if not self._open_memo(fr, 0):
            return self._fail("color_ui", "메모 아이콘을 눌러도 색 팝업이 안 뜸")
        info = fr.evaluate(r"""([box, save, del_]) => ({
            options: [...document.querySelectorAll(box + ' li')].map(li => ({cls: li.className.trim(),
                       title: (li.querySelector('a') || {}).title || ''})),
            save: !!document.querySelector(save), del: !!document.querySelector(del_) })""",
                           [cc["box"], cc["save"], "#memoDelBtn"])
        shot = self.screenshot("color_ui")
        self._close_memo(fr)
        return StepResult(True, "색 선택지 " + ", ".join(o["title"] for o in info["options"]), shot, data=info)

    def set_color(self, nos: list[str], color: str, dates: dict[str, str] | None = None) -> list[dict] | StepResult:
        """명세표번호들의 메모 색을 바꾼다: 목록에서 줄 찾기 → 메모 아이콘 → 색 → 저장(#memoSetBtn) → 아이콘 색 확인.
        기존 메모 글자는 팝업이 서버에서 다시 받아 채운 그대로 둔다(메모가 있는데 입력칸이 비어 있으면 저장 안 함).
        크롬 탭 크래시면 새 탭으로 복구해 처음부터 한 번 더 (이미 그 색인 줄은 건너뛰므로 안전)."""
        return self.guard("set_color", lambda: self._set_color(nos, color, dates))

    def _set_color(self, nos: list[str], color: str, dates: dict[str, str] | None = None) -> list[dict] | StepResult:
        from gyeongri.statements import color_code, icon_color
        code = color_code(color, self.cfg.get("colors"))
        cc = self.cfg["color"]
        found = self.locate(nos, dates)
        if isinstance(found, StepResult):
            return found
        out = []
        for no in nos:
            if no not in found:
                out.append({"no": no, "ok": False, "note": "목록에서 못 찾음"})
                continue
            fr, idx = self.show_row(no, dates)
            if fr is None or idx < 0:
                out.append({"no": no, "ok": False, "note": "목록 줄 위치 못 찾음"})
                continue
            row = fr.locator(self.cfg["list"]["row"]).nth(idx)
            if icon_color(row.locator(cc["icon"]).get_attribute("class") or "") == code:
                out.append({"no": no, "ok": True, "note": f"이미 {code}"})
                continue
            if not self._open_memo(fr, idx):
                r = self._fail("set_color", f"{no} 메모 팝업이 안 뜸")
                out.append({"no": no, "ok": False, "note": r.note, "screenshot": r.screenshot})
                continue
            memo = fr.evaluate("([a, b]) => [(document.querySelector(a) || {}).value || '', "
                               "((document.querySelector(b) || {}).innerText || '').trim()]",
                               [cc["memo_input"], cc["memo_text"]])
            if memo[1] and not memo[0].strip():
                self._close_memo(fr)
                r = self._fail("set_color", f"{no} 메모가 있는데 입력칸이 비어 있음 — 저장하면 메모가 지워질 수 있어 안 바꿈")
                out.append({"no": no, "ok": False, "note": r.note, "screenshot": r.screenshot})
                continue
            self.pause()
            fr.locator(cc["option"].format(code=code)).locator("a").click(timeout=4000)
            self.pause()
            fr.locator(cc["save"]).click(timeout=4000)
            ok = self.wait_for(lambda: icon_color(fr.locator(self.cfg["list"]["row"]).nth(idx).locator(cc["icon"])
                                                  .get_attribute("class") or "") == code, timeout=8)
            self._close_memo(fr)
            if ok:
                out.append({"no": no, "ok": True, "note": f"색 {code}"})
            else:
                r = self._fail("set_color", f"{no} 저장 뒤 아이콘 색이 {code} 로 안 바뀜")
                out.append({"no": no, "ok": False, "note": r.note, "screenshot": r.screenshot})
        return out

    # ================================================================== 담당자
    def list_users(self) -> list[str] | StepResult:
        """기초정보 → 사용자관리 의 성명 목록 (읽기만)."""
        res = self.run_paths(self.cfg["users"]["path"])
        if not res.ok:
            return self._fail("users", "사용자관리 메뉴 못 찾음: " + res.note)

        def names():
            for fr in self._frames():
                try:
                    # 머리 '성명'은 colspan=2(사진+이름) — 이름은 그 범위의 마지막 칸. 이름 칸 div[title] 우선
                    got = fr.evaluate(r"""() => { let col = 0, at = -1;
                        for (const th of document.querySelectorAll('thead th')) { const span = th.colSpan || 1;
                          if (th.innerText.trim() === '성명') { at = col + span - 1; break; } col += span; }
                        if (at < 0) return null;
                        return [...document.querySelectorAll('tbody tr')].filter(tr => tr.children.length > at).map(tr => {
                          const td = tr.children[at]; const d = td.querySelector('[title]');
                          return ((d && d.getAttribute('title')) || td.innerText || '').trim(); }).filter(Boolean); }""")
                except Exception:  # noqa: BLE001
                    continue
                if got:
                    return got
            return None
        got = self.wait_for(names, timeout=10)
        return got if got else self._fail("users", "사용자 표(성명 열)를 못 읽음")

    def set_manager(self, nos: list[str], name: str, dates: dict[str, str] | None = None) -> StepResult:
        """공급자 담당자 바꾸기. 경리나라 웹에서 담당자(SELR_CHRG_NM)는 명세표를 등록한 사용자 이름이 자동으로 들어가고
        수정 화면에 바꾸는 칸이 없다(2026-11-29 탐색). 그래서: 이름이 사용자 목록에 없으면 '사용자 등록 필요',
        있어도 바꾸는 화면이 없으므로 바꾸지 않고 사유를 돌려준다."""
        from gyeongri.statements import manager_available
        users = self.list_users()
        if isinstance(users, StepResult):
            return users
        if not manager_available(name, users):
            return StepResult(False, f"담당자 {name} 없음 — 경리나라 사용자 등록 필요 (지금 사용자: {', '.join(users)})",
                              data={"step": "manager", "users": users})
        return StepResult(False, f"담당자 {name} 은(는) 사용자 목록에 있지만, 등록된 명세표의 담당자를 바꾸는 화면이 없음 "
                                 f"(담당자 = 등록한 사용자 — '{name}' 계정으로 로그인해 올리면 그 이름이 들어감)",
                          data={"step": "manager", "users": users})

    # ================================================================== 업로드
    def _upload_frame(self):
        for fr in self._frames():
            if fr.locator(self.cfg["upload"]["file_open"]).count():
                return fr
        return None

    def _grid_cells(self, fr) -> list[list[dict]]:
        return fr.evaluate(r"""(sel) => [...document.querySelectorAll(sel)].map(tr => [...tr.querySelectorAll('td')]
            .map(td => ({t: (td.innerText || '').trim(), e: td.classList.contains('excel_err') ? (td.title || '오류') : ''})))""",
                           self.cfg["upload"]["grid_rows"])

    def _clear_grid(self, fr) -> None:
        """화면에 읽힌 파일을 비움(파일삭제 — 화면만 비우고 서버 호출 없음)."""
        try:
            if fr.locator(self.cfg["upload"]["grid_rows"]).count():
                self.pause()
                fr.locator(self.cfg["upload"]["clear"]).click(timeout=4000)
        except Exception:  # noqa: BLE001
            pass

    def load_upload_file(self, path: str | Path) -> StepResult:
        """엑셀일괄등록 화면 → 파일열기 → 새 창 input#ATTFILE 에 파일 → 확인 → 본창 표에 읽힐 때까지.
        data: {'cells': 표 칸, 'dialogs': 그 사이 알림}."""
        uc = self.cfg["upload"]
        res = self.goto_excel_upload()
        if not res.ok:
            return res
        fr = self.wait_for(self._upload_frame, timeout=15)
        if fr is None:
            return self._fail("upload", "엑셀일괄등록 화면(파일열기 버튼)이 안 보임")
        self._clear_grid(fr)
        work = self.page
        n_dialogs = len(self.dialogs)

        def file_popups():
            out = []
            for pg in self.context.pages:
                if pg is work or pg.is_closed():
                    continue
                try:
                    if "fileupload" in pg.url or pg.locator(uc["file_input"]).count():
                        out.append(pg)
                except Exception:  # noqa: BLE001
                    continue
            return out

        for stale in file_popups():   # 전에 남은 업로드 창 — 같은 이름(win)이라 새로 안 뜨고 재사용된다
            try:
                stale.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            fr.wait_for_load_state("load", timeout=10000)   # 화면 스크립트가 버튼에 동작을 붙인 뒤 누르기
        except Exception:  # noqa: BLE001
            pass
        self._settle()
        pop = None
        for _ in range(2):   # 안 뜨면 한 번 더
            self.pause()
            fr.locator(uc["file_open"]).click(timeout=5000)
            pop = self.wait_for(file_popups, timeout=6)
            if pop:
                break
        if not pop:
            return self._fail("upload", "파일열기 새 창이 안 뜸")
        for extra in pop[:-1]:
            try:
                extra.close()
            except Exception:  # noqa: BLE001
                pass
        pop = pop[-1]
        try:
            pop.wait_for_load_state("domcontentloaded", timeout=10000)
            pop.locator(uc["file_input"]).wait_for(state="attached", timeout=10000)
            self.pause()
            pop.locator(uc["file_input"]).set_input_files(str(path))
            self.pause()
            pop.locator(uc["confirm"]).click(timeout=5000)
        except Exception as e:  # noqa: BLE001
            try:
                pop.close()
            except Exception:  # noqa: BLE001
                pass
            self.page = work
            return self._fail("upload", f"파일 넣기 실패: {type(e).__name__}: {str(e)[:120]}")
        self.wait_for(lambda: pop.is_closed(), timeout=15)
        self.page = work
        rows = self.wait_for(lambda: fr.locator(uc["grid_rows"]).count() or len(self.dialogs) > n_dialogs, timeout=30)
        self._settle()
        msgs = [d["message"] for d in self.dialogs[n_dialogs:]]
        cells = self._grid_cells(fr)
        if not cells:
            return self._fail("upload", "파일이 화면에 안 읽힘" + (f" (알림: {' / '.join(msgs)})" if msgs else "")
                              + ("" if rows else " — 30초 넘음"))
        return StepResult(True, f"화면에 {len(cells)}줄 읽힘", self.screenshot("upload_grid"),
                          data={"cells": cells, "dialogs": msgs})

    def upload_file(self, path: str | Path, dry_run: bool = False, known_nos=()) -> dict:
        """_upload_file 을 시간 상한 안에서: 단계마다 STEP_SEC(90초), 전체 UPLOAD_SEC(3분).
        넘으면 {'status': '실패', 'step': 'timeout'} — 저장을 누른 뒤면 등록됐을 수 있으니 '불명'.
        (발행기 web 모드는 둘 다 1단계로 후퇴: 파일·상태 그대로 + '[자동업로드 실패: 시간 초과]')"""
        self._saved = False
        with self.limit(UPLOAD_SEC):
            try:
                return self._upload_file(path, dry_run=dry_run, known_nos=known_nos)
            except StepTimeout as e:
                saved = getattr(self, "_saved", False)
                logger.warning("업로드 시간 초과: {} 단계 {} (저장 {})", e.step or "-", e.what,
                               "누른 뒤 — 결과 불명" if saved else "전")
                shot = ""
                try:
                    shot = self.screenshot("upload_timeout")
                except Exception:  # noqa: BLE001
                    pass
                return {"status": "불명" if saved else "실패", "step": "timeout", "screenshot": shot,
                        "note": f"시간 초과 — {e.step or '-'} 단계 {e.what}"
                                + (" (저장은 누름 — 목록에서 등록 여부 확인 필요)" if saved else "")}
            except Exception as e:  # noqa: BLE001
                # guard 밖(대조·저장 중)에서 탭이 죽음 — 저장 전이면 '실패'(등록 전 단계 → 5분 재시도), 누른 뒤면 '불명'
                if not is_crash_error(e):
                    raise
                saved = getattr(self, "_saved", False)
                step = getattr(e, "step", "") or self._step
                record_crash(step, f"{type(e).__name__}: {str(e)[:80]}")
                return {"status": "불명" if saved else "실패", "step": "crash", "crash": True,
                        "note": f"크롬 탭 크래시 — {step or '-'} 단계"
                                + (" (저장은 누름 — 목록에서 등록 여부 확인 필요)" if saved else "")}

    def _upload_file(self, path: str | Path, dry_run: bool = False, known_nos=()) -> dict:
        """우리 엑셀일괄등록 파일 업로드. 순서: 파일 읽기 → 로그인 확인 → 중복 확인(파일의 명세표 일자(=발행일) 목록에서
        같은 날짜·거래처·합계 — 우리가 이미 올려 기록한 명세표번호 known_nos 는 빼고 — 가 있으면 중단 '중복 의심') →
        엑셀일괄등록 → 파일 넣기 → 화면에 읽힌 내용 대조(다르면 등록 안 함) →
        dry_run 이면 여기서 화면 비우고 끝 → 저장 → 알림 해석 + 목록 재조회로 새 명세표 확인.
        결과를 못 읽으면 '불명'으로 끝낸다(재시도 없음).
        → {'status': 성공|실패|불명|중복 의심|dry-run 일치, 'step', 'note', 'screenshot', 'ours', 'grid', 'nos', …}"""
        from gyeongri.statements import (compare_upload, final_upload_status, find_duplicates, grid_statements,
                                         interpret_save_result, read_xls_statements)
        path = Path(path)

        def fail(step, note, shot="", **kw):
            return {"status": "실패", "step": step, "note": note, "screenshot": shot, **kw}

        try:
            ours = read_xls_statements(path)
        except Exception as e:  # noqa: BLE001
            return fail("read_file", f"파일 읽기 실패: {e}")
        if not ours:
            return fail("read_file", "파일에 명세표가 없음")
        self.begin_step("open")
        res = self.open()
        if not res.ok:
            return fail("open", res.note)
        self.begin_step("login")
        res = self.guard("login", self.ensure_logged_in)
        if not res.ok:
            return fail("login", res.note, res.screenshot)
        # ---- 중복 확인 (날짜별로 목록 조회)
        self.begin_step("duplicate")
        listed_before: list[dict] = []
        for day in sorted({s["date"] for s in ours}):
            got = self.find_statements(day)
            if isinstance(got, StepResult):
                return fail(got.data.get("step", "find"), "중복 확인 실패: " + got.note, got.screenshot)
            listed_before += got
        dups = find_duplicates(ours, listed_before, known_nos)
        if dups:
            return {"status": "중복 의심", "step": "duplicate", "ours": ours,
                    "note": "중복 의심 — 확인: " + "; ".join(
                        f"{s['date']} {s['client']} {s['total']:,} → 기존 명세표번호 {r['no']}" for s, r in dups),
                    "nos": [r["no"] for _, r in dups], "duplicates": dups}
        # ---- 파일 넣기 → 대조
        self.check_time()
        self.begin_step("upload")
        res = self.guard("upload", lambda: self.load_upload_file(path))   # 저장 전 — 크래시면 새 탭에서 다시 넣기
        if not res.ok:
            return fail(res.data.get("step", "upload"), res.note, res.screenshot, ours=ours)
        self.check_time()
        self.begin_step("compare")
        grid, errs = grid_statements(res.data["cells"])
        problems = compare_upload(ours, grid, errs)
        fr = self._upload_frame()
        base = {"ours": ours, "grid": grid, "grid_errors": errs, "screenshot": res.screenshot,
                "dialogs": res.data["dialogs"]}
        if problems:
            self._clear_grid(fr)
            return {**base, "status": "실패", "step": "compare", "note": "대조 불일치 — 등록 안 함: " + "; ".join(problems),
                    "problems": problems}
        if dry_run:
            self._clear_grid(fr)
            return {**base, "status": "dry-run 일치", "step": "compare",
                    "note": f"화면에 읽힌 {len(grid)}장이 파일과 일치 — 저장 안 누름(화면 비움)"}
        # ---- 저장 (한 번만)
        self.begin_step("save")
        uc = self.cfg["upload"]
        n_dialogs = len(self.dialogs)
        save = fr.locator(f"{uc['save']}:visible", has_text="저장")
        if not save.count():
            return {**base, "status": "실패", "step": "save", "note": "저장 버튼 못 찾음"}
        self.pause()
        self.check_time()   # 누르기 직전 마지막 확인 — 누른 뒤의 시간 초과는 '불명'
        self._saved = True
        save.first.click(timeout=5000)
        self.wait_for(lambda: len(self.dialogs) > n_dialogs or not fr.locator(uc["grid_rows"]).count(), timeout=60)
        self._settle()
        if len(self.dialogs) == n_dialogs:  # 알림이 늦게 뜨는 경우
            self.wait_for(lambda: len(self.dialogs) > n_dialogs, timeout=3)
        msgs = [d["message"] for d in self.dialogs[n_dialogs:]]
        msg = interpret_save_result(msgs)
        shot = self.screenshot("upload_saved")
        # ---- 목록 재조회로 확인
        self.begin_step("verify")
        before_nos = {r["no"] for r in listed_before}
        new_rows = []
        for day in sorted({s["date"] for s in ours}):
            got = self.find_statements(day)
            if isinstance(got, StepResult):
                return {**base, "status": "불명", "step": "verify", "note": f"저장 뒤 목록 확인 실패 ({got.note}) — "
                        f"알림: {' / '.join(msgs) or '없음'}", "message": msg, "screenshot": shot}
            new_rows += [r for r in got if r["no"] not in before_nos]
        matched = find_duplicates(ours, new_rows)
        status = final_upload_status(msg, len(ours), len(matched))
        return {**base, "status": status, "step": "save", "message": msg, "screenshot": shot,
                "nos": [r["no"] for _, r in matched], "matched": matched,
                "note": f"알림: {' / '.join(msgs) or '없음'} · 목록에서 새로 확인 {len(matched)}/{len(ours)}장"}
