"""작성자 'AI' 칸 배경 (#4285f4): 에이전트가 'AI'를 쓸 때 같은 쓰기 묶음(batchUpdate 한 번)에 값+배경,
사람 이름 칸·다른 칸 색은 안 건드림, author 열 없는 탭은 아무것도 안 함, 첫 바퀴에 기존 'AI' 칸 한 번 칠하기."""
from tests import test_issuer as ti
from tests.test_watcher_legacy import FakeWS, make_watcher
from watcher import AI_FILL, SheetWriter, Watcher

AUTHOR = ti.COLS["author"]
BLACK = {}   # Sheets JSON은 0 값을 빼므로 검정 배경 = {}
BLUE = dict(AI_FILL)


class CountingWS(FakeWS):
    """values API(batch_update) 호출 수 세기."""

    def __init__(self, rows, header=None):
        super().__init__(rows, header)
        self.value_calls = 0

    def batch_update(self, updates, value_input_option=None):
        self.value_calls += 1
        super().batch_update(updates, value_input_option)


def requests_of(ws):
    return [req["updateCells"] for body in ws.sheet_batches for req in body["requests"]]


# ---------------------------------------------------------------- 1) 'AI' 쓰기 = 값+배경 한 묶음
def test_ai_author_write_paints_in_same_batch(tmp_path):
    rig, _ = ti.ready(ti.B_ROWS, tmp_path)
    ws = rig.w.ws
    ws.sheet_batches.clear()
    ws.fills.clear()
    rig.set(3, "author", "AI")   # 사람이 업로드 후 가운데 행만 AI → 에이전트가 2·4행에 AI
    rig.cycle()
    assert rig.col("author") == ["AI"] * 3
    # 시트 쓰기 = spreadsheet.batch_update 한 번 (값 쓰기를 따로 values API로 보내지 않음)
    assert len(ws.sheet_batches) == 1
    reqs = requests_of(ws)
    painted = [(u["start"]["rowIndex"] + 1, u["start"]["columnIndex"] + 1) for u in reqs
               if "userEnteredFormat.backgroundColor" in u["fields"]]
    assert sorted(painted) == [(2, AUTHOR), (4, AUTHOR)]   # 사람이 쓴 3행 AI 칸은 에이전트가 안 칠함
    for u in reqs:
        if "userEnteredFormat.backgroundColor" in u["fields"]:
            cell = u["rows"][0]["values"][0]
            assert cell["userEnteredValue"] == {"stringValue": "AI"}   # 값과 배경이 같은 요청
            assert cell["userEnteredFormat"] == {"backgroundColor": AI_FILL}
    # 상태 칸도 같은 묶음 안에 (값만, 배경 없음)
    status = [u for u in reqs if u["start"]["columnIndex"] + 1 == ti.COLS["status"]]
    assert status and all(u["fields"] == "userEnteredValue" for u in status)
    assert ws.fills == {(2, AUTHOR): AI_FILL, (4, AUTHOR): AI_FILL}


def test_writer_one_call_counts_and_keeps_raw_semantics():
    ws = CountingWS([["11/26", "가", "FALSE", "FALSE", "", "", "aaaaaaaa"]])
    cols = {"date": 1, "client": 2, "work_end": 3, "shipped": 4, "author": 5, "status": 6, "row_id": 7}
    w = SheetWriter(cols, 2, ["client"], "t")
    w.add(2, "author", "AI", [], row_id="aaaaaaaa")
    w.add(2, "status", "=1+1", [], row_id="aaaaaaaa")   # RAW: 수식 아님, 글자 그대로
    assert w.flush(ws) == 2
    assert ws.value_calls == 1 and len(ws.sheet_batches) == 1   # FakeSpreadsheet가 값 반영용으로 부른 1회뿐
    st = [u for u in requests_of(ws) if u["start"]["columnIndex"] == 5][0]
    assert st["rows"][0]["values"][0]["userEnteredValue"] == {"stringValue": "=1+1"}


def test_number_and_empty_values_in_paint_batch():
    ws = FakeWS([["11/26", "가", "FALSE", "FALSE", "", "x", "aaaaaaaa"]])
    cols = {"date": 1, "client": 2, "work_end": 3, "shipped": 4, "author": 5, "status": 6, "row_id": 7}
    w = SheetWriter(cols, 2, ["client"], "t")
    w.add(2, "author", "AI", [], row_id="aaaaaaaa")
    w.add(2, "work_end", 1200, [], row_id="aaaaaaaa")
    w.add(2, "status", "", [], row_id="aaaaaaaa")
    w.flush(ws)
    vals = {u["start"]["columnIndex"] + 1: u["rows"][0]["values"][0].get("userEnteredValue")
            for u in requests_of(ws)}
    assert vals[3] == {"numberValue": 1200} and vals[6] == {}


