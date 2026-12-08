"""봉투 프린터 큐 설정 (pywin32) — 명세표 프린터(기본) 옆에 꽂은 두 번째 삼성 SL-M2030을 'SHHONE-봉투'로.

1. 기본 프린터가 아닌 Samsung M2030(M203x) 큐를 찾음 — 없거나 둘 이상이면 목록만 찍고 끝 (--name 으로 지정).
   이미 'SHHONE-봉투'가 있으면 그것을 씀 (다시 돌려도 됨).
2. 이름 바꾸기 → 'SHHONE-봉투' (기본 프린터는 절대 바꾸지 않음 — 끝에 기본 프린터가 그대로인지 확인).
3. 사용자 지정 용지 폼 'SHHONE 봉투 220x105' (AddForm, 이미 있으면 SetForm).
   폼은 급지 방향 그대로 폭 105 x 길이 220mm로 만든다(윈도우 기본 'Envelope DL'이 110x220인 것과 같은 방식):
   M2030 사용자 지정 용지는 폭 76~216mm라 220mm 쪽을 폭으로 넣을 수 없음 → 짧은 변(105mm)부터 들어가고,
   큐 기본 방향을 '가로'로 해서 220x105 가로 PDF가 그대로 찍힌다.
4. 그 큐의 기본 DEVMODE(전역 + 이 사용자): 위 폼 + 가로 + 용지 종류 봉투(드라이버 목록에 '봉투'/'Envelope'가 있으면).
5. 윈도우 '기본 프린터 자동 관리'가 켜져 있으면 끔 (HKCU …\\Windows NT\\CurrentVersion\\Windows LegacyDefaultPrinterMode=1)
   — 마지막에 쓴 프린터가 기본이 되어 명세표가 봉투 프린터로 가는 일을 막음.
끝나면 두 큐의 이름·포트·드라이버·기본 용지·방향을 찍는다.

사용:  python scripts/setup_envelope_queue.py [--name "Samsung M203x Series (1 복사본)"] [--dry-run]
이름 바꾸기·폼 추가는 관리자 권한이 필요할 수 있다 (거부되면 관리자 PowerShell 에서 다시).
"""
from __future__ import annotations

import argparse
import sys

TARGET = "SHHONE-봉투"
FORM = "SHHONE 봉투 220x105"
FORM_W_MM, FORM_H_MM = 105, 220          # 급지 방향 (폭 x 길이)
MODEL_KEYS = ("m2030", "m203x", "m2020", "m202x")
DM_ORIENTATION, DM_PAPERSIZE, DM_PAPERLENGTH, DM_PAPERWIDTH = 0x1, 0x2, 0x4, 0x8
DM_FORMNAME, DM_MEDIATYPE = 0x10000, 0x2000000
DMORIENT_LANDSCAPE = 2
DM_IN_BUFFER, DM_OUT_BUFFER = 8, 2
DC_PAPERS, DC_PAPERNAMES, DC_MEDIATYPES, DC_MEDIATYPENAMES = 2, 16, 33, 34


def is_model(p: dict) -> bool:
    text = f"{p.get('pPrinterName', '')} {p.get('pDriverName', '')}".lower().replace(" ", "")
    return "samsung" in text and any(k in text for k in MODEL_KEYS)


def pick(printers: list[dict], default: str, name: str | None) -> tuple[dict | None, str]:
    """→ (봉투로 쓸 큐, 설명). 기본 프린터는 절대 고르지 않음."""
    if name:
        p = next((x for x in printers if x["pPrinterName"] == name), None)
        if p is None:
            return None, f"--name {name!r} 큐 없음"
        if name == default:
            return None, f"{name!r} 은 기본 프린터(명세표) — 봉투로 쓸 수 없음"
        return p, "지정"
    done = next((x for x in printers if x["pPrinterName"] == TARGET), None)
    if done is not None:
        return done, "이미 설정됨"
    cands = [x for x in printers if x["pPrinterName"] != default and is_model(x)]
    if len(cands) == 1:
        return cands[0], "자동 선택"
    return None, ("기본 프린터가 아닌 Samsung M2030 큐 없음" if not cands else
                  f"Samsung M2030 큐 {len(cands)}개 — --name 으로 지정")


