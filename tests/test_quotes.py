"""견적서 → 단가 ③ (gyeongri/quotes_sync.py · quote_price.py · pricer) — 실제 경리나라·운영 DB·문자 없이 메모리 DB·가짜로.

목록 파싱 · 6개월 컷 · 다른 거래처 제외 · 우선순위 ①②③④ · 견적 비고 전달 · 캐시 다시 읽기(행 미룸)·30분 제한.
"""
import json
import sqlite3
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

import pricer
import quote_price
from cases import DbLine, LineIndex
from gyeongri import quotes_sync as qs
from pricer_job import JobInput

REG = "111-11-11111"
OTHER_REG = "222-22-22222"
TODAY = date.today()


def d(days_ago: int) -> str:
    return (TODAY - timedelta(days=days_ago)).isoformat()


def qno(day: str, n: int = 1) -> str:
    return day.replace("-", "") + f"-D{n:03d}"


@pytest.fixture
def con():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE clients(name TEXT, reg_no TEXT)")
    c.execute("CREATE TABLE client_name_aliases(alias TEXT, reg_no TEXT, new_name TEXT, created_at TEXT,"
              " PRIMARY KEY(alias, reg_no))")
    c.executemany("INSERT INTO clients VALUES(?,?)", [("가사", REG), ("나다", OTHER_REG)])
    c.execute("INSERT INTO client_name_aliases VALUES('옛가사', ?, '가사', '2026-12-01')", (REG,))
    qs.ensure_tables(c)
    pricer.ensure_job_quotes(c)
    c.commit()   # 열린 트랜잭션이 있으면 dry-run 의 con.backup 이 끝나지 않음
    yield c
    c.close()


def add_quote(con, no, day, client="가사", reg=REG, items=(("시린더호닝", "Ø50 +0.0~+0.05 / 300", 5, 130000, ""),)):
    con.execute("INSERT INTO quotes(quote_no, quote_date, client, reg_no, total, read_at) VALUES(?,?,?,?,?,?)",
                (no, day, client, reg, sum(i[3] for i in items), "2000-01-01T00:00:00"))
    for n, (item, spec, qty, up, rm) in enumerate(items, 1):
        con.execute("INSERT INTO quote_items VALUES(?,?,?,?,?,?,?)", (no, n, item, spec, qty, up, rm))
    con.commit()


def job(e, d_msg="", client="가사", reg=REG, q=""):
    return JobInput.from_raw({"main_msg": d_msg, "spec_qty": e, "pre_note": q}, client, reg, TODAY)


# ---------------------------------------------------------------- 목록 파싱
LIST_ROW = {"ESTM_NO": "20261214-D001", "ESTM_DATE": "20261214", "BUYR_CORP_NM": "가사", "BUYR_CORP_NO": "1111111111",
            "SELR_CORP_NO": "999-99-99999", "SELR_CORP_NM": "(주)삼화호닝", "SUM_AMT": "143,000", "ITEM_NM_INFM": "시린더호닝 외 1건"}


def test_parse_list_hidden_rows_and_keys():
    got = qs.parse_list([LIST_ROW])
    q = got["quotes"]["20261214-D001"]
    assert q == {"quote_no": "20261214-D001", "quote_date": "2026-12-14", "client": "가사", "reg_no": REG,
                 "total": 143000}
    assert got["keys"]["client"] == "BUYR_CORP_NM" and got["keys"]["reg_no"] == "BUYR_CORP_NO"   # 공급자(SELR) 칸 아님
    assert got["items"] == {}     # 목록 줄의 '품목 외 1건' 요약은 품목 아님


def test_parse_list_items_from_responses_and_date_from_number():
    body = {"REC": [{"ESTM_NO": "20261201-D007", "ITEM_NM": "시린더호닝", "STND": "Ø50 +0~0.05 / 300", "QTY": "5",
                     "UNIT_PRC": "130,000", "RMRK": "5개인 경우"},
                    {"ESTM_NO": "20261201-D007", "ITEM_NM": "보링", "STND": "Ø80", "QTY": "1", "UNIT_PRC": "50000",
                     "RMRK": ""}]}
    got = qs.parse_list([], [{"url": "x_r001.jct", "body": json.dumps(body, ensure_ascii=False)},
                             {"url": "y", "body": "not json"}])
    assert got["quotes"]["20261201-D007"]["quote_date"] == "2026-12-01"     # 일자 칸 없음 → 견적번호 앞 8자리
    its = got["items"]["20261201-D007"]
    assert [(i["item"], i["qty"], i["unit_price"], i["remark"]) for i in its] == [
        ("시린더호닝", 5.0, 130000, "5개인 경우"), ("보링", 1.0, 50000, "")]


def test_parse_configured_fields_win():
    raw = {"A": "20261214-D002", "B": "2026-12-10", "C": "가사", "D": "111-11-11111", "E": "1000"}
    got = qs.parse_list([raw], fields={"no": "A", "date": "B", "client": "C", "reg_no": "D", "total": "E"})
    assert got["quotes"]["20261214-D002"]["quote_date"] == "2026-12-10"


def test_items_from_detail():
    body = {"DATA": {"LIST": [{"ITEM_NM": "호닝", "STND": "Ø40", "QTY": 2, "UNIT_PRC": 70000, "RMRK": "급"}]}}
    assert qs.items_from_detail(body)[0]["unit_price"] == 70000


# 실제 견적서 목록 응답(trgm_0000_01_r001, BILL_SET=17) 꼴 — 2026-12-14 덤프의 키 이름 그대로, 거래처 값은 가짜
API_ROW = {"INVOICE_NO": "20261214-D001       ", "REGS_DATE": "20261214", "BUYR_CORP_NM": "가사",
           "BUYR_CORP_NO": "1111111111", "TOTL_AMT": "143000", "CHRG_AMT": "130000", "TAX_AMT": "13000",
           "SUM_AMT": "", "DTL_CNT": "1", "TRANS_STAT_SEQ": "202612141254410310013069", "BILL_SET": "17",
           "SELR_CORP_NM": "(주)삼화호닝", "SELR_CORP_NO": "9999999999", "NOTE5": "부가세별도",
           "ITEM_NM_INFM": "주물 연마량 0.5 / 개당 키자리×2 (키 200파이 맞게 제작하여 막고 작업)",
           "ITEM_INFM": "Ø200 +0.05~+0.15 / 385L"}


def _yaml_quote_cfg() -> dict:
    import yaml
    from pathlib import Path
    cfg = yaml.safe_load((Path(qs.ROOT) / "config" / "sheets.yaml").read_text(encoding="utf-8"))
    return cfg["gyeongri"]["quote_list"]


def test_sheets_yaml_quote_fields_fixed():
    qc = _yaml_quote_cfg()
    assert qc["fields"] == {"no": "INVOICE_NO", "date": "REGS_DATE", "client": "BUYR_CORP_NM",
                            "reg_no": "BUYR_CORP_NO", "total": "TOTL_AMT"}
    # 폼 POST 직접 만들기(500)는 버림 → 보기 팝업을 열어 읽음. 함수 이름은 capture 로 확인 전이라 비움(줄 클릭)
    assert not any(k in qc for k in ("detail_api", "detail_post", "detail_query"))
    do = qc["detail_open"]
    assert do["enabled"] is True and do["fn"] == "fn_PopupCall" and do["args"] == ["{TRANS_STAT_SEQ}"]
    assert do["click"] == ".popupcall" and do["page"] == "trgm_srch_etc" and do["max"] == 100
    assert qc.get("auto") is True        # 자동 켜짐 (하루 1회 전체 + 캐시 2시간 넘은 거래처만), 여전히 읽기 전용


def test_parse_real_list_response_with_yaml_fields():
    body = {"TOTL_RSLT_CNT": 2, "COMMON_HEAD": {"ERROR": False},
            "LIST": [API_ROW, dict(API_ROW, INVOICE_NO="", TRANS_STAT_SEQ="202612010000000000000001")]}
    got = qs.parse_list([], [{"url": "https://ai.serp.co.kr/trgm_0000_01_r001.jct",
                              "body": json.dumps(body, ensure_ascii=False)}], _yaml_quote_cfg()["fields"])
    assert got["quotes"] == {"20261214-D001": {"quote_no": "20261214-D001", "quote_date": "2026-12-14", "client": "가사",
                                               "reg_no": REG, "total": 143000}}   # 견적번호 빈 줄(명세표)은 안 받음
    assert got["items"] == {}   # 목록의 첫 품목 요약(ITEM_NM_INFM·ITEM_INFM)엔 수량·단가·비고가 없어 품목으로 안 씀


