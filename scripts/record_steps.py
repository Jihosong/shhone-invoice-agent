"""사람 동작 기록 (2단계 준비 — 에이전트와 무관하게 단독 실행).

    python scripts/record_steps.py        # "기록 중, F8 로 종료" → 경리나라에서 평소대로 작업 → F8

마우스 클릭·더블클릭·키 입력마다: 시각, 종류, 화면 좌표, 그 좌표 아래 컨트롤(UIA 타입·이름·automation_id·사각형, 없으면
null) + 그 좌표의 win32 창(hwnd·클래스·글자·사각형 — 경리나라는 델파이라 UIA보다 이쪽이 쓸모 있음),
활성 창 제목, 클릭 직전 전체 스크린샷(클릭 지점 빨간 원) + 주변 200×200 크롭.
키는 글자를 남기지 않는다 — "텍스트 n글자 입력" / "Enter" / "Tab" / "Ctrl+V" 식으로만(비밀번호 보호).

결과: data/record/<시각>/steps.json (단계마다 갱신) + step_NNN.png / step_NNN_crop.png, 끝나면 steps.md.

입력을 늦추지 않게: 훅 콜백(pynput)은 시각·좌표·활성 창 제목만 적고 큐에 넣는다. 스크린샷은 별도 스레드가
0.2초마다 미리 떠 두고, 클릭 시각 직전 프레임을 쓴다(= 클릭 직전 화면, 최대 0.2초 전). UIA 조회·PNG 저장은 작업 스레드.
훅은 가로채지 않는다(suppress 안 함) — 경리나라는 입력을 그대로 받는다.
"""
from __future__ import annotations

import argparse
import json
import queue
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RECORD_DIR = ROOT / "data" / "record"
CROP = 200
FRAME_INTERVAL = 0.2
STOP_KEY = "F8"

SPECIAL_KEYS = {
    "enter": "Enter", "tab": "Tab", "esc": "Esc", "backspace": "Backspace", "delete": "Delete",
    "space": None,  # 공백은 텍스트로 센다
    "up": "↑", "down": "↓", "left": "←", "right": "→", "home": "Home", "end": "End",
    "page_up": "PageUp", "page_down": "PageDown", "insert": "Insert",
}
MODIFIERS = {"ctrl", "ctrl_l", "ctrl_r", "alt", "alt_l", "alt_r", "alt_gr", "shift", "shift_l", "shift_r",
             "cmd", "cmd_l", "cmd_r"}
MOD_LABEL = {"ctrl": "Ctrl", "alt": "Alt", "cmd": "Win"}
MOD_ORDER = ["ctrl", "alt", "shift", "cmd"]
KIND_LABEL = {"click": "클릭", "double_click": "더블클릭", "right_click": "오른쪽 클릭",
              "middle_click": "가운데 클릭", "key": "키", "text": "텍스트 입력"}


# ---------------------------------------------------------------- 순수 함수 (테스트 대상)
def mod_base(name: str) -> str:
    """ctrl_l → ctrl, alt_gr → alt."""
    return name.split("_")[0]


def describe_key(key_name: str | None, is_char: bool, mods: set[str], vk: int | None = None) -> dict:
    """키 하나 → {"kind": "text"|"key"|"ignore", "label": ...}. 글자 자체는 절대 담지 않는다.

    key_name: 특수키 이름(pynput Key.name, 예 'enter', 'f5') — 글자키면 None
    is_char: 글자키 여부, mods: 눌려 있는 수식키 기본 이름(ctrl/alt/shift/cmd), vk: 가상 키코드(단축키 글자용)
    """
    if key_name and key_name in MODIFIERS:
        return {"kind": "ignore"}
    combo = [m for m in MOD_ORDER if m in mods and m != "shift"]
    if is_char or key_name == "space":
        if combo:  # Ctrl+V 같은 단축키: 글자키는 vk로 (Ctrl 누르면 char가 제어문자로 옴)
            letter = chr(vk) if vk and (0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A) else "?"
            return {"kind": "key", "label": "+".join(MOD_LABEL[m] for m in combo) + "+" + letter}
        return {"kind": "text", "label": "텍스트"}
    if key_name is None:
        return {"kind": "ignore"}
    label = SPECIAL_KEYS.get(key_name)
    if label is None:
        label = key_name.upper() if key_name.startswith("f") and key_name[1:].isdigit() else key_name
    shift = ["Shift"] if "shift" in mods else []
    return {"kind": "key", "label": "+".join([MOD_LABEL[m] for m in combo] + shift + [label])}


