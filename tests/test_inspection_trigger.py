"""임가공 발행 트리거 = K 검수완료 후 거래명세표 출력 (2026-11-30 재배치 열, issue_trigger: inspection).

- 묶음 모든 줄 K TRUE + 견적완료 계열 + K 전환을 봄 → 명세표발행대기. 작업시작(I)은 통계용 (발행·기존건과 무관).
- 처음 봤을 때 이미 K TRUE + 작성자 없음 → 기존건-확인필요 (I·J TRUE만으로는 기존건 아님).
- K가 다 TRUE인데 견적확인필요·보류 줄 → 발행 안 함 + 그 줄 상태 끝 '[검수완료 — 단가 확인 필요]' + 확인 문자 즉시.
  사람이 '확인'/단가 수정 → 다음 바퀴 명세표발행대기.
- 유예 bundle_grace_sec 15초, bundle_now: 유예가 지나면 bundle_interval_min을 기다리지 않고 바로 파일.
"""
import schema
from datetime import datetime, timedelta

from gspread.utils import a1_to_rowcol

import feedback
import notifier
import pricer
import watcher
from issuer.outbox import Issuer
from tests.test_issuer_job import REG
from tests.test_post_quote_change import E50, HighAi
from tests.test_status_rename_cycle import RecWS
from tests.test_watcher_legacy import make_watcher
from tests.test_watcher_settle import age_all
from watcher import INSPECTION_NOTE, ST_CHECK, ST_LEGACY, ST_PENDING, ST_QUOTED, ST_QUOTED_OK, load_config

COLS = dict(load_config()["sheets"]["imgagong"]["columns"])
SCFG = {"spreadsheet_id": "x", "label": "임가공", "kind": "job", "data_start_row": 3, "columns": COLS,
        "hash_columns": ["client", "main_msg", "spec_qty", "difficulty", "stock_removal"],
        "item_columns": ["spec_qty", "main_msg"], "issue_trigger": "inspection", "legacy_columns": ["inspection"],
        "inspection_check": True, "ship_first_check": True, "bundle_grace_sec": 15, "bundle_now": True}
W = 26
S, P, B, ID = (COLS[k] - 1 for k in ("status", "unit_price", "basis", "row_id"))
E, I, J, K, AUTHOR = (COLS[k] - 1 for k in ("spec_qty", "work_start", "work_end", "inspection", "author"))
E60 = "Ø60 +0.0~+0.03 / 300 / 1개"   # HighAi → 20000 low → 견적확인필요


class Rig:
    def __init__(self, *specs, k="FALSE", i="FALSE", client="가사"):
        rows = [[""] * W]
        for n, spec in enumerate(specs):
            row = [""] * W
            if n == 0:
                row[0], row[1] = "11/30", client
            row[E], row[I], row[J], row[K] = spec, i, "FALSE", k
            rows.append(row)
        self.w = make_watcher(rows, clients=[(client, REG, 5)], scfg=SCFG, header=[""] * W)
        self.w.ws = RecWS(self.w.ws.values[1:], [""] * W)
        self.w.gc.ws = self.w.ws
        self.w.cfg = {"sheets": {"imgagong": SCFG}}
        self.w.common["status_values"] = load_config()["common"]["status_values"]
        self.w.post_quote = watcher.post_quote_states(self.w.common["status_values"])
        self.w.defer_flush = True
        schema.migrate(self.w.con)
        self.p = pricer.Pricer({"sheets": {"imgagong": SCFG}}, self.w.con)
        self.p._ai = HighAi()
        self.iss = Issuer({"sheets": {"imgagong": SCFG}, "common": {"author_ai_value": "AI"},
                           "issue": {"memo_text": "메모 (AI)", "bundle_grace_min": 5}}, self.w.con)

    def row(self, n=0):
        return self.w.ws.values[2 + n]

    def col(self, c):
        return [r[c] for r in self.w.ws.values[2:]]

    def cycle(self, out=None):
        self.w.ws.batches.clear()
        self.w.process_sheet("imgagong", SCFG)
        self.p.run_once(self.w.snapshots)
        self.w.flush_writes()
        self.w.con.commit()
        return self.iss.run_once(self.w.snapshots, bundle=False, out_dir=out)

    def quoted(self):
        self.cycle()
        age_all(self.w)
        self.cycle()
        return self

    def check(self, rows=None):
        for n in rows if rows is not None else range(len(self.w.ws.values) - 2):
            self.row(n)[K] = "TRUE"
        return self

    def grace_over(self, sec=20):
        past = (datetime.now() - timedelta(seconds=sec)).isoformat(timespec="seconds")
        self.w.con.execute("UPDATE rows SET pending_at=? WHERE pending_at IS NOT NULL", (past,))
        self.w.con.commit()


