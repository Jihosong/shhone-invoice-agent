"""열 밀림 안전장치 (시트 설정 header_check가 있는 시트): 열 밀림은 머리글 글자가 아니라 내용으로 판정.
- 행ID(8자리 16진)가 설정한 row_id 열이 아닌 다른 열에 나옴 / 상태 칸에 상태가 아닌 글자가 다수 → 그 탭 처리 중단
  + ERROR + 오류 문자, 지난 스냅샷 버림. SheetWriter도 쓰기 직전 같은 검사로 아무것도 안 씀.
- 머리글 글자만 바뀜 → WARNING 1회 + 일일 요약 "머리글 변경됨: K열 '…'" 한 줄, 처리는 계속.
- 체크박스 칸 TRUE/FALSE·날짜 칸 날짜 형식은 보조 확인 (WARNING만)."""
from datetime import date

import notifier
import watcher
from tests.test_issue_trigger_grace import COLS, SCFG, Rig, E50
from watcher import SheetWriter, column_hints, column_shift, header_problems, known_states

CHECK = {"status": "상태", "row_id": "행ID", "author": "거래명세표"}
KNOWN = known_states(watcher.load_config()["common"]["status_values"])
TODAY = date(2026, 11, 30)


def header_row(width=28, **over):
    row = [""] * width
    for name, text in {"status": "상태", "row_id": "행ID", "author": "거래명세표", **over}.items():
        row[COLS[name] - 1] = text
    return row


def data_row(rid="", status="", width=28, **over):
    row = [""] * width
    row[COLS["date"] - 1], row[COLS["client"] - 1] = "11/30", "가사"
    row[COLS["work_start"] - 1] = row[COLS["work_end"] - 1] = "FALSE"
    row[COLS["status"] - 1], row[COLS["row_id"] - 1] = status, rid
    for name, v in over.items():
        row[COLS[name] - 1] = v
    return row


def scfg():
    return {"columns": COLS, "header_rows": 2, "data_start_row": 3, "header_check": CHECK}


def insert_col(values, col):
    """시트에 col(1부터) 자리 열 하나 삽입 — 그 오른쪽은 한 칸씩 밀림."""
    return [r[:col - 1] + [""] + r[col - 1:] for r in values]


def sheet(n=3):
    return [[""] * 28, header_row()] + [data_row(f"abcd{i:04x}", "견적완료") for i in range(n)]


def test_header_text_only_is_warning():
    values = sheet()
    values[1][COLS["status"] - 1] = "진행 상태"   # 기대 '상태' 포함 → 문제 없음
    values[1][COLS["author"] - 1] = "거래명세표 출력자"
    assert header_problems(values, scfg()) == []
    values[1][COLS["author"] - 1] = "작성"
    probs = header_problems(values, scfg())
    assert len(probs) == 1 and "기대 '거래명세표' 실제 '작성'" in probs[0]
    assert column_shift(values, scfg(), KNOWN) == []   # 내용은 그대로 → 밀림 아님
    assert header_problems(values, {"columns": COLS}) == []   # 설정 없으면 검사 안 함


def test_inserted_column_is_shift():
    values = insert_col(sheet(), COLS["status"])   # 상태 앞에 열 삽입 → 상태·행ID가 한 칸씩 오른쪽
    probs = column_shift(values, scfg(), KNOWN)
    assert probs and "행ID 값이" in probs[0]
    # 행ID 오른쪽에 삽입하면 우리 칸은 그대로
    assert column_shift(insert_col(sheet(), 28), scfg(), KNOWN) == []


def test_empty_tab_passes():
    values = [[""] * 28, ["x"] * 28]   # 머리글이 엉망이어도 행이 없으면 통과
    assert column_shift(values, scfg(), KNOWN) == []


def test_new_tab_without_ids_checks_written_headers():
    values = [[""] * 28, header_row(), data_row()]
    assert column_shift(values, scfg(), KNOWN) == []
    values[1][COLS["author"] - 1] = "거래명세표 출력"   # 쓰지 않는 칸 → 상관없음
    assert column_shift(values, scfg(), KNOWN) == []
    values[1][COLS["row_id"] - 1] = "비고"
    assert column_shift(values, scfg(), KNOWN)


def test_digit_only_ids_elsewhere_ignored_and_stray_minority_ok():
    values = sheet(3)
    values[2][COLS["basis"] - 1] = "20261130"   # 8자리 숫자(날짜) — 행ID 아님
    assert column_shift(values, scfg(), KNOWN) == []
    values[3][COLS["basis"] - 1] = "deadbeef"   # 다른 열에 1개, 행ID 열엔 3개 → 밀림 아님
    assert column_shift(values, scfg(), KNOWN) == []


def test_status_column_not_status_values():
    values = [[""] * 28, header_row()] + [data_row(f"abcd{i:04x}") for i in range(4)]
    for i, text in enumerate(["1:30", "2:00", "0:45", "견적완료 [검수완료 — 단가 확인 필요]"]):
        values[2 + i][COLS["status"] - 1] = text
    probs = column_shift(values, scfg(), KNOWN)
    assert probs and "상태가 아닌 값 3/4개" in probs[0]
    values[2][COLS["status"] - 1] = "확인"
    values[3][COLS["status"] - 1] = "보류-화면이상"
    assert column_shift(values, scfg(), KNOWN) == []   # 사람 '확인'·보류-* 는 상태로 봄, 남은 1개는 다수 아님


