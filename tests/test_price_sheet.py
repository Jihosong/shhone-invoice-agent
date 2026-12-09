"""호닝파이프 단가표 구글 시트 읽기 (price_sheet.py) — 모의 reader."""
from decimal import Decimal
from pathlib import Path

import pytest

import price_sheet
from price_sheet import PriceTables, a1_range, tab_for_client
from pricer import quote_pipe

XLSX = Path(__file__).resolve().parent.parent / "data" / "price_table.xlsx"
SCFG = {"price_sheet_id": "X", "price_table": str(XLSX),
        "price_clients": dict(price_sheet.DEFAULT_CLIENTS), "price_default_tab": "삼화호닝"}

H1 = ["규격 (Spec)", "길이 (mm)", "단가 (Unit Price)", "가격인상 상수", "1M당 가격"]
H2 = ["규격 (Spec)", "길이 (mm)", "단가 (Unit Price)", "가격인상 상수", "", "1M당 가격"]
H3 = ["규격 (Spec)", "길이 (mm)", "소관 단가", "호닝 단가", "가격인상 상수", "", "1M당 호닝가격", "1M당 소관가격"]


def values(h1=H1, per_m=51700):
    return {
        "삼화호닝": [["삼화호닝 단가표"], h1, ["80x90", "", 0, 1, per_m], ["25x33(32)", "", 0, 1, 34100],
                  ["합계", "", "", "", ""]],
        "대성연마/삼화연마": [["대성"], H2, ["40x50", "", 0, 1, "", 21458]],
        "한국유압/영성기공": [["한국"], H3, ["40x50", "", 0, 0, 1, "", 23890, 18000]],
    }


class Reader:
    def __init__(self, vals=None, fail=False):
        self.vals, self.fail, self.calls = vals or values(), fail, 0

    def __call__(self, tabs):
        self.calls += 1
        if self.fail:
            raise ConnectionError("down")
        return {t: self.vals[t] for t in tabs}


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


def make(reader, alerts=None):
    clock = Clock()
    pt = PriceTables(SCFG, reader, clock=clock, alert=(alerts.append if alerts is not None else lambda _t: None))
    return pt, clock


def test_sheet_prices_match_rules():
    pt, _ = make(Reader())
    t = pt.get("삼화호닝")
    assert quote_pipe(t, "80x90", "760", "1", "H.P")[0] == 39_290
    assert quote_pipe(t, "25x33(32)", "1000", "1", "소관")[0] == 30_690   # ×0.9
    assert "합계" not in t and pt.source["삼화호닝"] == "sheet"
    tab, dt = pt.for_client("대성연마 4~5시")
    assert tab == "대성연마/삼화연마" and quote_pipe(dt, "40x50", "2050", "1", "H.P")[0] == 43_990
    tab, ht = pt.for_client("영성기공")
    assert tab == "한국유압/영성기공"
    assert quote_pipe(ht, "40x50", "820", "1", "H.P")[0] == 19_590      # 23890 × 0.82
    p, basis = quote_pipe(ht, "40x50", "820", "1", "소관")
    assert p == 14_760 and "0.9" not in basis                            # 1M당 소관가격 그대로
    assert pt.for_client("선기산업")[0] == "삼화호닝"


def test_cache_5min():
    r = Reader()
    pt, clock = make(r)
    pt.get()
    clock.t += 200
    pt.get("한국유압/영성기공")
    assert r.calls == 1
    clock.t += 101
    pt.get()
    assert r.calls == 2


def test_fail_uses_last_cache_then_xlsx(caplog):
    r = Reader()
    pt, clock = make(r)
    assert pt.get()["80x90"].per_m == 51700
    r.vals = values(per_m=99999)
    r.fail = True
    clock.t += 400
    assert pt.get()["80x90"].per_m == 51700 and pt.source["삼화호닝"] == "cache"


@pytest.mark.skipif(not XLSX.exists(), reason="data/price_table.xlsx 없음")
def test_fail_without_cache_uses_xlsx():
    pt, _ = make(Reader(fail=True))
    t = pt.get()
    assert pt.source["삼화호닝"] == "xlsx"
    assert t["80x90"].per_m == 51700 and "25x33" in t
    assert pt.get("한국유압/영성기공")["40x50"].per_m_sogwan == 18000


@pytest.mark.skipif(not XLSX.exists(), reason="data/price_table.xlsx 없음")
def test_header_mismatch_warns_and_skips_tab():
    alerts = []
    bad = list(H1)
    bad[4] = "가격 (2023기준)"
    pt, _ = make(Reader(values(h1=bad, per_m=99999)), alerts)
    t = pt.get()
    assert pt.source["삼화호닝"] == "xlsx" and t["80x90"].per_m == 51700   # 시트 값(99999) 안 씀
    assert pt.source["대성연마/삼화연마"] == "sheet"
    assert len(alerts) == 1 and "삼화호닝" in alerts[0] and "1M당" in alerts[0]


def test_header_mismatch_keeps_previous_sheet_cache():
    alerts = []
    r = Reader()
    pt, clock = make(r, alerts)
    pt.get()
    swapped = list(H1)
    swapped[0], swapped[3] = "길이", "규격"
    r.vals = values(h1=swapped, per_m=1)
    clock.t += 400
    assert pt.get()["80x90"].per_m == 51700 and pt.source["삼화호닝"] == "cache"
    assert alerts


def test_slash_tab_names_a1():
    assert a1_range("대성연마/삼화연마") == "'대성연마/삼화연마'!A1:H"
    assert a1_range("O'Neil") == "'O''Neil'!A1:H"


def test_sheet_reader_batch_get_once():
    class Sh:
        def __init__(self):
            self.calls = []

        def values_batch_get(self, ranges, params=None):
            self.calls.append((ranges, params))
            return {"valueRanges": [{"range": r, "values": values()[t]} for r, t in zip(ranges, price_sheet.LAYOUTS)]}

    sh = Sh()

    class Gc:
        def open_by_key(self, key):
            assert key == "SID"
            return sh

    cfg = {"common": {}, "sheets": {"pipe": {"price_sheet_id": "SID"}}}
    out = price_sheet.sheet_reader(cfg, gc=Gc())(list(price_sheet.LAYOUTS))
    assert len(sh.calls) == 1 and sh.calls[0][1] == {"valueRenderOption": "UNFORMATTED_VALUE"}
    assert sh.calls[0][0][1] == "'대성연마/삼화연마'!A1:H"
    assert out["한국유압/영성기공"][2][6] == 23890


def test_string_numbers_and_size_norm():
    vals = values()
    vals["삼화호닝"][2] = ["80X90", "", "", "1.1", "51,700"]
    pt, _ = make(Reader(vals))
    e = pt.get()["80x90"]
    assert e.per_m == Decimal(51700) and e.factor == Decimal("1.1")


def test_client_map():
    assert tab_for_client(SCFG, "한국하이드로릭") == "한국유압/영성기공"
    assert tab_for_client(SCFG, "") == "삼화호닝"


def test_pricer_picks_client_table():
    from pricer import Pricer

    p = Pricer({"sheets": {}}, None, dry_run=True)
    pt, _ = make(Reader())
    p._price_tables = pt
    assert p.table_of_row(SCFG, "영성기공")["40x50"].per_m_sogwan == 18000
    assert "80x90" in p.table_of_row(SCFG, "선기산업")
