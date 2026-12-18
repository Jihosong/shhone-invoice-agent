"""Y열 '명세표 품목' (item_text.py) — 품목명 작성기·제외 규칙·Y 덮어쓰기·발행 연결 (2026-12 품목란 개선 2단계)."""
import json
import sqlite3
from datetime import date
from types import SimpleNamespace

import pytest
import xlrd

import item_text as it
import schema
import watcher
from cases import DbLine, LineIndex
from issuer.excel_upload import ItemCountError, LineCtx, Statement, job_items, job_lines, write_xls
from issuer.outbox import Issuer

REG = "111-11-11111"
DAY = date(2026, 12, 4)
CUT = date(2026, 12, 5)
MEMO = "(주)삼화호닝 기업 451-079229-04-018, 감사합니다. (AI)"
NEW_Y = "호닝 임가공 (막힘)"   # v4 기본 품목명 (과거 예시 없음, 시트 '막힘 Ø50 / 300 / 2개')


def ln(i, d, item, spec="", dia=None, length=None, lo=0.0, hi=0.05, reg=REG, client="가사"):
    return DbLine(i, date.fromisoformat(d), client, reg, item, spec, 1, 45000, 45000, dia, length, lo, hi)


def idx(*lines):
    return LineIndex.build(list(lines))


def row(e="", d="", q="", u="45000", client="가사", reg=REG, h=""):
    return it.RowText(client, reg, d, e, h, q, u)


class FakeAI:
    """anthropic 클라이언트 흉내 — messages.create(**kw) → 정해 둔 답 (또는 예외)."""

    def __init__(self, answer="", exc=None, stop="end_turn"):
        self.answer, self.exc, self.stop = answer, exc, stop
        self.calls = []
        self.messages = self

    def create(self, **kw):
        self.calls.append(kw)
        if self.exc:
            raise self.exc
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=self.answer)], stop_reason=self.stop,
                               usage=SimpleNamespace(input_tokens=500, output_tokens=20))


def writer(tmp_path, fake):
    return it.NameWriter(client=fake, log_path=tmp_path / "ai.jsonl", daily_limit=None)


def user_msg(fake):
    return fake.calls[-1]["messages"][0]["content"]


# ---------------------------------------------------------------- 작성기
def test_follows_client_history_style(tmp_path):
    hist = idx(ln(1, "2026-10-02", "케이스 TG125 QL125", "Ø60 / 120", 60.0, 120),
               ln(2, "2026-08-02", "케이스 TG100 QL100", "Ø50 / 100", 50.0, 100))
    fake = FakeAI("케이스 TG125N QL120")
    got = it.compose(row(e="TG125N QL120 Ø62 +0~0.03 / 125 / 4개"), hist, CUT, writer(tmp_path, fake))
    assert (got.text, got.method) == ("케이스 TG125N QL120", "AI")
    msg = user_msg(fake)
    assert "케이스 TG125 QL125" in msg and "케이스 TG100 QL100" in msg   # 같은 거래처 과거 품목명 (최근순)
    assert msg.index("2026-10-02") < msg.index("2026-08-02")
    assert fake.calls[-1]["model"] == "claude-haiku-5-5"


def test_no_history_default_style_without_ai():
    got = it.compose(row(e="SUS 막힘 Ø50 +0~0.05 / 300 / 2개"), idx(), CUT, None)
    assert (got.text, got.method) == ("호닝 임가공 (SUS, 막힘)", "기본")


def test_exact_history_no_ai_and_sheet_part_number_wins(tmp_path):
    # 이력 오타 A884400213 vs 시트 A84400213-005 → 시트 품번. Ø·공차·기장 완전 일치 → AI 안 부름
    hist = idx(ln(1, "2026-09-01", "A884400213 (칼라토크)", "Ø40 +0~+0.05 / 200", 40.0, 200))
    fake = FakeAI("틀린 답")
    got = it.compose(row(e="A84400213-005 Ø40 +0~+0.05 / 200 / 3개", client="한화"), idx(
        ln(1, "2026-09-01", "A884400213 (칼라토크)", "Ø40 +0~+0.05 / 200", 40.0, 200, client="한화")),
        CUT, writer(tmp_path, fake))
    assert got.text == "A84400213-005 (칼라토크)" and got.method == "이력" and fake.calls == []
    assert hist  # (같은 거래처 이름으로만 찾음)


def test_history_part_number_only_on_exact_dims():
    # 기장이 다르면(290 vs 300) 완전 동일품 아님 → 이력 품번 QL999를 가져오지 않음 (AI 없으면 기본 방식)
    hist = idx(ln(1, "2026-09-01", "케이스 QL999", "Ø50 / 290", 50.0, 290))
    got = it.compose(row(e="Ø50 +0~0.05 / 300 / 2개"), hist, CUT, None)
    assert "QL999" not in got.text and got.text == "호닝 임가공"
    exact = idx(ln(1, "2026-09-01", "케이스 QL999", "Ø50 / 300", 50.0, 300, lo=0.0, hi=0.05))
    assert it.compose(row(e="Ø50 +0~0.05 / 300 / 2개"), exact, CUT, None).text == "케이스 QL999"


def test_spec_always_from_sheet_even_with_exact_history():
    hist = idx(ln(1, "2026-09-01", "엔겔 시린더", "Ø50 +0~+0.05 / 290 (지티씨 옛 규격)", 50.0, 300))
    get = row(e="Ø50+0.0~+0.05 / 300 / 2개").getter()
    got = job_lines(get, LineCtx("가사", REG, DAY, hist))[0]
    assert (got.name, got.spec) == ("엔겔 시린더", "Ø50+0.0~+0.05 / 300")


def test_model_tokens_kept_even_if_ai_drops_them(tmp_path):
    fake = FakeAI("펌프 케이스")
    got = it.compose(row(e="TID-200 펌프케이스 8831903 / 2개"), idx(), CUT, writer(tmp_path, fake))
    assert "TID-200" in got.text and "8831903" in got.text


def test_row_keywords_kept(tmp_path):
    fake = FakeAI("시린더호닝")
    got = it.compose(row(d="막힘", e="Ø80 +0~0.05 / 400 / 1개"), idx(), CUT, writer(tmp_path, fake))
    assert "막힘" in got.text
    got = it.compose(row(e="열처리후 2차 Ø30 / 100 / 2개 불량품"), idx(), CUT, writer(tmp_path, FakeAI("시린더호닝")))
    assert "열처리후 2차" in got.text and "불량품" in got.text


@pytest.mark.parametrize("e", ["Ø50 +0~0.05 / 300 / 2개 // 지난번 할인 30% 적용",
                              "Ø50 +0~0.05 / 300 / 2개 명세표에 쓰지 말 것: 할인 30% 적용"])
def test_private_text_never_on_statement(tmp_path, e):
    fake = FakeAI("시린더호닝")
    got = it.compose(row(e=e), idx(), CUT, writer(tmp_path, fake))
    assert "할인" not in user_msg(fake) and "할인" not in got.text
    line = job_lines(row(e=e).getter(), LineCtx())[0]
    assert line.spec == "Ø50 +0~0.05 / 300" and "할인" not in line.name


def test_price_reasons_stripped_from_names():
    assert it.clean_name("시린더호닝(동결 유지)") == "시린더호닝"
    assert it.clean_name("시린더호닝 유사품 단가 45,000원") == "시린더호닝"


