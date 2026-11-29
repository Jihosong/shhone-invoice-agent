"""scripts/probe_gyeongri.py · scripts/record_steps.py: 트리 줄 형식·요약·판정, 키 설명·더블클릭·프레임 선택·표."""
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import probe_gyeongri as pg  # noqa: E402
import record_steps as rs  # noqa: E402


def node(depth, ctype, name="", aid="", cls="", fw="", rect=(0, 0, 10, 10), visible=True):
    return {"depth": depth, "control_type": ctype, "name": name, "automation_id": aid,
            "class_name": cls, "framework_id": fw, "rect": rect, "visible": visible}


# ---------------------------------------------------------------- probe: 줄 형식
def test_format_parse_roundtrip_with_tabs_and_newlines_cleaned():
    n = node(2, "Button", "저장\t(F5)\n", "btnSave", "WindowsForms10.BUTTON.app.0", "WinForm", (-5, 10, 100, 40))
    line = pg.format_node(n)
    assert line.startswith("    [Button]\t")
    back = pg.parse_line(line)
    assert back == {**n, "name": "저장 (F5)"}


def test_parse_tree_skips_header_and_handles_missing_rect():
    text = "# 헤더\n[Window]\tname=경리나라\tid=\tclass=TMainForm\tfw=Win32\trect=()\n  [Pane]\tname=\tid=\tclass=\tfw=\trect=(1,2,3,4)\n"
    nodes = pg.parse_tree(text)
    assert [n["depth"] for n in nodes] == [0, 1]
    assert nodes[0]["rect"] is None and nodes[1]["rect"] == (1, 2, 3, 4)
    assert nodes[0]["name"] == "경리나라" and nodes[0]["class_name"] == "TMainForm"


def test_name_containing_equals_sign_kept():
    back = pg.parse_line(pg.format_node(node(0, "Text", "합계=1,000")))
    assert back["name"] == "합계=1,000"


# ---------------------------------------------------------------- probe: 요약·판정
def test_summarize_counts_named_interactive_and_classes():
    nodes = [node(0, "Window", "경리나라", cls="WindowsForms10.Window.8.app.0"),
             node(1, "Button", "발행", cls="WindowsForms10.BUTTON.app.0"),
             node(1, "Button", "", cls="WindowsForms10.BUTTON.app.0"),
             node(1, "MenuItem", "파일"), node(1, "Edit", "거래처"), node(1, "ComboBox", ""),
             node(0, "Window", "알림", cls="#32770")]
    s = pg.summarize(nodes)
    assert s["top_windows"] == 2 and s["total"] == 7
    assert s["named"] == {"버튼": 1, "메뉴": 1, "입력칸": 1}
    assert s["unnamed"] == {"버튼": 1, "메뉴": 0, "입력칸": 1}
    assert s["tech"]["닷넷 WinForms"] == 3 and s["tech"]["Win32 대화상자"] == 1
    assert s["verdict"] == "거의 없음(화면 인식 필요)"


def test_classify_tech_chromium_and_framework_fallback():
    assert pg.classify_tech(Counter({"Chrome_WidgetWin_1": 2, "Chrome_RenderWidgetHostHWND": 1})) == \
        Counter({"Chromium 웹뷰(CEF/Electron)": 3})
    assert pg.classify_tech(Counter({"Foo": 3}), Counter({"WPF": 5})) == Counter({"WPF": 5})


def _summary(total, named_btn, unnamed_btn):
    return {"total": total, "named": {"버튼": named_btn, "메뉴": 0, "입력칸": 0},
            "unnamed": {"버튼": unnamed_btn, "메뉴": 0, "입력칸": 0}}


def test_verdict_thresholds():
    assert pg.verdict(_summary(15, 10, 0)) == "거의 없음(화면 인식 필요)"   # 컨트롤이 너무 적음 (웹뷰 덩어리)
    assert pg.verdict(_summary(500, 4, 100)) == "거의 없음(화면 인식 필요)"
    assert pg.verdict(_summary(500, 40, 10)) == "UIA 노출 양호"
    assert pg.verdict(_summary(500, 40, 60)) == "부분"                        # 이름 없는 게 더 많음
    assert pg.verdict(_summary(500, 12, 0)) == "부분"