def test_fixed_no_key_still_needs_quote_number_shape():
    got = qs.parse_list([{"INVOICE_NO": "ABC", "REGS_DATE": "20261214"}], fields={"no": "INVOICE_NO"})
    assert got["quotes"] == {}


# ---------------------------------------------------------------- 6개월 컷 · 저장
def test_months_ago():
    assert qs.months_ago(date(2026, 12, 14)) == date(2026, 6, 14)
    assert qs.months_ago(date(2026, 8, 31)) == date(2026, 2, 28)
    assert qs.months_ago(date(2026, 3, 15)) == date(2025, 9, 15)


def test_merge_six_month_cut_and_other_client(con):
    today = date(2026, 12, 14)
    parsed = {"quotes": {"20261214-D001": {"quote_no": "20261214-D001", "quote_date": "2026-12-14", "client": "가사",
                                           "reg_no": REG, "total": 1},
                         "20260601-D001": {"quote_no": "20260601-D001", "quote_date": "2026-06-01", "client": "가사",
                                           "reg_no": REG, "total": 1},
                         "20261210-D002": {"quote_no": "20261210-D002", "quote_date": "2026-12-10", "client": "나다",
                                           "reg_no": OTHER_REG, "total": 1}},
              "items": {"20261214-D001": [{"item": "호닝", "spec": "Ø50", "qty": 1, "unit_price": 1, "remark": ""}]},
              "raw": {}}
    st = qs.merge(con, parsed, today=today, client="가사", now="2026-12-14T09:00:00")
    assert (st["saved"], st["old"], st["other_client"], st["items"]) == (1, 1, 1, 1)
    assert [r[0] for r in con.execute("SELECT quote_no FROM quotes")] == ["20261214-D001"]
    assert qs.read_today(con, "가사", REG, today) and not qs.read_today(con, "나다", OTHER_REG, today)


def test_merge_complete_removes_vanished_and_old(con):
    today = date(2026, 12, 14)
    add_quote(con, "20261201-D001", "2026-12-01")          # 경리나라에서 지워짐
    add_quote(con, "20260101-D001", "2026-01-01")          # 6개월 넘음
    st = qs.merge(con, {"quotes": {}, "items": {}, "raw": {}}, today=today, complete=True, now="2026-12-14T09:00:00")
    assert st["removed"] == 1
    assert con.execute("SELECT COUNT(*) FROM quotes").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM quote_items").fetchone()[0] == 0
    assert qs.read_today(con, today=today)


def test_find_items_alias_and_other_client_excluded(con):
    add_quote(con, qno(d(3)), d(3))
    add_quote(con, qno(d(2), 2), d(2), client="옛가사", reg="")             # 옛 이름(client_name_aliases) 견적
    add_quote(con, qno(d(1), 3), d(1), client="나다", reg=OTHER_REG)       # 다른 거래처
    add_quote(con, qno(d(250), 4), d(250))                                 # 6개월 넘음
    rows = qs.find_items(con, "가사")
    assert [r["quote_no"] for r in rows] == [qno(d(2), 2), qno(d(3))]
    assert qs.find_items(con, "가사", "보링") == []
    assert "130,000" in "\n".join(qs.format_items(rows))


# ---------------------------------------------------------------- 유사품 판정
def test_rule_match_same_client_most_recent_only(con):
    add_quote(con, qno(d(30)), d(30), items=(("시린더호닝", "Ø50 +0.0~+0.05 / 300", 5, 120000, ""),))
    add_quote(con, qno(d(5), 2), d(5), items=(("시린더호닝", "Ø50.1 +0.0~+0.05 / 300", 2, 130000, "5개인 경우"),))
    add_quote(con, qno(d(1), 3), d(1), client="나다", reg=OTHER_REG,
              items=(("시린더호닝", "Ø50 +0.0~+0.05 / 300", 1, 99000, ""),))   # 더 최근이지만 다른 거래처
    ql, how = quote_price.find(con, job("Ø50+0.0~+0.05 / 300 / 1개"), use_ai=False)
    assert (ql.quote_no, ql.unit_price, how) == (qno(d(5), 2), 130000, "1차")
    assert quote_price.tag(ql) == f"[견적서 {qno(d(5), 2)} {d(5)} 130,000 적용 / 5개인 경우]"


def test_other_client_quote_never_used(con):
    add_quote(con, qno(d(1)), d(1), client="나다", reg=OTHER_REG)
    assert quote_price.find(con, job("Ø50+0.0~+0.05 / 300 / 1개"), use_ai=False) is None


def test_old_quote_excluded(con):
    add_quote(con, qno(d(200)), d(200))
    assert quote_price.find(con, job("Ø50+0.0~+0.05 / 300 / 1개"), use_ai=False) is None


class FakeAI:
    def __init__(self, answer):
        self.answer, self.calls, self.messages = answer, [], self

    def create(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=self.answer)], stop_reason="end_turn",
                               usage=SimpleNamespace(input_tokens=300, output_tokens=2))


def judge(tmp_path, answer):
    return quote_price.QuoteJudge(client=FakeAI(answer), log_path=tmp_path / "ai.jsonl", daily_limit=None)