def test_checkbox_and_date_hints():
    values = sheet(3)
    assert column_hints(values, scfg(), TODAY) == []
    for r in values[2:]:
        r[COLS["work_end"] - 1] = "김철수"
        r[COLS["date"] - 1] = "가사"
    hints = column_hints(values, scfg(), TODAY)
    assert any("J열(work_end) TRUE/FALSE 아닌 값 3/3개" in h for h in hints)
    assert any("A열(date) 날짜 아닌 값 3/3개" in h for h in hints)
    assert column_shift(values, scfg(), KNOWN) == []   # 보조 확인은 중단 사유 아님


def test_pipe_same_rules():
    cfg = watcher.load_config()["sheets"]["pipe"]
    cols = cfg["columns"]
    width = max(cols.values())
    head = [""] * width
    for name, text in cfg["header_check"].items():
        head[cols[name] - 1] = text
    rows = []
    for i in range(3):
        r = [""] * width
        r[cols["date"] - 1], r[cols["work_end"] - 1], r[cols["shipped"] - 1] = "11/30", "TRUE", "FALSE"
        r[cols["status"] - 1], r[cols["row_id"] - 1] = "명세표발행대기", f"beef{i:04x}"
        rows.append(r)
    values = [head] + rows
    assert column_shift(values, cfg, KNOWN) == [] and column_hints(values, cfg, TODAY) == []
    values[0][cols["work_end"] - 1] = "절단 끝"   # 머리글만 → 경고만
    assert header_problems(values, cfg) and column_shift(values, cfg, KNOWN) == []
    assert column_shift(insert_col(values, cols["client"] + 1), cfg, KNOWN)   # 열 삽입 → 중단


def rig_with_check():
    scfg_ = dict(SCFG, header_rows=2, header_check=CHECK)
    rig = Rig(E50)
    rig.w.cfg = {"sheets": {"imgagong": scfg_}}
    rig.scfg = scfg_
    rig.w.ws.values[1] = header_row()
    return rig


def test_header_text_change_keeps_processing(monkeypatch):
    sent, notes = [], []
    monkeypatch.setattr(notifier, "error", lambda msg, plain=False: sent.append(msg))
    monkeypatch.setattr(notifier, "summary_note", notes.append)
    rig = rig_with_check()
    rig.w.process_sheet("imgagong", rig.scfg)
    rig.w.flush_writes()
    assert "imgagong" in rig.w.snapshots and notes == []
    rig.w.ws.values[1] = header_row(author="명세표 출력")   # 글자만 바뀜
    rig.w.process_sheet("imgagong", rig.scfg)
    assert "imgagong" in rig.w.snapshots   # 계속 처리
    assert sent == []
    col = watcher.col_letter(COLS["author"])
    assert notes == [f"머리글 변경됨: {col}열 '명세표 출력'"]


def test_inserted_column_stops_tab_and_alerts(monkeypatch):
    sent = []
    monkeypatch.setattr(notifier, "error", lambda msg, plain=False: sent.append(msg))
    rig = rig_with_check()
    rig.w.process_sheet("imgagong", rig.scfg)
    assert "imgagong" in rig.w.snapshots
    rig.w.flush_writes()
    assert watcher.ROW_ID_RE.match(rig.row()[COLS["row_id"] - 1])
    good = [list(r) for r in rig.w.ws.values]
    rig.w.ws.values[:] = insert_col(good, COLS["status"])   # 열 삽입
    rig.w.ws.batches.clear()
    rig.w.process_sheet("imgagong", rig.scfg)
    assert "imgagong" not in rig.w.snapshots   # 지난 스냅샷도 버림 → pricer·issuer가 옛 열로 안 씀
    assert rig.w.ws.batches == []
    assert len(sent) == 1 and "열 밀림 감지" in sent[0]
    rig.w.process_sheet("imgagong", rig.scfg)
    assert len(sent) == 1   # 같은 내용 문자 반복 없음
    rig.w.ws.values[:] = good
    rig.w.process_sheet("imgagong", rig.scfg)
    assert "imgagong" in rig.w.snapshots


def test_sheet_writer_refuses_on_shift():
    rig = rig_with_check()
    ws = rig.w.ws
    ws.values[2][COLS["row_id"] - 1] = "abcd1234"
    w = SheetWriter(COLS, 3, SCFG["hash_columns"], "임가공", check=rig.scfg)
    w.add(3, "status", "견적완료", ws.values[2], row_id="abcd1234")
    good = [list(r) for r in ws.values]
    ws.values[:] = insert_col(good, COLS["status"])
    assert w.flush(ws) == 0 and ws.batches == []
    ws.values[:] = good
    ws.values[1] = header_row(author="작성")   # 머리글만 바뀜 → 씀
    assert w.flush(ws) == 1


def test_summary_line():
    n = notifier.Notifier({}, None, creds={}, now=lambda: __import__("datetime").datetime(2026, 11, 30, 18))
    n.summary_note("머리글 변경됨: K열 '거래명세표 출력'")
    n.summary_note("머리글 변경됨: K열 '거래명세표 출력'")
    text = n.summary(date(2026, 11, 30))
    assert text.count("머리글 변경됨: K열 '거래명세표 출력'") == 1 and text.endswith("'거래명세표 출력'")


def test_real_config_has_header_checks():
    cfg = watcher.load_config()
    for key in ("imgagong", "pipe"):
        hc = cfg["sheets"][key]["header_check"]
        assert {"status", "row_id"} <= set(hc)
        assert all(name in cfg["sheets"][key]["columns"] for name in hc)
    cols = cfg["sheets"]["imgagong"]["columns"]
    assert (cols["author"], cols["shipped"], cols["pre_note"], cols["status"], cols["unit_price"], cols["basis"],
            cols["statement_no"], cols["row_id"]) == (12, 15, 17, 20, 21, 22, 23, 24)