# ---------------------------------------------------------------- 인도네시아어
def test_indonesian_interpreted_and_excluded(tmp_path):
    e = "Ø50 +0~0.03 / 300 / 2개 makan 0.1 dari sekarang hati-hati kiri"
    fake = FakeAI("시린더호닝(0.1 추가연마)")
    got = it.compose(row(e=e), idx(), CUT, writer(tmp_path, fake))
    msg = user_msg(fake)
    assert "makan" not in msg and "hati" not in msg and "kiri" not in msg   # 원문은 안 감
    assert "[추가 공정] 현재 치수에서 0.1 더 연마" in msg                      # 단가 영향만 한국어로
    assert "makan" not in got.text
    line = job_lines(row(e=e).getter(), LineCtx())[0]
    assert line.spec == "Ø50 +0~0.03 / 300"
    raw = row(e=e).raw
    assert it.id_basis_tag(raw) == "[ID: makan 0.1 dari sekarang → 현재 치수에서 0.1 더 연마]"
    assert it.id_basis_tag(row(e="Ø50 / 2개 hati-hati kiri dulu").raw) == ""   # 작업 지시는 견적·명세표 어디에도


def test_indonesian_price_note_goes_to_ai_not_same_item():
    from pricer_job import M_PENDING, JobInput, quote_ladder
    hist = idx(ln(1, "2026-11-01", "시린더호닝", "Ø50 / 300", 50.0, 300, lo=0.0, hi=0.03))
    inp = JobInput.from_raw({"spec_qty": "Ø50 +0~0.03 / 300 / 2개 makan 0.2"}, "가사", REG, DAY)
    q = quote_ladder(inp, hist, CUT)
    assert q.method == M_PENDING and "0.2 추가 연마" in q.basis and "동일품 후보" in q.hint
    plain = JobInput.from_raw({"spec_qty": "Ø50 +0~0.03 / 300 / 2개 hati-hati"}, "가사", REG, DAY)
    assert quote_ladder(plain, hist, CUT).method == "동일품"   # 작업 지시만이면 평소대로


def test_pricing_prompt_has_glossary():
    from pricer_ai import build_user_message
    from pricer_job import JobInput
    inp = JobInput.from_raw({"spec_qty": "Ø50 / 300 / 2개 potong dulu"}, "가사", REG, DAY)
    msg = build_user_message(inp, idx(), CUT)
    assert "potong → 절단" in msg and "dulu → 먼저 (작업 지시" in msg


# ---------------------------------------------------------------- '+' 누락 추정
def test_missing_plus_two_and_three_items():
    from job_parse import item_segments, plus_inferred
    e2 = "Ø130 +0.1~+0.12 / 190 / 4개 250 / 4개"
    assert [s for _, s in item_segments(e2)] == ["Ø130 +0.1~+0.12 / 190 / 4개", "Ø130 +0.1~+0.12 / 250 / 4개"]
    assert plus_inferred(e2) == 2
    e3 = "Ø50 / 100 / 2개 200 / 3개 300 / 1개"
    assert plus_inferred(e3) == 3
    lines = job_lines(row(e=e2, u="30000/35000").getter(), LineCtx())
    assert [(x.spec, x.qty, x.unit_price) for x in lines] == [("Ø130 +0.1~+0.12 / 190", 4, 30000),
                                                              ("Ø130 +0.1~+0.12 / 250", 4, 35000)]


@pytest.mark.parametrize("e", ["Ø130 +0.1~+0.12 / 190/250 4개", "Ø50 / 300 / 2개 급함 3개 추가",
                               "Ø50 / 2개 Ø40 / 3개"])
def test_missing_plus_not_split(e):
    from job_parse import plus_inferred
    assert plus_inferred(e) == 0


def test_missing_plus_tag_in_basis():
    import pricer
    from pricer_job import JobInput
    inp = JobInput.from_raw({"spec_qty": "Ø130 +0.1~+0.12 / 190 / 4개 250 / 4개"}, "가사", REG, DAY)
    assert pricer.plus_tag(inp) == "[+ 누락 추정: 2품목] "
    p = pricer.Pricer({}, sqlite3.connect(":memory:"), dry_run=True)
    price, basis, *_ = p.quote_job_row(inp, idx(), CUT)
    assert "[+ 누락 추정: 2품목] 다품목 2품목" in basis


def test_four_inferred_items_hits_three_item_limit():
    from pricer_job import MULTI_TOO_MANY, multi_problem
    raw = {"spec_qty": "Ø50 / 100 / 2개 200 / 3개 300 / 1개 400 / 1개"}
    assert multi_problem(raw) == MULTI_TOO_MANY


# ---------------------------------------------------------------- AI 실패 폴백 · 길이
@pytest.mark.parametrize("fake", [FakeAI(exc=TimeoutError("느림")), FakeAI(""), FakeAI("A + B + C"),
                                  FakeAI("x", stop="max_tokens")])
def test_ai_failure_falls_back(tmp_path, fake):
    got = it.compose(row(d="막힘", e="Ø80 / 400 / 1개"), idx(), CUT, writer(tmp_path, fake))
    assert (got.text, got.method) == (NEW_Y, "기본") and got.error
    logged = [json.loads(x) for x in (tmp_path / "ai.jsonl").read_text(encoding="utf-8").splitlines()]
    assert logged[-1]["source"] == "item_text" and logged[-1].get("error")


def test_length_limits_overflow_to_memo(tmp_path):
    name = "가" * 70 + " (특이사항 하나) (둘째 괄호 메모)"
    fitted, notes = it.fit_name(name)
    assert len(fitted) <= it.NAME_MAX and notes == ["둘째 괄호 메모"]
    spec, snotes = it.fit_spec("Ø50 +0~0.05 / 300 + Ø60 +0~0.05 / 400 + Ø70 +0~0.05 / 500 + Ø80 / 600")
    assert len(spec) <= it.SPEC_MAX and snotes
    get = row(e="Ø50 / 300 / 2개").getter()
    y = lambda n: name if n == "item_text" else get(n)  # noqa: E731
    lines = job_lines(y, LineCtx(use_item_text=True))
    assert len(lines[0].name) <= 80 and lines[0].note == "둘째 괄호 메모"
    st = Statement("B", "가사", REG, DAY, lines)
    path = write_xls([st], tmp_path / "x.xls", MEMO)
    sh = xlrd.open_workbook(str(path)).sheet_by_index(0)
    assert sh.cell_value(1, 19) == f"둘째 괄호 메모 / {MEMO}"   # 적요: '<특이사항> / <계좌 문구>'
    plain = write_xls([Statement("B", "가사", REG, DAY, job_lines(get, LineCtx()))], tmp_path / "y.xls", MEMO)
    assert xlrd.open_workbook(str(plain)).sheet_by_index(0).cell_value(1, 19) == MEMO   # 특이사항 없으면 그대로


# ---------------------------------------------------------------- Y 조각 수
def test_y_piece_count_mismatch_raises():
    get = row(e="Ø35 / 1개 + Ø40 / 3개", u="40000/25000").getter()
    one = lambda n: "케이스 하나" if n == "item_text" else get(n)  # noqa: E731
    with pytest.raises(ItemCountError, match="품목 수 불일치"):
        job_lines(one, LineCtx(use_item_text=True))
    two = lambda n: "케이스 A + 케이스 B" if n == "item_text" else get(n)  # noqa: E731
    assert [x.name for x in job_lines(two, LineCtx(use_item_text=True))] == ["케이스 A", "케이스 B"]


def test_job_items_matches_lines_merged_case():
    # 갯수 불명 + 단가 하나 → 한 품목 (Y도 한 조각)
    get = row(e="Ø67 + Ø45 + Ø25 / 1개", u="50000").getter()
    assert len(job_items(get)) == len(job_lines(get, LineCtx())) == 1


# ---------------------------------------------------------------- Y 덮어쓰기 규칙 (pricer)
COLS = {"date": 1, "client": 2, "main_msg": 4, "spec_qty": 5, "difficulty": 6, "stock_removal": 8,
        "pre_note": 17, "status": 20, "unit_price": 21, "basis": 22, "statement_no": 23, "row_id": 24, "item_text": 25}


def con_db():
    con = sqlite3.connect(":memory:")
    schema.migrate(con)
    return con


def y_row(y="", e="막힘 Ø50 / 300 / 2개"):
    r = [""] * 25
    r[0], r[1], r[4], r[23], r[24] = "12/4", "가사", e, "R1", y
    return r


