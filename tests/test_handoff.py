"""미업로드 인계 폴더 (issuer/handoff.py): 실패 확정 파일 → 드롭박스 미업로드\ 사본·_목록.txt·문자 안내,
사람이 처리하면 처리완료\ 로, 드롭박스가 안 돼도 멈추지 않음, 시작 때 남은 실패 파일 인계, 일일 요약 수."""
from datetime import date
from pathlib import Path

import pytest

import notifier
from issuer import handoff
from issuer.outbox import Issuer, archive_manual
from tests import test_issuer as ti
from tests.test_issuer_web_mode import HANDOFF, FakeUploader, _age, auto, go
from watcher import ST_ISSUED


@pytest.fixture(autouse=True)
def _clean():
    notifier.reset()
    notifier.sent.clear()
    FakeUploader.calls = []
    yield
    notifier.reset()


def base() -> Path:
    return Path(handoff.DEFAULT_DIR)


def pending_files():
    d = base() / "미업로드"
    return sorted(p.name for p in d.glob("*.xls")) if d.exists() else []


def listing() -> str:
    return (base() / "미업로드" / "_목록.txt").read_text(encoding="utf-8-sig")


def test_failure_copies_to_pending_with_list_and_sms(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", "compare"))
    total = rig.db("SELECT total FROM issue_files")[0][0]
    name = f"{path.stem}_{ti.CLIENT}_{total:,}.xls"
    assert pending_files() == [name]
    assert path.exists()                                            # 원본은 outbox 그대로
    assert (base() / "미업로드" / name).read_bytes() == path.read_bytes()
    assert notifier.sent == [f"[삼화AI] 자동 업로드 실패(대조) — 직접 업로드 필요: {path.name}" + HANDOFF]
    assert HANDOFF == " → 드롭박스 00_AGENT\미업로드"
    text = listing()
    assert text.startswith("미업로드 1건") and name in text and f"합계 {total:,}원" in text and "실패 대조" in text
    assert handoff.count_pending(rig.w.con) == 1
    assert "미업로드 인계 1건" in notifier.summary_text(date.today(), {
        "quotes": {"자동": 0, "확인": 0, "수정": 0}, "pending": {}, "files": 0, "sheets": 0, "ai_calls": 0,
        "ai_cost": 0, "errors": 0, "web": notifier.web_stats(rig.w.con, date.today())})


def test_multi_statement_name_first_client_and_count(tmp_path):
    rig, path = go(ti.C_ROWS, tmp_path, uploader=FakeUploader("실패", "save"))
    (name,) = pending_files()
    assert name.startswith(f"{path.stem}_{ti.CLIENT}_외1_")


def test_retry_wait_not_handed_off_until_final(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", "login"))
    assert auto(rig, path.name)[0] == "재시도 대기" and pending_files() == []
    _age(rig, path.name, 6)
    rig.cycle()                                                     # 재시도도 실패 → 그때 인계
    assert len(pending_files()) == 1 and notifier.sent[-1].endswith(HANDOFF)


def test_retry_success_never_handed_off(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", "login"))
    _age(rig, path.name, 6)
    rig.up = FakeUploader()
    rig.cycle()
    assert rig.col("status") == [ST_ISSUED] and pending_files() == []


def test_human_close_with_ai_author_moves_to_done(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", "save"))
    (name,) = pending_files()
    rig.set(2, "author", "AI")                                      # 사람이 메인 PC에서 올리고 작성자 AI
    rig.cycle()
    rig.cycle()
    assert rig.col("status") == [ST_ISSUED]
    assert pending_files() == [] and (base() / "처리완료" / name).exists()
    assert listing().startswith("미업로드 없음") and handoff.count_pending(rig.w.con) == 0


def test_human_own_author_moves_to_done(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", "save"))
    (name,) = pending_files()
    rig.set(2, "author", "송지호")
    rig.cycle()
    rig.cycle()
    assert pending_files() == [] and (base() / "처리완료" / name).exists()


def test_outbox_archive_moves_to_done(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", "save"))
    (name,) = pending_files()
    archive_manual(rig.w.con, tmp_path, path.name)
    rig.cycle()
    assert pending_files() == [] and (base() / "처리완료" / name).exists()


def test_later_upload_success_moves_to_done(tmp_path):
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", "save"))
    rig.w.con.execute("UPDATE issue_files SET uploaded_at='2026-11-30T13:00:00', auto_status='성공'")
    rig.w.con.commit()
    rig.cycle()
    assert pending_files() == [] and len(list((base() / "처리완료").glob("*.xls"))) == 1


def test_dropbox_unavailable_does_not_stop(tmp_path, monkeypatch):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    monkeypatch.setattr(handoff, "DEFAULT_DIR", str(blocker / "00_AGENT"))   # 폴더를 만들 수 없음
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", "save"))
    assert notifier.sent == [f"[삼화AI] 자동 업로드 실패(저장) — 직접 업로드 필요: {path.name}"]   # 안내 없이 문자는 감
    assert path.exists() and handoff.count_pending(rig.w.con) == 0
    rig.cycle()                                                     # 다음 바퀴도 멈추지 않음


def test_creates_missing_folder(tmp_path):
    assert not base().exists()
    go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", "save"))
    assert (base() / "미업로드" / "_목록.txt").exists()


def test_startup_sweep_hands_off_existing_failures_once(tmp_path, monkeypatch):
    blocker = tmp_path / "off"
    blocker.write_text("x")
    monkeypatch.setattr(handoff, "DEFAULT_DIR", str(blocker / "00_AGENT"))   # 실패 당시 드롭박스 꺼짐
    rig, path = go(ti.A_ROWS, tmp_path, uploader=FakeUploader("실패", "save"))
    assert handoff.count_pending(rig.w.con) == 0
    monkeypatch.setattr(handoff, "DEFAULT_DIR", str(tmp_path / "Dropbox" / "00_AGENT"))
    rig.iss = Issuer(rig.iss.cfg, rig.w.con, today=ti.TODAY)        # 에이전트 재시작
    rig.iss.web_uploader_factory = lambda: rig.up
    rig.iss.web_headless = lambda: False
    rig.cycle()
    assert len(pending_files()) == 1 and handoff.count_pending(rig.w.con) == 1
    assert rig.db("SELECT handoff_reason FROM issue_files")[0][0] == "저장"
    rig.cycle()
    assert len(pending_files()) == 1                                # 한 번만


def test_handoff_dir_disabled(tmp_path):
    assert handoff.handoff_dir({"issue": {"handoff_dir": ""}}) is None
    assert handoff.sms_suffix({"issue": {"handoff_dir": False}}) == ""
    assert handoff.handoff_dir({}) == Path(handoff.DEFAULT_DIR)