def text_label(n: int) -> str:
    return f"텍스트 {n}글자 입력"


def is_double_click(prev: dict | None, cur: dict, max_ms: int, max_px: int) -> bool:
    """prev/cur = {"t": 초, "x", "y", "button"}. 같은 버튼·시간 안·거리 안이면 더블클릭."""
    if not prev or prev.get("button") != cur.get("button"):
        return False
    if (cur["t"] - prev["t"]) * 1000 > max_ms:
        return False
    return abs(cur["x"] - prev["x"]) <= max_px and abs(cur["y"] - prev["y"]) <= max_px


def click_kind(button: str) -> str:
    return {"left": "click", "right": "right_click", "middle": "middle_click"}.get(button, "click")


def pick_frame(frames, t: float):
    """frames = [(시각, 데이터), ...] 오래된 순. t 이전(같음 포함) 가장 늦은 프레임, 없으면 가장 오래된 것."""
    best = None
    for ft, data in frames:
        if ft <= t:
            best = (ft, data)
        else:
            break
    if best is None and frames:
        best = frames[0]
    return best


def crop_box(x: int, y: int, w: int, h: int, size: int = CROP) -> tuple[int, int, int, int]:
    """(x,y) 중심 size×size, 화면 밖으로 나가면 안쪽으로 밀기. 반환 (l,t,r,b)."""
    size_w, size_h = min(size, w), min(size, h)
    l = min(max(x - size_w // 2, 0), w - size_w)
    t = min(max(y - size_h // 2, 0), h - size_h)
    return l, t, l + size_w, t + size_h


def _md(s) -> str:
    return str(s if s not in (None, "") else "-").replace("|", "\\|").replace("\n", " ")


def control_label(c: dict | None, hwnd: dict | None = None) -> str:
    if not c:
        if hwnd and hwnd.get("class_name"):
            return f"[{hwnd['class_name']}]" + (f" '{hwnd['text']}'" if hwnd.get("text") else "")
        return "-"
    parts = [c.get("control_type") or "?"]
    if c.get("name"):
        parts.append(f"'{c['name']}'")
    if c.get("automation_id"):
        parts.append(f"#{c['automation_id']}")
    return " ".join(parts)


def steps_markdown(steps: list[dict], title: str = "") -> str:
    lines = [f"# 동작 기록 {title}".rstrip(), "", f"단계 {len(steps)}개", "",
             "| 번호 | 시각 | 동작 | 좌표 | 컨트롤 | 창 제목 | 스크린샷 |",
             "|---:|---|---|---|---|---|---|"]
    for s in steps:
        act = s.get("label") or KIND_LABEL.get(s["kind"], s["kind"])
        pos = f"({s['x']},{s['y']})" if s.get("x") is not None else "-"
        shot = s.get("screenshot") or ""
        shot = f"{shot} / {s['crop']}" if shot and s.get("crop") else shot
        lines.append(f"| {s['no']} | {_md(s['time'][11:19])} | {_md(act)} | {pos} | {_md(control_label(s.get('control'), s.get('hwnd')))} "
                     f"| {_md(s.get('window'))} | {_md(shot)} |")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- Windows 연동
def set_dpi_aware():
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass


def foreground_title() -> str:
    try:
        import win32gui
        return win32gui.GetWindowText(win32gui.GetForegroundWindow())
    except Exception:
        return ""


def double_click_limits() -> tuple[int, int]:
    try:
        import ctypes
        u = ctypes.windll.user32
        return int(u.GetDoubleClickTime()), max(int(u.GetSystemMetrics(36)) // 2, 2)  # SM_CXDOUBLECLK
    except Exception:
        return 500, 2


def _elem_dict(info) -> dict | None:
    if info is None:
        return None
    try:
        r = info.rectangle
        rect = [r.left, r.top, r.right, r.bottom]
    except Exception:
        rect = None

    def g(a):
        try:
            return getattr(info, a) or ""
        except Exception:
            return ""
    return {"control_type": g("control_type"), "name": g("name"), "automation_id": g("automation_id"),
            "class_name": g("class_name"), "rect": rect}


def hwnd_at(x: int, y: int) -> dict | None:
    """좌표 아래 win32 창(가장 안쪽 자식). 델파이 화면은 UIA보다 이쪽 클래스 이름이 쓸모 있다."""
    try:
        import win32gui
        h = win32gui.WindowFromPoint((x, y))
        if not h:
            return None
        l, t, r, b = win32gui.GetWindowRect(h)
        return {"hwnd": h, "class_name": win32gui.GetClassName(h), "text": win32gui.GetWindowText(h),
                "rect": [l, t, r, b]}
    except Exception:
        return None


def control_at(x: int, y: int, hwnd: int | None = None) -> dict | None:
    """좌표 아래 UIA 컨트롤. ElementFromPoint가 거부되면(경리나라에서 '액세스 거부' 실측) 그 HWND에서 다시."""
    from pywinauto.uia_element_info import UIAElementInfo
    try:
        return _elem_dict(UIAElementInfo.from_point(x, y))
    except Exception:
        pass
    if hwnd:
        try:
            return _elem_dict(UIAElementInfo(hwnd))
        except Exception:
            pass
    return None


def focused_control() -> dict | None:
    try:
        from pywinauto.uia_element_info import UIAElementInfo
        from pywinauto.uia_defines import IUIA
        return _elem_dict(UIAElementInfo(IUIA().iuia.GetFocusedElement()))
    except Exception:
        return None


class FrameBuffer(threading.Thread):
    """0.2초마다 전체 화면을 떠서 최근 몇 장만 들고 있는다 (클릭 직전 화면용)."""

    def __init__(self, keep: int = 8):
        super().__init__(daemon=True)
        self.frames = deque(maxlen=keep)
        self.lock = threading.Lock()
        self.stop_evt = threading.Event()
        self.origin = (0, 0)
        self.size = (0, 0)

    def run(self):
        import mss
        with (mss.MSS() if hasattr(mss, "MSS") else mss.mss()) as sct:
            mon = sct.monitors[0]
            self.origin = (mon["left"], mon["top"])
            self.size = (mon["width"], mon["height"])
            while not self.stop_evt.is_set():
                t = time.time()
                img = sct.grab(mon)
                with self.lock:
                    self.frames.append((t, (img.size, img.bgra)))
                self.stop_evt.wait(max(FRAME_INTERVAL - (time.time() - t), 0.01))

    def get(self, t: float):
        with self.lock:
            frames = list(self.frames)
        return pick_frame(frames, t)


class Recorder:
    def __init__(self, out_dir: Path):
        self.out = out_dir
        self.out.mkdir(parents=True, exist_ok=True)
        self.q: queue.Queue = queue.Queue()
        self.steps: list[dict] = []
        self.mods: set[str] = set()
        self.stopped = threading.Event()
        self.frames = FrameBuffer()
        self.dbl_ms, self.dbl_px = double_click_limits()
        self.last_click: dict | None = None
        self.text_step: dict | None = None

    # --- 훅 콜백: 가볍게 (시각·좌표·창 제목만) ---
    def on_click(self, x, y, button, pressed):
        if pressed:
            self.q.put({"ev": "click", "t": time.time(), "x": int(x), "y": int(y),
                        "button": getattr(button, "name", str(button)), "window": foreground_title()})

    def on_press(self, key):
        name = getattr(key, "name", None)
        char = getattr(key, "char", None)
        if name and name in MODIFIERS:
            self.mods.add(mod_base(name))
            return
        if name and name.upper() == STOP_KEY:
            self.q.put({"ev": "stop"})
            return False
        self.q.put({"ev": "key", "t": time.time(), "name": name, "is_char": name is None,
                    "vk": getattr(key, "vk", None), "mods": set(self.mods), "window": foreground_title()})

    def on_release(self, key):
        name = getattr(key, "name", None)
        if name and name in MODIFIERS:
            self.mods.discard(mod_base(name))

    # --- 작업 스레드 ---
    def _base(self, ev, kind) -> dict:
        return {"no": len(self.steps) + 1, "time": datetime.fromtimestamp(ev["t"]).isoformat(timespec="milliseconds"),
                "kind": kind, "x": ev.get("x"), "y": ev.get("y"), "control": None, "hwnd": None,
                "window": ev.get("window", ""),
                "screenshot": None, "crop": None}

    def _save_shots(self, step, ev):
        got = self.frames.get(ev["t"])
        if not got:
            return
        from PIL import Image, ImageDraw
        _, (size, bgra) = got
        img = Image.frombuffer("RGB", size, bgra, "raw", "BGRX", 0, 1)
        x, y = ev["x"] - self.frames.origin[0], ev["y"] - self.frames.origin[1]
        crop = img.crop(crop_box(x, y, *size))
        draw = ImageDraw.Draw(img)
        for r, w in ((18, 3), (4, 0)):
            draw.ellipse((x - r, y - r, x + r, y + r), outline=(255, 0, 0), width=max(w, 1),
                         fill=(255, 0, 0) if w == 0 else None)
        base = f"step_{step['no']:03d}"
        img.save(self.out / f"{base}.png", optimize=False, compress_level=1)
        crop.save(self.out / f"{base}_crop.png")
        step["screenshot"], step["crop"] = f"{base}.png", f"{base}_crop.png"
        step["frame_age_ms"] = int((ev["t"] - got[0]) * 1000)

    def handle(self, ev):
        if ev["ev"] == "click":
            self.text_step = None
            if ev["button"] == "left" and is_double_click(self.last_click, ev, self.dbl_ms, self.dbl_px) \
                    and self.steps and self.steps[-1]["kind"] == "click":
                self.steps[-1]["kind"] = "double_click"
                self.last_click = None
                print(f"  {self.steps[-1]['no']:3d} 더블클릭")
                return
            self.last_click = ev
            step = self._base(ev, click_kind(ev["button"]))
            self._save_shots(step, ev)
            step["hwnd"] = hwnd_at(ev["x"], ev["y"])
            step["control"] = control_at(ev["x"], ev["y"], (step["hwnd"] or {}).get("hwnd"))
            self.steps.append(step)
            print(f"  {step['no']:3d} {KIND_LABEL[step['kind']]} ({ev['x']},{ev['y']}) "
                  f"{control_label(step['control'], step['hwnd'])}")
            return
        d = describe_key(ev["name"], ev["is_char"], ev["mods"], ev["vk"])
        if d["kind"] == "ignore":
            return
        if d["kind"] == "text":
            if self.text_step is not None:
                self.text_step["chars"] += 1
                self.text_step["label"] = text_label(self.text_step["chars"])
                return
            step = self._base(ev, "text")
            step["chars"] = 1
            step["label"] = text_label(1)
            step["control"] = focused_control()
            self.text_step = step
        else:
            self.text_step = None
            step = self._base(ev, "key")
            step["label"] = d["label"]
            step["control"] = focused_control()
        self.steps.append(step)
        print(f"  {step['no']:3d} {step['label']}")

    def save(self, final=False):
        (self.out / "steps.json").write_text(json.dumps(
            {"started": self.out.name, "screen": list(self.frames.size), "steps": self.steps},
            ensure_ascii=False, indent=1), encoding="utf-8")
        if final:
            (self.out / "steps.md").write_text(steps_markdown(self.steps, self.out.name), encoding="utf-8")

    def worker(self):
        try:
            import pythoncom
            pythoncom.CoInitialize()  # pywinauto는 STA 기준
        except Exception:
            pass
        while True:
            ev = self.q.get()
            if ev["ev"] == "stop":
                break
            try:
                self.handle(ev)
                self.save()
            except Exception as e:
                print(f"  (기록 실패: {e})")
        self.stopped.set()

    def run(self):
        from pynput import keyboard, mouse
        self.frames.start()
        time.sleep(FRAME_INTERVAL * 2)
        w = threading.Thread(target=self.worker, daemon=True)
        w.start()
        ml = mouse.Listener(on_click=self.on_click)
        kl = keyboard.Listener(on_press=self.on_press, on_release=self.on_release)
        ml.start()
        kl.start()
        print(f"기록 중, {STOP_KEY} 로 종료   (저장 위치: {self.out})")
        try:
            while not self.stopped.wait(0.5):
                pass
        except KeyboardInterrupt:
            self.q.put({"ev": "stop"})
            self.stopped.wait(5)
        ml.stop()
        kl.stop()
        self.frames.stop_evt.set()
        self.save(final=True)
        print(f"끝: 단계 {len(self.steps)}개 → {self.out / 'steps.md'}")


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="사람 동작 기록 (F8 로 종료)")
    ap.add_argument("--out", help="저장 폴더 (기본 data/record/<시각>)")
    a = ap.parse_args(argv)
    set_dpi_aware()
    out = Path(a.out) if a.out else RECORD_DIR / datetime.now().strftime("%Y%m%d_%H%M%S")
    Recorder(out).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