# ---------------------------------------------------------------- 2) 사람 이름·다른 값은 안 건드림
def test_human_name_author_not_painted(tmp_path):
    rig, _ = ti.ready(ti.B_ROWS, tmp_path)
    ws = rig.w.ws
    ws.sheet_batches.clear()
    ws.fills.clear()
    rig.set(3, "author", "팀장")
    rig.cycle()
    assert not any("userEnteredFormat.backgroundColor" in u["fields"] for u in requests_of(ws))
    assert ws.fills == {}


def test_no_ai_write_uses_values_api_only():
    ws = CountingWS([["11/26", "가", "FALSE", "FALSE", "팀장", "", "aaaaaaaa"]])
    cols = {"date": 1, "client": 2, "work_end": 3, "shipped": 4, "author": 5, "status": 6, "row_id": 7}
    w = SheetWriter(cols, 2, ["client"], "t")
    w.add(2, "status", "진행중", [], row_id="aaaaaaaa")
    w.add(2, "author", "팀장", [], row_id="aaaaaaaa")   # 'AI'가 아닌 값 → 배경 없음
    w.flush(ws)
    assert ws.value_calls == 1 and ws.sheet_batches == []


def test_ai_then_overwritten_same_cell_not_painted():
    ws = FakeWS([["11/26", "가", "FALSE", "FALSE", "", "", "aaaaaaaa"]])
    cols = {"date": 1, "client": 2, "work_end": 3, "shipped": 4, "author": 5, "status": 6, "row_id": 7}
    w = SheetWriter(cols, 2, ["client"], "t")
    w.add(2, "author", "AI", [], row_id="aaaaaaaa")
    w.add(2, "author", "고문", [], row_id="aaaaaaaa")   # 같은 칸 마지막 값이 이김
    w.flush(ws)
    assert ws.sheet_batches == [] and ws.fills == {}


def test_paint_never_clears_any_color():
    """어떤 요청도 배경을 지우는(배경 없는 서식) 쓰기가 아님."""
    ws = FakeWS([["11/26", "가", "FALSE", "FALSE", "", "", "aaaaaaaa"]])
    cols = {"date": 1, "client": 2, "work_end": 3, "shipped": 4, "author": 5, "status": 6, "row_id": 7}
    w = SheetWriter(cols, 2, ["client"], "t")
    w.add(2, "author", "AI", [], row_id="aaaaaaaa")
    w.add(2, "status", "명세표발행완료(AI)", [], row_id="aaaaaaaa")
    w.flush(ws)
    for u in requests_of(ws):
        if "userEnteredFormat" in u["fields"]:
            assert u["rows"][0]["values"][0]["userEnteredFormat"]["backgroundColor"] == AI_FILL
        else:
            assert u["fields"] == "userEnteredValue"


# ---------------------------------------------------------------- author 열 없는 탭
def test_tab_without_author_column_does_nothing():
    cols = {"date": 1, "client": 2, "status": 3, "row_id": 4}
    ws = CountingWS([["11/26", "AI", "", "aaaaaaaa"]], header=["날짜", "거래처", "상태", "행ID"])
    w = SheetWriter(cols, 2, ["client"], "t")
    w.paint(2, ws.values[1], "aaaaaaaa")          # author 열 없음 → 항목도 안 생김
    assert len(w) == 0
    scfg = {"columns": cols, "data_start_row": 2, "hash_columns": ["client"]}
    assert Watcher.paint_existing_ai(w, ws, ws.get_all_values(), scfg, "t") == 0
    w.add(2, "status", "진행중", [], row_id="aaaaaaaa")
    w.flush(ws)
    assert ws.meta_calls == [] and ws.sheet_batches == [] and ws.value_calls == 1


# ---------------------------------------------------------------- 3) 첫 바퀴: 기존 'AI' 칸 한 번
def legacy_rows():
    # A 날짜, B 거래처, C 작업완료, D 출고완료, E 작성자, F 상태, G 행ID
    return [["11/24", "가", "TRUE", "FALSE", "AI", "명세표발행완료(AI)", "a0000001"],   # 배경 없음 → 칠함
            ["11/24", "나", "TRUE", "TRUE", "AI", "명세표발행완료(AI)", "a0000002"],    # 출고완료 → 제외
            ["11/24", "다", "TRUE", "FALSE", "AI", "명세표발행완료(AI)", "a0000003"],   # 이미 파랑 → 그대로
            ["11/24", "가", "TRUE", "FALSE", "팀장", "", "a0000004"],                    # 사람 이름 → 안 봄
            ["11/24", "나", "TRUE", "FALSE", "AI", "명세표발행완료(AI)", "a0000005"]]   # 흰색 → 칠함