def test_format_summary_ends_with_verdict_line():
    s = pg.summarize([node(0, "Window", "경리나라", cls="Chrome_WidgetWin_1")])
    out = pg.format_summary(s)
    assert out.splitlines()[-1] == "판정: 거의 없음(화면 인식 필요)"
    assert "Chromium 웹뷰(CEF/Electron)(1)" in out


def test_from_file_cli(tmp_path, capsys):
    f = tmp_path / "tree.txt"
    f.write_text("\n".join(pg.format_node(node(0 if i == 0 else 1, "Button", f"b{i}")) for i in range(40)),
                 encoding="utf-8")
    assert pg.main(["--from-file", str(f)]) == 0
    assert "판정: UIA 노출 양호" in capsys.readouterr().out


def test_hidden_flag_roundtrip_and_old_lines_default_visible():
    assert pg.parse_line(pg.format_node(node(1, "HWND", visible=False)))["visible"] is False
    assert pg.parse_line("[Pane]	name=	id=	class=	fw=	rect=()")["visible"] is True


def test_tech_of_delphi_cef_ie():
    assert pg.tech_of("TMainForm") == "델파이 VCL"
    assert pg.tech_of("TcxControlScrollBar") == "델파이 VCL"
    assert pg.tech_of("Tc1Panel") == "델파이 VCL"
    assert pg.tech_of("TCEFWindowParent") == "Chromium 웹뷰(CEF/Electron)"
    assert pg.tech_of("Shell Embedding") == "IE 웹브라우저 컨트롤"
    assert pg.tech_of("ToolbarWindow32") is None and pg.tech_of("Button") is None


def test_summarize_splits_uia_and_hwnd_lines():
    """경리나라 실측 모양: UIA는 창 틀만, HWND 트리에 델파이 패널 + CEF 웹뷰."""
    nodes = [node(0, "Window", "주식회사 삼화호닝", cls="TMainForm", fw="Win32"), node(1, "TitleBar"),
             node(0, "HWND", cls="TMainForm"), node(1, "HWND", cls="Tc1Panel"),
             node(1, "HWND", cls="Tc1Button", visible=False), node(2, "HWND", cls="TCEFWindowParent"),
             node(3, "HWND", "Chrome Legacy Window", cls="Chrome_RenderWidgetHostHWND"),
             node(4, "Pane", "Chrome Legacy Window", cls="Chrome_RenderWidgetHostHWND")]
    s = pg.summarize(nodes)
    assert s["top_windows"] == 1 and s["total"] == 3
    assert s["hwnd_total"] == 5 and s["hwnd_visible"] == 4
    assert s["tech"]["델파이 VCL"] == 4 and s["tech"]["Chromium 웹뷰(CEF/Electron)"] == 3
    out = pg.format_summary(s)
    assert "win32 자식 창(HWND): 5개 (보이는 것 4)" in out
    assert out.splitlines()[-1] == "판정: 거의 없음(화면 인식 필요)"


def test_pick_windows_by_hidden_title_or_exe_path_largest_first():
    wins = [{"hwnd": 1, "pid": 10, "title": "AI 경리나라", "class": "TApplication", "area": 0},
            {"hwnd": 2, "pid": 10, "title": "주식회사 삼화호닝(2478103793)", "class": "TMainForm", "area": 2_000_000},
            {"hwnd": 3, "pid": 10, "title": "알림", "class": "TNoticeForm", "area": 50_000},
            {"hwnd": 4, "pid": 20, "title": "메모장", "class": "Notepad", "area": 900_000}]
    got = pg.pick_windows(wins, "경리나라", lambda pid: "")
    assert [w["hwnd"] for w in got] == [2, 3]                       # 크기 0 창 제외, 큰 순
    no_title = [w for w in wins if w["hwnd"] != 1]
    paths = {10: r"C:\Program Files (x86)\Webcash\경리나라(1)\Terminal.exe", 20: r"C:\Windows\notepad.exe"}
    assert [w["hwnd"] for w in pg.pick_windows(no_title, "경리나라", paths.get)] == [2, 3]
    assert pg.pick_windows(no_title, "경리나라", lambda pid: "") == []