@pytest.mark.parametrize("y,agent,writes,kept", [
    ("", None, True, False),                       # 빔 → 씀
    ("막힘 시린더호닝", "막힘 시린더호닝", True, False),   # 에이전트 글(옛 규칙) 그대로 → 새로 씀
    ("케이스 (사람)", "막힘 시린더호닝", False, True),     # 한 글자라도 다름 → 사람 글, 안 건드림 + 표시
    ("", "옛 에이전트 글", True, False),               # 사람이 지움 → 새로 만들어 다시 씀
])
def test_y_overwrite_rules(y, agent, writes, kept):
    import pricer
    con = con_db()
    con.execute("INSERT INTO rows(row_id, item_text_agent) VALUES('R1', ?)", (agent,))
    p = pricer.Pricer({}, con)
    p._name_writer = False   # AI 없음 → 기본 방식
    sets = []
    r = {"row_id": "R1", "rownum": 3, "client_resolved": "가사", "client_reg_no": REG}
    got = p.item_text_step(r, y_row(y), COLS, {"item_col": True}, lambda *a: sets.append(a), "45000", idx(), CUT)
    assert got is kept
    assert sets == ([(3, "item_text", NEW_Y)] if writes else [])
    db = con.execute("SELECT item_text_agent, item_text_kept FROM rows WHERE row_id='R1'").fetchone()
    assert db == ((NEW_Y, 0) if writes else (agent, 1))


def test_y_step_skipped_on_tab_without_y():
    import pricer
    p = pricer.Pricer({}, con_db())
    sets = []
    r = {"row_id": "R1", "rownum": 3}
    assert p.item_text_step(r, y_row(), COLS, {"item_col": False}, lambda *a: sets.append(a), "1", idx(), CUT) is False
    assert sets == []


def test_keep_mark_is_block_tag():
    basis = f"[가사 12/4 1/1] {it.KEEP_MARK} [가견적-mid] 동일품 | x | mid"
    assert watcher.strip_block_tag(basis) == "[가견적-mid] 동일품 | x | mid"   # 가견적 판정은 그대로


# ---------------------------------------------------------------- Y 없는 탭
def test_tab_without_y_detected_and_header_not_checked():
    scfg = {"kind": "job", "columns": COLS, "header_rows": 2, "header_check": {"status": "상태", "item_text": "품목"}}
    assert watcher.item_text_available(SimpleNamespace(col_count=24), [], scfg) is False
    assert watcher.item_text_available(SimpleNamespace(col_count=26), [], scfg) is True
    header = [[""] * 24, [""] * 19 + ["상태"] + [""] * 4]
    assert watcher.header_changes(header, scfg) == []          # Y 없는 탭 → Y 머리글 비교 안 함
    header2 = [[""] * 25, [""] * 19 + ["상태"] + [""] * 4 + ["명세서상 품목 내용"]]
    assert watcher.header_changes(header2, scfg) == []
    assert Issuer.uses_item_text({"kind": "job", "columns": COLS}, {"item_col": False}) is False


# ---------------------------------------------------------------- 발행 (K) — Y 사용·Y 비면 만들어 씀·기록
JOB = {"kind": "job", "data_start_row": 3, "columns": COLS, "hash_columns": ["client", "main_msg", "spec_qty"]}


def snap(rows, item_col=True):
    return {"label": "12월", "ws": SimpleNamespace(title="12월"), "item_col": item_col,
            "rows": [{"rownum": i + 3, "row_id": f"R{i}", "row": r, "fp": "f", "status": "명세표발행대기",
                      "author": "", "legacy": False, "block_id": "B1", "client_resolved": "가사",
                      "client_reg_no": REG, "block_date": "12/4", "work_end_flipped_at": "2026-12-04T10:00:00"}
                     for i, r in enumerate(rows)]}


def job_row(e, price, y=""):
    r = [""] * 25
    r[0], r[1], r[4], r[19], r[20], r[23], r[24] = "12/4", "가사", e, "명세표발행대기", price, "J", y
    return r


def issuer_for(con, dry_run=True):
    cfg = {"sheets": {"imgagong": JOB}, "common": {"author_ai_value": "AI"}, "issue": {"memo_text": MEMO}}
    iss = Issuer(cfg, con, dry_run=dry_run, today=DAY)
    iss._name_writer = False
    return iss


def test_k_uses_y_text(tmp_path):
    con = con_db()
    s = snap([job_row("TG125N Ø62 / 125 / 4개", "45000", y="케이스 TG125N QL120"),
              job_row("Ø35 / 1개 + Ø40 / 3개", "40000/25000", y="링 A + 링 B")])
    path = issuer_for(con).bundle({"imgagong": s}, out_dir=tmp_path)
    sh = xlrd.open_workbook(str(path)).sheet_by_index(0)
    assert [sh.cell_value(r, 9) for r in range(1, sh.nrows)] == ["케이스 TG125N QL120", "링 A", "링 B"]


def test_k_with_empty_y_generates_writes_and_records(tmp_path):
    con = con_db()
    for rid in ("R0",):
        con.execute("INSERT INTO rows(row_id) VALUES(?)", (rid,))
    s = snap([job_row("막힘 Ø50 / 300 / 2개", "45000")])
    iss = issuer_for(con, dry_run=False)
    iss._fresh_rows = lambda *a: None   # 다시 읽기(시트 그대로인지) 생략
    writes = []
    cands = []
    import issuer.outbox as ob

    class W:
        def __init__(self, *a, **kw):
            pass

        def add(self, rownum, name, value, *a, **k):
            writes.append((rownum, name, value))

        def flush(self, ws, dry_run=False):
            return 0

        def __len__(self):
            return len(writes)

    orig = ob.SheetWriter
    ob.SheetWriter = W
    try:
        cands = iss.candidates({"imgagong": s})
    finally:
        ob.SheetWriter = orig
    assert writes == [(3, "item_text", NEW_Y)]
    st = cands[0].statement
    assert st.lines[0].name == NEW_Y and st.item_texts == {"R0": NEW_Y}
    assert con.execute("SELECT item_text_agent FROM rows WHERE row_id='R0'").fetchone() == (NEW_Y,)


def test_k_mismatch_blocks_pending():
    con = con_db()
    s = snap([job_row("Ø35 / 1개 + Ø40 / 3개", "40000/25000", y="링 하나")])
    with pytest.raises(ItemCountError):
        issuer_for(con).statement("imgagong", JOB, s, "B1", s["rows"])


def test_tab_without_y_uses_current_naming(tmp_path):
    con = con_db()
    s = snap([job_row("막힘 Ø50 / 300 / 2개", "45000", y="무시될 글")], item_col=False)
    st = issuer_for(con).statement("imgagong", JOB, s, "B1", s["rows"])
    assert st.lines[0].name == "막힘 시린더호닝" and st.item_texts == {}


# ---------------------------------------------------------------- 발행 뒤 Y 변경 · 상태 안내 · 문자
def test_post_issue_y_change_detected_once():
    ch = watcher.Watcher.item_text_changed
    assert ch({"item_text": "새 글", "y_issued": "옛 글", "y_seen": "옛 글"}) is True
    assert ch({"item_text": "새 글", "y_issued": "옛 글", "y_seen": "새 글"}) is False   # 이미 알린 변경
    assert ch({"item_text": "옛 글", "y_issued": "옛 글", "y_seen": ""}) is False      # 에이전트가 발행 직후 채움
    assert ch({"item_text": "새 글", "y_issued": None, "y_seen": "옛 글"}) is False     # 발행 기록 없음


def test_post_issue_y_change_goes_post_edit():
    con = con_db()
    con.execute("INSERT INTO rows(row_id) VALUES('R1')")
    w = watcher.Watcher.__new__(watcher.Watcher)
    w.con = con
    e = {"row_id": "R1", "rownum": 3, "client_log": "가사", "db_status": "명세표발행완료(AI)", "status_raw": "",
         "pre_edit": None, "post_edit_note": None, "watch_diff": {}, "changed": False, "is_new": False,
         "item_text": "새 품목명", "y_issued": "옛 품목명", "y_seen": "옛 품목명"}
    got = w.post_edit_step(e, "명세표발행완료(AI)", ("f.xls", None, "2026-12-04"), ["main_msg"], COLS, "12월")
    assert got == "발행후수정-확인" and e["post_edit_note"] == "Y 품목 변경"