def test_ai_match_second_stage_once_per_row(con, tmp_path):
    add_quote(con, qno(d(10)), d(10), items=(("TG125 케이스 호닝", "QL125", 1, 88000, ""),))
    j = judge(tmp_path, "1")
    inp = job("TG125 케이스 1개", q="QL125")
    ql, how = quote_price.find(con, inp, j)
    assert (ql.unit_price, how) == (88000, "2차")
    quote_price.find(con, inp, j)                                     # 같은 행 → 다시 안 부름
    assert len(j.client.calls) == 1
    kw = j.client.calls[0]
    assert kw["max_tokens"] <= 200 and kw["model"].startswith("claude-haiku")
    assert "TG125 케이스 호닝 | QL125" in kw["messages"][0]["content"]
    rec = json.loads((tmp_path / "ai.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert rec["source"] == "quote_match"


def test_ai_says_not_same(con, tmp_path):
    add_quote(con, qno(d(10)), d(10), items=(("다른 물건", "", 1, 88000, ""),))
    assert quote_price.find(con, job("TG125 케이스 1개"), judge(tmp_path, "0")) is None


# ---------------------------------------------------------------- 우선순위 ①②③④ (pricer)
class StubAi:
    calls = 0

    def quote(self, inp, index, cutoff, hint="", tag="", max_conf=None, **kw):
        StubAi.calls += 1
        from pricer_job import Quote
        return Quote("AI-유사품", 61000, "mid", "근거")

    def quote_multi(self, inp, segs, qs_, index, cutoff, tag=""):
        StubAi.calls += 1
        from pricer_job import Quote
        return [Quote("AI-유사품", 61000, "high", "근거") for q in qs_ if q.method == "미결"]


def mk(con, tmp_path, answer="0"):
    p = pricer.Pricer({}, con)
    p._ai = StubAi()
    p._quote_judge = judge(tmp_path, answer)
    StubAi.calls = 0
    return p


CUT = TODAY + timedelta(days=1)
E = "Ø50+0.0~+0.05 / 300 / 1개"


def test_priority_1_human_price_in_d_wins(con, tmp_path):
    add_quote(con, qno(d(5)), d(5))
    price, basis, st, method, _ = mk(con, tmp_path).quote_job_row(job(E, d_msg="8"), LineIndex.build([]), CUT)
    assert (price, method) == (80000, "사전단가") and "견적서" not in basis


def test_priority_2_same_item_history_wins(con, tmp_path):
    add_quote(con, qno(d(5)), d(5))
    hist = [DbLine(1, TODAY - timedelta(days=20), "가사", REG, "시린더호닝", "", 1, 45000, 45000, 50.0, 300.0, 0.0, 0.05)]
    price, basis, st, method, _ = mk(con, tmp_path).quote_job_row(job(E), LineIndex.build(hist), CUT)
    assert (price, method) == (45000, "동일품") and "견적서" not in basis


def test_priority_3_quote_with_remark(con, tmp_path):
    add_quote(con, qno(d(5)), d(5), items=(("시린더호닝", "Ø50 +0.0~+0.05 / 300", 5, 130000, "5개인 경우"),))
    p = mk(con, tmp_path)
    price, basis, st, method, conf = p.quote_job_row(job(E), LineIndex.build([]), CUT)
    assert (price, st, method, conf) == (130000, pricer.ST_QUOTED, "견적서", "high")
    assert basis.startswith(f"[견적서 {qno(d(5))} {d(5)} 130,000 적용 / 5개인 경우] 견적서 | 1차")
    assert StubAi.calls == 0 and p._quote_judge.client.calls == []


def test_priority_3_ai_match_is_check_status(con, tmp_path):
    add_quote(con, qno(d(5)), d(5), items=(("TG125 케이스 호닝", "QL125", 1, 88000, ""),))
    price, basis, st, method, conf = mk(con, tmp_path, "1").quote_job_row(job("TG125 케이스 1개"), LineIndex.build([]),
                                                                          CUT)
    assert (price, st, conf) == (88000, pricer.ST_CHECK, "mid")
    assert basis.startswith(f"[가견적-mid] [견적서 {qno(d(5))} {d(5)} 88,000 적용] 견적서 | 2차")


def test_priority_4_logic_when_no_quote(con, tmp_path):
    add_quote(con, qno(d(5)), d(5), client="나다", reg=OTHER_REG)      # 다른 거래처 견적뿐
    price, basis, st, method, _ = mk(con, tmp_path).quote_job_row(job(E), LineIndex.build([]), CUT)
    assert (price, method) == (61000, "AI-유사품") and StubAi.calls == 1


def test_multi_item_uses_rule_match_only(con, tmp_path):
    add_quote(con, qno(d(5)), d(5), items=(("시린더호닝", "Ø35", 1, 40000, ""),))
    p = mk(con, tmp_path)
    price, basis, *_ = p.quote_job_row(job("Ø35 / 1개 + Ø40 / 1개"), LineIndex.build([]), CUT)
    assert price == "40000/61000" and "[견적서" in basis
    assert p._quote_judge.client.calls == []


# ---------------------------------------------------------------- 캐시 다시 읽기 (행 미룸)·30분 제한
class Lock:
    def __init__(self, ok=True):
        self.ok, self.released = ok, 0

    def try_acquire(self):
        return self.ok

    def release(self):
        self.released += 1


def mk_sync(con, clock, runs, lock_ok=True, enabled=True):
    def runner(targets):
        runs.append(targets)
        if targets is None:
            qs.mark_read(con, [qs.ALL_KEY])
        for t in targets or []:
            qs.mark_read(con, [t])
        return 0, ["견적서 0건 읽음"]
    return qs.QuoteSync(con, enabled=enabled, runner=runner, lock_factory=lambda: Lock(lock_ok),
                        clock=lambda: clock[0], headless=False)


def test_row_deferred_then_quoted_after_client_sync(con, tmp_path):
    clock, runs = [0.0], []
    sync = mk_sync(con, clock, runs)
    qs.mark_read(con, [qs.ALL_KEY], now="2000-01-01T00:00:00")   # 오늘 전체 안 읽음 → 하루 1회 대상이지만 먼저 거래처 요청
    p = mk(con, tmp_path)
    p.quote_sync = sync
    with pytest.raises(pricer.QuoteDeferred):
        p.quote_job_row(job(E), LineIndex.build([]), CUT)
    assert sync.pending == {REG: "가사"} and StubAi.calls == 0
    assert sync.maybe_run() == "ok" and runs == [None]            # 오늘 전체를 안 읽었으면 전체 1회 (그 거래처 포함)
    add_quote(con, qno(d(0)), d(0))                                # 오늘 쓴 견적서가 들어옴
    price, basis, *_ = p.quote_job_row(job(E), LineIndex.build([]), CUT)
    assert price == 130000 and basis.startswith("[견적서")


def test_no_defer_when_cache_today_or_tried(con, tmp_path):
    clock, runs = [0.0], []
    sync = mk_sync(con, clock, runs)
    qs.mark_read(con, [qs.ALL_KEY])                                 # 오늘 읽음
    p = mk(con, tmp_path)
    p.quote_sync = sync
    price, *_ = p.quote_job_row(job(E), LineIndex.build([]), CUT)  # 미루지 않고 ④
    assert price == 61000 and sync.pending == {}


def test_thirty_minute_limit_and_once_per_client_per_two_hours(con):
    clock, runs = [0.0], []
    sync = mk_sync(con, clock, runs)
    sync.full_tried = TODAY                               # 오늘 전체는 시도함(실패) → 거래처만
    assert sync.want("가사", REG) and sync.maybe_run() == "ok" and runs == [["가사"]]
    con.execute("DELETE FROM quote_reads WHERE key=?", (REG,))
    clock[0] = 60
    assert not sync.want("가사", REG)                    # 2시간 안에 이미 시도한 거래처
    assert not sync.want("나다", OTHER_REG)              # 30분 안 → 미루지 않음 (④로)
    clock[0] = 31 * 60
    assert sync.want("나다", OTHER_REG) and sync.maybe_run() == "ok" and runs[-1] == ["나다"]


def test_client_reread_when_cache_older_than_two_hours(con):
    clock, runs = [0.0], []
    sync = mk_sync(con, clock, runs)
    sync.full_tried = TODAY
    wall = [datetime(2026, 12, 14, 9, 0, 0)]
    sync.now = lambda: wall[0]
    qs.mark_read(con, [qs.ALL_KEY], now="2026-12-14T06:00:00")    # 오늘 06:00 전체 읽음 → 3시간 지남
    assert sync.want("가사", REG) and sync.maybe_run() == "ok" and runs == [["가사"]]
    qs.mark_read(con, [REG, "가사"], now="2026-12-14T09:00:00")   # 러너가 실제 시각으로 적은 것을 고정
    clock[0], wall[0] = 31 * 60, datetime(2026, 12, 14, 10, 0, 0)
    assert not sync.want("가사", REG)                             # 그 거래처 캐시 1시간 → 그대로 ③/④
    clock[0], wall[0] = 2 * 3600 + 60, datetime(2026, 12, 14, 11, 1, 0)
    assert sync.want("가사", REG)                                 # 2시간 넘음 → 다시 읽기
    assert sync.maybe_run() == "ok" and runs[-1] == ["가사"]


def test_failed_client_read_retried_after_two_hours_not_thirty_minutes(con):
    clock, runs = [0.0], []
    sync = qs.QuoteSync(con, runner=lambda t: (runs.append(t), (1, ["실패"]))[1], lock_factory=lambda: Lock(),
                        clock=lambda: clock[0], headless=False)
    sync.full_tried = TODAY
    assert sync.want("가사", REG) and sync.maybe_run() == "fail"   # 캐시 없음 → 시도, 실패
    clock[0] = 31 * 60
    assert not sync.want("가사", REG)                             # 30분 지나도 같은 거래처는 2시간 안 → 미루지 않음
    clock[0] = 2 * 3600
    assert sync.want("가사", REG)


def test_daily_full_once_and_busy_lock(con):
    clock, runs = [0.0], []
    busy = mk_sync(con, clock, runs, lock_ok=False)
    assert busy.maybe_run() == "busy" and runs == []
    sync = mk_sync(con, clock, runs)
    assert sync.maybe_run() == "ok" and runs == [None]
    clock[0] = 99 * 60
    assert sync.maybe_run() == "none"                      # 오늘 전체 읽음 → 다시 안 함


def test_disabled_does_nothing(con, tmp_path):
    clock, runs = [0.0], []
    sync = mk_sync(con, clock, runs, enabled=False)
    assert not sync.want("가사", REG) and sync.maybe_run() == "off" and runs == []


def test_failed_daily_sync_not_retried_today(con):
    sync = qs.QuoteSync(con, runner=lambda t: (1, ["실패"]), lock_factory=lambda: Lock(), clock=lambda: 0.0,
                        headless=False)
    assert sync.maybe_run() == "fail" and not sync.daily_due()
    assert not qs.read_today(con)                          # 실패는 '오늘 읽음'이 아님 → 거래처만 다시 읽기는 가능


# ---------------------------------------------------------------- CLI (가짜 web — 실제 경리나라 안 엶)
class FakeWeb:
    result = None
    calls: list = []

    def __init__(self, *a, **k):
        pass

    def open(self):
        from gyeongri.web import StepResult
        return StepResult(True, "ok")

    ensure_logged_in = open

    def read_quote_list(self, start, end, log_dir):
        FakeWeb.calls.append((start, end, log_dir))
        return FakeWeb.result

    def detach(self):
        pass


@pytest.fixture
def cli_env(con, tmp_path, monkeypatch):
    from gyeongri import cli, web
    monkeypatch.setattr(web, "GyeongriWeb", FakeWeb)
    monkeypatch.setattr(web, "headless_session", lambda *a, **k: False)
    monkeypatch.setattr(cli, "_db", lambda: con)
    monkeypatch.setattr(cli, "_cfg", lambda: {"gyeongri": {"quote_list": {}}})
    monkeypatch.setattr(qs, "LOG_DIR", tmp_path)
    FakeWeb.calls = []
    return cli


def fake_result(rows):
    return {"rows": rows, "responses": [], "dump": "web_quote_list_x.txt", "api": "quote_list_api_x.json",
            "period": "기간 ok", "period_ok": True, "frame": None}


def test_cli_dry_run_does_not_touch_db(cli_env, con, capsys):
    FakeWeb.result = fake_result([dict(LIST_ROW, ESTM_NO=qno(d(1)), ESTM_DATE=d(1))])
    assert cli_env.cmd_quotes_sync(dry_run=True) == 0
    out = capsys.readouterr().out
    assert "(dry-run, DB 안 바꿈)" in out and "품목(품목·규격·수량·단가·비고)은 목록 응답에 없음" in out
    assert con.execute("SELECT COUNT(*) FROM quotes").fetchone()[0] == 0
    assert FakeWeb.calls[0][0] == qs.since_of()


def test_cli_unknown_structure_stops_without_db(cli_env, con, capsys):
    FakeWeb.result = fake_result([{"FOO": "bar"}])
    assert cli_env.cmd_quotes_sync() == 1
    assert "못 찾음" in capsys.readouterr().out
    assert con.execute("SELECT COUNT(*) FROM quotes").fetchone()[0] == 0


def test_cli_find_table(cli_env, con, capsys):
    add_quote(con, qno(d(3)), d(3), items=(("시린더호닝", "Ø50", 5, 130000, "5개인 경우"),))
    assert cli_env.cmd_quotes_find("가사") == 0
    out = capsys.readouterr().out
    assert "130,000" in out and "5개인 경우" in out and "1줄" in out


def test_lock_owner_only_for_sync():
    import argparse

    import agent
    ns = argparse.Namespace(command="gyeongri", gyeongri_cmd="quotes", quotes_cmd="sync")
    assert agent.gyeongri_lock_owner(ns) == "cli gyeongri quotes sync"
    assert agent.gyeongri_lock_owner(argparse.Namespace(command="gyeongri", gyeongri_cmd="quotes",
                                                        quotes_cmd="find")) is None


# ---------------------------------------------------------------- 상세 찾기 (quotes capture)
DETAIL_JSON = {"COMMON_HEAD": {"ERROR": False}, "TRSC_DTL": [
    {"ITEM_NM": "주물 연마량 0.5 / 개당 키자리×2 (키 200파이 맞게 제작하여 막고 작업)", "STND": "Ø200 +0.05~+0.15 / 385L",
     "QTY": "1", "UNIT_PRC": "130000", "RMRK": "5개인 경우"}]}
DETAIL_HTML = """<div class="pop"><table><tr><th>견적일</th><td><input type="text" value="2026-12-14"></td></tr></table>
<table class="grid"><thead><tr><th><input type="checkbox"></th><th>품목명</th><th>규격</th><th>수량</th><th>단가</th>
<th>공급가액</th><th>비고</th></tr></thead><tbody>
<tr><td><input type="checkbox"></td><td><input type="text" value="주물 연마량 0.5 / 개당 키자리×2"></td>
<td><input value="Ø200 +0.05~+0.15 / 385L"></td><td><input value="1"></td><td><input value="130,000"></td>
<td>130,000</td><td><textarea>5개인 경우</textarea></td></tr>
<tr><td><input type="checkbox"></td><td><input value=""></td><td></td><td></td><td></td><td></td><td></td></tr>
<tr><td></td><td>합계</td><td></td><td></td><td></td><td>130,000</td><td></td></tr></tbody></table></div>"""
DETAIL_POST = "_JSON_=%257B%2522TRANS_STAT_SEQ%2522%253A%2522202612141254410310013069%2522%252C%2522BILL_SET%2522%253A%252217%2522%257D"


def test_items_from_html_inputs_and_skip_rows():
    its = qs.items_from_html(DETAIL_HTML)
    assert its == [{"item": "주물 연마량 0.5 / 개당 키자리×2", "spec": "Ø200 +0.05~+0.15 / 385L", "qty": 1.0,
                    "unit_price": 130000, "remark": "5개인 경우"}]      # 빈 줄·합계 줄 제외, 입력 칸 값으로 읽음


def test_items_from_text_json_or_html():
    assert qs.items_from_text(json.dumps(DETAIL_JSON, ensure_ascii=False))[0]["remark"] == "5개인 경우"
    assert qs.items_from_text(DETAIL_HTML)[0]["unit_price"] == 130000
    assert qs.items_from_text("") == [] and qs.items_from_text("<p>없음</p>") == []


def test_post_query_and_template():
    q = qs.post_query(DETAIL_POST)
    assert q == {"TRANS_STAT_SEQ": "202612141254410310013069", "BILL_SET": "17"}
    tmpl, row = qs.query_template(q, [dict(API_ROW, TRANS_STAT_SEQ="202612010000000000000001"), API_ROW])
    assert tmpl == {"TRANS_STAT_SEQ": "{TRANS_STAT_SEQ}", "BILL_SET": "17"}   # 짧은 고정값은 그대로
    assert row is API_ROW
    raw = dict(API_ROW)
    assert {k: v.format(**raw) for k, v in tmpl.items()}["TRANS_STAT_SEQ"] == API_ROW["TRANS_STAT_SEQ"]


def _list_resp():
    return {"url": "https://ai.serp.co.kr/trgm_0000_01_r001.jct", "post": "_JSON_=%257B%257D",
            "body": json.dumps({"LIST": [API_ROW]}, ensure_ascii=False)}


def test_analyze_capture_json_api_prefers_marker():
    other = {"url": "https://ai.serp.co.kr/item_0001_01_r001.jct", "post": "",
             "body": json.dumps({"L": [{"ITEM_NM": "a", "UNIT_PRC": 1}, {"ITEM_NM": "b", "UNIT_PRC": 2}]})}
    det = {"url": "https://ai.serp.co.kr/trgm_0004_01_r002.jct?x=1", "post": DETAIL_POST,
           "body": json.dumps(DETAIL_JSON, ensure_ascii=False)}
    an = qs.analyze_capture([_list_resp(), other, det, {"url": "a.js", "body": "x"}, {"url": "e", "error": "E"}])
    assert an["kind"] == "api" and an["api"] == "trgm_0004_01_r002.jct" and an["has_marker"]
    assert an["detail_query"] == {"TRANS_STAT_SEQ": "{TRANS_STAT_SEQ}", "BILL_SET": "17"}
    assert an["matched_row"] == "20261214-D001" and not an["note"]
    it = an["items"][0]
    assert (it["spec"], it["qty"], it["unit_price"], it["remark"]) == ("Ø200 +0.05~+0.15 / 385L", 1.0, 130000, "5개인 경우")
    assert [c["api"] for c in an["candidates"]] == ["trgm_0004_01_r002.jct", "item_0001_01_r001.jct"]


def test_analyze_capture_html_response_screen_and_none():
    det = {"url": "https://ai.serp.co.kr/trgm_p004_01.act", "post": DETAIL_POST, "body": DETAIL_HTML}
    an = qs.analyze_capture([_list_resp(), det])
    assert an["kind"] == "html_api" and an["api"] == "trgm_p004_01.act" and an["has_marker"]
    tables = qs.html_tables(DETAIL_HTML)
    an = qs.analyze_capture([_list_resp()], dom_tables=tables)
    assert an["kind"] == "screen" and an["has_marker"] and an["items"][0]["unit_price"] == 130000
    an = qs.analyze_capture([_list_resp()], dom_tables=[[["견적일", "2026-12-14"]]])
    assert an["kind"] == "none" and an["items"] == []


def test_analyze_capture_without_marker_warns():
    body = dict(DETAIL_JSON, TRSC_DTL=[dict(DETAIL_JSON["TRSC_DTL"][0], RMRK="")])
    an = qs.analyze_capture([{"url": "x/d_r001.jct", "post": "", "body": json.dumps(body, ensure_ascii=False)}])
    assert an["kind"] == "api" and not an["has_marker"] and "5개인 경우" in an["note"]


class CaptureWeb(FakeWeb):
    result = None
    waited: list = []

    def capture_quote_detail(self, log_dir, wait_done, timeout_s=300):
        CaptureWeb.waited.append((wait_done(), timeout_s))
        return CaptureWeb.result

    def __getattr__(self, name):     # 메뉴·기간 말고 누르는 동작(클릭·저장·인쇄…)은 명령이 부르지 않아야 함
        raise AssertionError(f"capture 가 {name} 를 부름")


def test_cli_capture_reports_api_and_yaml(cli_env, monkeypatch, capsys):
    from gyeongri import web
    monkeypatch.setattr(web, "GyeongriWeb", CaptureWeb)
    CaptureWeb.waited = []
    CaptureWeb.result = {"responses": [_list_resp(), {"url": "https://ai.serp.co.kr/trgm_0004_01_r002.jct",
                                                      "post": DETAIL_POST, "body": json.dumps(DETAIL_JSON)}],
                         "tables": [], "list_rows": [], "api": "quote_detail_api_x.json",
                         "dump": "web_quote_detail_x.txt", "timed_out": False, "period": "기간 ok"}
    assert cli_env.cmd_quotes_capture(timeout_s=7, wait_done=lambda: True) == 0
    out = capsys.readouterr().out
    assert CaptureWeb.waited == [(True, 7)]
    assert "quote_detail_api_x.json" in out and "web_quote_detail_x.txt" in out
    assert "팝업 요청 trgm_0004_01_r002.jct" in out and '"TRANS_STAT_SEQ": "{TRANS_STAT_SEQ}"' in out
    assert "detail_api:" not in out
    assert "주물 연마량 0.5 / 개당 키자리×2 (키 200파이 맞게 제작하여 막고 작업) / Ø200 +0.05~+0.15 / 385L / 1 / 130,000 / 5개인 경우" in out
    assert "'5개인 경우' 있음" in out


def test_cli_capture_nothing_found_exit_1(cli_env, monkeypatch, capsys):
    from gyeongri import web
    monkeypatch.setattr(web, "GyeongriWeb", CaptureWeb)
    CaptureWeb.result = {"responses": [_list_resp()], "tables": [], "list_rows": [], "api": "a.json",
                         "dump": "d.txt", "timed_out": True, "period": "기간 ok"}
    assert cli_env.cmd_quotes_capture(wait_done=lambda: False) == 1
    out = capsys.readouterr().out
    assert "시간 초과" in out and "못 찾음" in out


def test_lock_owner_capture():
    import argparse

    import agent
    ns = argparse.Namespace(command="gyeongri", gyeongri_cmd="quotes", quotes_cmd="capture")
    assert agent.gyeongri_lock_owner(ns) == "cli gyeongri quotes capture"


# ---------------------------------------------------------------- 상세: 견적서 조회 팝업 (trgm_srch_etc.jsp)
# 2026-12-14 캡처 화면 구조 그대로 (세션 값은 뺌): 수량 칸 안에 숨은 div(item_qunt·unit) 가 같은 숫자를 또 가짐
SRCH_ETC_HTML = """<html><body><form name="form1" method="post">
<input type="hidden" name="tranSeq" value="202612141254410310013069"/></form>
<div class="tbl_trans2"><table class="t_center">
<colgroup><col style="width:40px"><col><col style="width:9%;display:none;"></colgroup>
<tr><td class="th">순번</td><td class="th">품목</td><td class="th">규격</td>
<td class="th" style="display:none;"><div>창고</div></td><td class="th">수량</td><td class="th">단가</td>
<td class="th">공급가액</td><td class="th">세액</td><td class="th">비고</td></tr>
<tr name="itemTr" seqNo="0001"><td>1</td>
<td class="t_left">주물 연마량 0.5 / 개당 키자리×2 (키 200파이 맞게 제작하여 막고 작업)</td>
<td class="t_right">Ø200 +0.05~+0.15 / 385L</td>
<td style="display:none;"><div class="t_right">창고A</div><input type="hidden" name="STRG_PLCE_CD" value=""></td>
<td class="t_right">1
  <div class="item_qunt" style="display:none;">1</div>
  <div class="unit" style="display:none;">EA</div>
</td>
<td class="t_right"><div class="fontResize">130,000</div></td>
<td class="t_right"><div class="fontResize">130,000</div></td>
<td class="t_right"><div class="fontResize">13,000</div></td>
<td class="t_left br">5개인 경우</td></tr>
<tr name="itemTr" seqNo="0002"><td>2</td><td>슬리브 호닝</td><td>Ø80</td><td style="display:none;"></td>
<td class="t_right">12<div class="item_qunt" style="display:none;">12</div><div class="unit" style="display:none;">개</div></td>
<td><div>8,500</div></td><td><div>102,000</div></td><td><div>10,200</div></td><td></td></tr>
<tr><td>합계</td><td></td><td>232,000</td><td>23,200</td><td></td></tr>
</table></div></body></html>"""

SRCH_ETC_POST = ("userOption=%257B%2522TRSC_SETUP_44%2522%253A%2522Y%2522" + "%2522" * 80 + "%257D"
                 "&tranSeq=202612141254410310013069&bsnnNo=9999999999"
                 "&sessionData=%257B%2522USER_DV%2522%253A%2522A%2522" + "%2522" * 80 + "%257D&taxgb=17")


def test_html_qty_reads_visible_cell_only():
    its = qs.items_from_html(SRCH_ETC_HTML)
    assert [(i["item"][:6], i["spec"], i["qty"], i["unit_price"], i["remark"]) for i in its] == [
        ("주물 연마량", "Ø200 +0.05~+0.15 / 385L", 1.0, 130000, "5개인 경우"),   # '1 1' → 11 이던 것
        ("슬리브 호닝", "Ø80", 12.0, 8500, "")]


def test_html_hidden_cell_keeps_column_position():
    t = qs.html_tables(SRCH_ETC_HTML)[0]
    assert t[0][3] == "" and t[0][4] == "수량"       # 숨은 '창고' 머리 칸도 자리는 유지
    assert t[1][3] == "" and t[1][4] == "1"


def test_cell_num_first_token_only():
    assert qs._cell_num("1 1") == "1" and qs._cell_num("130,000 원") == "130,000" and qs._cell_num("") == ""
    rows = [["품목", "수량", "단가"], ["a", "3 EA", "1,000 2,000"]]
    assert qs.items_from_table(rows)[0]["qty"] == 3.0 and qs.items_from_table(rows)[0]["unit_price"] == 1000


def test_post_query_form_hides_long_session_values():
    q = qs.post_query(SRCH_ETC_POST)
    assert q == {"userOption": "@page", "tranSeq": "202612141254410310013069", "bsnnNo": "9999999999",
                 "sessionData": "@page", "taxgb": "17"}
    tmpl, row = qs.query_template(q, [API_ROW])
    assert tmpl == {"userOption": "@page", "tranSeq": "{TRANS_STAT_SEQ}", "bsnnNo": "{SELR_CORP_NO}",
                    "sessionData": "@page", "taxgb": "17"}


def test_analyze_capture_srch_etc_path_and_query():
    det = {"url": "https://ai.serp.co.kr/tcmc/jsp/trgm_srch_etc.jsp?t=1797241810339", "type": "document",
           "post": SRCH_ETC_POST, "body": SRCH_ETC_HTML}
    an = qs.analyze_capture([_list_resp(), det])
    assert an["kind"] == "html_api" and an["api"] == "tcmc/jsp/trgm_srch_etc.jsp" and an["has_marker"]
    assert an["detail_query"]["tranSeq"] == "{TRANS_STAT_SEQ}" and an["detail_query"]["sessionData"] == "@page"
    assert an["items"][0]["qty"] == 1.0


# ---------------------------------------------------------------- 상세: 보기 팝업을 열어 읽고 닫기 (폼 POST 직접 X)
LIST_URL = "https://ai.serp.co.kr/trgm_m004_01.act#none"
POPUP_URL = "https://ai.serp.co.kr/tcmc/jsp/trgm_srch_etc.jsp?t="


def _web_cls():
    from gyeongri.web import GyeongriWeb
    return GyeongriWeb


class FakeEl:
    def __init__(self, app, row, info):
        self.app, self.row, self.info = app, row, info

    def count(self):
        return 1 if self.info else 0

    @property
    def first(self):
        return self

    def evaluate(self, js, arg=None):
        return dict(self.info)

    def scroll_into_view_if_needed(self, timeout=0):
        pass

    def click(self, timeout=0):
        self.app.clicks.append((self.row["TRANS_STAT_SEQ"], self.info["text"]))
        self.app.open_popup(self.row)


class FakeRows:
    def __init__(self, app):
        self.app = app

    def nth(self, i):
        app, row = self.app, self.app.rows[i]
        return SimpleNamespace(locator=lambda sel: FakeEl(app, row, app.click_info(row, sel)))


class FakePopupFrame:
    def __init__(self, url, text, html):
        self.url, self.text, self.html = url, text, html

    def wait_for_load_state(self, *a, **k):
        pass

    def evaluate(self, js, arg=None):
        return self.text

    def content(self):
        return self.html


class FakePage:
    def __init__(self, app, frames):
        self.app, self.frames = app, frames
        self.main_frame = frames[0]

    def close(self):
        self.app.closed.append(self.frames[0].url)
        self.app.context.pages.remove(self)

    def wait_for_url(self, pred, timeout=0):
        self.app.waited_url.append(self.main_frame.url)
        if self.main_frame.url == "about:blank":      # 빈 창 → 폼 POST 로 trgm_srch_etc.jsp
            self.main_frame.url = self.app.later_url
        if not pred(self.main_frame.url):
            raise TimeoutError("url")


class FakeContext:
    """playwright context 흉내: pages + expect_page (안에서 새 창이 생기면 그 창, 아니면 시간 초과)."""

    def __init__(self, pages):
        self.pages = pages

    def expect_page(self, timeout=0):
        ctx = self

        class _CM:
            def __enter__(self):
                self.n = len(ctx.pages)
                return self

            def __exit__(self, et, ev, tb):
                if et is not None:
                    return False
                if len(ctx.pages) <= self.n:
                    raise TimeoutError("expect_page")
                self.value = ctx.pages[-1]
                return False
        return _CM()


class FakeListFrame:
    url = LIST_URL

    def __init__(self, app):
        self.app = app

    def locator(self, sel):
        assert sel == "tr#dataOneRow", sel
        return FakeRows(self.app)

    def evaluate(self, js, arg=None):
        W = _web_cls()
        if js == W._JS_ROW_INDEX:
            _, _, key, val = arg
            return next((i for i, r in enumerate(self.app.rows) if str(r[key]).strip() == val), -1)
        if js == W._JS_HAS_FN:
            return arg in self.app.funcs
        if js == W._JS_CALL_FN:
            fn, args = arg
            if fn not in self.app.funcs:
                return "nofn"
            self.app.fn_calls.append((fn, args))
            self.app.open_popup(next(r for r in self.app.rows if r["TRANS_STAT_SEQ"].strip() == args[0]), via="fn")
            return "ok"
        if js == W._JS_OPEN_HOOK:
            return True
        if js == W._JS_OPEN_CALLS:
            return self.app.calls
        raise AssertionError("모르는 JS")


class FakeApp:
    """경리나라 견적서 목록 + 보기 팝업(새 창) 흉내 — 누른 것·부른 함수·닫은 창 기록."""

    def __init__(self, rows, funcs=(), popup_no=None, html=None, opens=True, blank_first=False, block_fn=False):
        self.rows, self.funcs, self.popup_no, self.opens = rows, set(funcs), popup_no, opens
        self.blank_first, self.block_fn = blank_first, block_fn
        self.html = html or SRCH_ETC_HTML
        self.clicks, self.fn_calls, self.closed, self.calls, self.waited_url = [], [], [], [], []
        self.n = 0
        self.later_url = ""
        self.via = "click"
        self.fr = FakeListFrame(self)
        self.main = FakePage(self, [SimpleNamespace(url="https://ai.serp.co.kr/wserp_0001_01.act"), self.fr])
        self.context = FakeContext([self.main])
        self.cells = {"text": "태영크랑크", "cls": "ellipsis popupcall link", "id": "", "tag": "SPAN", "type": ""}

    def click_info(self, row, sel):
        assert sel == ".popupcall", sel
        return self.cells

    def open_popup(self, row, via="click"):
        if not self.opens:
            return
        blocked = self.block_fn and via == "fn"
        self.calls = self.calls + [{"kind": "window.open", "url": "", "name": "trgm_srch_etc", "blocked": blocked,
                       "stack": "Error\n    at window.open (<anonymous>:9:13)\n    at fnTrgmView (trgm_m004_01.js:120:5)\n"
                                "    at HTMLSpanElement.<anonymous> (trgm_m004_01.js:88:9)\n    at HTMLSpanElement.dispatch (jquery.js:5:1)"}]
        if blocked:
            return
        self.n += 1
        no = self.popup_no or row["INVOICE_NO"].strip()
        url = POPUP_URL + str(self.n)
        if self.blank_first:
            self.later_url, url = url, "about:blank"
        self.context.pages.append(FakePage(self, [FakePopupFrame(url, f"견적서 수정 삭제 NO.{no} 견 적 서", self.html)]))

    def web(self):
        W = _web_cls()
        w = W(cfg={"main_url": "x", "login_url": "x", "menu": {}, "pace": [0, 0],
                   "list": {"row": "tr#dataOneRow", "row_data": "tr#dataOneRow input#data"}, "quote_list": {}})
        w.context, w.page = self.context, self.main
        return w


DROWS = [{"INVOICE_NO": "20261214-D001 ", "TRANS_STAT_SEQ": "111"},
         {"INVOICE_NO": "20261214-D002 ", "TRANS_STAT_SEQ": "222"}]


def test_detail_click_reads_popup_and_closes():
    app = FakeApp(DROWS)
    r = app.web().read_quote_detail(app.fr, "20261214-D002", DROWS[1], {"page": "trgm_srch_etc"}, timeout_s=1)
    assert r["ok"] and r["how"] == "click" and r["closed"] == "창 닫음"
    assert app.clicks == [("222", "태영크랑크")]                      # 그 줄의 공급받는자상호만 누름
    assert app.context.pages == [app.main] and app.closed == [POPUP_URL + "1"]
    its = qs.items_from_text(r["html"])
    assert [(i["qty"], i["unit_price"], i["remark"]) for i in its] == [(1.0, 130000, "5개인 경우"), (12.0, 8500, "")]
    assert [c["fn"] for c in qs.opener_candidates(None, r["calls"])] == ["fnTrgmView"]


def test_detail_fn_call_uses_tran_seq_no_click():
    app = FakeApp(DROWS, funcs={"fnTrgmView"})
    r = app.web().read_quote_detail(app.fr, "20261214-D001", DROWS[0],
                                    {"fn": "fnTrgmView", "args": ["{TRANS_STAT_SEQ}"]}, timeout_s=1)
    assert r["ok"] and r["how"] == "fn" and app.fn_calls == [("fnTrgmView", ["111"])] and app.clicks == []
    assert app.context.pages == [app.main]


def test_detail_missing_fn_falls_back_to_click():
    app = FakeApp(DROWS)
    r = app.web().read_quote_detail(app.fr, "20261214-D001", DROWS[0], {"fn": "noSuchFn"}, timeout_s=1)
    assert r["ok"] and r["how"] == "click" and "noSuchFn 없음" in r["note"] and app.clicks == [("111", "태영크랑크")]


def test_detail_wrong_quote_in_popup_not_read_but_closed():
    app = FakeApp(DROWS, popup_no="20261214-D009")
    r = app.web().read_quote_detail(app.fr, "20261214-D001", DROWS[0], {}, timeout_s=1)
    assert not r["ok"] and r["html"] == "" and "견적번호 20261214-D001 없음" in r["note"]
    assert app.context.pages == [app.main]                          # 그래도 닫음


def test_detail_never_clicks_action_buttons():
    for info in ({"text": "수정", "cls": "btn_style1 mod"}, {"text": "삭 제", "cls": "x"}, {"text": "", "cls": "btn_style1 print"},
                 {"text": "x", "id": "btnDel"}, {"text": "견적서 등록", "cls": "btn_style1_b"}, {"text": "인쇄"}):
        app = FakeApp(DROWS)
        app.cells = dict(info, tag="A")
        r = app.web().read_quote_detail(app.fr, "20261214-D001", DROWS[0], {}, timeout_s=0.2)
        assert not r["ok"] and "안 누름" in r["note"] and app.clicks == [], info
    W = _web_cls()
    assert W.unsafe_click({"text": "태영크랑크", "cls": "ellipsis popupcall link", "tag": "SPAN"}) == ""
    assert W.unsafe_click({"text": "143,000", "cls": "tar popupcall link", "tag": "DIV"}) == ""


def test_detail_row_not_found_or_popup_not_opened():
    app = FakeApp(DROWS)
    r = app.web().read_quote_detail(app.fr, "20261214-D003", {"TRANS_STAT_SEQ": "333"}, {}, timeout_s=0.2)
    assert not r["ok"] and "333 줄 못 찾음" in r["note"] and app.clicks == []
    app = FakeApp(DROWS, opens=False)
    r = app.web().read_quote_detail(app.fr, "20261214-D001", DROWS[0], {}, timeout_s=0.3)
    assert not r["ok"] and "안 열림" in r["note"]


def test_detail_fn_popupcall_blank_window_then_post():
    """fn_PopupCall: window.open('') 빈 창이 먼저 뜨고 폼 POST 로 trgm_srch_etc.jsp — expect_page 로 잡고 주소 바뀔 때까지 기다림."""
    app = FakeApp(DROWS, funcs={"fn_PopupCall"}, blank_first=True)
    r = app.web().read_quote_detail(app.fr, "20261214-D002", DROWS[1],
                                    {"fn": "fn_PopupCall", "args": ["{TRANS_STAT_SEQ}"]}, timeout_s=1)
    assert r["ok"] and r["how"] == "fn" and app.fn_calls == [("fn_PopupCall", ["222"])] and app.clicks == []
    assert app.waited_url == ["about:blank"] and app.closed == [POPUP_URL + "1"] and app.context.pages == [app.main]


def test_detail_stale_popup_closed_first():
    """전에 남은 같은 이름(trgm_srch_etc) 창이 있으면 window.open 이 재사용해 새 창 이벤트가 안 옴 → 먼저 닫음."""
    app = FakeApp(DROWS, funcs={"fn_PopupCall"})
    old = FakePage(app, [FakePopupFrame(POPUP_URL + "old", "NO.20261214-D009", "")])
    app.context.pages.append(old)
    r = app.web().read_quote_detail(app.fr, "20261214-D001", DROWS[0], {"fn": "fn_PopupCall"}, timeout_s=1)
    assert r["ok"] and "남은 보기 팝업 1개 닫음" in r["note"]
    assert app.closed == [POPUP_URL + "old", POPUP_URL + "1"] and app.context.pages == [app.main]


def test_detail_fn_blocked_falls_back_to_click():
    app = FakeApp(DROWS, funcs={"fn_PopupCall"}, block_fn=True)
    r = app.web().read_quote_detail(app.fr, "20261214-D001", DROWS[0], {"fn": "fn_PopupCall"}, timeout_s=0.3)
    assert r["ok"] and r["how"] == "click" and "팝업 차단" in r["note"]
    assert app.fn_calls == [("fn_PopupCall", ["111"])] and app.clicks == [("111", "태영크랑크")]


def test_detail_no_popup_reason():
    app = FakeApp(DROWS, funcs={"fn_PopupCall"}, opens=False)
    r = app.web().read_quote_detail(app.fr, "20261214-D001", DROWS[0], {"fn": "fn_PopupCall"}, timeout_s=0.2)
    assert not r["ok"] and r["how"] == "fn" and "window.open 호출 없음" in r["note"] and app.clicks == []
    W = _web_cls()
    assert "팝업 차단" in W._why_no_popup([{"kind": "window.open", "blocked": True}], "click")
    assert "재사용" in W._why_no_popup([{"kind": "window.open", "name": "trgm_srch_etc", "blocked": False}], "click")


def test_wait_for_pumps_playwright_events():
    """wait_for 는 time.sleep 대신 page.wait_for_timeout 으로 쉼 — sync playwright 가 그 사이 새 창 이벤트를 받음."""
    W = _web_cls()
    w = W(cfg={"main_url": "x", "login_url": "x", "menu": {}, "pace": [0, 0], "list": {}})
    pumped = []
    pages = []

    class Pg:
        def wait_for_timeout(self, ms):
            pumped.append(ms)
            pages.append("popup")              # 이벤트 처리 중에만 새 창이 생김
    w.page = Pg()
    assert w.wait_for(lambda: pages, timeout=2, step=0.01) == ["popup"] and pumped == [10.0]


def test_opener_candidates_from_stack_and_handlers():
    scripts = {"functions": ["fnTrgmView", "getSQL", "uf_init"],
               "handlers": [{"tag": "SPAN", "cls": "ellipsis popupcall link", "text": "태영크랑크", "onclick": "",
                             "jq": [{"type": "click", "on": "TABLE#tbl", "selector": ".popupcall",
                                     "src": "function(e){ var d = $(this).closest('tr').find('#data').val(); "
                                            "getSQL('1', {}); fnTrgmView(JSON.parse(d).TRANS_STAT_SEQ); }"}]}]}
    calls = [{"kind": "form.submit", "action": "/tcmc/jsp/trgm_srch_etc.jsp",
              "stack": "Error\n at note (<anonymous>:3:1)\n at HTMLFormElement.submit (<anonymous>:12:3)\n"
                       " at fnTrgmView (https://ai.serp.co.kr/js/trgm.js:10:2)\n at HTMLSpanElement.<anonymous> (x:1:1)"}]
    got = qs.opener_candidates(scripts, calls)
    assert [c["fn"] for c in got] == ["fnTrgmView", "getSQL"] and got[0]["from"] == "stack"
    assert "trgm_srch_etc" in got[0]["note"]
    assert qs.opener_candidates({"functions": ["a"]}, []) == []      # 전역에 없는 이름은 후보 아님


def test_fill_tmpl():
    from gyeongri.web import _fill_tmpl
    assert _fill_tmpl("{TRANS_STAT_SEQ}", {"TRANS_STAT_SEQ": " 2026 "}) == "2026" and _fill_tmpl("17", {}) == "17"
    with pytest.raises(KeyError):
        _fill_tmpl("{NO_SUCH}", {})


class DetailWeb(FakeWeb):
    reads: list = []
    html = SRCH_ETC_HTML
    fail_on: set = set()

    def read_quote_detail(self, fr, no, raw, opt=None, timeout_s=15):
        DetailWeb.reads.append((no, raw["TRANS_STAT_SEQ"], dict(opt or {})))
        if no in DetailWeb.fail_on:
            return {"ok": False, "note": "15초 안에 상세 팝업(trgm_srch_etc) 안 열림", "calls": [], "closed": ""}
        return {"ok": True, "how": "click", "html": DetailWeb.html, "text": no, "note": "", "closed": "창 닫음",
                "calls": [{"kind": "window.open", "stack": "Error\n at window.open (a:1:1)\n at fnTrgmView (b:2:2)"}]}

    def __getattr__(self, name):     # 폼 POST·저장·인쇄 같은 다른 동작은 부르지 않아야 함
        raise AssertionError(f"sync 가 {name} 를 부름")


@pytest.fixture
def detail_env(cli_env, monkeypatch):
    from gyeongri import web
    monkeypatch.setattr(web, "GyeongriWeb", DetailWeb)
    qc = {k: v for k, v in _yaml_quote_cfg().items() if k in ("fields", "detail_open")}
    monkeypatch.setattr(cli_env, "_cfg", lambda: {"gyeongri": {"quote_list": qc}})
    sleeps: list = []
    monkeypatch.setattr(cli_env.time, "sleep", lambda s: sleeps.append(s))
    DetailWeb.reads, DetailWeb.html, DetailWeb.fail_on = [], SRCH_ETC_HTML, set()
    cli_env.sleeps = sleeps
    return cli_env


def _list_with(*rows):
    body = {"LIST": [dict(API_ROW, **r) for r in rows]}
    res = fake_result([])
    res["responses"] = [{"url": "https://ai.serp.co.kr/trgm_0000_01_r001.jct", "body": json.dumps(body, ensure_ascii=False)}]
    res["frame"] = SimpleNamespace(url="https://ai.serp.co.kr/trgm_0000_01.act")
    return res


def test_cli_sync_reads_detail_popup_for_new_quotes_only(detail_env, con, capsys):
    today = date.today().strftime("%Y%m%d")
    old_no, new_no, new2 = f"{today}-D001", f"{today}-D002", f"{today}-D003"
    qs.ensure_tables(con)
    con.execute("INSERT INTO quotes(quote_no, quote_date, client, reg_no, total, read_at, raw) VALUES(?,?,?,?,?,?,?)",
                (old_no, date.today().isoformat(), "가사", "", 1, "x", "{}"))
    con.execute("INSERT INTO quote_items(quote_no, seq, item, spec, qty, unit_price, remark) VALUES(?,?,?,?,?,?,?)",
                (old_no, 1, "기존 품목", "", 2, 500, ""))
    con.commit()
    FakeWeb.result = _list_with({"INVOICE_NO": old_no, "REGS_DATE": today, "TRANS_STAT_SEQ": "111"},
                                {"INVOICE_NO": new_no + " ", "REGS_DATE": today, "TRANS_STAT_SEQ": "222"},
                                {"INVOICE_NO": new2, "REGS_DATE": today, "TRANS_STAT_SEQ": "333"})
    assert detail_env.cmd_quotes_sync() == 0
    out = capsys.readouterr().out
    assert [(n, s) for n, s, _ in DetailWeb.reads] == [(new_no, "222"), (new2, "333")]   # 품목 있는 D001 은 안 엶
    assert DetailWeb.reads[0][2]["click"] == ".popupcall"
    assert detail_env.sleeps == [1.0]                                 # 견적서 사이 1초 (첫 건 앞엔 없음)
    assert "상세 읽음 2건 (줄 클릭) · 품목 이미 있어 건너뜀 1건" in out
    assert "함수 후보 (sheets.yaml quote_list.detail_open.fn): fnTrgmView" in out
    got = con.execute("SELECT quote_no, seq, item, qty, unit_price, remark FROM quote_items ORDER BY quote_no, seq").fetchall()
    assert got[0] == (old_no, 1, "기존 품목", 2, 500, "")
    assert [(g[0], g[1], g[3], g[4], g[5]) for g in got[1:3]] == [(new_no, 1, 1.0, 130000, "5개인 경우"),
                                                                (new_no, 2, 12.0, 8500, "")]


def test_cli_sync_detail_max_100_rest_next_time(detail_env, con, capsys):
    today = date.today().strftime("%Y%m%d")
    FakeWeb.result = _list_with(*[{"INVOICE_NO": f"{today}-D{i:03d}", "REGS_DATE": today, "TRANS_STAT_SEQ": str(i)}
                                  for i in range(1, 104)])
    assert detail_env.cmd_quotes_sync() == 0
    out = capsys.readouterr().out
    assert len(DetailWeb.reads) == 100 and len(detail_env.sleeps) == 99
    assert "상세 읽음 100건" in out and "다음 sync 로 미룸 3건" in out
    assert con.execute("SELECT COUNT(*) FROM quotes").fetchone()[0] == 103
    assert con.execute("SELECT COUNT(DISTINCT quote_no) FROM quote_items").fetchone()[0] == 100


def test_cli_sync_stops_details_when_first_popup_fails(detail_env, con, capsys):
    today = date.today().strftime("%Y%m%d")
    DetailWeb.fail_on = {f"{today}-D001"}
    FakeWeb.result = _list_with({"INVOICE_NO": f"{today}-D001", "REGS_DATE": today, "TRANS_STAT_SEQ": "1"},
                                {"INVOICE_NO": f"{today}-D002", "REGS_DATE": today, "TRANS_STAT_SEQ": "2"})
    assert detail_env.cmd_quotes_sync() == 0
    out = capsys.readouterr().out
    assert len(DetailWeb.reads) == 1 and "안 열림" in out and "상세 중단" in out and "quotes capture" in out
    assert con.execute("SELECT COUNT(*) FROM quotes").fetchone()[0] == 2           # 견적 줄은 저장
    assert con.execute("SELECT COUNT(*) FROM quote_items").fetchone()[0] == 0


def test_cli_sync_stops_details_when_first_has_no_table(detail_env, con, capsys):
    today = date.today().strftime("%Y%m%d")
    DetailWeb.html = "<html><body>세션 만료</body></html>"
    FakeWeb.result = _list_with({"INVOICE_NO": f"{today}-D001", "REGS_DATE": today, "TRANS_STAT_SEQ": "1"},
                                {"INVOICE_NO": f"{today}-D002", "REGS_DATE": today, "TRANS_STAT_SEQ": "2"})
    assert detail_env.cmd_quotes_sync() == 0
    out = capsys.readouterr().out
    assert len(DetailWeb.reads) == 1 and "품목 표 없음" in out and "상세 중단" in out
    assert con.execute("SELECT COUNT(*) FROM quote_items").fetchone()[0] == 0


def test_cli_sync_detail_disabled(detail_env, con, capsys, monkeypatch):
    today = date.today().strftime("%Y%m%d")
    monkeypatch.setattr(detail_env, "_cfg", lambda: {"gyeongri": {"quote_list": {"detail_open": {"enabled": False}}}})
    FakeWeb.result = _list_with({"INVOICE_NO": f"{today}-D001", "REGS_DATE": today, "TRANS_STAT_SEQ": "1"})
    assert detail_env.cmd_quotes_sync() == 0
    assert DetailWeb.reads == [] and "detail_open.enabled: false" in capsys.readouterr().out


def test_cli_capture_prints_scripts_and_opener(cli_env, monkeypatch, capsys):
    from gyeongri import web
    monkeypatch.setattr(web, "GyeongriWeb", CaptureWeb)
    CaptureWeb.waited = []
    CaptureWeb.result = {"responses": [_list_resp()], "tables": [], "list_rows": [], "api": "a.json", "dump": "d.txt",
                         "timed_out": False, "period": "기간 ok", "scripts": "quote_list_scripts_x.json",
                         "page_scripts": {"functions": ["fnTrgmView"], "handlers": []},
                         "open_calls": [{"kind": "window.open", "url": "", "stack": "Error\n at window.open (a)\n at fnTrgmView (b:1:1)"}]}
    cli_env.cmd_quotes_capture(wait_done=lambda: True)
    out = capsys.readouterr().out
    assert "quote_list_scripts_x.json" in out and "detail_open.fn" in out and "fnTrgmView   ← stack window.open" in out
