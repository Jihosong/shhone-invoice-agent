"""열 밀림 안전장치 (시트 설정 header_check): 헤더 행(header_rows 마지막 행) 머리글이 설정과 다르면
그 탭은 처리 중단 + ERROR + 오류 문자, 지난 스냅샷 버림. SheetWriter도 쓰기 직전 같은 검사로 아무것도 안 씀."""
import notifier
import watcher
from tests.test_issue_trigger_grace import COLS, SCFG, Rig, E50
from watcher import SheetWriter, header_problems

CHECK = {"status": "상태", "row_id": "행ID", "author": "거래명세표"}


def header_row(width=28, **over):
    row = [""] * width
    for name, text in {"status": "상태", "row_id": "행ID", "author": "거래명세표", **over}.items():
        row[COLS[name] - 1] = text
    return row


def test_header_problems_ok_and_mismatch():
    scfg = {"columns": COLS, "header_rows": 2, "header_check": CHECK}
    ok = [["Status"] * 28, header_row()]
    assert header_problems(ok, scfg) == []
    ok[1][COLS["status"] - 1] = "\t상 태 "   # 공백·탭 무시
    assert header_problems(ok, scfg) == []
    bad = [[""] * 28, header_row(status="총 작업 시간")]
    probs = header_problems(bad, scfg)
    assert len(probs) == 1 and "(status) 기대 '상태' 실제 '총 작업 시간'" in probs[0]
    assert header_problems(bad, {"columns": COLS}) == []   # 설정 없으면 검사 안 함


def test_header_contains_match():
    scfg = {"columns": {"inspection": 3}, "header_rows": 1, "header_check": {"inspection": "검수완료"}}
    assert header_problems([["", "", "검수완료 후 거래명세표 출력"]], scfg) == []
    assert header_problems([["", "", "검수자"]], scfg)


def rig_with_check():
    scfg = dict(SCFG, header_rows=2, header_check=CHECK)
    rig = Rig(E50)
    rig.w.cfg = {"sheets": {"imgagong": scfg}}
    rig.scfg = scfg
    rig.w.ws.values[1] = header_row()
    return rig


def test_mismatch_stops_tab_and_alerts(monkeypatch):
    sent = []
    monkeypatch.setattr(notifier, "error", lambda msg, plain=False: sent.append(msg))
    rig = rig_with_check()
    rig.w.process_sheet("imgagong", rig.scfg)
    assert "imgagong" in rig.w.snapshots   # 머리글 맞음 → 평소대로
    rig.w.flush_writes()
    rig.w.ws.values[1] = header_row(status="작업 시작 시간")   # 열이 밀림
    rig.w.ws.batches.clear()
    rig.w.process_sheet("imgagong", rig.scfg)
    assert "imgagong" not in rig.w.snapshots   # 지난 스냅샷도 버림 → pricer·issuer가 옛 열로 안 씀
    assert rig.w.ws.batches == []
    assert len(sent) == 1 and "열 머리글 불일치" in sent[0]
    rig.w.process_sheet("imgagong", rig.scfg)
    assert len(sent) == 1   # 같은 내용 문자 반복 없음
    rig.w.ws.values[1] = header_row()
    rig.w.process_sheet("imgagong", rig.scfg)
    assert "imgagong" in rig.w.snapshots


def test_sheet_writer_refuses_on_mismatch():
    rig = rig_with_check()
    ws = rig.w.ws
    ws.values[2][COLS["row_id"] - 1] = "abcd1234"
    w = SheetWriter(COLS, 3, SCFG["hash_columns"], "임가공", check=rig.scfg)
    w.add(3, "status", "견적완료", ws.values[2], row_id="abcd1234")
    ws.values[1] = header_row(row_id="")
    assert w.flush(ws) == 0 and ws.batches == []
    ws.values[1] = header_row()
    assert w.flush(ws) == 1


def test_real_config_has_header_checks():
    cfg = watcher.load_config()
    for key in ("imgagong", "pipe"):
        hc = cfg["sheets"][key]["header_check"]
        assert {"status", "row_id"} <= set(hc)
        assert all(name in cfg["sheets"][key]["columns"] for name in hc)
    cols = cfg["sheets"]["imgagong"]["columns"]
    assert (cols["author"], cols["shipped"], cols["pre_note"], cols["status"], cols["unit_price"], cols["basis"],
            cols["statement_no"], cols["row_id"]) == (12, 15, 17, 20, 21, 22, 23, 24)