def test_mismatch_note_rows():
    entries = [{"legacy": False, "unknown_status": False, "trigger": "TRUE", "flipped_at": "t",
                "new_status": "견적완료", "item_text": "링 하나", "cols": COLS,
                "row": job_row("Ø35 / 1개 + Ø40 / 3개", "40000/25000", y="링 하나")}]
    blk = {"manual": None}
    f = watcher.Watcher.item_text_mismatch
    assert f(JOB, blk, entries, None, None, False, True) == entries
    assert f(JOB, blk, entries, None, None, False, False) == []      # Y 없는 탭
    entries[0]["trigger"] = "FALSE"
    assert f(JOB, blk, entries, None, None, False, True) == []       # K 전에는 안내 안 함


def test_mismatch_note_sends_check_sms():
    import notifier
    con = con_db()
    n = notifier.Notifier.__new__(notifier.Notifier)
    n.con, n.now, n.opts = con, lambda: __import__("datetime").datetime(2026, 12, 4, 10), {"check_needed": True}
    n.on = lambda k: True
    n.status_written("R1", f"견적완료 [{it.MISMATCH_NOTE}]", "가사")
    assert con.execute("SELECT kind FROM notify_queue").fetchall() == [("check_now",)]


# ---------------------------------------------------------------- 시트에 없는 사실 빼기 (재질·조도·각도)
def test_ai_material_not_on_sheet_dropped(tmp_path):
    got = it.compose(row(d="막힘 형상", e="Ø52 / 1020L / 4개"), idx(), CUT, writer(tmp_path, FakeAI("SUS 막힘 시린더호닝")))
    assert got.text == "막힘 호닝 임가공 형상"   # AI의 '시린더'는 시트·과거에 근거 없음 → '호닝 임가공'   # SUS는 빼고, 시트 D 낱말 '형상'은 남김 (시트 낱말 보존)
    got = it.compose(row(e="SUS316 Ø52 / 1020L / 4개"), idx(), CUT, writer(tmp_path, FakeAI("SUS 시린더호닝")))
    assert got.text == "SUS 호닝 임가공"


def test_history_ra_angle_follow_sheet():
    hist = idx(ln(1, "2026-09-01", "TID-200 각도 15도 Ra 1.9~2.1", "Ø45.43", 45.43, None))
    got = it.compose(row(e="호닝각도25, Ra1.7 Ø45.43 +0~+0.05 / 500개"), hist, CUT, None)
    assert got.text == "TID-200 호닝각도25 Ra1.7" and got.method == "이력"


# ---------------------------------------------------------------- 이력 품목명의 행별 특이사항 빼기
GOOSENECK = "구스넥(산처리 1차호닝 열처리 2차호닝)NO41상태나빠통보후1mm"


def test_exact_history_drops_row_notes_keeps_skeleton():
    hist = idx(ln(1, "2026-09-01", GOOSENECK, "Ø40 +0~+0.05 / 200", 40.0, 200))
    got = it.compose(row(e="NO43 Ø40 +0~+0.05 / 200 / 2개"), hist, CUT, None)
    assert (got.text, got.method) == ("구스넥(산처리 1차호닝 열처리 2차호닝)NO43", "이력")


def test_history_note_kept_when_sheet_has_it():
    # 이번 행 시트(Q)에 같은 메모가 있으면 근거 있음 → 남김
    assert it.history_notes(GOOSENECK, "NO41 상태나빠통보후1mm")[0] == GOOSENECK
    assert it.history_notes("시린더호닝(막힘)", "막힘 Ø50")[0] == "시린더호닝(막힘)"
    assert it.history_notes("시린더호닝(막힘)", "Ø50")[0] == "시린더호닝"   # 그때만 막힘


@pytest.mark.parametrize("name,want", [
    ("A84400213-005 (칼라토크)", "A84400213-005 (칼라토크)"),     # 품명 괄호는 골격
    ("케이스 TG125 QL125", "케이스 TG125 QL125"),
    ("케이스 TG125(수정요청) QL125", "케이스 TG125 QL125"),
    ("시린더호닝 호닝전-0.3", "시린더호닝"),                          # 치수 메모
])
def test_history_notes_rules(name, want):
    assert it.history_notes(name, "Ø50 / 300")[0] == want


def test_history_unsure_tail_goes_to_haiku(tmp_path):
    hist = idx(ln(1, "2026-09-01", "케이스 호닝치수43.2", "Ø43 / 100", 43.0, 100))
    assert it.history_notes("케이스 호닝치수43.2", "")[1] == ["호닝치수43.2"]
    fake = FakeAI("케이스")
    got = it.compose(row(e="Ø43 +0~0.05 / 100 / 2개"), hist, CUT, writer(tmp_path, fake))
    assert got.text == "케이스 호닝" and got.method == "이력" and len(fake.calls) == 1   # 품명만 → ' 호닝'(v4)
    assert "호닝치수43.2" in user_msg(fake)
    # AI가 글을 더하거나 바꾸면 안 씀 → 규칙 결과(그대로)
    got = it.compose(row(e="Ø43 +0~0.05 / 100 / 2개"), hist, CUT, writer(tmp_path, FakeAI("케이스 새로운글")))
    assert got.text == "케이스 호닝치수43.2"
    # AI 없으면 애매한 조각은 남김
    assert it.compose(row(e="Ø43 +0~0.05 / 100 / 2개"), hist, CUT, None).text == "케이스 호닝치수43.2"


# ---------------------------------------------------------------- 시트 한국어 낱말 보존
def test_korea_nakajo_sample_not_dropped(tmp_path):
    fake = FakeAI("재생호닝 STO-401")
    got = it.compose(row(e="재생호닝 샘플 STO-401 Ø30 +0~0.02 / 150 / 1개", client="코리아 나까조"), idx(), CUT,
                     writer(tmp_path, fake))
    assert got.text == "재생호닝 STO-401 (샘플)"   # v4: 사람 메모는 괄호 병기


@pytest.mark.parametrize("word", ["샘플", "재생", "수리품", "막힘", "양품", "불량품"])
@pytest.mark.parametrize("where", ["d", "e", "q"])
def test_sheet_korean_words_kept_after_ai(tmp_path, word, where):
    kw = {"e": "Ø50 +0~0.05 / 300 / 2개"}
    kw[where] = f"{word} {kw.get(where, '')}".strip()
    got = it.compose(row(**kw), idx(), CUT, writer(tmp_path, FakeAI("시린더호닝")))
    assert word in got.text


@pytest.mark.parametrize("e,gone", [
    ("Ø50 +0~0.05 / 300 / 2개 // 샘플 무상", ["샘플", "무상"]),               # // 뒤
    ("Ø50 +0~0.05 / 300 / 2개 명세표에 쓰지 말 것 재생", ["재생"]),
    ("Ø50 +0~0.05 / 300 / 2개 (동결)", ["동결"]),                             # 단가 사유
])
def test_excluded_words_not_restored(tmp_path, e, gone):
    got = it.compose(row(e=e), idx(), CUT, writer(tmp_path, FakeAI("시린더호닝")))
    assert got.text == "호닝 임가공" and not any(g in got.text for g in gone)


def test_sheet_words_multi_item_goes_to_own_item(tmp_path):
    fake = FakeAI("시린더호닝 + 시린더호닝")
    got = it.compose(row(e="샘플 Ø50 / 300 / 2개 + 수리품 Ø60 / 200 / 1개", d="재생"), idx(), CUT,
                     writer(tmp_path, fake))
    a, b = got.names
    assert "샘플" in a and "샘플" not in b and "수리품" in b and "재생" in got.text


