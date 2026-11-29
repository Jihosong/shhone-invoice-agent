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

import os
import re
import socket
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from loguru import logger

ROOT = Path(__file__).resolve().parent.parent
SHEETS_YAML = ROOT / "config" / "sheets.yaml"
PROBE_DIR = ROOT / "data" / "probe"

DEFAULTS = {
    "login_url": "https://ai.serp.co.kr/wserp_0002_01.act",
    "main_url": "https://ai.serp.co.kr/wserp_0001_01.act",
    "profile_dir": "data/chrome-profile",
    "cdp_port": 9333,
    "chrome_path": "",
    "menu": {
        "excel_upload": [["거래처", "매출거래명세표", "거래명세표 등록", "엑셀일괄등록"]],
        "statement_list": [["거래처", "매출거래명세표"]],
    },
    "print": {
        "path": [["기능버튼", "인쇄", "거래명세표 인쇄", "전체@#layer_print_1"]],
        "row_checkbox": "tr#dataOneRow input[type=checkbox]",
    },
    "list": {"row_data": "tr#dataOneRow input#data"},
}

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
    for k in ("menu", "print", "list"):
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
    """'logged_in'(주소가 main_url — 쿼리 무시) / 'login'(비번 칸 보임 또는 login_url) / 'unknown'."""
    key = _url_key(url)
    if key[1] and key == _url_key(main_url):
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
    return "dismiss"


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


