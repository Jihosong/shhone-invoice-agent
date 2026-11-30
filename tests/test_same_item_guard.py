"""동일품 안전장치: 합계 줄(aggregate) 제외 · 기장 규칙 · 자유 지시문 → AI 우선 · 자재 분리 거래처.
원인 사례: 2026-11-30 케이엠제이 '용접용시린더호닝 Ø80 / 253 / 1개'가 2025-09-08 '용접후호닝 Ø80 … / 305 / 외 1건'
120,000원(두 줄 명세표 합계)을 동일품으로 집어 126,000원 제안 (실제 임가공은 1~2만 원대)."""
import sqlite3
from datetime import date

import pytest

import clients_cli
import feedback
import schema
from cases import DbLine, LineIndex, is_material_line, load_job_lines, material_separate_regs
from pricer_job import M_PENDING, M_SAME, JobInput, directive_text, quote_ladder

REG = "136-81-27909"
CUT = date(2026, 12, 1)


def ln(i, d, price, dia=80.0, length=None, qty=1, lo=0.0, hi=0.05, item="용접후호닝", spec=""):
    return DbLine(i, date.fromisoformat(d), "(주)케이엠제이", REG, item, spec, qty, price, price, dia, length, lo, hi)


def job(e, d="", s=""):
    return JobInput.from_raw({"main_msg": d, "spec_qty": e, "pre_note": s}, "(주)케이엠제이", REG, date(2026, 11, 30))


def ladder(inp, lines):
    return quote_ladder(inp, LineIndex.build(list(lines)), CUT)


# ---------------------------------------------------------------- 합계 줄 (aggregate=1)
@pytest.mark.parametrize("item,spec,agg", [
    ("용접후호닝", "Ø80 0.0~ 0.05 / 305 / 외 1건", True),
    ("소관 외2건", "", True),
    ("호닝파이프", "70/80/253 외 1건", True),
    ("용접후호닝", "Ø80 0.0~ 0.05 / 305 /", False),
    ("외경연마", "Ø20/1000", False),
])
def test_aggregate_detect(item, spec, agg):
    assert feedback.is_aggregate_line(item, spec) == agg


def agg_db():
    con = sqlite3.connect(":memory:")
    schema.migrate(con)
    for d, item, spec, price, length, agg in [
            ("2025-08-21", "용접후호닝", "Ø80 0.0~ 0.05 / 305 /", 18000, 305.0, 0),
            ("2025-09-08", "용접후호닝", "Ø80 0.0~ 0.05 / 305 / 외 1건", 120000, 305.0, 1)]:
        con.execute("INSERT INTO lines(date, client, item, spec, qty, unit_price, supply, kind, dia, length, tol_lo,"
                    " tol_hi, source, reg_no, aggregate) VALUES(?,'(주)케이엠제이',?,?,1,?,?,'job',80,?,0,0.05,'export',?,?)",
                    (d, item, spec, price, price, length, REG, agg))
    return con


def test_aggregate_line_never_a_price():
    """케이엠제이 사례: 120,000 합계 줄은 동일품 후보도 아니고 색인에도 없다 (자재 분리 설정과 무관)."""
    con = agg_db()
    lines = load_job_lines(con, material_separate=frozenset())
    assert [x.unit_price for x in lines] == [18000]
    q = ladder(job("Ø80+0.0~+0.05 / 305 / 1개", d="용접용시린더호닝"), lines)
    assert "120,000" not in q.label()


def test_mark_aggregate_backfill_idempotent():
    con = agg_db()
    con.execute("UPDATE lines SET aggregate=NULL")
    assert feedback.mark_aggregate_lines(con) == 1
    assert con.execute("SELECT unit_price, aggregate FROM lines ORDER BY id").fetchall() == [(18000, 0), (120000, 1)]
    assert feedback.mark_aggregate_lines(con) == 0


def test_migration_backfills_existing_db(tmp_path):
    """aggregate 칸이 없던 DB: 시작 때 마이그레이션이 칸을 만들고 기존 '외 N건' 줄을 표시."""
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript(feedback.SCHEMA)
    con.execute("INSERT INTO lines(date, item, spec, kind) VALUES('2025-09-08','용접후호닝','Ø80 / 305 / 외 1건','job')")
    con.execute("INSERT INTO lines(date, item, spec, kind) VALUES('2025-08-21','용접후호닝','Ø80 / 305 /','job')")
    con.commit()
    schema.reset()
    schema.migrate(con)
    assert con.execute("SELECT aggregate FROM lines ORDER BY id").fetchall() == [(1,), (0,)]
    con.close()


def test_sheet_line_not_replaced_by_aggregate():
    """시트 즉시 학습 줄은 합계 줄을 공식 줄로 보고 지워지지 않는다."""
    import sheet_lines
    from issuer.excel_upload import Line

    con = agg_db()
    con.execute("DELETE FROM lines WHERE aggregate=0")
    sheet_lines.add_sheet_lines(con, "R1", "(주)케이엠제이", REG, date(2025, 9, 8), [Line("용접후호닝", "Ø80/305", 1, 18000)])
    assert sheet_lines.replace_by_official(con) == 0


# ---------------------------------------------------------------- 기장 규칙
def test_sheet_length_requires_candidate_length():
    assert ladder(job("Ø80+0.0~+0.05 / 253 / 1개"), [ln(1, "2026-10-01", 18000)]).method == M_PENDING
    assert ladder(job("Ø80+0.0~+0.05 / 253 / 1개"), [ln(1, "2026-10-01", 18000, length=305)]).method == M_PENDING


