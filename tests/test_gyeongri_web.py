"""gyeongri/web.py · check.py 판별 로직: 로그인 상태, 팝업·보안 안내 글자, 대화상자, 글자 후보 순위, dump 형식, 판정."""
from gyeongri import check
from gyeongri import web as gw

MAIN = "https://ai.serp.co.kr/wserp_0001_01.act"
LOGIN = "https://ai.serp.co.kr/wserp_0002_01.act"


# ---------------------------------------------------------------- 로그인 상태
def test_login_state_main_url_ignores_query_and_case():
    assert gw.login_state(MAIN + "?x=1#top", MAIN, LOGIN, False) == "logged_in"
    assert gw.login_state("https://AI.serp.co.kr/wserp_0001_01.act", MAIN, LOGIN, False) == "logged_in"


def test_login_form_at_main_url_is_login():
    """경리나라는 로그아웃·세션 만료 뒤 로그인 화면을 메인 주소 그대로 보여 줌 (2026-11-30) → 비번 칸이 보이면 로그인 필요."""
    assert gw.login_state(MAIN, MAIN, LOGIN, True) == "login"


def test_password_error_and_dup_login_texts():
    assert gw.is_password_error("아이디 또는 비밀번호가 일치하지 않습니다.")
    assert gw.is_password_error("비밀번호가 올바르지 않습니다 (3/5)")
    assert not gw.is_password_error("아이디찾기 · 비밀번호 변경")
    assert gw.dup_login_score("기존 접속 종료 후 로그인")
    assert not gw.dup_login_score("다른 곳에서 로그인 중입니다. 기존 접속을 종료하고 로그인하시겠습니까? 아래 버튼을 누르세요")
    assert gw.dialog_action("confirm", "로그아웃 하시겠습니까?") == "accept"


def test_policy_plan_only_missing():
    cur = {"LoopbackNetworkAllowedForUrls": ["https://ai.serp.co.kr"], "LocalNetworkAllowedForUrls":
           ["https://ai.serp.co.kr", "https://[*.]serp.co.kr"]}
    plan = gw.policy_plan(cur)
    assert plan["LoopbackNetworkAllowedForUrls"] == ["https://[*.]serp.co.kr"]
    assert "LocalNetworkAllowedForUrls" not in plan
    assert plan["LocalNetworkAccessAllowedForUrls"] == list(gw.LOCAL_NETWORK_URLS)


def test_profile_prefs_allow_local_network(tmp_path):
    import json
    prof = tmp_path / "p"
    p = gw.prefs_path(prof)
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps({"profile": {"content_settings": {"exceptions": {
        "permission_autoblocking_data": {gw.SERP_ORIGIN: {"setting": {"LoopbackNetwork": {"ignore_count": 2}}}},
        "loopback_network": {gw.SERP_ORIGIN: {"setting": 1, "last_modified": "1"}}}}}}), encoding="utf-8")
    assert not gw.profile_prefs_ok(prof)   # 비번 저장 제안 끄기 빠짐
    assert gw.apply_profile_prefs(prof)
    assert gw.profile_prefs_ok(prof)
    ex = json.loads(p.read_text(encoding="utf-8"))["profile"]["content_settings"]["exceptions"]
    assert ex["loopback_network"][gw.SERP_ORIGIN] == {"setting": 1, "last_modified": "1"}   # 사람 기록 그대로
    assert ex["local_network"][gw.SERP_ORIGIN]["setting"] == 1
    assert gw.SERP_ORIGIN not in ex["permission_autoblocking_data"]   # 무시 횟수(자동 차단 직전) 지움
    assert not gw.apply_profile_prefs(prof)   # 다 있으면 안 씀


def test_login_state_login_by_url_or_password_field():
    assert gw.login_state(LOGIN, MAIN, LOGIN, False) == "login"
    assert gw.login_state("https://ai.serp.co.kr/other.act", MAIN, LOGIN, True) == "login"


def test_login_state_unknown():
    assert gw.login_state("about:blank", MAIN, LOGIN, False) == "unknown"
    assert gw.login_state("https://ai.serp.co.kr/wserp_0003_01.act", MAIN, LOGIN, False) == "unknown"
    assert gw.login_state("https://evil.example/wserp_0001_01.act", MAIN, LOGIN, False) == "unknown"


# ---------------------------------------------------------------- 팝업 글자
def test_close_score_dont_show_beats_close():
    assert gw.close_score("오늘 하루 보지 않기") == 3
    assert gw.close_score("다시 보지 않음") == 3
    assert gw.close_score("7일간 보지 않기") == 3
    assert gw.close_score("닫기") == 2 and gw.close_score("X") == 2 and gw.close_score("×") == 2
    assert gw.close_score("", aria="닫기") == 2 and gw.close_score("", title="Close") == 2


def test_close_score_class_only_for_textless():
    assert gw.close_score("", cls="btn_close") == 1
    assert gw.close_score("", cls="pop-wrap closeBtn") == 1
    assert gw.close_score("", cls="layer_close") == 1
    assert gw.close_score("저장", cls="btn_close") == 0       # 글자가 있으면 class로 판단 안 함
    assert gw.close_score("", cls="enclosed-box") == 0