def test_sheet_words_unit():
    assert it.sheet_words("재생호닝 샘플 STO-401 Ø30 / 150 / 3개 // 할인") == ["재생호닝", "샘플"]
    assert it.sheet_words("막힘이 있음, 기장 300") == ["막힘"]


# ---------------------------------------------------------------- 첫 바퀴 Y 채우기
def bf_row(rid, rownum, status, y="", stmt="", e="막힘 Ø50 / 300 / 2개"):
    r = y_row(y, e)
    r[19], r[20], r[22], r[23] = status, "45000", stmt, rid
    return {"row_id": rid, "rownum": rownum, "row": r, "status": status, "author": "", "legacy": False,
            "fp": "fp", "client_resolved": "가사", "client_reg_no": REG}


def test_first_pass_backfills_empty_y_once():
    import pricer
    con = con_db()
    rows = [bf_row("A", 3, "견적완료"), bf_row("B", 4, "견적확인필요"), bf_row("C", 5, "견적완료(사람확인)"),
            bf_row("D", 6, "견적완료(사람수정)"), bf_row("E", 7, "견적완료", y="사람 글"),
            bf_row("F", 8, "견적완료", stmt="20261201-1"), bf_row("G", 9, "확정"), bf_row("H", 10, "명세표발행완료(AI)")]
    for r in rows:
        con.execute("INSERT INTO rows(row_id) VALUES(?)", (r["row_id"],))
    p = pricer.Pricer({}, con)
    p._name_writer = False
    p.job_index = lambda: idx()
    writes = []

    class W:
        def add(self, rownum, name, value, *a, **k):
            writes.append((rownum, name, value))

    def cell(row, name):
        i = COLS.get(name)
        return row[i - 1].strip() if i and i - 1 < len(row) else ""

    s = {"rows": rows, "item_col": True, "label": "임가공"}
    assert p.y_backfill("imgagong", s, COLS, W(), cell, None, CUT) == 4
    assert writes == [(n, "item_text", NEW_Y) for n in (3, 4, 5, 6)]
    assert con.execute("SELECT item_text_agent FROM rows WHERE row_id='A'").fetchone() == (NEW_Y,)
    assert p.y_backfill("imgagong", s, COLS, W(), cell, None, CUT) == 0   # 같은 바퀴에 Y를 다룬 행은 다시 안 함
    assert len(writes) == 4
    # 다음 바퀴: Y가 채워졌으면 그대로, 아직(또는 다시) 비었으면 매 바퀴 새로 만듦
    p._y_touched = set()
    for r in rows[:3]:
        r["row"][COLS["item_text"] - 1] = NEW_Y
    writes.clear()
    assert p.y_backfill("imgagong", s, COLS, W(), cell, None, CUT) == 1 and writes == [(6, "item_text", NEW_Y)]
    # Y열 없는 탭은 아무것도 안 함
    p2 = pricer.Pricer({}, con)
    assert p2.y_backfill("imgagong", dict(s, item_col=False), COLS, W(), cell, None, CUT) == 0
    # 이번 바퀴 견적하며 Y를 다룬 행은 건너뜀
    p3 = pricer.Pricer({}, con_db())
    p3._name_writer, p3.job_index, p3._y_touched = False, (lambda: idx()), {"A", "B", "C"}
    writes.clear()
    assert p3.y_backfill("imgagong", s, COLS, W(), cell, None, CUT) == 1 and writes[0][0] == 6


# ---------------------------------------------------------------- 난이도(F) 제외·치수 중복 제거
CASE_AI = "씸레스파이프 면작업 (Ø36 / 660 기준, 작업 난이도 중급) 작업어려움"


def test_difficulty_f_not_in_writer_input(tmp_path):
    rt = it.RowText.from_get(lambda n: {"main_msg": "씸레스파이프 면작업", "spec_qty": "Ø36 / 660 / 1개",
                                        "difficulty": "중급", "pre_note": "작업어려움"}.get(n, ""), "가사", REG)
    assert "중급" not in json.dumps(rt.raw, ensure_ascii=False) and not hasattr(rt, "f")
    fake = FakeAI("씸레스파이프 면작업")
    it.compose(rt, idx(), CUT, writer(tmp_path, fake))
    msg = user_msg(fake)
    assert "난이도" not in msg and "중급" not in msg and "F " not in msg


@pytest.mark.parametrize("answer", [CASE_AI, "시린더호닝 (난이도 상급)", "시린더호닝 하급", "작업난이도:중 시린더호닝"])
def test_difficulty_words_never_in_name(tmp_path, answer):
    got = it.compose(row(d="씸레스파이프 면작업", e="Ø36 / 660 / 1개", q="작업어려움 난이도 중급"), idx(), CUT,
                     writer(tmp_path, FakeAI(answer)))
    for bad in ("난이도", "중급", "상급", "하급"):
        assert bad not in got.text


def test_case_dims_and_difficulty_removed(tmp_path):
    get_row = row(d="씸레스파이프 면작업", e="Ø36 / 660 / 1개", q="작업어려움")
    got = it.compose(get_row, idx(), CUT, writer(tmp_path, FakeAI(CASE_AI)))
    assert got.text in ("씸레스파이프 면작업 작업어려움", "씸레스파이프 면작업 (작업어려움)")
    assert job_items(get_row.getter())[0].spec == "Ø36 / 660"


@pytest.mark.parametrize("answer", ["시린더호닝 Ø50 +0~0.05 / 300", "시린더호닝 (Ø50 기준)", "시린더호닝 300L",
                                    "시린더호닝 L300", "시린더호닝 +0~+0.05"])
def test_dims_removed_without_client_style(tmp_path, answer):
    got = it.compose(row(e="Ø50 +0~0.05 / 300 / 2개"), idx(), CUT, writer(tmp_path, FakeAI(answer)))
    assert got.text == "호닝 임가공"


def test_dims_kept_when_client_history_uses_them(tmp_path):
    hist = idx(ln(1, "2026-10-02", "NO44 Ø74(Ø74.5+0.0~Ø75+0.0)", "Ø74 / 200", 74.0, 200, client="모베이스"))
    fake = FakeAI("NO45 Ø80(Ø80.5+0.0~Ø81+0.0)")
    got = it.compose(row(e="NO45 Ø80 / 200 / 1개", client="모베이스"), hist, CUT, writer(tmp_path, fake))
    assert got.text == "NO45 Ø80(Ø80.5+0.0~Ø81+0.0)"
    assert "품목명 안에 치수를 쓰는 양식" in user_msg(fake)


def test_dims_not_restored_by_word_check(tmp_path):
    got = it.compose(row(e="기장 660 기준 Ø36 / 1개"), idx(), CUT, writer(tmp_path, FakeAI("면작업 Ø36 / 660 기준")))
    assert "660" not in got.text and "기준" not in got.text and "Ø" not in got.text


def test_model_tokens_survive_dim_strip():
    assert it.strip_dims("케이스 TG125N QL120 A84400213-005") == "케이스 TG125N QL120 A84400213-005"