def _ts() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _safe_name(name: str) -> str:
    return re.sub(r"[^0-9A-Za-z_가-힣-]+", "_", name)[:40] or "x"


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

    def _launch_chrome(self) -> None:
        prof = Path(self.cfg["profile_dir"])
        if not prof.is_absolute():
            prof = ROOT / prof
        prof.mkdir(parents=True, exist_ok=True)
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
        """크롬에 붙는다. 이 객체가 이미 붙어 있으면 그대로, 포트가 열려 있으면(이미 띄운 크롬) 재사용, 아니면 띄움."""
        if self.context is not None and self.browser is not None and self.browser.is_connected():
            return StepResult(True, "이미 열림(재사용)")
        reused = self._port_open()
        try:
            if not reused:
                self._launch_chrome()
            from playwright.sync_api import sync_playwright
            if self._pw_api is None:
                self._pw_api = sync_playwright().start()
            self.browser = self._pw_api.chromium.connect_over_cdp(f"http://127.0.0.1:{int(self.cfg['cdp_port'])}")
        except Exception as e:  # noqa: BLE001
            return StepResult(False, f"크롬 열기 실패: {type(e).__name__}: {e}")
        self.context = self.browser.contexts[0] if self.browser.contexts else self.browser.new_context()
        granted = self._grant_local_network()
        self.context.on("page", self._watch_page)
        for p in self.context.pages:
            self._watch_page(p)
        pages = [p for p in self.context.pages if not p.url.startswith(("devtools://", "chrome-extension://"))]
        host = urlsplit(self.cfg["main_url"]).netloc
        mains = [p for p in pages if login_state(p.url, self.cfg["main_url"], self.cfg["login_url"], False) != "unknown"
                 or (urlsplit(p.url).netloc == host and urlsplit(p.url).path.rstrip("/").endswith("wserp_0001_01.act"))]
        self.page = (mains or pages or [None])[0] or self.context.new_page()
        try:
            self.page.bring_to_front()
        except Exception:  # noqa: BLE001
            pass
        return StepResult(True, ("기존 크롬 재사용" if reused else "크롬 새로 띄움")
                          + ("" if granted else " (로컬 네트워크 권한 부여 실패)"))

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

    def detach(self) -> None:
        """playwright 연결만 끊는다 — 크롬 창은 그대로."""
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

    def _settle(self, page=None, ms: int = 1200) -> None:
        page = page or self.page
        try:
            page.wait_for_load_state("domcontentloaded", timeout=10000)
        except Exception:  # noqa: BLE001
            pass
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(ms)

    def screenshot(self, name: str, page=None) -> str:
        page = page or self.page
        self.out_dir.mkdir(parents=True, exist_ok=True)
        path = self.out_dir / f"web_{_safe_name(name)}_{_ts()}.png"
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
        shot = self.screenshot(f"fail_{name}") if self.page else ""
        logger.warning("{} 실패: {} {}", name, reason, shot)
        return StepResult(False, reason, shot)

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
                   scope: str | None = None) -> tuple[bool, str]:
        """글자로 찾아 누름 → (눌렀나, 누른 글자). 새 창이 뜨면 작업 창을 그 창으로 바꾼다."""
        hit = self.find_text(targets, page, scope)
        if not hit:
            return False, ""
        fr, loc, cand = hit
        before = set(id(p) for p in self.context.pages)
        try:
            if hover:
                loc.hover(timeout=3000)
                (page or self.page).wait_for_timeout(300)
            loc.click(timeout=5000)
        except Exception as e:  # noqa: BLE001
            try:
                loc.click(timeout=3000, force=True)
            except Exception:  # noqa: BLE001
                return False, f"{cand['text']} (클릭 실패: {type(e).__name__})"
        (page or self.page).wait_for_timeout(800)
        new = [p for p in self.context.pages if id(p) not in before]
        if new:
            self.page = new[-1]
            self._settle()
        return True, cand["text"]

    # ------------------------------------------------------------------ 로그인
    def state(self) -> str:
        return login_state(self.page.url, self.cfg["main_url"], self.cfg["login_url"],
                           self._visible_password() is not None)

    def _main_page(self):
        for p in self.context.pages:
            if login_state(p.url, self.cfg["main_url"], self.cfg["login_url"], False) == "logged_in":
                return p
        return None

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

    def ensure_logged_in(self, timeout_s: int = 30) -> StepResult:
        main = self._main_page()
        if main is not None:
            self.page = main
            return StepResult(True, "이미 로그인됨")
        st = self.state()
        if st != "login":
            try:
                self.page.goto(self.cfg["main_url"], timeout=30000)
            except Exception as e:  # noqa: BLE001
                return self._fail("login", f"주소 열기 실패: {type(e).__name__}")
            self._settle()
            if self.state() == "logged_in":
                return StepResult(True, "이미 로그인됨(세션 유지)")
            if self.state() != "login":
                self.page.goto(self.cfg["login_url"], timeout=30000)
                self._settle()
        sec = self.dismiss_security()
        if sec is not None and not sec.ok:
            return sec
        uid, pw = self._creds()
        if not uid or not pw:
            return self._fail("login", ".env GYEONGRI_ID / GYEONGRI_PW 비어 있음")
        found = self._visible_password()
        if not found:
            return self._fail("login", f"로그인 화면인데 비밀번호 칸 없음 (주소 {self.page.url})")
        fr, pw_loc = found
        id_loc = self._id_field(fr)
        if id_loc is None:
            return self._fail("login", "아이디 칸 못 찾음")
        n_dialogs = len(self.dialogs)
        if not self._wait_clear(pw_loc):
            return self._fail("login", "로딩 덮개(스피너)가 15초 넘게 안 걷힘")
        try:
            id_loc.fill(uid, timeout=5000)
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
        while time.time() < deadline:
            self.page.wait_for_timeout(1000)
            main = self._main_page()
            if main is not None:
                self.page = main
                self._settle()
                return StepResult(True, "로그인 완료")
            sec = self.dismiss_security()
            if sec is not None and not sec.ok:
                return sec
        msgs = [d["message"] for d in self.dialogs[n_dialogs:]]
        why = ("알림: " + " / ".join(_clean(m)[:80] for m in msgs)) if msgs else f"주소 {self.page.url}"
        return self._fail("login", f"{timeout_s}초 안에 메인 화면(main_url) 도달 못 함 — {why}")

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
            main.wait_for_timeout(700)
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
            page.wait_for_timeout(500)
            return True
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ 메뉴 이동
    def goto_menu(self, key: str) -> StepResult:
        """sheets.yaml gyeongri.menu.<key> 의 경로들(글자 목록)을 차례로 시도 — 경로의 글자를 순서대로 눌러 들어간다."""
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
                ok, txt = self.click_text([text], scope=scope)
                if not ok:
                    break
                done.append(txt)
                self._settle(ms=900)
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
            work.wait_for_timeout(wait_ms)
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