def test_close_score_ignores_long_or_other_text():
    assert gw.close_score("거래명세표") == 0
    assert gw.close_score("공지사항 오늘 하루 보지 않기 이벤트 안내 자세히 보기 클릭") == 0
    assert gw.close_score("확인") == 0


def test_security_text_and_skip_score():
    assert gw.is_security_text("원활한 이용을 위해 보안 프로그램을 설치해 주세요")
    assert gw.is_security_text("키보드 보안 설치 안내")
    assert not gw.is_security_text("공지사항")
    assert gw.security_skip_score("설치하지 않고 계속") == 4
    assert gw.security_skip_score("나중에 설치") == 3
    assert gw.security_skip_score("닫기") == 2
    assert gw.security_skip_score("설치하기") == 0
    assert gw.security_skip_score("나중에 하시려면 아래 버튼을 눌러 주세요 감사합니다") == 0  # 긴 문장


def test_dialog_action():
    assert gw.dialog_action("alert", "아이디 또는 비밀번호가 틀렸습니다") == "accept"
    assert gw.dialog_action("confirm", "보안프로그램을 설치하시겠습니까?") == "dismiss"
    assert gw.dialog_action("confirm", "이미 다른 곳에서 로그인 중입니다. 기존 접속을 끊고 계속하시겠습니까?") == "accept"
    assert gw.dialog_action("confirm", "선택한 명세표를 삭제하시겠습니까?") == "dismiss"
    assert gw.dialog_action("confirm", "인쇄하시겠습니까? 로그인") == "dismiss"
    assert gw.dialog_action("prompt", "값") == "dismiss"
    assert gw.dialog_action("beforeunload", "") == "accept"


# ---------------------------------------------------------------- 글자 후보 순위
def test_rank_candidates_exact_then_clickable_then_small():
    cands = [
        {"text": "거래명세표목록", "tag": "div", "area": 500},
        {"text": "거래명세표", "tag": "div", "area": 9000},
        {"text": "거래명세표", "tag": "a", "area": 2000},
        {"text": "거래명세표", "tag": "span", "area": 300},
        {"text": "거래처관리", "tag": "a", "area": 100},
        {"text": "거래명세표", "tag": "a", "area": 50, "visible": False},
    ]
    r = gw.rank_candidates(cands, ["거래명세표"])
    assert [(c["tag"], c["area"]) for c in r] == [("a", 2000), ("span", 300), ("div", 9000), ("div", 500)]


def test_rank_candidates_contains_limited_length_and_spaces():
    cands = [{"text": "매출거래명세표목록", "tag": "a", "area": 1},
             {"text": "거래명세표목록엑셀다운로드및인쇄설정", "tag": "a", "area": 1}]
    r = gw.rank_candidates(cands, ["거래명세표 목록"])
    assert [c["text"] for c in r] == ["매출거래명세표목록"]


# ---------------------------------------------------------------- dump 형식
def _snap():
    return {"name": "list", "time": "20261129_120000",
            "dialogs": [{"type": "alert", "message": "환영합니다\n오늘", "action": "accept"}],
            "pages": [{"index": 0, "url": MAIN, "title": "AI 경리나라", "active": True, "frames": [
                {"index": 0, "depth": 0, "name": "", "url": MAIN, "body_text": "거래명세표 목록\n작성자",
                 "elements": [
                     {"kind": "button", "tag": "button", "text": "인쇄", "id": "btnPrint", "rect": [10, 20, 60, 24]},
                     {"kind": "header", "tag": "th", "text": "작성자", "rect": [0, 0, 80, 20]},
                     {"kind": "clickable", "tag": "span", "text": "", "cls": "flag_red", "onclick": True,
                      "rect": [1, 2, 3, 4]},
                     {"kind": "input", "tag": "input", "text": "", "type": "password", "name": "pw",
                      "rect": [0, 0, 100, 20]},
                 ]},
                {"index": 1, "depth": 1, "name": "ifr", "url": "about:blank", "elements": [
                    {"kind": "file", "tag": "input", "type": "file", "name": "upfile", "visible": False,
                     "rect": [0, 0, 0, 0]},
                    {"kind": "button", "tag": "a", "text": "업로드", "rect": [5, 5, 50, 20]}]},
            ]}]}


def test_summarize_dump_counts_and_keywords():
    s = gw.summarize_dump(_snap())
    assert s["pages"] == 1 and s["frames"] == 2 and s["file_inputs"] == 1
    assert s["counts"]["button"] == 2 and s["counts"]["header"] == 1
    assert s["keywords"]["인쇄"] == ["인쇄"]
    assert s["keywords"]["작성자"] == ["작성자"]
    assert s["keywords"]["색/플래그"] == ["flag_red"]
    assert s["keywords"]["업로드"] == ["업로드"]