def test_first_pass_rewrites_old_rule_agent_y_only():
    import pricer
    con = con_db()
    rows = [bf_row("A", 3, "견적완료", y=CASE_AI), bf_row("B", 4, "견적완료", y="사람이 고친 글"),
            bf_row("C", 5, "견적완료", y=NEW_Y), bf_row("D", 6, "견적완료", y=CASE_AI, stmt="20261201-1")]
    con.execute("INSERT INTO rows(row_id, item_text_agent, item_text_src) VALUES('A', ?, 'abcdef0123456789')", (CASE_AI,))
    con.execute("INSERT INTO rows(row_id, item_text_agent, item_text_src) VALUES('B', ?, 'abcdef0123456789')", (CASE_AI,))
    con.execute("INSERT INTO rows(row_id, item_text_agent, item_text_src) VALUES('C', ?, ?)",
                (NEW_Y, f"{it.RULES_VERSION}:0123456789abcdef"))
    con.execute("INSERT INTO rows(row_id, item_text_agent, item_text_src) VALUES('D', ?, 'abcdef0123456789')", (CASE_AI,))
    p = pricer.Pricer({}, con)
    p._name_writer = False
    p.job_index = lambda: idx()
    writes = []

    class W:
        def add(self, rownum, name, value, *a, **k):
            writes.append((rownum, name, value))

    def cell(r, name):
        i = COLS.get(name)
        return r[i - 1].strip() if i and i - 1 < len(r) else ""

    assert p.y_backfill("imgagong", {"rows": rows, "item_col": True, "label": "임가공"}, COLS, W(), cell, None, CUT) == 1
    assert writes == [(3, "item_text", NEW_Y)]
    agent, src = con.execute("SELECT item_text_agent, item_text_src FROM rows WHERE row_id='A'").fetchone()
    assert agent == NEW_Y and src.startswith(f"{it.RULES_VERSION}:")


def test_old_rule_agent_y_rewritten_on_first_pass_only():
    import pricer
    con = con_db()
    con.execute("INSERT INTO rows(row_id, item_text_agent, item_text_src) VALUES('A', ?, 'abcdef0123456789')", (CASE_AI,))
    p = pricer.Pricer({}, con)
    p._name_writer, p.job_index = False, (lambda: idx())
    p._y_backfilled = {("imgagong", False)}   # 첫 바퀴는 지났음
    writes = []

    class W:
        def add(self, rownum, name, value, *a, **k):
            writes.append((rownum, name, value))

    def cell(r, name):
        i = COLS.get(name)
        return r[i - 1].strip() if i and i - 1 < len(r) else ""

    s = {"rows": [bf_row("A", 3, "견적완료", y=CASE_AI)], "item_col": True, "label": "임가공"}
    assert p.y_backfill("imgagong", s, COLS, W(), cell, None, CUT) == 0 and writes == []   # Y에 글 → 안 건드림


# ---------------------------------------------------------------- Y 비면 지금 규칙으로 재생성 (process_job 경로)
OLD_Y = "옛 규칙 품목명 (Ø50 / 300 기준, 작업 난이도 중급)"


@pytest.fixture
def yjob(monkeypatch):
    import pricer
    from tests.test_pricer_ai import FakeWriter

    monkeypatch.setattr(pricer, "SheetWriter", FakeWriter)
    con = con_db()
    pricer.ensure_job_quotes(con)
    # 지난 에이전트 견적 (지문 fp) + 옛 규칙으로 쓴 Y 글이 DB에 남아 있음
    con.execute("INSERT INTO rows(row_id, status, item_text_agent, item_text_src) VALUES('A', '견적완료', ?, 'v1:0123')",
                (OLD_Y,))
    con.execute("INSERT INTO job_quotes(row_id, price, fp, method, confidence, basis, quoted_at)"
                " VALUES('A', '45000', 'fp', 'AI-동일품', 'high', 'AI-동일품 | 지난 견적 | high', '2026-12-04')")
    p = pricer.Pricer({}, con)
    p._name_writer, p.job_index = False, (lambda: idx())
    scfg = {"columns": COLS, "data_start_row": 3, "hash_columns": ["client", "main_msg", "spec_qty"]}

    def run(status, y="", price="", basis=""):
        r = bf_row("A", 3, status, y=y)
        r["row"][COLS["unit_price"] - 1], r["row"][COLS["basis"] - 1] = price, basis
        p.process_job("imgagong", scfg, {"label": "임가공", "ws": None, "item_col": True, "rows": [r]})
        return FakeWriter.last.writes

    return p, con, run


def test_all_cleared_restore_regenerates_y_with_current_rules(yjob):
    """사람이 상태·단가·산출근거·Y를 모두 지움 → 단가·산출근거·상태는 DB 복원, Y는 옛 글이 아니라 지금 규칙으로 새로."""
    p, con, run = yjob
    # 실제 사례(row 83): 재시작 첫 바퀴는 보호(상태 빈칸)로 지나가고, 복원은 두 번째 바퀴 — 첫 바퀴 채우기는 이미 끝남
    p._y_backfilled = {("imgagong", False)}
    w = run("확정")
    assert w[(3, "unit_price")] == 45000 and w[(3, "status")] == "견적완료"
    assert w[(3, "basis")].startswith("AI-동일품 | 지난 견적")
    assert w[(3, "item_text")] == NEW_Y != OLD_Y            # 같은 batch에 새로 만든 Y
    agent, src = con.execute("SELECT item_text_agent, item_text_src FROM rows WHERE row_id='A'").fetchone()
    assert agent == NEW_Y and src.startswith(f"{it.RULES_VERSION}:")


def test_only_y_cleared_regenerated_next_pass(yjob):
    p, con, run = yjob
    p._y_backfilled = {("imgagong", False)}   # 재시작 첫 바퀴가 아닌 보통 바퀴
    w = run("견적완료", price="45000", basis="AI-동일품 | 지난 견적 | high")
    assert w == {(3, "item_text"): NEW_Y}
    assert con.execute("SELECT item_text_agent FROM rows WHERE row_id='A'").fetchone() == (NEW_Y,)


@pytest.mark.parametrize("status", ["확정", "견적완료"])   # 복원 경로 / 보통 바퀴 검사
def test_human_y_kept(yjob, status):
    p, con, run = yjob
    p._y_backfilled = {("imgagong", False)}
    w = run(status, y="사람이 적은 품목", price="" if status == "확정" else "45000",
            basis="" if status == "확정" else "AI-동일품 | 지난 견적 | high")
    assert (3, "item_text") not in w
    if status == "확정":
        assert w[(3, "status")] == "견적완료"   # 단가·상태 복원은 그대로


# ---------------------------------------------------------------- v4: 과거 품목명 우선 · 기본 '호닝 임가공' · 메모 괄호 병기
AIRVAC = "수리품호닝#120 조도Ra1.3~1.4 해칭각도60"


def airvac_hist():
    return idx(ln(1, "2026-10-22", AIRVAC, "Ø180", 180.0, client="에어베큠서비스"),
               ln(2, "2026-10-13", AIRVAC, "Ø120", 120.0, client="에어베큠서비스"))


@pytest.mark.parametrize("d,want", [
    ("수리품 #120 Ra1.3~1.4 해칭각도60", AIRVAC),                                    # 같은 값 → 같은 글
    ("수리품 메시#120 조도 Ra1.5~1.6 각도 45", "수리품호닝#120 조도Ra1.5~1.6 해칭각도45"),  # 숫자만 바뀜
])
def test_airvac_similar_history_same_format(tmp_path, d, want):
    # Ø150은 동일품 아님(이력 Ø180·Ø120) — 품명·메모 낱말이 같아 비슷한 품목 → 과거 뼈대 + 이번 숫자, AI 안 부름
    fake = FakeAI("틀린 답")
    got = it.compose(row(d=d, e="Ø150 +0~0.05 / 1개", client="에어베큠서비스"), airvac_hist(), CUT, writer(tmp_path, fake))
    assert (got.text, got.method) == (want, "유사이력") and fake.calls == []


def test_airvac_ai_gets_recent_examples(tmp_path):
    hist = idx(*[ln(i, f"2026-{m:02d}-01", AIRVAC if i % 2 else "큰 진공펌프 하우징호닝(수리품)", f"Ø{100 + i}",
                    100.0 + i, client="에어베큠서비스") for i, m in enumerate(range(1, 12), 1)])
    fake = FakeAI("수리품호닝#120 조도Ra1.3~1.4 해칭각도60")
    got = it.compose(row(d="수리품 급함", e="Ø150 +0~0.05 / 1개", client="에어베큠서비스"), hist, CUT, writer(tmp_path, fake))
    msg = user_msg(fake)
    assert "이 거래처가 예전에 쓴 품목명 예시" in msg and "같은 자리에" in msg
    ex = msg.split("이 거래처가 예전에 쓴 품목명 예시")[1].split("같은 거래처 비슷한")[0]
    assert ex.count(AIRVAC) == 1 and ex.count("큰 진공펌프 하우징호닝(수리품)") == 1   # 중복 제거
    # 시트에 조도·각도·메시가 없으면 AI가 예시대로 써도 빼고, 나열 양식이라 메모(급함)는 괄호 없이
    assert got.text == "수리품호닝 급함" and got.method == "AI"