def test_both_no_length_high():
    """밸브류처럼 기장이 의미 없는 품목 — 시트·명세표 둘 다 기장 없으면 예전처럼 high."""
    hist = [ln(1, "2026-10-01", 18000, item="시린더호닝")]
    assert ladder(job("Ø80 / 1개"), hist).confidence == "high"
    q = ladder(job("Ø80+0.0~+0.05 / 1개"), hist)
    assert (q.method, q.unit_price, q.confidence) == (M_SAME, 18000, "high")
    assert "기장 없음" not in q.basis


def test_sheet_no_length_candidate_has_length_mid():
    q = ladder(job("Ø80+0.0~+0.05 / 1개"), [ln(1, "2026-10-01", 18000, length=253, item="시린더호닝")])
    assert (q.method, q.unit_price, q.confidence) == (M_SAME, 18000, "mid")
    assert "기장 없음(시트) → 최대 mid" in q.basis


def test_both_lengths_stay_high():
    q = ladder(job("Ø80+0.0~+0.05 / 253 / 1개"), [ln(1, "2026-10-01", 18000, length=250, item="시린더호닝")])
    assert (q.method, q.confidence) == (M_SAME, "high")


def test_no_outlier_rule():
    """거래처 중앙값 3배 이상치 규칙은 없음 (백테스트에서 맞던 행만 뺐음)."""
    hist = [ln(i, f"2026-0{i}-01", 15000, dia=60.0, length=300) for i in range(1, 6)]
    hist.append(ln(9, "2026-10-01", 90000, length=253, item="시린더호닝"))
    q = ladder(job("Ø80+0.0~+0.05 / 253 / 1개"), hist)
    assert (q.method, q.unit_price, q.confidence) == (M_SAME, 90000, "high")


# ---------------------------------------------------------------- 자유 지시문
@pytest.mark.parametrize("d,s,hit", [
    ("자재값은 이미 결제함", "", True),
    ("", "호닝비별도게산", True),
    ("재료비 별도", "", True),
    ("용접 변형 있음", "", True),
    ("서비스", "", True),
    ("보링비포함", "", True),
    ("긴급", "", False),
    ("월요일 출고", "", False),
    ("택배", "", False),
    ("현금결제", "", False),
    ("소재S45C", "", False),
])
def test_free_directive_detection(d, s, hit):
    assert bool(directive_text({"main_msg": d, "pre_note": s})) == hit


def test_free_directive_skips_same_item_and_passes_refs():
    hist = [ln(1, "2026-10-17", 12000, length=253)]
    assert ladder(job("Ø80+0.0~+0.05 / 253 / 1개"), hist).method == M_SAME
    q = ladder(job("Ø80+0.0~+0.05 / 253 / 1개", d="자재값은 이미 결제함"), hist)
    assert (q.method, q.tag) == (M_PENDING, "[지시]") and q.directive == "D: 자재값은 이미 결제함"
    assert q.hint.startswith("동일품 후보(참고 사례 — 운영자 지시가 우선): 2026-10-17 12,000원")


# ---------------------------------------------------------------- 자재 분리 거래처
@pytest.mark.parametrize("item,spec,mat", [
    ("소관", "80/90/305", True),
    ("소관파이프", "63*73*177", True),
    ("용접용 자재", "", True),
    ("용접용시린더호닝", "Ø60+0.0~+0.05/302", False),
    ("소관용접후호닝", "Ø80+0.0~+0.05 / 201", False),
    ("임호닝 소관용접", "Ø80 0.03/383", False),
])
def test_material_line(item, spec, mat):
    assert is_material_line(item, spec) == mat


def db():
    con = sqlite3.connect(":memory:")
    schema.migrate(con)
    for item, spec, price, dia in [("용접용 자재", "Ø80", 30000, 80.0),
                                   ("소관", "80/90/305", 14200, None),
                                   ("소관용접후호닝", "Ø80+0.0~+0.05 / 201", 12000, 80.0)]:
        con.execute("INSERT INTO lines(date, client, item, spec, qty, unit_price, supply, kind, dia, source, reg_no)"
                    " VALUES('2025-09-08','(주)케이엠제이',?,?,1,?,?,'job',?,'export',?)", (item, spec, price, price, dia, REG))
    return con


def test_load_job_lines_material_separate():
    con = db()
    assert [x.unit_price for x in load_job_lines(con, material_separate=frozenset({REG}))] == [12000]
    # 자재 분리 아님: '용접용 자재'는 남고, '소관 80/90/305'는 원래 파이프 판매 줄이라 빠짐
    assert [x.unit_price for x in load_job_lines(con, material_separate=frozenset())] == [30000, 12000]


def test_material_separate_regs_yaml(tmp_path):
    p = tmp_path / "a.yaml"
    p.write_text('material_separate:\n  - "136-81-27909"   # 케이엠제이\n', encoding="utf-8")
    assert material_separate_regs(p) == frozenset({REG})
    assert material_separate_regs(tmp_path / "없음.yaml") == frozenset()
    assert REG in material_separate_regs()   # 실제 설정에 케이엠제이 등록


def test_aliases_check_material_separate(tmp_path):
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE clients(name TEXT, reg_no TEXT, n_statements INTEGER, first_date TEXT, last_date TEXT)")
    con.execute("CREATE TABLE statements(date TEXT, client TEXT, reg_no TEXT)")
    con.execute("INSERT INTO clients VALUES('(주)케이엠제이', ?, 10, NULL, '2026-11-01')", (REG,))
    p = tmp_path / "a.yaml"
    p.write_text('material_separate:\n  - "136-81-27909"\n  - "136-81-27909"\n  - "123-45"\n  - "999-99-99999"\n',
                 encoding="utf-8")
    got = [(line, level) for line, level, _ in clients_cli.check_aliases(p, con)]
    assert got == [(3, "경고"), (4, "오류"), (5, "경고")]