def test_format_dump_layout():
    text = gw.format_dump(_snap())
    lines = text.splitlines()
    assert lines[0] == "# web dump list 20261129_120000"
    assert "# 파일 input 1" in lines
    assert any(ln.startswith("# 대화상자 [alert] 환영합니다 오늘 → accept") for ln in lines)
    assert any(ln.startswith("## 창 0 (작업 중)\ttitle=AI 경리나라\turl=" + MAIN) for ln in lines)
    assert any(ln.startswith("### 프레임 1 depth=1\tname=ifr") for ln in lines)
    btn = next(ln for ln in lines if "btnPrint" in ln)
    assert btn == "  [button]\ttext=인쇄\ttag=button\tid=btnPrint\trect=(10,20,60,24)\tvis=1"
    f = next(ln for ln in lines if "[file]" in ln)
    assert f.endswith("vis=0") and "name=upfile" in f
    assert "onclick=1" in next(ln for ln in lines if "cls=flag_red" in ln)


def test_format_element_has_no_value_field():
    line = gw.format_element({"kind": "input", "tag": "input", "type": "password", "value": "secret123"})
    assert "secret123" not in line


def test_describe_print_result():
    assert gw.describe_print_result([], [], [], 0, []) == "눈에 띄는 반응 없음"
    d = gw.describe_print_result(["https://x/print.act"], [], [], 1, ["선택된 명세표가 없습니다"])
    assert d.startswith("새 창 https://x/print.act + 브라우저 인쇄 대화상자 호출")
    assert d.endswith("알림창 선택된 명세표가 없습니다")
    assert "PDF 응답 a.pdf" in gw.describe_print_result([], ["s.pdf"], ["a.pdf"], 0, [])


def test_safe_name():
    assert gw._safe_name("fail login/../x") == "fail_login_x"


# ---------------------------------------------------------------- check 판정·표
def R(step, status="성공", note=""):
    return check.Row(step, status, 1.0, note)


def test_verdict_possible_conditional_impossible():
    ok = [R("열기"), R("로그인"), R("팝업 정리"), R("파일 input"), R("인쇄 버튼 반응")]
    assert check.verdict(ok) == "웹 자동화 가능"
    v = check.verdict(ok[:3] + [R("파일 input", "실패", "파일 input 0개")] + [R("인쇄 버튼 반응", "건너뜀", "목록 못 감")])
    assert v == "조건부 (막힌 곳: 파일 input — 파일 input 0개; 인쇄 버튼 반응 — 목록 못 감)"
    assert check.verdict([R("열기"), R("로그인", "실패", "보안프로그램")]) == "불가 (로그인: 보안프로그램)"
    assert check.verdict([R("열기")]) == "불가 (로그인: 실행 안 됨)"


def test_format_table_aligns_korean():
    t = check.format_table([R("열기", note="재사용"), R("엑셀일괄등록 이동", "실패")])
    lines = t.splitlines()
    assert lines[0].startswith("단계")
    assert check._w(lines[2].split("  성공")[0]) == check._w(lines[3].split("  실패")[0])


def test_describe_print_result_viewer_buttons():
    d = gw.describe_print_result(["https://x/trgm_print.jsp"], [], [], 0, [], ["저장(OZ)", "인쇄(OZ)"])
    assert d == "새 창 https://x/trgm_print.jsp + 새 창 버튼 저장(OZ)·인쇄(OZ)(안 누름)"


# ---------------------------------------------------------------- 경로 칸·줄 데이터
def test_parse_step():
    assert gw.parse_step("거래명세표 등록") == ("거래명세표 등록", None)
    assert gw.parse_step("전체@#layer_print_1") == ("전체", "#layer_print_1")
    assert gw.parse_step("전체@") == ("전체", None)


def test_summarize_rows_and_format():
    rows = [{"COLOR_NM": "하얀색", "SELR_CHRG_NM": "송홍조", "X": 1},
            {"COLOR_NM": "빨간색", "SELR_CHRG_NM": "송홍조"},
            {"COLOR_NM": "하얀색", "SELR_CHRG_NM": ""}]
    s = gw.summarize_rows(rows)
    assert s["n"] == 3 and "X" in s["keys"]
    assert s["fields"]["COLOR_NM"] == [("하얀색", 2), ("빨간색", 1)]
    assert s["fields"]["SELR_CHRG_NM"] == [("송홍조", 2), ("(빈칸)", 1)]
    assert "BUYR_CHRG_NM1" not in s["fields"]
    assert gw.format_rows_summary(s) == "3줄 · 색(COLOR_NM) 하얀색 2, 빨간색 1 · 공급자 담당자(SELR_CHRG_NM) 송홍조 2, (빈칸) 1"
    assert gw.format_rows_summary(gw.summarize_rows([])) == "줄 데이터 없음"


def test_load_config_defaults_and_override(tmp_path):
    f = tmp_path / "s.yaml"
    f.write_text("gyeongri:\n  cdp_port: 9444\n  print:\n    row_checkbox: 'tr input'\n", encoding="utf-8")
    c = gw.load_config(f)
    assert c["cdp_port"] == 9444 and c["print"]["row_checkbox"] == "tr input"
    assert c["print"]["path"] == gw.DEFAULTS["print"]["path"]
    assert c["menu"]["statement_list"] == [["거래처", "매출거래명세표"]]
    assert gw.load_config(tmp_path / "없음.yaml")["main_url"] == MAIN