# ---------------------------------------------------------------- record: 키
def test_text_keys_never_reveal_characters():
    d = rs.describe_key(None, True, set(), vk=0x41)
    assert d == {"kind": "text", "label": "텍스트"}
    assert rs.describe_key(None, True, {"shift"}, vk=0x41)["kind"] == "text"   # 대문자도 텍스트
    assert rs.describe_key("space", False, set())["kind"] == "text"
    assert rs.text_label(7) == "텍스트 7글자 입력"


def test_special_keys_and_shortcuts():
    assert rs.describe_key("enter", False, set())["label"] == "Enter"
    assert rs.describe_key("tab", False, {"shift"})["label"] == "Shift+Tab"
    assert rs.describe_key("f5", False, set())["label"] == "F5"
    assert rs.describe_key(None, True, {"ctrl"}, vk=0x56)["label"] == "Ctrl+V"
    assert rs.describe_key(None, True, {"ctrl", "shift"}, vk=0x53)["label"] == "Ctrl+S"
    assert rs.describe_key(None, True, {"ctrl"}, vk=0xBA)["label"] == "Ctrl+?"
    assert rs.describe_key("ctrl_l", False, set())["kind"] == "ignore"
    assert rs.mod_base("alt_gr") == "alt"


# ---------------------------------------------------------------- record: 클릭·프레임
def test_double_click_detection():
    a = {"t": 10.0, "x": 100, "y": 100, "button": "left"}
    assert rs.is_double_click(a, {"t": 10.3, "x": 101, "y": 99, "button": "left"}, 500, 2)
    assert not rs.is_double_click(a, {"t": 10.6, "x": 100, "y": 100, "button": "left"}, 500, 2)
    assert not rs.is_double_click(a, {"t": 10.1, "x": 110, "y": 100, "button": "left"}, 500, 2)
    assert not rs.is_double_click(a, {"t": 10.1, "x": 100, "y": 100, "button": "right"}, 500, 2)
    assert not rs.is_double_click(None, a, 500, 2)
    assert rs.click_kind("right") == "right_click"


def test_pick_frame_uses_latest_before_click():
    frames = [(1.0, "a"), (1.2, "b"), (1.4, "c")]
    assert rs.pick_frame(frames, 1.3) == (1.2, "b")
    assert rs.pick_frame(frames, 1.2) == (1.2, "b")
    assert rs.pick_frame(frames, 0.5) == (1.0, "a")
    assert rs.pick_frame([], 1.0) is None


def test_crop_box_clamped_to_screen():
    assert rs.crop_box(960, 540, 1920, 1080) == (860, 440, 1060, 640)
    assert rs.crop_box(5, 5, 1920, 1080) == (0, 0, 200, 200)
    assert rs.crop_box(1919, 1079, 1920, 1080) == (1720, 880, 1920, 1080)


def test_steps_markdown_table():
    steps = [
        {"no": 1, "time": "2026-11-29T10:00:01.123", "kind": "double_click", "x": 10, "y": 20,
         "control": {"control_type": "Button", "name": "엑셀|업로드", "automation_id": "btnUp"},
         "window": "경리나라", "screenshot": "step_001.png", "crop": "step_001_crop.png"},
        {"no": 2, "time": "2026-11-29T10:00:03.000", "kind": "text", "label": "텍스트 4글자 입력",
         "x": None, "y": None, "control": None, "window": "", "screenshot": None, "crop": None},
    ]
    md = rs.steps_markdown(steps, "20261129_100000")
    rows = [l for l in md.splitlines() if l.startswith("| ") and l[2].isdigit()]
    assert rows[0] == ("| 1 | 10:00:01 | 더블클릭 | (10,20) | Button '엑셀\\|업로드' #btnUp | 경리나라 "
                       "| step_001.png / step_001_crop.png |")
    assert rows[1] == "| 2 | 10:00:03 | 텍스트 4글자 입력 | - | - | - | - |"