def test_recent_items_limit_and_dedupe():
    hist = idx(*[ln(i, "2026-11-01", f"케이스 QL{i % 25}", "", 50.0) for i in range(60)])
    got = it.recent_items(hist, "가사", REG, CUT)
    assert len(got) == 20 and len({g.item for g in got}) == 20


def test_no_examples_no_cylinder_word_neutral_default(tmp_path):
    assert it.compose(row(e="Ø50 +0~0.05 / 300 / 2개"), idx(), CUT, None).text == "호닝 임가공"
    fake = FakeAI("시린더호닝")
    got = it.compose(row(e="Ø50 +0~0.05 / 300 / 2개"), idx(), CUT, writer(tmp_path, fake))
    assert got.text == "호닝 임가공"                                        # AI가 '시린더'를 써도 근거 없으면 바꿈
    assert "[기본 공정명] 호닝 임가공" in user_msg(fake)
    assert "시린더" not in fake.calls[-1]["system"] and "실린더 내경" not in fake.calls[-1]["system"]


@pytest.mark.parametrize("d,want", [("라이너", "라이너 호닝"), ("LINER", "라이너 호닝"),
                                    ("실린더", "실린더 호닝"), ("CYLINDER", "실린더 호닝")])
def test_liner_or_cylinder_word_on_sheet(d, want):
    got = it.compose(row(d=d, e="Ø50 +0~0.05 / 300 / 2개"), idx(), CUT, None)
    assert got.text.startswith(want)


def test_cylinder_kept_when_client_history_has_it(tmp_path):
    hist = idx(ln(1, "2026-10-01", "시린더호닝(막힘)", "Ø80 / 400", 80.0, 400))
    got = it.compose(row(e="Ø50 +0~0.05 / 300 / 2개"), hist, CUT, writer(tmp_path, FakeAI("시린더호닝")))
    assert got.text == "시린더호닝"


def test_memo_terms_in_parens():
    got = it.compose(row(d="SUS 막힘 긴급", e="Ø50 +0~0.05 / 300 / 2개"), idx(), CUT, None)
    assert got.text == "호닝 임가공 (SUS, 막힘, 긴급)"
    got = it.compose(row(d="수리품 #120 Ra1.3~1.4 해칭각도 60", e="Ø50 +0~0.05 / 300 / 2개"), idx(), CUT, None)
    assert got.text == "수리품 호닝 (#120, Ra1.3~1.4, 해칭각도 60)"
    got = it.compose(row(d="인코넬 관통 샘플 2차", e="Ø50 +0~0.05 / 300 / 2개"), idx(), CUT, None)
    assert got.text == "호닝 임가공 (인코넬, 관통, 샘플, 2차)"


def test_memo_terms_added_to_ai_answer(tmp_path):
    fake = FakeAI("케이스 호닝")
    got = it.compose(row(d="케이스 SUS304 막힘", q="긴급", e="Ø50 +0~0.05 / 300 / 2개"), idx(), CUT,
                     writer(tmp_path, fake))
    assert got.text == "케이스 호닝 (SUS304, 막힘, 긴급)"
    assert "[괄호 병기: SUS304, 막힘, 긴급]" in user_msg(fake)


@pytest.mark.parametrize("d,gone", [
    ("SUS 막힘 // 긴급", "긴급"),                          # // 뒤
    ("SUS 막힘 명세표에 쓰지 말 것 샘플", "샘플"),
    ("SUS 막힘\ntolong segera dicoba", "segera"),           # 인도네시아어 구간
])
def test_memo_terms_exclusions_kept(d, gone):
    got = it.compose(row(d=d, e="Ø50 +0~0.05 / 300 / 2개"), idx(), CUT, None)
    assert got.text == "호닝 임가공 (SUS, 막힘)" and gone not in got.text


def test_memo_terms_skip_difficulty_dims_qty():
    nature, cond = it.memo_terms("SUS 난이도 상급 Ø50 +0~0.05 / 300 / 2개 Ra0.4")
    assert (nature, cond) == ([], ["SUS", "Ra0.4"])


def test_ra_range_not_stripped_as_tolerance():
    # v3 버그: 'Ra1.3~1.4' 의 '3~1.4' 를 공차로 보고 지워 'Ra1.' 이 됨
    assert it.strip_dims("케이스호닝 조도Ra1.3~1.4 해칭각도60") == "케이스호닝 조도Ra1.3~1.4 해칭각도60"
    assert it.strip_dims("시린더호닝 +0~+0.05") == "시린더호닝"


def test_similar_requires_same_words():
    hist = airvac_hist()
    assert it.similar_history(hist, "에어베큠서비스", REG, "수리품 Ra1.3", CUT) is not None
    assert it.similar_history(hist, "에어베큠서비스", REG, "신품 Ra1.3", CUT) is None          # 낱말 다름
    assert it.similar_history(hist, "에어베큠서비스", REG, "Ø150 / 1개", CUT) is None          # 과거엔 수리품


def test_client_standard_name_kept_whole():
    # 같은 품목명 3번 이상 = 거래처 표준 품목명 → 시트에 '#120'만 있어도 양식째 (조도·각도는 과거 값, 시트에 있으면 그 값)
    hist = idx(*[ln(i, f"2026-{m:02d}-01", AIRVAC, "Ø180", 180.0, client="에어베큠서비스", lo=None, hi=None)
                 for i, m in ((1, 7), (2, 8), (3, 9))])
    got = it.compose(row(e="#120  Ø180 / 4개", client="에어베큠서비스"), hist, CUT, None)
    assert (got.text, got.method) == (AIRVAC, "이력")
    got = it.compose(row(e="#120 Ra1.5~1.6 Ø150 / 4개", client="에어베큠서비스"), hist, CUT, None)   # 새 구경 → 비슷한 품목
    assert (got.text, got.method) == ("수리품호닝#120 조도Ra1.5~1.6 해칭각도60", "유사이력")
    got = it.compose(row(d="신품", e="Ø150 / 1개", client="에어베큠서비스"), hist, CUT, None)      # 낱말이 다르면 아님
    assert got.method == "기본" and "신품" in got.text


@pytest.mark.parametrize("item", ["시린더호닝", "막힘 시린더호닝", "수리품 시린더호닝", "2HOLE SUS 시린더호닝"])
def test_old_default_history_not_used(item, tmp_path):
    # 옛 기본 품목명(에이전트가 발행해 이력으로 돌아온 글)은 동일품·예시·실린더 근거로 안 씀
    hist = idx(ln(1, "2026-12-17", item, "Ø145 +0~+0.03", 145.0, None, lo=0.0, hi=0.03),
               ln(2, "2026-10-01", "케이스 호닝 TG100 QL100", "Ø100", 100.0))
    fake = FakeAI("케이스 호닝")
    got = it.compose(row(e="Ø145 +0~+0.03 / 2개"), hist, CUT, writer(tmp_path, fake))
    assert got.method == "AI" and got.text == "케이스 호닝"
    assert f"- {item}\n" not in user_msg(fake) and f"| {item} |" not in user_msg(fake)


def test_ordinal_word_not_split():
    assert it.sheet_words("2차호닝 TG800C Ø546") == ["2차호닝"]


def test_dims_only_parens_removed():
    assert it.strip_dims("수리품 면작업 (+0. / 380) 작업") == "수리품 면작업 작업"
    assert it.strip_dims("진공펌프케이스 호닝 해칭각도60(120)") == "진공펌프케이스 호닝 해칭각도60(120)"