def test_first_round_paints_existing_ai_once():
    w = make_watcher(legacy_rows())
    ws = w.ws
    ws.fills[(4, 5)] = BLUE
    ws.fills[(6, 5)] = {"red": 1, "green": 1, "blue": 1}
    ws.fills[(3, 5)] = BLACK   # 출고완료 줄 검정 (스크립트) — 대상 아님
    w.process_sheet("t", w.cfg["sheets"]["t"])
    assert len(ws.meta_calls) == 1
    assert ws.fills[(2, 5)] == AI_FILL and ws.fills[(6, 5)] == AI_FILL
    assert ws.fills[(3, 5)] == BLACK and ws.fills[(4, 5)] == BLUE and (5, 5) not in ws.fills
    paint_only = [u for u in requests_of(ws) if u["fields"] == "userEnteredFormat.backgroundColor"]
    assert sorted(u["start"]["rowIndex"] + 1 for u in paint_only) == [2, 6]   # 값은 안 씀
    assert [r[4] for r in ws.values[1:]] == ["AI", "AI", "AI", "팀장", "AI"]
    # 다음 바퀴: 다시 훑지 않음
    ws.fills.pop((2, 5))
    w.process_sheet("t", w.cfg["sheets"]["t"])
    assert len(ws.meta_calls) == 1 and (2, 5) not in ws.fills


def test_first_round_no_ai_rows_no_read():
    w = make_watcher([["11/24", "가", "FALSE", "FALSE", "", "", ""]])
    w.process_sheet("t", w.cfg["sheets"]["t"])
    assert w.ws.meta_calls == []


def test_existing_paint_skipped_if_human_changed_before_flush():
    """훑은 뒤 쓰기 직전 사람이 이름으로 바꿨으면 칠하지 않음."""
    ws = FakeWS(legacy_rows()[:1])
    cols = {"date": 1, "client": 2, "work_end": 3, "shipped": 4, "author": 5, "status": 6, "row_id": 7}
    scfg = {"columns": cols, "data_start_row": 2, "hash_columns": ["client"]}
    w = SheetWriter(cols, 2, ["client"], "t")
    assert Watcher.paint_existing_ai(w, ws, ws.get_all_values(), scfg, "t") == 1
    ws.values[1][4] = "고문"
    w.flush(ws)
    assert ws.sheet_batches == [] and ws.fills == {}


# ---------------------------------------------------------------- 4) 출고완료 줄은 안 칠함 (스크립트 회색 A~I 유지)
COLS7 = {"date": 1, "client": 2, "work_end": 3, "shipped": 4, "author": 5, "status": 6, "row_id": 7}


def test_ai_write_on_shipped_row_writes_value_without_paint():
    """출고완료 TRUE 줄: 'AI' 값은 쓰되 배경은 안 칠함. 같은 묶음의 출고 전 줄은 그대로 칠함."""
    ws = CountingWS([["11/26", "가", "TRUE", "TRUE", "", "", "aaaaaaaa"],
                     ["11/26", "가", "TRUE", "FALSE", "", "", "bbbbbbbb"]])
    ws.fills[(2, 5)] = BLACK   # 스크립트 회색 (테스트에선 아무 색)
    w = SheetWriter(COLS7, 2, ["client"], "t")
    w.add(2, "author", "AI", [], row_id="aaaaaaaa")
    w.add(3, "author", "AI", [], row_id="bbbbbbbb")
    w.flush(ws)
    assert [r[4] for r in ws.values[1:]] == ["AI", "AI"]
    assert w.paint_rows == [3]
    painted = [u["start"]["rowIndex"] + 1 for u in requests_of(ws) if "userEnteredFormat" in u["fields"]]
    assert painted == [3]
    assert ws.fills == {(2, 5): BLACK, (3, 5): AI_FILL}


def test_ai_write_only_on_shipped_rows_uses_values_api():
    ws = CountingWS([["11/26", "가", "TRUE", "true", "", "", "aaaaaaaa"]])   # 대소문자 무관
    w = SheetWriter(COLS7, 2, ["client"], "t")
    w.add(2, "author", "AI", [], row_id="aaaaaaaa")
    assert w.flush(ws) == 1
    assert ws.values[1][4] == "AI" and ws.sheet_batches == [] and ws.fills == {}


def test_backfill_skipped_if_shipped_before_flush():
    """첫 바퀴 기존 'AI' 칸 칠하기: 훑은 뒤 쓰기 직전 출고완료가 체크됐으면 안 칠함 (회색을 파랗게 덮지 않음)."""
    ws = FakeWS(legacy_rows()[:1])
    scfg = {"columns": COLS7, "data_start_row": 2, "hash_columns": ["client"]}
    w = SheetWriter(COLS7, 2, ["client"], "t")
    assert Watcher.paint_existing_ai(w, ws, ws.get_all_values(), scfg, "t") == 1
    ws.values[1][3] = "TRUE"
    w.flush(ws)
    assert ws.sheet_batches == [] and ws.fills == {}


def test_backfill_never_reads_or_paints_shipped_rows():
    ws = FakeWS([legacy_rows()[1]])   # 출고완료 TRUE + AI + 배경 없음
    scfg = {"columns": COLS7, "data_start_row": 2, "hash_columns": ["client"]}
    w = SheetWriter(COLS7, 2, ["client"], "t")
    assert Watcher.paint_existing_ai(w, ws, ws.get_all_values(), scfg, "t") == 0
    assert ws.meta_calls == [] and len(w) == 0
