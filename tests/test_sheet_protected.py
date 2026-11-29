"""시트 보호 범위 쓰기 오류(APIError 400 'protected cell'): 다음 쓰기가 멈추지 않는지(잠금·트랜잭션이 남지 않음),
그 묶음은 버리고 다음 바퀴에 다시 쓰는지, ERROR + 4번 문자(시트마다 한 번, 성공하면 초기화)."""
import json
import threading
from types import SimpleNamespace

import pytest
import requests
from gspread.exceptions import APIError
from loguru import logger

import notifier
import pricer_ai
import watcher
from tests.test_notifier import make
from watcher import PROTECTED_ALERT, SheetWriter

COLS = {"status": 1, "client": 2, "row_id": 3}
RID = "0e08972d"


def protected_error() -> APIError:
    r = requests.Response()
    r.status_code = 400
    r._content = json.dumps({"error": {"code": 400, "status": "INVALID_ARGUMENT", "message":
                             "Invalid data[0]: You are trying to edit a protected cell or object. Please contact the "
                             "spreadsheet owner to remove protection if you need to edit."}}).encode()
    return APIError(r)


class Ws:
    """batch_update가 fail번 보호 오류, 그다음 성공."""

    def __init__(self, fail=0, title="당월"):
        self.fail, self.title = fail, title
        self.values = [["상태", "거래처", "ID"], ["", "테스트거래처(삼화)", RID]]
        self.updates = []

    def get_all_values(self):
        return [list(r) for r in self.values]

    def batch_update(self, updates, value_input_option=None):
        if self.fail:
            self.fail -= 1
            raise protected_error()
        self.updates.append(updates)


def writer():
    w = SheetWriter(COLS, 2, ["client"], label="임가공")
    w.add(2, "status", "견적확인필요", ["", "테스트거래처(삼화)", RID], row_id=RID)
    return w


def bounded(fn, sec=5):
    """fn이 sec초 안에 끝나야 함 (교착이면 실패)."""
    box = {}

    def run():
        try:
            box["v"] = fn()
        except BaseException as e:  # noqa: BLE001
            box["e"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(sec)
    assert not t.is_alive(), "멈춤(교착)"
    if "e" in box:
        raise box["e"]
    return box.get("v")


@pytest.fixture(autouse=True)
def _clean():
    notifier.reset()
    notifier.sent.clear()
    watcher._protect_alerted.clear()
    yield
    notifier.reset()
    watcher._protect_alerted.clear()


@pytest.fixture
def logs():
    out = []
    hid = logger.add(lambda m: out.append((m.record["level"].name, m.record["message"])), level="DEBUG")
    yield out
    logger.remove(hid)


def test_flush_after_protected_error_does_not_hang(logs):
    ws = Ws(fail=1)
    with pytest.raises(APIError):
        bounded(lambda: writer().flush(ws))
    assert ws.updates == []
    assert notifier.sent == [PROTECTED_ALERT]
    assert any(lv == "ERROR" and "보호 범위" in m for lv, m in logs)
    # 다음 flush(새 묶음): 멈추지 않고 씀
    assert bounded(lambda: writer().flush(ws)) == 1
    assert ws.updates == [[{"range": "A2", "values": [["견적확인필요"]]}]]


def test_alert_once_per_sheet_until_write_succeeds():
    ws = Ws(fail=3)
    for _ in range(3):   # 15초마다 재시도해도 문자는 한 번
        with pytest.raises(APIError):
            writer().flush(ws)
    assert notifier.sent == [PROTECTED_ALERT]
    writer().flush(ws)   # 권한 고쳐서 성공 → 초기화
    ws.fail = 1
    with pytest.raises(APIError):
        writer().flush(ws)
    assert notifier.sent == [PROTECTED_ALERT, PROTECTED_ALERT]


def test_other_write_error_no_protected_alert():
    class Boom(Ws):
        def batch_update(self, updates, value_input_option=None):
            raise requests.exceptions.ReadTimeout("read timeout=30")
    with pytest.raises(requests.exceptions.ReadTimeout):
        writer().flush(Boom())
    assert notifier.sent == []


def test_flush_writes_drops_failed_batch_continues_and_rewrites_next_round(logs):
    """watcher+pricer 공용 writer: 한 시트가 보호 오류여도 다른 시트는 씀, 실패한 묶음은 버림, 다음 바퀴 새 묶음은 씀."""
    w = watcher.Watcher.__new__(watcher.Watcher)
    w.dry_run = False
    bad, good = Ws(fail=1), Ws(title="11월")

    def round_():
        w.snapshots = {"imgagong": {"label": "임가공", "ws": bad, "writer": writer()},
                       "pipe": {"label": "파이프", "ws": good, "writer": writer()}}
        return bounded(w.flush_writes)
    assert round_() == 1
    assert bad.updates == [] and len(good.updates) == 1
    assert all("writer" not in s for s in w.snapshots.values())   # 실패한 묶음 버림 (다음 바퀴로 안 넘김)
    assert any(lv == "WARNING" and "버림 (보호 범위)" in m for lv, m in logs)
    assert round_() == 2   # 다음 바퀴: 다시 판단한 새 묶음 → 둘 다 씀
    assert len(bad.updates) == 1 and len(good.updates) == 2
    assert notifier.sent == [PROTECTED_ALERT]


def test_protected_alert_sms_text_exact(tmp_path):
    n, con, _, post = make(tmp_path)
    notifier._inst = n
    watcher.sheet_write_failed("임가공", protected_error())
    assert post.bodies == ["[삼화AI] 시트 보호 범위에 막힘 — 서비스계정 편집 권한 확인(열 V~Z, O)"]


def test_ai_locks_released_after_exceptions(tmp_path):
    """pricer_ai의 잠금(_log_lock·_count_lock)은 with — 호출이 예외로 끝나도 다음 호출이 멈추지 않음."""
    class Raise:
        def create(self, **kw):
            raise RuntimeError("boom")
    ai = pricer_ai.AiPricer(client=SimpleNamespace(messages=Raise()), rules="r", daily_limit=10,
                            log_path=tmp_path / "c.jsonl")
    for _ in range(3):
        with pytest.raises(RuntimeError):
            bounded(lambda: ai._call("x", "t", "c", pricer_ai.parse_answer))
    assert not pricer_ai._log_lock.locked() and not ai._count_lock.locked()