@pytest.mark.parametrize("answer,want", [
    ("수리품 실린더 호닝 (막힘형) 면작업", "수리품 면작업"),                   # 지어낸 '막힘형' + 면작업 행의 '실린더 호닝'
    ("수리품 면작업 호닝 (면 0.1 잡기)", "수리품 면작업"),
])
def test_ai_invented_words_dropped(tmp_path, answer, want):
    hist = idx(ln(1, "2026-07-03", "시린더호닝 (막힘)", "Ø50", 50.0), ln(2, "2026-12-01", "수리품 막힘 면작업", "Ø60", 60.0))
    got = it.compose(row(d="", e="수리품 면작업 Ø200+0.12 / 830 / 2개"), hist, CUT, writer(tmp_path, FakeAI(answer)))
    assert got.text == want


def test_ai_field_label_and_extra_base_dropped(tmp_path):
    got = it.compose(row(d="6.8", e="Ø25.2 +0~+0.05 / 1000 / 6개"), idx(), CUT,
                     writer(tmp_path, FakeAI("호닝 임가공 (이하 내경, 6.8 주요 메시지)")))
    assert got.text == "호닝 임가공"
    hist = idx(ln(1, "2026-10-01", "케이싱 열처리후2차호닝 TG640", "Ø640", 640.0, client="탑드릴"))
    fake = FakeAI("2차호닝 TG800C (호닝 임가공)")
    got = it.compose(row(e="2차호닝 TG800C Ø546+0.05 /1개", client="탑드릴"), hist, CUT, writer(tmp_path, fake))
    assert got.text == "2차호닝 TG800C" and "[기본 공정명]" not in user_msg(fake)   # 예시가 있으면 기본 공정명 안 줌


def test_ai_row_condition_must_be_on_this_row(tmp_path):
    # '막힘형'은 거래처 과거 품목명에 있어도 이번 행 시트에 막힘이 없으면 뺌 (그때 행 조건)
    hist = idx(ln(1, "2026-03-23", "시린더호닝(막힘형)호닝전-0.03", "Ø50", 50.0))
    got = it.compose(row(d="현재0.1 면만잡을것", e="수리품 면작업 Ø200+0.12 / 830 / 2개"), hist, CUT,
                     writer(tmp_path, FakeAI("수리품 면작업 (면 0.1, 막힘형)")))
    assert "막힘" not in got.text and got.text.startswith("수리품 면작업")
    assert "(면)" not in got.text


def test_ai_duplicate_paren_items_dropped(tmp_path):
    got = it.compose(row(e="수리품막힘 면작업 Ø275 / 2개"), idx(), CUT,
                     writer(tmp_path, FakeAI("수리품 막힘 면작업 (수리품, 막힘)")))
    assert got.text == "수리품 막힘 면작업"


def test_ai_stray_numbers_dropped_angle_kept(tmp_path):
    got = it.compose(row(d="작업하지말것 큰칫수0.2넘어서 작업취소", e="수리품 면작업 Ø100+0.  / 380 / 2개"), idx(), CUT,
                     writer(tmp_path, FakeAI("수리품 면작업 (+0. / 0.2 시 작업취소, 2개)")))
    assert "+0" not in got.text and "0.2" not in got.text and " 시 " not in got.text and "2개" not in got.text
    got = it.compose(row(d="수리품 #120 Ra1.3~1.4 해칭각도 60", e="Ø50 / 300 / 2개"), idx(), CUT,
                     writer(tmp_path, FakeAI("수리품 호닝 (#120, Ra1.3~1.4, 해칭각도 60)")))
    assert got.text == "수리품 호닝 (#120, Ra1.3~1.4, 해칭각도 60)"



# ---------------------------------------------------------------- v4 보완: 작업 지시 구간 제외 · 품명만이면 ' 호닝'
@pytest.mark.parametrize("text,want", [
    ("현재0.1 면만잡을것", ""),
    ("작업하지말것 큰칫수0.2넘어서 작업취소", ""),
    ("호닝전 칫수공차확인 부탁함짱구0.1 작은부위-0,1~-0.14", ""),
    ("면작업 단차까지275파이부분", ""),
    ("천천히 해 주세요, 막힘 형상", "막힘 형상"),
    ("SUS 주의 / 샘플", "샘플"),
    ("막힘 형상", "막힘 형상"),
])
def test_strip_instructions(text, want):
    assert it.strip_instructions(text) == want


def test_instruction_segment_dropped_conditions_kept(tmp_path):
    # 소연정밀 169: '단차까지275파이부분' 구간은 빼되 조건 낱말 '단차'는 괄호로
    fake = FakeAI("수리품 막힘 면작업 단차 파이부분")
    got = it.compose(row(d="면작업 단차까지275파이부분", e="수리품막힘  면작업 Ø275+0. /  / 2개"), idx(), CUT,
                     writer(tmp_path, fake))
    assert got.text == "수리품 막힘 면작업 (단차)"
    assert "파이부분" not in user_msg(fake)
    # AI 없어도 같은 규칙
    got = it.compose(row(d="현재0.1 면만잡을것", e="수리품 면작업 Ø200+0.12 / 830 / 2개"), idx(), CUT, None)
    assert got.text == "수리품 면작업"


def test_instruction_tail_dropped_from_ai_answer(tmp_path):
    # 탑드릴 165
    fake = FakeAI("2차호닝 TG800C (호닝전 칫수공차확인) 부탁함짱구 작은부위")
    got = it.compose(row(d="호닝전 칫수공차확인 부탁함짱구0.1 작은부위-0,1~-0.14", e="2차호닝  TG800C Ø546+0.05 /1개",
                         client="탑드릴"), idx(), CUT, writer(tmp_path, fake))
    assert got.text == "2차호닝 TG800C"


@pytest.mark.parametrize("name,want", [
    ("케이스", "케이스 호닝"), ("라이너", "라이너 호닝"), ("케이스 (SUS)", "케이스 호닝 (SUS)"),
    ("호닝 임가공", "호닝 임가공"), ("수리품 면작업", "수리품 면작업"), ("1차원통연마", "1차원통연마"),
    ("케이스 TG125 QL125", "케이스 TG125 QL125"), ("A84400038-003", "A84400038-003"),
])
def test_add_process(name, want):
    assert it.add_process(name) == want


def test_name_only_gets_honing(tmp_path):
    got = it.compose(row(e="Ø50 +0~0.05 / 300 / 2개"), idx(), CUT, writer(tmp_path, FakeAI("케이스")))
    assert got.text in ("호닝 임가공", "케이스 호닝")   # '케이스'는 근거 없으면 빠짐 → 기본
    got = it.compose(row(d="케이스", e="Ø50 +0~0.05 / 300 / 2개"), idx(), CUT, writer(tmp_path, FakeAI("케이스")))
    assert got.text == "케이스 호닝"


@pytest.mark.parametrize("answer,want", [
    ("수리품 호닝 (막힘, 면작업)", "수리품 면작업 (막힘, 단차)"),
    ("수리품 막힘 면작업 단차 파이부분", "수리품 막힘 면작업 (단차)"),
])
def test_face_work_out_of_parens_and_compound_word(tmp_path, answer, want):
    # 면작업이 괄호 속에만 있으면 밖으로, E의 '수리품막힘'은 수리품·막힘이 따로 있으면 다시 안 붙임
    got = it.compose(row(d="면작업 단차까지275파이부분", e="수리품막힘  면작업 Ø275+0. /  / 2개"), idx(), CUT,
                     writer(tmp_path, FakeAI(answer)))
    assert got.text == want


def test_face_work_drops_ai_honing(tmp_path):
    got = it.compose(row(d="작업하지말것 큰칫수0.2넘어서 작업취소", e="수리품 면작업 Ø100+0.  / 380 / 2개"), idx(), CUT,
                     writer(tmp_path, FakeAI("수리품 호닝 임가공 (면작업, Ø100+0)")))
    assert got.text == "수리품 면작업"
