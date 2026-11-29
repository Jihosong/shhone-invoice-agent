"""경리나라 창 구조 조사 (2단계 준비 — 에이전트와 무관하게 단독 실행).

    python scripts/probe_gyeongri.py                 # 창 찾기 → 전면 → 트리 덤프 + 스크린샷 + 요약
    python scripts/probe_gyeongri.py --title 경리나라  # 제목에 들어갈 글자 (기본 경리나라)
    python scripts/probe_gyeongri.py --list          # 최상위 창 목록만 (제목으로 못 찾을 때)
    python scripts/probe_gyeongri.py --from-file data/probe/tree_20261129_101500.txt   # 저장된 덤프만 다시 요약

결과: data/probe/tree_<시각>.txt (한 줄 = 컨트롤 하나, 들여쓰기 = 깊이, 탭 구분)
      data/probe/screen_<시각>.png (전체 화면)
트리 줄 형식:  <들여쓰기 2칸×깊이>[타입]\tname=…\tid=…\tclass=…\tfw=…\trect=(l,t,r,b)\tvis=1|0
트리는 두 부분: ① UIA 트리(창마다) ② win32 자식 창(HWND) 트리 — 타입이 [HWND]인 줄. 델파이처럼 UIA가 속을 못 보는
프로그램도 HWND 트리로는 화면 구성(클래스 이름)을 알 수 있다. 크롬 렌더 창(Chrome_RenderWidgetHostHWND) 아래에는
그 창에서 다시 뜬 UIA 트리를 붙인다(웹뷰 접근성이 켜져 있으면 버튼·입력칸이 보임).
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROBE_DIR = ROOT / "data" / "probe"

INTERACTIVE = {"Button": "버튼", "MenuItem": "메뉴", "Menu": "메뉴", "MenuBar": "메뉴",
               "Edit": "입력칸", "ComboBox": "입력칸"}

HWND = "HWND"  # win32 자식 창 줄의 타입

WEB = "Chromium 웹뷰(CEF/Electron)"
# 클래스 이름 → 화면 기술 추정 (앞부분 일치, 위에서부터). 못 맞추면 'T'+대문자 → 델파이 VCL.
CLASS_HINTS = [
    ("Chrome_WidgetWin", WEB), ("Chrome_RenderWidgetHostHWND", WEB),
    ("TCEFWindowParent", WEB), ("TChromium", WEB), ("CefBrowserWindow", WEB),
    ("Internet Explorer_Server", "IE 웹브라우저 컨트롤"), ("Shell Embedding", "IE 웹브라우저 컨트롤"),
    ("Shell DocObject View", "IE 웹브라우저 컨트롤"),
    ("WindowsForms10", "닷넷 WinForms"),
    ("HwndWrapper", "WPF"),
    ("Afx:", "MFC"),
    ("Qt", "Qt"),
    ("#32770", "Win32 대화상자"),
]
_DELPHI = re.compile(r"^T[A-Za-z0-9_]+$")  # TMainForm, TcxButton, Tc1Panel …
_WIN32_T = ("ToolbarWindow", "Tray", "TaskList", "TabControl", "TitleBar")  # T로 시작하는 표준 win32 클래스
FRAMEWORK_HINTS = {"Chrome": WEB, "WinForm": "닷넷 WinForms", "WPF": "WPF",
                   "Win32": "Win32", "DirectUI": "DirectUI", "XAML": "UWP/XAML", "InternetExplorer": "IE 웹브라우저 컨트롤"}


# ---------------------------------------------------------------- 트리 줄 형식 (쓰기·읽기)
def _clean(s) -> str:
    return re.sub(r"[\t\r\n]+", " ", str(s or "")).strip()


def format_node(n: dict) -> str:
    r = n.get("rect")
    rect = f"({r[0]},{r[1]},{r[2]},{r[3]})" if r else "()"
    return ("  " * n["depth"] + f"[{_clean(n.get('control_type')) or '?'}]"
            f"\tname={_clean(n.get('name'))}\tid={_clean(n.get('automation_id'))}"
            f"\tclass={_clean(n.get('class_name'))}\tfw={_clean(n.get('framework_id'))}\trect={rect}"
            f"\tvis={0 if n.get('visible') is False else 1}")


_LINE = re.compile(r"^(?P<ind> *)\[(?P<type>[^\]]*)\]\t(?P<rest>.*)$")


def parse_line(line: str) -> dict | None:
    m = _LINE.match(line.rstrip("\r\n"))
    if not m:
        return None
    fields = {}
    for part in m["rest"].split("\t"):
        k, _, v = part.partition("=")
        fields[k] = v
    rect = None
    rm = re.fullmatch(r"\((-?\d+),(-?\d+),(-?\d+),(-?\d+)\)", fields.get("rect", ""))
    if rm:
        rect = tuple(int(x) for x in rm.groups())
    return {"depth": len(m["ind"]) // 2, "control_type": m["type"], "name": fields.get("name", ""),
            "automation_id": fields.get("id", ""), "class_name": fields.get("class", ""),
            "framework_id": fields.get("fw", ""), "rect": rect, "visible": fields.get("vis", "1") != "0"}


def parse_tree(text: str) -> list[dict]:
    return [n for n in (parse_line(l) for l in text.splitlines()) if n]


# ---------------------------------------------------------------- 요약·판정
def tech_of(cls: str) -> str | None:
    for prefix, label in CLASS_HINTS:
        if cls.startswith(prefix):
            return label
    return "델파이 VCL" if _DELPHI.match(cls) and not cls.startswith(_WIN32_T) else None


def classify_tech(class_counts: Counter, fw_counts: Counter | None = None) -> Counter:
    """클래스 이름·framework_id 분포 → 화면 기술 추정 (컨트롤 수 기준)."""
    tech = Counter()
    for cls, c in class_counts.items():
        label = tech_of(cls)
        if label:
            tech[label] += c
    if not tech and fw_counts:
        for fw, c in fw_counts.items():
            if fw in FRAMEWORK_HINTS:
                tech[FRAMEWORK_HINTS[fw]] += c
    return tech


def summarize(nodes: list[dict]) -> dict:
    """UIA 줄과 [HWND] 줄을 나눠 센다. 컨트롤 총 수·조작 컨트롤·판정은 UIA 기준."""
    uia = [n for n in nodes if n["control_type"] != HWND]
    hwnds = [n for n in nodes if n["control_type"] == HWND]
    named = Counter()
    unnamed = Counter()
    for n in uia:
        kind = INTERACTIVE.get(n["control_type"])
        if kind:
            (named if _clean(n["name"]) else unnamed)[kind] += 1
    uia_classes = Counter(n["class_name"] for n in uia if n["class_name"])
    hwnd_classes = Counter(n["class_name"] for n in hwnds if n["class_name"])
    fws = Counter(n["framework_id"] for n in uia if n["framework_id"])
    s = {"top_windows": sum(1 for n in uia if n["depth"] == 0), "total": len(uia),
         "hwnd_total": len(hwnds), "hwnd_visible": sum(1 for n in hwnds if n.get("visible", True)),
         "named": {k: named.get(k, 0) for k in ("버튼", "메뉴", "입력칸")},
         "unnamed": {k: unnamed.get(k, 0) for k in ("버튼", "메뉴", "입력칸")},
         "classes": uia_classes, "hwnd_classes": hwnd_classes, "frameworks": fws,
         "types": Counter(n["control_type"] for n in uia),
         "tech": classify_tech(uia_classes + hwnd_classes, fws)}
    s["verdict"] = verdict(s)
    return s


def verdict(s: dict) -> str:
    """UIA 노출 정도. 이름 있는 조작 컨트롤(버튼·메뉴·입력칸) 수와 비율로 판정."""
    named = sum(s["named"].values())
    inter = named + sum(s["unnamed"].values())
    ratio = named / inter if inter else 0.0
    if s["total"] <= 20 or named < 5:
        return "거의 없음(화면 인식 필요)"
    if named >= 30 and ratio >= 0.6:
        return "UIA 노출 양호"
    return "부분"


def format_summary(s: dict, top_n: int = 12) -> str:
    lines = [
        f"최상위 창 수: {s['top_windows']}",
        f"컨트롤 총 수: {s['total']}",
        "이름 있는 조작 컨트롤: " + ", ".join(f"{k} {v}" for k, v in s["named"].items())
        + "   (이름 없음: " + ", ".join(f"{k} {v}" for k, v in s["unnamed"].items()) + ")",
        "컨트롤 타입 상위: " + ", ".join(f"{k} {v}" for k, v in s["types"].most_common(top_n)),
        "UIA 클래스 이름 분포 상위:",
    ]
    lines += [f"  {c:6d}  {k}" for k, c in s["classes"].most_common(top_n)] or ["  (없음)"]
    if s["hwnd_total"]:
        lines.append(f"win32 자식 창(HWND): {s['hwnd_total']}개 (보이는 것 {s['hwnd_visible']}) — 클래스 분포 상위:")
        lines += [f"  {c:6d}  {k}" for k, c in s["hwnd_classes"].most_common(top_n)]
    if s["frameworks"]:
        lines.append("framework_id: " + ", ".join(f"{k} {v}" for k, v in s["frameworks"].most_common()))
    lines.append("기술 추정: " + (", ".join(f"{k}({v})" for k, v in s["tech"].most_common()) or "알 수 없음"))
    lines.append(f"판정: {s['verdict']}")
    return "\n".join(lines)


# ---------------------------------------------------------------- 실제 창 (Windows 전용)
def set_dpi_aware():
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass


def process_path(pid: int) -> str:
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            return buf.value if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) else ""
        finally:
            k32.CloseHandle(h)
    except Exception:
        return ""


def enum_top_windows() -> list[dict]:
    """보이는 최상위 창 전부 (win32 열거 — UIA 데스크톱 목록은 델파이 소유 창을 빠뜨린다)."""
    import win32gui
    import win32process
    out = []

    def cb(h, _):
        if win32gui.IsWindowVisible(h):
            _, pid = win32process.GetWindowThreadProcessId(h)
            l, t, r, b = win32gui.GetWindowRect(h)
            out.append({"hwnd": h, "pid": pid, "title": win32gui.GetWindowText(h),
                        "class": win32gui.GetClassName(h), "area": max(r - l, 0) * max(b - t, 0)})
    win32gui.EnumWindows(cb, None)
    return out


def pick_windows(wins: list[dict], title_part: str, path_of) -> list[dict]:
    """경리나라 프로세스의 보이는 창들, 큰 순서(첫째 = 주 창).

    프로세스 고르기: 창 제목에 title_part가 있거나(숨은 'AI 경리나라' TApplication 창 포함)
    실행 파일 경로에 있는 프로세스 (주 창 제목은 회사명이라 '경리나라'가 없다).
    """
    pids = {w["pid"] for w in wins if title_part in w["title"]}
    pids |= {pid for pid in {w["pid"] for w in wins} - pids if title_part in path_of(pid)}
    hits = [w for w in wins if w["pid"] in pids and w["area"] > 0]
    return sorted(hits, key=lambda w: -w["area"])


def find_windows(title_part: str) -> list[dict]:
    return pick_windows(enum_top_windows(), title_part, process_path)


def list_windows():
    for w in enum_top_windows():
        print(f"hwnd={w['hwnd']:<9} pid={w['pid']:<6} {w['title']!r:45} class={w['class']!r:30} "
              f"area={w['area']:<8} {process_path(w['pid'])}")


def bring_front(hwnd: int):
    try:
        from pywinauto.controls.hwndwrapper import HwndWrapper
        w = HwndWrapper(hwnd)
        if w.is_minimized():
            w.restore()
        w.set_focus()
    except Exception as e:
        print(f"전면으로 올리기 실패(무시): {e}")


def _info_to_node(info, depth: int) -> dict:
    def g(attr):
        try:
            return getattr(info, attr)
        except Exception:
            return ""
    try:
        r = info.rectangle
        rect = (r.left, r.top, r.right, r.bottom)
    except Exception:
        rect = None
    return {"depth": depth, "control_type": g("control_type") or "", "name": g("name") or "",
            "automation_id": g("automation_id") or "", "class_name": g("class_name") or "",
            "framework_id": g("framework_id") or "", "rect": rect}


def walk(info, max_nodes: int = 200_000):
    """깊이 제한 없이 전위 순회 (재귀 대신 스택). 안전장치로 노드 수 상한만."""
    stack = [(info, 0)]
    count = 0
    while stack and count < max_nodes:
        cur, d = stack.pop()
        yield _info_to_node(cur, d)
        count += 1
        try:
            kids = cur.children()
        except Exception:
            kids = []
        for k in reversed(kids):
            stack.append((k, d + 1))


RENDER_HOST = "Chrome_RenderWidgetHostHWND"


def walk_hwnd(hwnd: int, depth: int = 0, max_nodes: int = 50_000):
    """win32 자식 창 트리 (전위). 크롬 렌더 창 아래에는 그 창의 UIA 트리를 붙인다."""
    import win32con
    import win32gui
    from pywinauto.uia_element_info import UIAElementInfo
    stack = [(hwnd, depth)]
    count = 0
    while stack and count < max_nodes:
        h, d = stack.pop()
        try:
            l, t, r, b = win32gui.GetWindowRect(h)
            cls = win32gui.GetClassName(h)
            node = {"depth": d, "control_type": HWND, "name": win32gui.GetWindowText(h), "automation_id": "",
                    "class_name": cls, "framework_id": "win32", "rect": (l, t, r, b),
                    "visible": bool(win32gui.IsWindowVisible(h))}
        except Exception:
            continue
        yield node
        count += 1
        if cls == RENDER_HOST:
            for n in walk(UIAElementInfo(h)):
                count += 1
                yield {**n, "depth": n["depth"] + d + 1}
        kids = []
        try:
            c = win32gui.GetWindow(h, win32con.GW_CHILD)
            while c:
                kids.append(c)
                c = win32gui.GetWindow(c, win32con.GW_HWNDNEXT)
        except Exception:
            pass
        for k in reversed(kids):
            stack.append((k, d + 1))


def wake_render_hosts(hwnds: list[int]) -> int:
    """크롬 렌더 창에 UIA 요청을 한 번 보내 둔다 — 크로미엄은 첫 요청 뒤 접근성 트리를 비동기로 만든다."""
    import win32gui
    from pywinauto.uia_element_info import UIAElementInfo
    hosts = []

    def cb(h, acc):
        if win32gui.GetClassName(h) == RENDER_HOST:
            acc.append(h)
        return True
    for top in hwnds:
        try:
            win32gui.EnumChildWindows(top, cb, hosts)
        except Exception:
            pass
    for h in hosts:
        try:
            UIAElementInfo(h).children()
        except Exception:
            pass
    return len(hosts)


def screenshot(path: Path):
    import mss
    import mss.tools
    with (mss.MSS() if hasattr(mss, "MSS") else mss.mss()) as sct:
        mon = sct.monitors[0]  # 모든 모니터 합친 화면
        img = sct.grab(mon)
        mss.tools.to_png(img.rgb, img.size, output=str(path))


def probe(title_part: str) -> int:
    set_dpi_aware()
    wins = find_windows(title_part)
    if not wins:
        print(f"'{title_part}' 창·프로세스를 찾지 못했습니다. 경리나라를 켜고 로그인한 뒤 다시 실행하세요. (창 목록: --list)")
        return 1
    PROBE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    tree_path = PROBE_DIR / f"tree_{stamp}.txt"
    shot_path = PROBE_DIR / f"screen_{stamp}.png"

    bring_front(wins[0]["hwnd"])
    time.sleep(0.8)  # 다시 그려질 시간

    screenshot(shot_path)
    from pywinauto.uia_element_info import UIAElementInfo
    if wake_render_hosts([w["hwnd"] for w in wins]):
        time.sleep(1.5)
    t0 = time.time()
    nodes = []
    with tree_path.open("w", encoding="utf-8") as f:
        f.write(f"# 경리나라 UIA 트리 {stamp}  창: " + " | ".join(f"{w['title']}({w['class']})" for w in wins) + "\n")
        for w in wins:
            for n in walk(UIAElementInfo(w["hwnd"])):
                nodes.append(n)
                f.write(format_node(n) + "\n")
        f.write("# ---- win32 자식 창(HWND) 트리 ----\n")
        for w in wins:
            for n in walk_hwnd(w["hwnd"]):
                nodes.append(n)
                f.write(format_node(n) + "\n")

    print(f"트리: {tree_path}  ({time.time() - t0:.1f}초)")
    print(f"스크린샷: {shot_path}")
    print("찾은 창: " + " | ".join(f"{w['title']!r}({w['class']})" for w in wins))
    print(format_summary(summarize(nodes)))
    return 0


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="경리나라 창 구조(UIA) 조사")
    ap.add_argument("--title", default="경리나라", help="창 제목에 들어갈 글자")
    ap.add_argument("--from-file", help="저장된 tree_*.txt 를 다시 요약만")
    ap.add_argument("--list", action="store_true", help="최상위 창 목록(pid·제목·클래스·실행 파일)만 출력")
    a = ap.parse_args(argv)
    if a.list:
        set_dpi_aware()
        list_windows()
        return 0
    if a.from_file:
        print(format_summary(summarize(parse_tree(Path(a.from_file).read_text(encoding="utf-8")))))
        return 0
    return probe(a.title)


if __name__ == "__main__":
    sys.exit(main())