def describe(api, name: str) -> str:
    h = api.OpenPrinter(name)
    try:
        p = api.GetPrinter(h, 2)
        dm = p.get("pDevMode")
        if not dm:
            paper = "?"
        elif dm.PaperSize == 256:   # DMPAPER_USER — FormName 칸은 드라이버가 옛 값을 남겨 둘 수 있어 안 봄
            paper = f"사용자 정의 {dm.PaperWidth / 10:g}x{dm.PaperLength / 10:g}mm"
        else:
            paper = f"{dm.FormName} (PaperSize {dm.PaperSize})"
        orient = {1: "세로", 2: "가로"}.get(getattr(dm, "Orientation", 0), "?") if dm else "?"
        return f"{name!r} 포트 {p.get('pPortName')} 드라이버 {p.get('pDriverName')} 기본 용지 {paper} 방향 {orient}"
    finally:
        api.ClosePrinter(h)


def legacy_default_mode(write: bool) -> str:
    import winreg
    path = r"Software\Microsoft\Windows NT\CurrentVersion\Windows"
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as k:
        try:
            cur = winreg.QueryValueEx(k, "LegacyDefaultPrinterMode")[0]
        except FileNotFoundError:
            cur = 0
        if cur == 1:
            return "기본 프린터 자동 관리: 이미 꺼짐"
        if not write:
            return "기본 프린터 자동 관리: 켜짐 → 끔 예정 (dry-run)"
        winreg.SetValueEx(k, "LegacyDefaultPrinterMode", 0, winreg.REG_DWORD, 1)
        return "기본 프린터 자동 관리: 켜져 있어 끔 (LegacyDefaultPrinterMode=1)"


def ensure_form(api, h) -> str:
    um = 1000   # 폼 단위 = 1/1000 mm
    form = {"Flags": 0, "Name": FORM, "Size": {"cx": FORM_W_MM * um, "cy": FORM_H_MM * um},
            "ImageableArea": {"left": 0, "top": 0, "right": FORM_W_MM * um, "bottom": FORM_H_MM * um}}
    names = [f["Name"] for f in api.EnumForms(h)]
    if FORM in names:
        api.SetForm(h, FORM, form)
        return f"용지 폼 {FORM!r} 있음 → 크기 다시 맞춤 ({FORM_W_MM}x{FORM_H_MM}mm 급지 방향)"
    api.AddForm(h, form)
    return f"용지 폼 {FORM!r} 추가 ({FORM_W_MM}x{FORM_H_MM}mm 급지 방향)"


def _devcaps(name: str, port: str, cap: int, width: int = 0) -> list:
    """DeviceCapabilitiesW 직접 (pywin32 는 DC_MEDIATYPES 를 못 읽음). width=0 → DWORD 배열, >0 → 글자 칸 너비."""
    import ctypes
    from ctypes import wintypes
    f = ctypes.WinDLL("winspool.drv").DeviceCapabilitiesW
    f.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.WORD, ctypes.c_void_p, ctypes.c_void_p]
    n = f(name, port, cap, None, None)
    if n <= 0:
        return []
    if not width:
        buf = (wintypes.DWORD * n)()
        f(name, port, cap, buf, None)
        return list(buf)
    buf = ctypes.create_unicode_buffer(width * n)
    f(name, port, cap, buf, None)
    return [ctypes.wstring_at(ctypes.addressof(buf) + i * width * 2) for i in range(n)]


def envelope_media(name: str, port: str) -> tuple[int | None, str]:
    try:
        ids, names = _devcaps(name, port, DC_MEDIATYPES), _devcaps(name, port, DC_MEDIATYPENAMES, 64)
    except Exception as e:  # noqa: BLE001
        return None, f"용지 종류 목록 못 읽음 ({e})"
    hit = next((i for i, n in enumerate(names) if "봉투" in n or "envelope" in n.lower()), None)
    if hit is None:
        return None, "드라이버 용지 종류에 봉투 없음: " + ", ".join(names[:12])
    if len(ids) != len(names):   # 삼성 SPL 클래스 드라이버: 이름 17개에 번호 6개 — 짝을 알 수 없음
        return None, (f"드라이버가 용지 종류 이름 {len(names)}개에 번호 {len(ids)}개만 줌 → '봉투' 번호를 알 수 없어 안 바꿈"
                      f" — 인쇄 기본 설정에서 용지 종류 '봉투'로 직접 (rundll32 printui.dll,PrintUIEntry /e /n \"{TARGET}\")")
    return int(ids[hit]), names[hit]


