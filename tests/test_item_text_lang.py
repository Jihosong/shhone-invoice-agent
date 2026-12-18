"""Y열 품목명 인도네시아어 차단 강화 (item_text: stop_words 구간 · 알파벳 연속 낱말 · 언어 판정 AI)."""
import json
from datetime import date
from types import SimpleNamespace

import pytest
from loguru import logger

import item_text as it
from cases import DbLine, LineIndex

REG = "111-11-11111"
CUT = date(2026, 12, 15)


def row(e="", d="", q="", u="45000", client="가사"):
    return it.RowText(client, REG, d, e, "", q, u)


class SeqAI:
    """anthropic 흉내 — 부를 때마다 다음 답."""

    def __init__(self, *answers):
        self.answers, self.calls, self.messages = list(answers), [], self

    def create(self, **kw):
        self.calls.append(kw)
        a = self.answers.pop(0) if self.answers else "없음"
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=a)], stop_reason="end_turn",
                               usage=SimpleNamespace(input_tokens=100, output_tokens=5))


def writer(tmp_path, fake):
    return it.NameWriter(client=fake, log_path=tmp_path / "ai.jsonl", daily_limit=None)


@pytest.fixture
def logs():
    got = []
    hid = logger.add(lambda m: got.append(m.record["message"]), level="INFO")
    yield got
    logger.remove(hid)


# ---------------------------------------------------------------- a) stop_words 구간
@pytest.mark.parametrize("text,kept", [
    ("Coba Ø33.12 dihoning", ""),
    ("SUS304 Ø45 HOLE 2EA / coba Ø33.12 dihoning", "SUS304 Ø45 HOLE 2EA"),
    ("Ø50 막힘 (jangan sampai rusak)", "Ø50 막힘"),
    ("Ø60 +0~0.02 / mendekati 60.02, halus", "Ø60 +0~0.02"),
    ("ukurannya Ø40 harus pas", ""),                       # -nya 붙은 꼴
    ("Ø30 dicuci\nSUS 막힘", "SUS 막힘"),                   # di- 붙은 꼴, 줄바꿈 구간
    ("Ø45 · Selesai besok", "Ø45"),
    ("Ø70; tolong cek angka", "Ø70"),
])
def test_stop_word_segments_dropped_whole(text, kept):
    assert it.strip_foreign(text) == kept


def test_honing_alone_is_kept():
    assert it.strip_foreign("honing Ø50") == "honing Ø50"
    assert it.foreign_segments("honing Ø50") == []


def test_stop_words_loaded_from_glossary(tmp_path):
    words = it.stop_words()
    assert {"coba", "dihoning", "mendekati", "oli", "gauge"} <= words and "honing" not in words
    g = tmp_path / "g.yaml"
    g.write_text("stop_words: [tipis]\n", encoding="utf-8")
    assert it.strip_foreign("Ø40 / tipis", g) == "Ø40"


# ---------------------------------------------------------------- b) 알파벳 낱말 2개 이상 연속
def test_two_unknown_alpha_words_dropped_tech_kept():
    assert it.strip_foreign("Ø45 tipis sekali / SUS304 Ø45 HOLE 2EA") == "SUS304 Ø45 HOLE 2EA"
    for t in ("SUS304 Ø45 HOLE 2EA", "S45C KEY TAP M10", "STKM Ø80 PIPE L 300", "ID Ø40 OD Ø50 Ra 0.4",
              "SCM440 PCD 120 R 5 C 1"):
        assert it.strip_foreign(t) == t, t


def test_client_and_history_english_kept():
    hist = LineIndex.build([DbLine(1, date(2026, 11, 1), "HANWHA(한화)", REG, "CYLINDER BODY", "", 1, 1, 1, 80.0,
                                   None)])
    ok = it.known_words(hist)
    assert it.strip_foreign("CYLINDER BODY Ø80", ok=ok) == "CYLINDER BODY Ø80"
    assert it.strip_foreign("CYLINDER BODY Ø80") == ""      # 화이트리스트 없으면 빠짐
    assert it.strip_foreign("DAEJIN HYDRAULIC Ø50", ok=it.english_words(["대진유압(DAEJIN HYDRAULIC)"])) \
        == "DAEJIN HYDRAULIC Ø50"


# ---------------------------------------------------------------- 작성기 연결
def test_compose_drops_segment_and_logs(tmp_path, logs):
    got = it.compose(row(e="SUS304 Ø45 HOLE 2EA", d="Coba Ø33.12 dihoning"), LineIndex.build([]), CUT)
    assert "coba" not in got.text.lower() and "dihoning" not in got.text.lower()
    assert "SUS" in got.text
    assert any('[품목 제외: ID "Coba Ø33.12 dihoning"]' in m for m in logs)


def test_compose_ai_never_sees_indonesian(tmp_path):
    fake = SeqAI("SUS 시린더호닝")
    it.compose(row(e="SUS304 Ø45 HOLE 2EA", q="jangan sampai rusak / 막힘"), LineIndex.build([]), CUT,
               writer(tmp_path, fake))
    msg = fake.calls[0]["messages"][0]["content"]
    assert "jangan" not in msg and "rusak" not in msg and "막힘" in msg


def test_lang_check_removes_flagged_word(tmp_path):
    fake = SeqAI("SUS 시린더호닝 (tipis)", "tipis")
    got = it.compose(row(e="SUS304 Ø45 / 1개"), LineIndex.build([]), CUT, writer(tmp_path, fake))
    assert got.text == "SUS 호닝 임가공"   # 시트·과거에 실린더 없음 → '호닝 임가공'
    assert len(fake.calls) == 2 and fake.calls[1]["max_tokens"] <= 200
    recs = [json.loads(x) for x in (tmp_path / "ai.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["source"] for r in recs] == ["item_text", "item_text_lang"]


def test_lang_check_skipped_when_only_tech_words(tmp_path):
    fake = SeqAI("SUS HOLE 시린더호닝")
    got = it.compose(row(e="SUS304 Ø45 HOLE 2EA"), LineIndex.build([]), CUT, writer(tmp_path, fake))
    assert "HOLE" in got.text and len(fake.calls) == 1     # 화이트리스트 밖 낱말 없음 → 언어 판정 안 부름


def test_lang_check_cannot_remove_part_number(tmp_path):
    fake = SeqAI("재생호닝 STO-401 (bagus)", "STO, bagus")
    got = it.compose(row(e="재생호닝 STO-401 Ø30 +0~0.02 / 150 / 1개"), LineIndex.build([]), CUT, writer(tmp_path, fake))
    assert "STO-401" in got.text and "bagus" not in got.text


def test_rules_version_bumped_for_rewrite():
    assert it.RULES_VERSION == "v4"    # 에이전트가 쓴 옛 Y(사람이 안 고친 것)만 첫 바퀴에 새 규칙으로 다시 씀