def test_k_flip_goes_pending_work_start_does_nothing():
    rig = Rig(E50).quoted()
    assert rig.col(S) == [ST_QUOTED]
    rig.row()[I] = rig.row()[J] = "TRUE"   # 작업시작·작업완료 — 통계용, 발행 안 함
    rig.cycle()
    assert rig.col(S) == [ST_QUOTED]
    rig.check().cycle()
    assert rig.col(S) == [ST_PENDING]


def test_first_seen_k_true_is_legacy_but_work_start_is_not():
    assert Rig(E50, k="TRUE").quoted().col(S) == [ST_LEGACY]
    rig = Rig(E50, i="TRUE").quoted()
    assert rig.col(S) == [ST_QUOTED]
    rig.check().cycle()
    assert rig.col(S) == [ST_PENDING]


def test_k_with_unpriced_row_flags_and_alerts_then_human_ok_issues(monkeypatch):
    rig = Rig(E50, E60).quoted()
    assert rig.col(S) == [ST_QUOTED, ST_CHECK]
    queued = []
    monkeypatch.setattr(notifier, "status_written", lambda rid, st, *a, **k: queued.append(st))
    rig.check().cycle()
    assert rig.col(S) == [ST_QUOTED, f"{ST_CHECK} [{INSPECTION_NOTE}]"]   # 발행 안 함, 그 줄에만 안내
    assert queued == [f"{ST_CHECK} [{INSPECTION_NOTE}]"]
    rig.cycle()
    assert rig.col(S)[1] == f"{ST_CHECK} [{INSPECTION_NOTE}]" and len(queued) == 1   # 다시 안 씀
    rig.row(1)[S] = "확인"   # 사람이 적힌 단가로 확인
    rig.cycle()
    assert rig.col(S) == [ST_QUOTED, ST_QUOTED_OK]
    rig.cycle()
    assert rig.col(S) == [ST_PENDING, ST_PENDING]


def test_k_unchecked_removes_note():
    rig = Rig(E50, E60).quoted().check()
    rig.cycle()
    assert INSPECTION_NOTE in rig.row(1)[S]
    rig.row(0)[K] = "FALSE"
    rig.cycle()
    assert rig.col(S) == [ST_QUOTED, ST_CHECK]


def test_human_price_edit_on_noted_row_issues():
    rig = Rig(E50, E60).quoted().check()
    rig.cycle()
    rig.row(1)[P] = "25000"
    rig.cycle()
    rig.cycle()
    assert rig.col(S) == [ST_PENDING, ST_PENDING]


def test_grace_15s_bundle_now_without_interval(tmp_path):
    rig = Rig(E50).quoted().check()
    assert rig.cycle(out=tmp_path) is None and rig.col(S) == [ST_PENDING]
    rig.grace_over(5)
    assert rig.cycle(out=tmp_path) is None   # 15초 안 지남
    rig.grace_over(20)
    path = rig.cycle(out=tmp_path)            # bundle=False여도 bundle_now → 바로 파일
    assert path is not None and f"[→ {path.name}]" in rig.row()[B]


def test_switch_from_work_start_with_k_already_true_issues():
    rig = Rig(E50).quoted()
    rig.w.con.execute("UPDATE rows SET trigger_col='work_start', work_end_state='FALSE'")
    rig.w.con.commit()
    rig.check().cycle()
    assert rig.col(S) == [ST_PENDING]


def test_split_status():
    known = {ST_CHECK}
    assert watcher.split_status(f"{ST_CHECK} [{INSPECTION_NOTE}]", known) == (ST_CHECK, INSPECTION_NOTE)
    assert watcher.split_status("모르는 값 [메모]", known) == ("모르는 값 [메모]", "")
    assert watcher.status_cell(ST_CHECK, "x") == f"{ST_CHECK} [x]" and watcher.status_cell("", "x") == ""


def test_notifier_note_is_immediate(tmp_path):
    import sqlite3
    con = sqlite3.connect(":memory:")
    notifier.ensure_tables(con)
    sent = []
    n = notifier.Notifier({"notify": {"quiet_start": "23:59", "quiet_end": "00:00"}}, con,
                          creds={k: "x" for k in notifier.CRED_KEYS}, now=lambda: datetime(2026, 11, 30, 10, 0),
                          post=lambda *a, **k: sent.append(a) or type("R", (), {"status_code": 202, "text": ""})())
    n.status_written("r1", ST_CHECK, "가사", "Ø60")
    n.tick(summary=False)
    assert sent == []   # 보통 확인 필요는 10분 묶음
    n.status_written("r1", f"{ST_CHECK} [{INSPECTION_NOTE}]", "가사", "Ø60")
    n.tick(summary=False)
    assert len(sent) == 1   # 안내 붙은 것은 즉시 (쌓인 것과 한 통)
    assert con.execute("SELECT status FROM status_events ORDER BY rowid DESC").fetchone() == (ST_CHECK,)