def paper_id(name: str, port: str) -> int | None:
    """드라이버가 그 폼에 매긴 용지 번호 (DC_PAPERNAMES ↔ DC_PAPERS). 없으면 None."""
    import win32print
    try:
        papers = list(win32print.DeviceCapabilities(name, port, DC_PAPERS))
        names = [str(n).strip("\x00 ") for n in win32print.DeviceCapabilities(name, port, DC_PAPERNAMES)]
    except Exception:  # noqa: BLE001
        return None
    for pid, n in zip(papers, names):
        if n == FORM:
            return int(pid)
    return None


def set_devmode(api, name: str, port: str) -> list[str]:
    notes = []
    h = api.OpenPrinter(name, {"DesiredAccess": api.PRINTER_ALL_ACCESS})
    try:
        info = api.GetPrinter(h, 2)
        dm = info["pDevMode"]
        dm.FormName = FORM
        dm.Orientation = DMORIENT_LANDSCAPE
        pid = paper_id(name, port)
        fields = DM_FORMNAME | DM_ORIENTATION
        if pid:
            dm.PaperSize = pid
            fields |= DM_PAPERSIZE
            notes.append(f"용지 번호 {pid}")
        else:
            dm.PaperSize = 256          # DMPAPER_USER
            dm.PaperWidth, dm.PaperLength = FORM_W_MM * 10, FORM_H_MM * 10
            fields |= DM_PAPERSIZE | DM_PAPERWIDTH | DM_PAPERLENGTH
            notes.append("드라이버 목록에 폼이 없어 사용자 지정 크기로")
        media, why = envelope_media(name, port)
        if media is not None:
            dm.MediaType = media
            fields |= DM_MEDIATYPE
            notes.append(f"용지 종류 {why}")
        else:
            notes.append(why)
        dm.Fields |= fields
        api.DocumentProperties(0, h, name, dm, dm, DM_IN_BUFFER | DM_OUT_BUFFER)   # 드라이버가 검증·병합
        info["pDevMode"] = dm
        api.SetPrinter(h, 2, info, 0)          # 전역 기본
        try:
            api.SetPrinter(h, 9, {"pDevMode": dm}, 0)   # 이 사용자 기본 (있으면 전역보다 우선)
        except Exception:  # noqa: BLE001 — 드라이버가 지원 안 하면 전역 기본만 (사용자 기본이 없으면 전역을 씀)
            pass
    finally:
        api.ClosePrinter(h)
    return notes


def main(argv=None) -> int:
    import win32print as api

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--name", help="봉투로 쓸 큐 이름 (자동으로 못 고를 때)")
    ap.add_argument("--dry-run", action="store_true", help="찾기·확인만, 아무것도 안 바꿈")
    a = ap.parse_args(argv)
    default = api.GetDefaultPrinter()
    printers = list(api.EnumPrinters(api.PRINTER_ENUM_LOCAL | api.PRINTER_ENUM_CONNECTIONS, None, 2))
    print(f"기본 프린터(명세표): {default!r}")
    for p in printers:
        print(f"  큐 {p['pPrinterName']!r} 포트 {p['pPortName']} 드라이버 {p['pDriverName']}")
    p, why = pick(printers, default, a.name)
    if p is None:
        print(f"봉투 큐 못 고름: {why}")
        return 1
    name, port = p["pPrinterName"], p["pPortName"]
    print(f"봉투 큐: {name!r} ({why}, 포트 {port})")
    print(legacy_default_mode(write=not a.dry_run))
    if a.dry_run:
        print("dry-run — 이름·폼·DEVMODE 안 바꿈")
        return 0
    access = {"DesiredAccess": api.PRINTER_ALL_ACCESS}
    if name != TARGET:
        h = api.OpenPrinter(name, access)
        try:
            info = api.GetPrinter(h, 2)
            info["pPrinterName"] = TARGET
            api.SetPrinter(h, 2, info, 0)
        finally:
            api.ClosePrinter(h)
        print(f"이름 변경 {name!r} → {TARGET!r}")
        name = TARGET
    h = api.OpenPrinter(name, access)
    try:
        print(ensure_form(api, h))
    finally:
        api.ClosePrinter(h)
    for n in set_devmode(api, name, port):
        print("  " + n)
    now_default = api.GetDefaultPrinter()
    if now_default != default:
        print(f"경고: 기본 프린터가 {default!r} → {now_default!r} 로 바뀜 — 되돌림")
        api.SetDefaultPrinter(default)
    print("결과:")
    print("  명세표  " + describe(api, api.GetDefaultPrinter()))
    print("  봉투    " + describe(api, TARGET))
    return 0


if __name__ == "__main__":
    sys.exit(main())
