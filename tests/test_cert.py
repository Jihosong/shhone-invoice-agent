"""성적서(cert/): 가짜 스캔(빈 양식을 코드로 만들고 칸에 글꼴 글자를 그려 회전·배율) → 정렬·QR·칸 자르기·정규화·
이어 번호·확인 판정·감시·명령. 비전은 가짜 클라이언트 — 실제 API·DB·폴더 안 건드림."""
import json
import os
import re
import sqlite3
from datetime import date, datetime
from decimal import Decimal as D
from types import SimpleNamespace

import cv2
import numpy as np
import pymupdf
import pytest
from PIL import Image, ImageDraw, ImageFont

import notifier
import watcher
from cert import CertError, align, cli, clients, forms, itemname, output, printing, products, reader, sheetrows, store, values, watch
from cert import blanks as blank_store
from cert.vision import CONF_OK, INK_MIN, CertVision, VisionError, montage

DAY = date(2026, 12, 16)


# ---------------------------------------------------------------- 가짜 스캔·가짜 비전
@pytest.fixture(scope="module")
def blanks(tmp_path_factory):
    """종류 → 300dpi 빈 양식 그림 (BGR)."""
    path = forms.blank_pdf(tmp_path_factory.mktemp("cert") / "all.pdf", list(forms.KINDS))
    return dict(zip(forms.KINDS, align.load_pages(path)))


def scan(blanks, kind, cells, angle=0.0, scale=1.0, turn=0, version=None):
    """빈 양식에 글자를 써 넣고 스캐너 유리(A4보다 조금 큼) 위에 삐딱하게 놓은 그림."""
    im = Image.fromarray(cv2.cvtColor(blanks[kind], cv2.COLOR_BGR2RGB))
    d = ImageDraw.Draw(im)
    for fid, s in cells.items():
        x, t, w, h = forms.load_layout(kind, version)["fields"][fid]["rect"]
        size = int(min(h * 0.62, 4.2) * align.PX)
        font = ImageFont.truetype(forms.FONT_FILES["KR"], size)
        while d.textlength(s, font=font) > (w - 1) * align.PX and size > 12:
            size -= 1
            font = ImageFont.truetype(forms.FONT_FILES["KR"], size)
        d.text(((x + w / 2) * align.PX, (t + h / 2) * align.PX), s, font=font, fill=(20, 30, 120), anchor="mm")
    a = cv2.copyMakeBorder(cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2BGR), 110, 110, 110, 110, cv2.BORDER_CONSTANT,
                           value=(250, 250, 250))
    h, w = a.shape[:2]
    a = cv2.warpAffine(a, cv2.getRotationMatrix2D((w / 2, h / 2), angle, scale), (w, h), borderValue=(250, 250, 250))
    return np.rot90(a, turn).copy() if turn else a


def save_pdf(path, imgs):
    pages = [Image.fromarray(cv2.cvtColor(i, cv2.COLOR_BGR2RGB)) for i in imgs]
    pages[0].save(path, save_all=True, append_images=pages[1:], resolution=300)
    stamp = datetime(2026, 12, 16, 15, 0).timestamp()
    os.utime(path, (stamp, stamp))
    return path


class FakeClaude:
    """쪽마다 정해 둔 글자를 답함. low = {칸ID: 1차 conf}, fixed = {칸ID: 2차(Sonnet) 답}, wrong = {칸ID: 1차 글자}."""

    def __init__(self, pages, low=None, fixed=None, wrong=None, fail=(), pick=""):
        self.pick = pick
        self.pages, self.low, self.fixed, self.wrong = pages, low or {}, fixed or {}, wrong or {}
        self.fail = set(fail)
        self.page, self.calls = -1, []
        self.messages = self

    def create(self, **kw):
        text = kw["messages"][0]["content"][1]["text"]
        ids = [ln.split(":")[0] for ln in text.splitlines()[1:]]
        second = "sonnet" in kw["model"]
        self.calls.append((kw["model"], ids, kw))
        if kw["model"] in self.fail:
            raise ConnectionError("끊김")
        if not second and "insp_y" in ids:
            self.page += 1
        cells = []
        for i in ids:
            s, conf = self.pages[self.page].get(i, ""), 0.97
            if second:
                s, conf = self.fixed.get(i, (s, conf))
            else:
                s, conf = self.wrong.get(i, s), self.low.get(i, conf)
            cells.append({"id": i, "text": s, "conf": conf})
        return SimpleNamespace(stop_reason="end_turn", usage=SimpleNamespace(input_tokens=1000, output_tokens=200),
                               content=[SimpleNamespace(type="text", text=json.dumps({"cells": cells, "client_pick": self.pick}))])


def vis(tmp_path, pages, **kw):
    fake = FakeClaude(pages, **kw)
    return CertVision(client=fake, log_path=tmp_path / "ai.jsonl"), fake


def master(*names, aliases=None):
    return watcher.ClientMaster([(n, f"100-00-{i:05d}", 5, "2026-12-01", None) for i, n in enumerate(names)],
                                aliases, DAY)


MASTER = ("주식회사 해길상사", "태승기계", "코리아 나까조(주)", "씨에스엠", "대한정밀", "(주)한빛유압기계")
OLD_IN = {"in_y": "2026", "in_m": "12", "in_d": "14"}         # 옛 버전 종이에만 있는 입고일자
DATES = {"insp_y": "2026", "insp_m": "12", "insp_d": "16"}
HH = {**DATES, "spec": "Ø45.43 +0~+0.05", "qty": "500개", "tol_hint": "45.43 +0~+0.05", "ra_lo": "1.7", "ra_hi": "2.0",
      "ang_hint": "25"}


def h_rows(n, start=1):
    out = {}
    for i in range(start, start + n):
        out.update({f"r{i}_tol": f"+0.0{i}" if i < 6 else "+0.01", f"r{i}_ra1": "1.7", f"r{i}_ra2": "1.8",
                    f"r{i}_ra3": "1.9", f"r{i}_ang": "25"})
    return out


def t_page(base="57.15", lo="0", hi="0.03", n=2, **over):
    out = {**DATES, "tol_base": base, "tol_lo": lo, "tol_hi": hi if hi[0] in "+-0" and hi[:2] != "0." else "+" + hi, "ra_lo": "0.2", "ra_hi": "0.4", "ang_hint": "60"}
    for i in range(1, n + 1):
        out[f"r{i}_ra"] = "0.3"
        for ax in "XY":
            for c in "ABC":
                out[f"r{i}_{ax}_{c}"] = "+0.02"
    return {**out, **over}


def read(tmp_path, blanks, kind_pages, m=None, items=(), **kw):
    imgs = [scan(blanks, k, c, 1.3 if i % 2 else -1.1, 0.98) for i, (k, c) in enumerate(kind_pages)]
    path = save_pdf(tmp_path / "scan.pdf", imgs)
    v, fake = vis(tmp_path, [c for _, c in kind_pages], **kw)
    return reader.read_file(path, v, m or master(*MASTER), items), fake


# ---------------------------------------------------------------- 양식
def _geometry(page):
    mm = 25.4 / 72
    lines = sorted((g["type"], *(round(v * mm, 1) for v in g["rect"])) for g in page.get_drawings())
    images = sorted(tuple(round(v * mm, 1) for v in page.get_image_rects(i[0])[0]) for i in page.get_images())
    return lines, images


def test_blank_forms_same_geometry_as_reference(tmp_path):
    """v1 은 참고 PDF(확정 시안)와 선·표·그림·도장·QR·코너마크 자리가 같음 (글꼴만 다름)."""
    with pymupdf.open(forms.blank_pdf(tmp_path / "b.pdf", list(forms.DRAFT_PDF), version="v1")) as mine, \
            pymupdf.open(forms.ASSETS / "reference_blank_v1.pdf") as ref:
        assert len(mine) == len(ref) == 7
        for kind, a, b in zip(forms.DRAFT_PDF, mine, ref):
            assert _geometry(a) == _geometry(b), kind
            assert "".join(a.get_text().split()) and "Malgun" in str(a.get_fonts())


def test_layout_json_matches_code():
    counts = {}
    for kind in forms.KINDS:
        lay = forms.load_layout(kind)
        for v in forms.readable(kind):
            assert forms.load_layout(kind, v) == json.loads(json.dumps(forms.build_layout(kind, v))), \
                f"{kind}-{v}: python -m cert.forms 로 다시 만들 것"
        counts[kind] = len(lay["fields"])
        for fid, f in lay["fields"].items():
            x, t, w, h = f["rect"]
            assert w > 3 and h > 3 and 0 < x and x + w <= 196 and t + h < 290, fid
    assert counts == {"A": 16, "AC": 16, "P": 21, "H": 42, "T": 90, "M": 16, "C": 16, "S": 90, "AM": 91, "ACM": 91}


def test_haegil_v2_moves_table_off_the_qr():
    """H-v2: 표 칸만 4mm 위로, 머리글·QR 은 그대로, 어느 칸도 QR 과 안 겹침."""
    v1, v2 = forms.load_layout("H", "v1"), forms.load_layout("H", "v2")
    assert (v1["version"], v2["version"]) == ("v1", "v2") and (forms.LAYOUTS / "H-v2.json").is_file()
    assert v1["qr"] == v2["qr"] and v1["fields"].keys() == v2["fields"].keys()
    for fid, a in v1["fields"].items():
        (x, t, w, h), b = a["rect"], v2["fields"][fid]["rect"]
        up = 0 if a["group"] == "head" else 4
        assert b == pytest.approx([x, t - up, w, h]), fid

    def over(lay):
        x, t, w, h = lay["qr"]
        return [k for k, f in lay["fields"].items() if f["rect"][0] < x + w and f["rect"][0] + f["rect"][2] > x
                and f["rect"][1] < t + h and f["rect"][1] + f["rect"][3] > t]
    assert over(v1) == ["r6_ang"] and over(v2) == []
    for kind, version in (("A", "v3"), ("H", "v4")):
        with pytest.raises(KeyError):
            forms.load_layout(kind, version)


def test_newest_forms_have_one_date_and_move_up(tmp_path):
    """7종 마지막 버전: 입고일자 없음, 검사일자가 그 자리로, 아래는 모두 6.5mm 위로. 해길 6행 각도와 QR 사이 6mm 이상."""
    assert {k: forms.versions(k)[-1] for k in forms.KINDS} == {
        "A": "v2", "AC": "v2", "P": "v2", "H": "v3", "T": "v3", "M": "v2", "C": "v2", "S": "v1", "AM": "v1", "ACM": "v1"}
    for kind in forms.DRAFT_PDF:
        prev, last = forms.versions(kind)[-2:]
        a, lay = forms.load_layout(kind, prev), forms.load_layout(kind)
        assert a["fields"].keys() - lay["fields"].keys() == set(OLD_IN)
        assert lay["qr"][1] == a["qr"][1] - (6.5 if kind == "T" else 0)
        for fid, f in lay["fields"].items():
            old = a["fields"][fid]
            up = 0 if fid == "client" else 6.5
            assert f["rect"][1] == pytest.approx(old["rect"][1] - up), (kind, fid)
            if f["group"] != "hint" or kind == "T":
                assert f["rect"] == pytest.approx([old["rect"][0], old["rect"][1] - up, *old["rect"][2:]]), (kind, fid)
        for version, n in ((prev, 1), (last, 0)):
            with pymupdf.open(forms.blank_pdf(tmp_path / "b.pdf", kind, version=version)) as d:
                assert d[0].get_text().count("입고일자") == n and "검사일자" in d[0].get_text()
    h = forms.load_layout("H")
    x, t, w, hh = h["fields"]["r6_ang"]["rect"]
    assert h["qr"][1] - (t + hh) >= 6


@pytest.mark.parametrize("kind", ["P", "H"])
def test_hint_brackets_are_wider(kind):
    """괄호 빈칸: 공차 22칸, 조도 앞뒤 똑같이 11칸, 각도 12칸 — 머리글 칸 안에 들어감."""
    prev, last = (forms.load_layout(kind, v)["fields"] for v in forms.versions(kind)[-2:])
    w = {k: last[k]["rect"][2] for k in ("tol_hint", "ra_lo", "ra_hi", "ang_hint")}
    assert w["ra_lo"] == w["ra_hi"] and all(w[k] > prev[k]["rect"][2] * 1.3 for k in w)
    for k, col in (("tol_hint", "r1_tol"), ("ang_hint", "r1_ang")):
        x, cw = last[col]["rect"][0], last[col]["rect"][2]
        assert x + 9 < last[k]["rect"][0] and last[k]["rect"][0] + w[k] + 3 < x + cw


@pytest.mark.parametrize("kind", list(forms.DRAFT_PDF))
def test_old_sheets_still_read_without_incoming_date(tmp_path, kind):
    """지난 버전 종이의 입고일자는 AI 에 안 보내고, 값·검토·제출용에도 없음."""
    version = forms.versions(kind)[-2]
    page = {kind: align.load_pages(forms.blank_pdf(tmp_path / "b.pdf", kind, version=version))[0]}
    cells = {**DATES, **OLD_IN}
    v, fake = vis(tmp_path, [cells])
    img = scan(page, kind, cells, 1.0, 0.98, version=version)
    assert align.align(img).version == version
    (r,) = reader.read_file(save_pdf(tmp_path / "s.pdf", [img]), v, master(*MASTER))
    assert r.day == DAY and not any(set(OLD_IN) & set(ids) for _, ids, _ in fake.calls)
    assert not any(k in p for p in r.pages for k in OLD_IN) and not any("입고" in t.label for t in r.tiles)
    with pymupdf.open(output.write(r, tmp_path / "o")[0]) as d:
        assert "입고일자" not in d[0].get_text()


# ---------------------------------------------------------------- 칸이 인쇄된 선과 맞는지·잘못 찍힌 QR
def _dark_near(gray, x0, t0, x1, t1):
    """mm 자리 안에서 어두운 점이 있는 줄·칸의 비율 (긴 쪽을 따라). 선이 지나가면 1 에 가까움."""
    a = gray[round(t0 * align.PX):round(t1 * align.PX), round(x0 * align.PX):round(x1 * align.PX)] < 170
    return float(a.any(axis=0 if x1 - x0 > t1 - t0 else 1).mean())


def check_boxes(al):
    """표 칸은 네 변에 테두리, 머리글·Tolerance 칸은 바닥에 밑줄, 괄호 칸은 양옆에 인쇄 글자, 안쪽은 빈칸."""
    lay = forms.load_layout(al.kind, al.version)
    g, d = cv2.cvtColor(al.img, cv2.COLOR_BGR2GRAY), 0.5
    for fid, f in lay["fields"].items():
        (x, t, w, h), name = f["rect"], f"{al.kind}-{al.version} {fid}"
        if f["border"]:
            for side in ((x + 1, t - d, x + w - 1, t + d), (x + 1, t + h - d, x + w - 1, t + h + d),
                         (x - d, t + 1, x + d, t + h - 1), (x + w - d, t + 1, x + w + d, t + h - 1)):
                assert _dark_near(g, *side) > 0.9, name          # H 6행 각도 아래 선은 QR 흰 바탕이 조금 덮음
        elif f["group"] == "head" or al.kind in forms.TAG_FORMS:
            assert _dark_near(g, x + 1, t + h - 1.2, x + w - 1, t + h + 1) > 0.8, name
        else:
            for a, b in ((x - 3, x - 0.1), (x + w + 0.1, x + w + 3)):
                assert (g[round(t * align.PX):round((t + h) * align.PX), round(a * align.PX):round(b * align.PX)] < 170).any(), name
        if "fixed" not in f and not (al.kind == "H" and al.version in ("v0", "v1") and fid == "r6_ang"):   # H-v1 6행 각도는 QR 과 겹침
            assert align.ink_mm2(al.img, (x, t, w, h - (0 if f["border"] else 0.9)), f["border"]) < INK_MIN, name


@pytest.mark.parametrize("kind,version", [(k, v) for k in forms.KINDS for v in forms.versions(k)])
def test_boxes_sit_on_printed_lines(tmp_path, kind, version):
    """빈 양식을 그려 래스터·정렬 → JSON 칸 자리에 인쇄된 선이 실제로 있음 (10종, 모든 버전)."""
    page = align.load_pages(forms.blank_pdf(tmp_path / "b.pdf", kind, version=version))[0]
    al = align.align(scan({kind: page}, kind, {}, 1.0, 0.98))
    assert (al.kind, al.version, al.note) == (kind, version, "")
    check_boxes(al)


def test_boxes_check_catches_wrong_form(blanks):
    al = align.align(blanks["T"])
    with pytest.raises(AssertionError):
        check_boxes(align.Aligned(al.img, "A", "v1"))             # TEST1.pdf 에서 난 일: 태승 종이를 A 칸으로 자름


def test_draft_sheets_with_wrong_qr_are_read_as_printed(tmp_path):
    """시안 PDF 는 7쪽 QR 이 모두 A-v1 — 인쇄된 그림·표로 종류를 알아내고, 글꼴 폭이 다른 괄호 칸은 v0 자리로."""
    pages = align.load_pages(forms.ASSETS / "reference_blank_v1.pdf")
    for kind, page in zip(forms.DRAFT_PDF, pages):
        assert align.read_qr(align.warp(page, align.find_marks(page))) == "SHHONE-CERT|form=A-v1"
        al = align.align(scan({kind: page}, kind, {}, -1.2, 0.97, version="v1"))
        assert (al.kind, al.version) == (kind, "v0" if kind in "PHT" else "v1")
        assert bool(al.note) == (kind != "A")
        check_boxes(al)
    cells = t_page(n=2)
    v, _ = vis(tmp_path, [cells])
    path = save_pdf(tmp_path / "t.pdf", [scan({"T": pages[4]}, "T", cells, 0.8, version="v0")])
    (r,) = reader.read_file(path, v, master(*MASTER))
    assert r.kind == "T" and not r.checks and r.pages[0]["r2_Y_C"] == "+0.02"
    assert len(r.notes) == 1 and "T 양식" in r.notes[0]
    r.notes[0].encode("cp949")                                    # 파이프로 받는 콘솔에서도 찍힘


def test_a_qr_on_unknown_print_goes_to_human(tmp_path):
    a = align.load_pages(forms.blank_pdf(tmp_path / "b.pdf", "A", version="v1"))[0]
    a[int(100 * align.PX):int(266 * align.PX), int(14 * align.PX):int(196 * align.PX)] = 255     # 표·그림이 없는 종이
    with pytest.raises(CertError, match="QR 다름"):
        align.align(a)


@pytest.mark.parametrize("version", ["v1", "v2", "v3"])
def test_haegil_both_versions_are_read(tmp_path, version):
    """이미 인쇄한 v1 종이도 QR 버전대로 읽고, 제출용은 새 양식으로."""
    page = {"H": align.load_pages(forms.blank_pdf(tmp_path / "b.pdf", "H", version=version))[0]}
    cells = {**HH, **h_rows(6)}
    img = scan(page, "H", cells, 1.2, 0.98, version=version)
    assert align.align(img).version == version
    v, _ = vis(tmp_path, [cells])
    (r,) = reader.read_file(save_pdf(tmp_path / "s.pdf", [img]), v, master(*MASTER))
    assert not r.checks and r.pages[0]["r6_ang"] == "25°" and r.pages[0]["r6_tol"] == "+0.01"
    lay = forms.load_layout("H", version)
    done, empty = align.align(img).img, align.align(page["H"]).img
    for k in h_rows(6):
        f = lay["fields"][k]
        assert align.ink_mm2(done, f["rect"], f["border"], lay["qr"]) >= INK_MIN, k
        assert align.ink_mm2(empty, f["rect"], f["border"], lay["qr"]) < INK_MIN, k


def test_filled_uses_same_boxes_and_has_no_corner_marks(tmp_path):
    cells = {**HH, **h_rows(6), "note": "비고 [확인] 글"}
    pdf = forms.filled_pdf(tmp_path / "f.pdf", "H", [cells], "SH-H-20261216-ABC123", "SHHONE QC Report SH-H")
    with pymupdf.open(pdf) as doc:
        text = doc[0].get_text()
        assert "SH-H-20261216-ABC123" in text and "[확인]" not in text and "현장 기록용" not in text
        r = doc[0].search_for("+0.03")[0]           # 공차 3행 값이 그 칸 안에
        x, t, w, h = (v * 72 / 25.4 for v in forms.load_layout("H")["fields"]["r3_tol"]["rect"])
        assert x < r.x0 and r.x1 < x + w and t < r.y0 + 2 and r.y1 - 2 < t + h
    img = align.load_pages(pdf)[0]
    assert align.find_marks(img) is None
    assert align.read_qr(img) == "SHHONE QC Report SH-H"


def test_cmd_blank(tmp_path, capsys):
    assert cli.cmd_blank("t", 3, str(tmp_path / "o")) == 0
    with pymupdf.open(next((tmp_path / "o").glob("*.pdf"))) as d:
        assert len(d) == 3
    assert [p.name for p in (tmp_path / "o").iterdir()] == [f"빈양식_T_{forms.versions('T')[-1]}_3장.pdf"]
    assert cli.cmd_blank("Z") == 1 and "모르는 양식" in capsys.readouterr().out


BLANK_NAMES = {f"빈양식_{k}_{forms.versions(k)[-1]}.pdf" for k in forms.KINDS} | {"빈양식_전체.pdf"}


def test_cmd_blank_default_folder_gets_all_kinds(tmp_path, capsys):
    cfg = {"cert": {"blank_dir": str(tmp_path / "빈성적서")}}
    assert cli.cmd_blank(cfg=cfg) == 0
    assert {p.name for p in (tmp_path / "빈성적서").iterdir()} == BLANK_NAMES
    assert capsys.readouterr().out.count("저장") == 11
    assert cli.cmd_blank("T", 2, cfg=cfg) == 0
    assert {p.name for p in (tmp_path / "빈성적서").iterdir()} == BLANK_NAMES | {blank_store.file_name("T", 2)}
    assert capsys.readouterr().out.count("그대로") == 11
    assert cli.cmd_blank(cfg={"cert": {"blank_dir": ""}}) == 0 and len(list((cli.OUT / "blank").iterdir())) == 11


def test_blank_dir_config():
    real = watcher.load_config()["cert"]["blank_dir"]
    assert real.endswith("\\00_AGENT\\성적서\\빈성적서")
    assert blank_store.blank_dir({}).name == "빈성적서" and blank_store.blank_dir({"cert": {"blank_dir": ""}}) is None


def test_blanks_rewrite_only_changed(tmp_path):
    s = blank_store.save(tmp_path)
    assert {p.name for p in s.written} == BLANK_NAMES and not s.errors
    with pymupdf.open(tmp_path / "빈양식_전체.pdf") as d:
        assert len(d) == 10
    assert align.read_qr(align.load_pages(tmp_path / blank_store.file_name("T"))[0]).endswith(f"T-{forms.versions('T')[-1]}")
    for p in s.files:
        os.utime(p, (1e9, 1e9))
    (tmp_path / blank_store.file_name("A")).write_bytes(b"old")
    s = blank_store.save(tmp_path)
    assert [p.name for p in s.written] == [blank_store.file_name("A")] and len(s.files) == 11
    assert (tmp_path / "빈양식_전체.pdf").stat().st_mtime == 1e9


def test_blanks_old_versions_move(tmp_path):
    for n in ("빈양식_T_v1.pdf", "빈양식_T_v1_3장.pdf", "빈양식_T_v99.pdf", "빈양식_메모.pdf", "다른파일_T_v1.pdf"):
        (tmp_path / n).write_bytes(b"x")
    (tmp_path / "이전버전").mkdir()
    (tmp_path / "이전버전" / "빈양식_T_v1.pdf").write_bytes(b"before")
    s = blank_store.save(tmp_path)
    assert sorted(p.name for p in (tmp_path / "이전버전").iterdir()) == [
        "빈양식_T_v1 (2).pdf", "빈양식_T_v1.pdf", "빈양식_T_v1_3장.pdf"]
    assert (tmp_path / "이전버전" / "빈양식_T_v1.pdf").read_bytes() == b"before" and len(s.moved) == 2
    assert {p.name for p in tmp_path.glob("*.pdf")} == BLANK_NAMES | {
        "빈양식_T_v99.pdf", "빈양식_메모.pdf", "다른파일_T_v1.pdf"}


def test_blanks_locked_file_does_not_stop_others(tmp_path, monkeypatch):
    real = type(tmp_path).write_bytes

    def locked(self, data):
        if self.name == blank_store.file_name("A"):
            raise PermissionError("열려 있음")
        return real(self, data)
    monkeypatch.setattr(type(tmp_path), "write_bytes", locked)
    s = blank_store.save(tmp_path)
    assert len(s.written) == 10 and s.errors == [f"{blank_store.file_name('A')} 저장 실패 (PermissionError)"]


def test_blanks_at_start(tmp_path, monkeypatch):
    cfg = {"cert": {"enabled": False, "blank_dir": str(tmp_path / "성적서" / "빈성적서")}}
    assert blank_store.at_start(cfg) is None and not (tmp_path / "성적서").exists()      # 드롭박스 없는 PC
    (tmp_path / "성적서").mkdir()
    assert len(blank_store.at_start(cfg).written) == 11 and blank_store.at_start(cfg).written == []
    assert blank_store.at_start({"cert": {"blank_dir": ""}}) is None
    monkeypatch.setattr(blank_store, "save", lambda folder: 1 / 0)
    assert blank_store.at_start(cfg) is None                                             # 에이전트는 계속


@pytest.mark.parametrize("dry", [False, True])
def test_run_loop_saves_blanks_at_start(monkeypatch, dry):
    import argparse

    import agent

    class Stop(Exception):
        pass

    def stop(*a):
        raise Stop
    seen, cfg = [], {"common": {}}
    monkeypatch.setattr(agent, "_pipeline", lambda d: (cfg, SimpleNamespace(con=None), None, None))
    monkeypatch.setattr(agent, "_guarded", stop)
    monkeypatch.setattr(blank_store, "at_start", seen.append)
    with pytest.raises(Stop):
        agent._run_loop(argparse.Namespace(dry_run=dry, once=True))
    assert seen == ([] if dry else [cfg])


# ---------------------------------------------------------------- 정렬·QR·칸
@pytest.mark.parametrize("kind", list(forms.KINDS))
@pytest.mark.parametrize("angle,scale,turn", [(1.0, 1.05, 0), (-2.0, 0.95, 0), (2.0, 1.05, 2), (-1.5, 0.97, 1)])
def test_align_qr_and_crops(blanks, kind, angle, scale, turn):
    lay = forms.load_layout(kind)
    ids = [k for k, f in lay["fields"].items() if "fixed" not in f]
    cells = {k: "0.57" for k in ids[::2]}            # 한 칸 걸러 씀 → 이웃 칸과 안 섞이는지
    al = align.align(scan(blanks, kind, cells, angle, scale, turn))
    assert (al.kind, al.version) == (kind, forms.versions(kind)[-1])
    ink = {k: align.ink_mm2(al.img, lay["fields"][k]["rect"], lay["fields"][k]["border"], lay["qr"]) for k in ids}
    assert {k for k, v in ink.items() if v >= INK_MIN} == set(cells)
    g = cv2.cvtColor(al.img, cv2.COLOR_BGR2GRAY)     # 코너마크가 제자리 (0.3mm 안)
    for x, t in forms.MARKS:
        a = g[int((t - 2) * align.PX):int((t + 7) * align.PX), int((x - 2) * align.PX):int((x + 7) * align.PX)]
        ys, xs = np.nonzero(a < 120)
        assert abs(xs.mean() / align.PX - 4.5) < 0.3 and abs(ys.mean() / align.PX - 4.5) < 0.3


@pytest.mark.parametrize("kind", list(forms.KINDS))
def test_four_orientations_give_same_page(blanks, kind):
    """바로·90°·180°·270° 스캔 → QR 위치로 방향을 바로 세워 같은 쪽·같은 칸."""
    lay = forms.load_layout(kind)
    ids = [k for k, f in lay["fields"].items() if "fixed" not in f]
    cells = {k: "0.57" for k in ids[1::3]}
    got = []
    for turn in range(4):
        al = align.align(scan(blanks, kind, cells, 0.7, 1.0, turn))
        ink = {k for k in ids if align.ink_mm2(al.img, lay["fields"][k]["rect"], lay["fields"][k]["border"], lay["qr"]) >= INK_MIN}
        got.append(((al.kind, al.version), ink, cv2.cvtColor(al.img, cv2.COLOR_BGR2GRAY).astype(int)))
        assert align.qr_finders(al.img) == 3
    for g in got[1:]:
        assert g[:2] == got[0][:2] == ((kind, forms.versions(kind)[-1]), set(cells))
        assert np.abs(g[2] - got[0][2]).mean() < 3                       # 거의 같은 그림


@pytest.mark.parametrize("kind,pages", [("H", [{**HH, **h_rows(3)}]), ("T", [t_page(n=3, r1_tag="#1")])])
def test_four_orientations_read_same_values(tmp_path, blanks, kind, pages):
    out = []
    for turn in range(4):
        path = save_pdf(tmp_path / f"s{turn}.pdf", [scan(blanks, kind, pages[0], -0.8, 0.99, turn)])
        v, _ = vis(tmp_path, pages)
        (r,) = reader.read_file(path, v, master(*MASTER), [])
        out.append((r.kind, r.client, r.pages, r.checks))
    assert out[1:] == out[:1] * 3


def test_orientation_from_qr_position_even_if_unreadable(blanks):
    """QR 글자는 못 읽어도(가운데가 지워짐) 찾기 무늬 위치로 방향은 정함 → 바로 선 쪽이 첫 후보."""
    a = blanks["H"].copy()
    x, t, w, h = (int(v * align.PX) for v in forms.load_layout("H")["qr"])
    a[t + h // 2 - 25:t + h // 2 + 25, x + w // 2 - 25:x + w // 2 + 25] = 255    # 찾기 무늬(세 모서리)는 남김
    upright = align.warp(a, align.find_marks(a))
    for turn in (1, 2, 3):
        b = np.rot90(a, turn).copy()
        first = align.orient(b, align.find_marks(b))[0]
        assert align.qr_finders(first) == 3
        assert np.abs(cv2.cvtColor(first, cv2.COLOR_BGR2GRAY).astype(int)
                      - cv2.cvtColor(upright, cv2.COLOR_BGR2GRAY).astype(int)).mean() < 3


def test_perspective_is_corrected(blanks):
    a = scan(blanks, "M", {"X_A": "+0.02"})
    h, w = a.shape[:2]
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    m = cv2.getPerspectiveTransform(src, np.float32([[25, 10], [w - 8, 0], [w, h - 12], [0, h]]))
    al = align.align(cv2.warpPerspective(a, m, (w, h), borderValue=(250, 250, 250)))
    f = forms.load_layout("M")["fields"]
    assert align.ink_mm2(al.img, f["X_A"]["rect"], True) >= INK_MIN > align.ink_mm2(al.img, f["X_B"]["rect"], True)


def test_no_marks_or_no_qr(blanks):
    a = blanks["A"].copy()
    a[:200, :200] = 255
    with pytest.raises(CertError, match="정렬 실패"):
        align.align(a)
    b = blanks["A"].copy()
    x, t, w, h = (int(v * align.PX) for v in forms.load_layout("A")["qr"])
    b[t - 5:t + h + 5, x - 5:x + w + 5] = 255
    with pytest.raises(CertError, match="QR 못 읽음"):
        align.align(b)


def test_montage_fits_api_limit(blanks):
    from cert.vision import Cell
    al = align.align(blanks["T"])
    f = al and forms.load_layout("T")["fields"]
    m = montage([Cell(k, v["type"], align.crop(al.img, v["rect"])) for k, v in f.items() if v["group"] == "table"])
    assert max(m.shape) <= 2576 and -(-m.shape[0] // 28) * -(-m.shape[1] // 28) <= 4784


# ---------------------------------------------------------------- 정규화
@pytest.mark.parametrize("raw", ["Ø57.15 +0.025", "57.15+0.025", "φ57.15 + 0.025", "57.175", "+0.025", "0.025", "0,025",
                                 ".025", "57.15 0.025"])
def test_dev_same_result_either_way(raw):
    base = D("57.15")
    assert values.dev_value(raw, base, "57.15", True).text == "Ø57.15 +0.025"
    assert values.dev_value(raw, base, "57.15", False).text == "+0.025"


def test_dev_problems_keep_raw():
    base = D("57.15")
    for raw in ("5715", "75.15 +0.02", "60", "가.02", "5 7"):
        v = values.dev_value(raw, base, "57.15", False)
        assert v.problem and v.text == raw
    assert values.dev_value("n/a", base, "57.15", True).text == "N/A"
    assert values.dev_value("", base, "57.15", True).text == ""
    assert values.dev_value("-0.01", base, "57.15", False).text == "-0.01"
    assert values.dev_value("57.15", base, "57.15", False).text == values.dev_value("0", base, "57.15", False).text == "0"
    assert values.dev_value("+0.02", None, "", True).problem == "기준값 없음"


def test_ra_angle_tol():
    assert [values.ra_value(s).text for s in ("0.52", "Ra0.52", "Ra 0.52", "NA", "")] == ["Ra 0.52"] * 3 + ["N/A", ""]
    assert values.ra_value("052").problem                     # 소수점 빠짐
    assert [values.angle_value(s).text for s in ("30", "30°", "30도")] == ["30°"] * 3
    T = values.Tol
    assert values.parse_tol("Ø45.43+0~+0.05") == T(D("45.43"), D(0), D("0.05"), "45.43")
    assert values.parse_tol("Ra1.7 Ø45.43 0~+0.2") == T(D("45.43"), D(0), D("0.2"), "45.43")
    assert values.parse_tol("Ø25.4-0.0~-0.025") == T(D("25.4"), D("-0.025"), D("0.0"), "25.4")
    assert values.parse_tol("Ø45.5~45.53 Ra1.7 15도") == T(D("45.5"), D(0), D("0.03"), "45.5")
    assert values.parse_tol("Ø30 +0.03 / 720 × 2개") == T(D(30), D(0), D("0.03"), "30")
    assert values.parse_tol("Ø74(Ø74.5+0.0~Ø75+0.0)").base is None     # 기준값 둘 → 추측 안 함


PLUS = ("0.00~0.025", "0~+0.025", "+0.025~0", "+0~0.025", "+0~+0.025", "0,00~0,025")
MINUS = ("-0.025~0", "-0.025~-0", "0~-0.025", "-0~0.025", "-0.0~-0.025")


@pytest.mark.parametrize("raw", PLUS + MINUS)
def test_tolerance_range_zero_first_and_signed(raw):
    want = "+0~+0.025" if raw in PLUS else "-0~-0.025"
    lo, hi = (D(0), D("0.025")) if raw in PLUS else (D("-0.025"), D(0))
    assert values.norm_tol(raw) == (want, False)                       # 0 이 있으면 부호를 짐작해도 [확인] 아님
    assert values.norm_tol("Ø50.8 " + raw) == ("Ø50.8 " + want, False)
    assert values.norm_spec(f"Ø50,8 {raw}") == "Ø50.8 " + want
    assert values.parse_tol("Ø50.8 " + raw) == values.Tol(D("50.8"), lo, hi, "50.8")
    assert values.num_value(raw).text == want and values.num_value(raw).nums == (lo, hi)
    a, b = raw.split("~")
    p = values.pair_of(a, b)
    assert p.text == want and (p.lo, p.hi) == (lo, hi) and not any(p.unsigned)


def test_tolerance_range_mixed_unsigned_and_text():
    assert values.norm_tol("+0.02~-0.01") == ("-0.01~+0.02", False)          # 둘 다 0 아님: 작은 값이 앞
    assert values.norm_tol("+0.03~+0.01") == ("+0.01~+0.03", False)
    assert values.norm_tol("Ø25.4-0.0~-0.025") == ("Ø25.4-0~-0.025", False)  # 치수에 붙어 써도
    assert values.norm_tol("0.01~0.03", known=True) == ("+0.01~+0.03", True)  # 부호 없음 → + 로 보되 [확인]
    assert values.norm_tol("0.01~0.03") == ("0.01~0.03", False)               # 규격 글에선 공차인지 몰라 그대로
    assert values.pair_of("0.01", "0.03").unsigned == (True, True)
    assert values.pair_of("0.01", "0.03", plus=True).unsigned == (False, False)   # + 가 인쇄된 양식
    for keep in ("Ø45.5~45.53", "25~35°", "Ra0.8~1.0", "Ra 1.7~2.0", "720~730"):
        assert values.norm_tol(keep)[0] == keep
    assert values.tol_show(D("-0.025"), D(0)) == "-0~-0.025" and values.tol_show(D(0), D("0.05")) == "+0~+0.05"
    assert values.tol_show(D("-0.01"), D("0.02")) == "-0.01~+0.02"


def test_decimal_comma_and_ra_order():
    assert values.dev_value("0,025", D("57.15"), "57.15", False).text == "+0.025"
    assert values.dev_value("45,43", D("45.43"), "45.43", True).text == "Ø45.43 0"
    assert values.point("45,43 +0~+0,05") == "45.43 +0~+0.05"
    assert values.ra_value("0,4").text == "Ra 0.4"
    assert values.ra_value("Ra 0.3~0.2").text == "Ra 0.2~0.3" and values.ra_value("0.3~0.2").nums == (D("0.2"), D("0.3"))
    assert values.norm_ra("Ø45.43 Ra 0.3~0.2 30°") == "Ø45.43 Ra 0.2~0.3 30°"
    assert values.norm_ra("Ra0,3~0,2") == "Ra0.2~0.3" and values.norm_ra("Ra 0.3") == "Ra 0.3"
    assert values.norm_spec("Ø50.8 0~0.03 Ra0.4~0.2") == "Ø50.8 +0~+0.03 Ra0.2~0.4"
    assert values.parse_ra_range("Ra 0.3~0.2") == (D("0.2"), D("0.3"))
    assert values.ra_pair(D("0.3"), D("0.2")) == (D("0.2"), D("0.3")) and values.ra_pair(D("0.3"), None) == (D("0.3"), None)


def test_cert_types_use_same_rules(tmp_path):
    y = tmp_path / "t.yaml"
    y.write_text('types:\n  - {type: X1, dia: "45,43", tol: "0.00~0.05", len: 300, angle: "45°", ra: "2.0~1.7"}\n',
                 encoding="utf-8")
    (p,) = products.load(y)
    assert (p.tol.base, p.tol.lo, p.tol.hi, p.ra) == (D("45.43"), D(0), D("0.05"), (D("1.7"), D("2.0")))
    w = products.Written(values.parse_tol("Ø45.43 -0.05~0"), "45", (D("2.0"), D("1.7")))
    assert "Ø45.43 -0~-0.05" in products.mismatch("P", w, [p])
    assert not products.mismatch("P", products.Written(values.parse_tol("Ø45.43 +0.05~0"), "45"), [p])


def test_taeseung_minus_tolerance_zero_first_in_pdf(tmp_path, blanks):
    cells = t_page("25.4", "-0.025", "0", n=1, ra_lo="0.4", ra_hi="0,2",
                   **{f"r1_{x}_{k}": "-0,01" for x in "XY" for k in "ABC"})
    (r,), _ = read(tmp_path, blanks, [("T", cells)])
    p = r.pages[0]
    assert not r.checks, r.checks
    assert (p["tol_lo"], p["tol_hi"], p["ra_lo"], p["ra_hi"]) == ("-0", "-0.025", "0.2", "0.4")
    assert p["r1_X_A"] == "Ø25.4 -0.01" and "Ø25.4 -0~-0.025" in r.meta
    with pymupdf.open(output.write(r, tmp_path / "o")[0]) as d:
        text = " ".join(d[0].get_text().split())
    assert re.search(r"Ø _+ 25\.4 _+ -0 ~ _+ -0\.025 / Ra _+ 0\.2 ~ _+ 0\.4", text) and "0,2" not in text


def test_taeseung_both_unsigned_nonzero_is_checked(tmp_path, blanks):
    (r,), _ = read(tmp_path, blanks, [("T", t_page(lo="0.03", n=1, tol_hi="0.01"))])
    p = r.pages[0]
    assert (p["tol_lo"], p["tol_hi"]) == ("+0.01", "+0.03") and r.checks == ["공차 하한", "공차 상한"]
    (r,), _ = read(tmp_path, blanks, [("T", t_page(lo="0.00", hi="0.03", n=1))])
    assert (r.pages[0]["tol_lo"], r.pages[0]["tol_hi"]) == ("+0", "+0.03") and not r.checks


def test_haegil_bracket_normalized_in_pdf(tmp_path, blanks):
    cells = {**HH, **h_rows(2), "tol_hint": "45,43 0.00~0,05", "ra_lo": "2.0", "ra_hi": "1.7",
             "spec": "Ø45.43 0~0.05 Ra2.0~1.7", "r1_tol": "+0,01"}
    (r,), _ = read(tmp_path, blanks, [("H", cells)])
    p = r.pages[0]
    assert not r.checks and not r.mismatch, (r.checks, r.mismatch)
    assert p["tol_hint"] == "45.43 +0~+0.05" and (p["ra_lo"], p["ra_hi"]) == ("1.7", "2.0")
    assert p["spec"] == "Ø45.43 +0~+0.05 Ra1.7~2.0" and p["r1_tol"] == "+0.01"
    with pymupdf.open(output.write(r, tmp_path / "o")[0]) as d:
        text = d[0].get_text()
    assert "45.43 +0~+0.05" in text and "Ra1.7~2.0" in text and "0,05" not in text
    (r,), _ = read(tmp_path, blanks, [("H", {**HH, **h_rows(1), "tol_hint": "45.43 0.01~0.05"})])
    assert r.pages[0]["tol_hint"] == "45.43 +0.01~+0.05" and "공차 힌트" in r.checks


def test_inspection_date():
    """기본은 스캔한 날. 두 자리 년도(26·0026)는 스캔 날짜, ±1년 안의 다른 실제 날짜만 손글씨대로."""
    scan = date(2026, 12, 22)
    f = values.inspection_date
    assert f("2026", "12", "22", scan) == (scan, False)
    assert f("26", "12", "22", scan) == (scan, False)
    assert f("0026", "12", "22", scan) == (scan, False)          # 실제 사고: 서기 26년 → SH-AC-00261222
    assert f("2026", "12", "8", scan) == (date(2026, 12, 8), True)
    assert f("26", "12", "8", scan) == (date(2026, 12, 8), True)
    assert f("", "12", "8", scan) == (date(2026, 12, 8), True)   # 년 빈칸 → 스캔 년도
    assert f("", "1", "3", date(2027, 1, 2)) == (date(2027, 1, 3), True)
    assert f("2025", "12", "30", date(2026, 1, 2)) == (date(2025, 12, 30), True)
    assert f("", "", "", scan) == (scan, False)
    assert f("2026", "13", "8", scan) == (scan, False)            # 없는 날짜
    assert f("2026", "2", "30", scan) == (scan, False)
    assert f("2024", "12", "22", scan) == (scan, False)           # 1년 넘게 차이
    assert f("2026", "12", "", scan) == (scan, False)
    assert f("?", "?", "?", scan) == (scan, False)


# ---------------------------------------------------------------- 판독 (가짜 비전)
def test_vision_request_and_retry_only_doubtful(tmp_path, blanks):
    cells = {**DATES, "spec": "Ø57.15 +0~+0.03", **{f"{a}_{c}": "+0.02" for a in "XY" for c in "ABCD"}}
    (r,), fake = read(tmp_path, blanks, [("C", cells)], low={"X_B": 0.5}, wrong={"Y_C": "+0.O2", "X_D": ""},
                      fixed={"X_B": ("+0.02", 0.95)})
    assert [m for m, *_ in fake.calls] == ["claude-haiku-5-5", "claude-haiku-5-5", "claude-sonnet-5-5"]
    assert set(fake.calls[2][1]) == {"X_B", "Y_C", "X_D"}          # 확신 낮음·숫자 꼴 아님·글씨 있는데 빈 답
    assert not r.checks and r.pages[0]["X_A"] == "Ø57.15 +0.02" and r.pages[0]["Y_D"] == "+0.02"
    img = fake.calls[0][2]["messages"][0]["content"][0]
    assert img["type"] == "image" and img["source"]["media_type"] == "image/jpeg"
    log = [json.loads(x) for x in (tmp_path / "ai.jsonl").read_text(encoding="utf-8").splitlines()]
    assert {x["source"] for x in log} == {"cert_read"} and len(log) == 3 and all(x["cost_usd"] > 0 for x in log)


def test_vision_failures(tmp_path, blanks):
    with pytest.raises(VisionError):
        read(tmp_path, blanks, [("C", DATES)], fail=("claude-haiku-5-5", "claude-sonnet-5-5"))
    (r,), _ = read(tmp_path, blanks, [("C", {**DATES, "spec": "Ø57.15 +0~+0.03", "X_A": "+0.02"})],
                   low={"X_A": CONF_OK - 0.1}, fail=("claude-sonnet-5-5",))
    assert r.checks == ["A-X"] and r.pages[0]["X_A"] == "Ø57.15 +0.02"   # 2차가 안 되면 1차 값 + [확인]


def test_haegil_range_checks_and_message(tmp_path, blanks):
    cells = {**HH, **h_rows(3), "r2_tol": "+0.07", "r1_ra3": "2.1", "r3_ang": "N/A"}
    (r,), _ = read(tmp_path, blanks, [("H", cells)])
    assert r.checks == ["조도 1-3", "공차 2행"]
    assert r.pages[0]["r2_tol"] == "+0.07" and r.pages[0]["r1_ra3"] == "Ra 2.1" and r.pages[0]["r3_ang"] == "N/A"
    assert watch.message([r]) == "성적서 해길상사 — 확인 2칸(조도 1-3, 공차 2행)"
    assert r.base_name.startswith("해길상사_20261216_SH-H-20261216-") and r.base_name.endswith("_확인필요")
    r.tiles = [t for t in r.tiles if not t.reason]
    assert watch.message([r]) == "성적서 해길상사 완료" and not r.base_name.endswith("_확인필요")


def test_haegil_two_sheets_keep_paper_rows_and_inherit_header(tmp_path, blanks):
    (r,), _ = read(tmp_path, blanks, [("H", {**HH, **h_rows(5)}), ("H", h_rows(3))])
    assert len(r.pages) == 2 and not r.checks and r.source_pages == [1, 2]
    assert not any(k.startswith("no") and k[2:].isdigit() for p in r.pages for k in p)      # 줄 번호는 인쇄된 1~6 그대로
    assert "r6_tol" not in r.pages[0] and r.pages[1]["r3_tol"] == "+0.03" and "r4_tol" not in r.pages[1]
    assert r.pages[1]["tol_hint"] == r.pages[0]["tol_hint"] == "45.43 +0~+0.05"
    assert r.pages[1]["spec"] == HH["spec"]


def test_nakajo_different_hint_makes_two_reports(tmp_path, blanks):
    p = {**DATES, "spec": "STO401", "tol_hint": "45.43 +0~+0.05", "ra_lo": "0.8", "ra_hi": "1.0", "ang_hint": "30",
         "r1_tol": "+0.03", "r1_ra": "0.9", "r1_ang": "30"}
    q = {**p, "tol_hint": "45.5 +0~+0.05"}
    reports, _ = read(tmp_path, blanks, [("P", p), ("P", p), ("P", q)])
    assert [len(r.pages) for r in reports] == [2, 1] and [r.source_pages for r in reports] == [[1, 2], [3]]
    assert reports[0].pages[1]["r1_tol"] == "+0.03" and len({r.report_no for r in reports}) == 2


def test_taeseung_split_by_tolerance_numbers_and_base_once(tmp_path, blanks):
    a = t_page(n=10, r1_X_A="57.17", r1_tag="#1", r2_tag="2")
    b = t_page(n=2, r1_X_A="Ø57.15 +0.02", r1_tag="11번")
    c = t_page("25.4", "-0.025", "0", n=1, **{f"r1_{x}_{k}": "-0.01" for x in "XY" for k in "ABC"})
    reports, _ = read(tmp_path, blanks, [("T", a), ("T", c), ("T", b)])
    assert [r.source_pages for r in reports] == [[1, 3], [2]]
    one, two = reports
    assert not one.checks and not two.checks, (one.checks, two.checks)
    assert len(one.pages) == 2
    assert one.pages[0]["r1_X_A"] == "Ø57.15 +0.02" and one.pages[0]["r2_X_A"] == one.pages[0]["r1_Y_A"] == "+0.02"
    assert one.pages[0]["r10_tag"] == "#10" and one.pages[1]["r1_tag"] == "#11" and one.pages[1]["r2_tag"] == "#12"
    assert one.pages[0]["tol_hi"] == "+0.03" and one.pages[0]["r1_ra"] == "Ra 0.3"
    assert two.pages[0]["r1_X_A"] == "Ø25.4 -0.01" and (two.pages[0]["tol_lo"], two.pages[0]["tol_hi"]) == ("-0", "-0.025")


@pytest.mark.parametrize("version", ["v1", "v2", "v3"])
def test_taeseung_versions_and_signed_range(tmp_path, version):
    """T-v2 는 + 가 안 인쇄됨. 이미 인쇄한 v1 도 QR 버전대로 읽고, 음수·혼합 범위는 부호 그대로."""
    page = {"T": align.load_pages(forms.blank_pdf(tmp_path / "b.pdf", "T", version=version))[0]}
    cells = t_page(lo="-0.02", hi="+0.01", n=2, **{f"r{i}_{x}_{c}": "-0.01" for i in (1, 2) for x in "XY" for c in "ABC"})
    cells.update(r1_X_B="+0.02", r1_X_C="-0.03", r2_X_A="57.14", r2_X_B="+0.01", r2_X_C="-0.02")
    img = scan(page, "T", cells, 1.1, 0.98, version=version)
    assert align.align(img).version == version
    v, _ = vis(tmp_path, [cells])
    (r,) = reader.read_file(save_pdf(tmp_path / "s.pdf", [img]), v, master(*MASTER))
    p = r.pages[0]
    assert (p["tol_lo"], p["tol_hi"], p["r1_X_A"], p["r2_X_A"]) == ("-0.02", "+0.01", "Ø57.15 -0.01", "-0.01")
    assert r.checks == ["#1 B-X", "#1 C-X"]                       # 위·아래로 벗어난 것만
    assert "Ø57.15 -0.02~+0.01" in r.meta
    with pymupdf.open(output.write(r, tmp_path / "o")[0]) as d:
        text = " ".join(d[0].get_text().split())
    assert "-0.02" in text and "+ -0.02" not in text and "+-" not in text


def test_taeseung_v2_prints_no_plus_and_unsigned_is_checked(tmp_path, blanks):
    def line(version):
        with pymupdf.open(forms.blank_pdf(tmp_path / "x.pdf", "T", version=version)) as d:
            return next(s for s in d[0].get_text().splitlines() if "Tolerance" in s or "~" in s), d[0].get_text().count("+")
    assert line("v1")[1] == 2 and line("v2")[1] == 0
    a, b = (forms.load_layout("T", v)["fields"] for v in ("v1", "v2"))
    assert {k for k in a if a[k] != b[k]} == {"tol_lo", "tol_hi", "ra_lo", "ra_hi", "ang_hint"}     # 표·머리글은 그대로
    (r,), _ = read(tmp_path, blanks, [("T", {**t_page(lo="-0.02"), "tol_hi": "0.03"})])
    assert r.checks == ["공차 상한"] and r.pages[0]["tol_hi"] == "+0.03"      # 부호를 빠뜨리면 + 로 두되 사람이 봄
    (r,), _ = read(tmp_path, blanks, [("T", {**t_page(lo="-0.05", hi="-0.02", n=1), **{
        f"r1_{x}_{c}": "-0.03" for x in "XY" for c in "ABC"}, "r1_Y_C": "+0.03"})])
    assert r.checks == ["#1 C-Y"] and r.pages[0]["r1_X_A"] == "Ø57.15 -0.03"


def strike(img_cells, kind, fid, old, new):
    """빈 양식 칸에 old 를 쓰고 X표를 친 뒤 옆에 new 를 씀."""
    im = Image.fromarray(cv2.cvtColor(img_cells, cv2.COLOR_BGR2RGB))
    d, (x, t, w, h) = ImageDraw.Draw(im), forms.load_layout(kind)["fields"][fid]["rect"]
    font, mid, pen = ImageFont.truetype(forms.FONT_FILES["KR"], int(3.6 * align.PX)), (t + h / 2) * align.PX, (20, 30, 120)
    x0 = (x + 3) * align.PX
    x1 = x0 + d.textlength(old, font=font)
    d.text((x0, mid), old, font=font, fill=pen, anchor="lm")
    for a, b in ((-18, 18), (18, -18)):
        d.line((x0 - 4, mid + a, x1 + 4, mid + b), fill=pen, width=5)
    d.text((x1 + 3 * align.PX, mid), new, font=font, fill=pen, anchor="lm")
    return {kind: cv2.cvtColor(np.asarray(im), cv2.COLOR_RGB2BGR)}


def test_crossed_out_number_with_new_one_beside(tmp_path, blanks):
    """X표 친 숫자 + 옆의 새 숫자: 조각에 둘 다 들어가고 규칙이 나감. 애매해서 conf 가 낮으면 [확인]."""
    cells = {**DATES, "spec": "Ø57.15 +0~+0.03", "X_B": "+0.02"}
    page = strike(blanks["C"], "C", "X_A", "+0.05", "+0.02")
    path = save_pdf(tmp_path / "s.pdf", [scan(page, "C", cells, 1.0, 0.98)])
    for conf, checks in ((0.95, []), (0.6, ["A-X"])):
        v, fake = vis(tmp_path, [{**cells, "X_A": "+0.02"}], low={"X_A": conf}, fixed={"X_A": ("+0.02", conf)})
        (pg,) = reader.read_pages(path, v)
        wide = np.nonzero((cv2.cvtColor(pg.crop["X_A"], cv2.COLOR_BGR2GRAY)[40:-40, 40:-40] < 120).any(axis=0))[0]
        assert (wide[-1] - wide[0]) / align.PX > 20               # 지운 글자부터 새 글자까지 한 조각에
        v, fake = vis(tmp_path, [{**cells, "X_A": "+0.02"}], low={"X_A": conf}, fixed={"X_A": ("+0.02", conf)})
        (r,) = reader.read_file(path, v, master(*MASTER))
        assert r.checks == checks and r.pages[0]["X_A"] == "Ø57.15 +0.02"
        rules = fake.calls[0][2]["system"]
        assert "X표" in rules and "덧칠" in rules and "다시 쓴 값" in rules and "애매하면 conf" in rules


def test_taeseung_serial_tags_are_kept(tmp_path, blanks):
    (r,), _ = read(tmp_path, blanks, [("T", t_page(n=2, r1_tag="K-17", r2_tag="K-21"))])
    assert (r.pages[0]["r1_tag"], r.pages[0]["r2_tag"]) == ("K-17", "K-21") and not r.checks


def tags_of(page):
    return [page.get(f"r{i}_tag") for i in range(1, 11) if f"r{i}_X_A" in page]


@pytest.mark.parametrize("kind", ["T", "S", "AM", "ACM"])
def test_tag_numbers_as_written_blank_continues_on_the_sheet(tmp_path, blanks, kind):
    (r,), _ = read(tmp_path, blanks, [(kind, t_page(client="대한정밀", n=6, r1_tag="#11", r2_tag="12", r3_tag="13번", r5_tag="#20"))])
    assert tags_of(r.pages[0]) == ["#11", "#12", "#13", "#14", "#20", "#21"] and not r.checks
    (r,), _ = read(tmp_path, blanks, [(kind, t_page(client="대한정밀", n=3))])
    assert tags_of(r.pages[0]) == ["#1", "#2", "#3"] and not r.checks


def test_tag_doubtful_cases_are_checked(tmp_path, blanks):
    (r,), _ = read(tmp_path, blanks, [("T", t_page(n=3, r3_tag="#13"))])
    assert tags_of(r.pages[0]) == ["#11", "#12", "#13"] and r.checks == ["TAG 1째 줄", "TAG 2째 줄"]
    (r,), _ = read(tmp_path, blanks, [("T", t_page(n=2, r1_tag="K-17"))])
    assert tags_of(r.pages[0]) == ["K-17", ""] and r.checks == ["TAG 2째 줄"]            # 고유 번호 다음은 짐작 안 함
    (r,), _ = read(tmp_path, blanks, [("T", t_page(n=3, r1_tag="#5", r3_tag="#6"))])
    assert tags_of(r.pages[0]) == ["#5", "#6", "#6"] and r.checks == ["TAG 3째 줄"]
    (r,), _ = read(tmp_path, blanks, [("T", t_page(n=2, r1_tag="11"))], low={"r1_tag": 0.5}, fixed={"r1_tag": ("11", 0.5)})
    assert tags_of(r.pages[0]) == ["#11", "#12"] and r.checks == ["TAG 1째 줄"]          # 쓴 번호는 흐리면 사람이 봄
    (r,), _ = read(tmp_path, blanks, [("T", t_page(n=2)), ("T", t_page(n=2))])
    assert [tags_of(p) for p in r.pages] == [["#1", "#2"]] * 2 and r.checks == ["2장째 TAG 1째 줄"]


def test_skipped_row_stays_in_place(tmp_path, blanks):
    cells = {k: v for k, v in t_page(n=3, r1_tag="#7").items() if not k.startswith("r2_")}
    (r,), _ = read(tmp_path, blanks, [("T", cells)])
    assert (r.pages[0]["r1_tag"], r.pages[0]["r3_tag"]) == ("#7", "#8") and "r2_X_A" not in r.pages[0]


def test_blank_inspection_date_uses_scan_file_date(tmp_path, blanks):
    cells = {k: v for k, v in HH.items() if not k.startswith("insp")} | h_rows(1)
    (r,), _ = read(tmp_path, blanks, [("H", cells)])
    assert r.day == DAY and [r.pages[0][f"insp_{k}"] for k in "ymd"] == ["2026", "12", "16"] and not r.checks


def test_inspection_date_defaults_to_scan_day_without_check(tmp_path, blanks):
    """'2026' 을 '0026' 으로 읽어도 스캔 날짜 (SH-AC-00261222 사고). 다른 실제 날짜만 손글씨대로. 어느 쪽도 [확인] 없음."""
    rows = h_rows(1)
    (r,), fake = read(tmp_path, blanks, [("H", {**HH, **rows, "insp_y": "0026"})], low={"insp_y": 0.3})
    tile = next(t for t in r.tiles if t.label == "검사일자")
    assert r.day == DAY and "-20261216-" in r.report_no and not r.checks
    assert [r.pages[0][f"insp_{k}"] for k in "ymd"] == ["2026", "12", "16"]
    assert tile.reason == "" and tile.note.startswith("검사일자: 스캔 날짜 사용") and tile.value == "2026-12-16"
    hint = [c["text"] for *_, kw in fake.calls for c in kw["messages"][0]["content"][2:] if "insp_y" in c.get("text", "")]
    assert hint and "2026년 12월 16일" in hint[0] and "명백히 다른 날짜" in hint[0]
    (r,), _ = read(tmp_path, blanks, [("H", {**HH, **rows, "insp_d": "14"})])
    tile = next(t for t in r.tiles if t.label == "검사일자")
    assert r.day == date(2026, 12, 14) and "-20261214-" in r.report_no and not r.checks
    assert tile.note == "검사일자: 손글씨 날짜 사용" and r.pages[0]["insp_d"] == "14"
    (r,), _ = read(tmp_path, blanks, [("H", {**HH, **rows, "insp_y": "2024"})])
    assert r.day == DAY and not r.checks                                   # 1년 넘게 차이 → 보류 없이 스캔 날짜


def test_second_sheet_other_date_is_not_a_check(tmp_path, blanks):
    (r,), _ = read(tmp_path, blanks, [("H", {**HH, **h_rows(1)}), ("H", {**HH, **h_rows(1, 2), "insp_d": "15"})])
    assert not r.checks and r.day == DAY


def test_scan_day_from_scanner_file_name(tmp_path):
    for name, day in (("scan_2026-12-22_19-24-30.pdf", date(2026, 12, 22)), ("img20261218_08484501.pdf", date(2026, 12, 18))):
        f = tmp_path / name
        f.write_bytes(b"x")
        assert reader.scan_day(f) == day
    f = tmp_path / "TEST1.pdf"
    f.write_bytes(b"x")
    os.utime(f, (datetime(2026, 12, 16, 9).timestamp(),) * 2)
    assert reader.scan_day(f) == DAY


def test_basic_form_client_matching(tmp_path, blanks):
    cells = {**DATES, "client": "대한 정밀", "item": "실린더", "spec": "Ø30 +0~+0.03", "qty": "2", "X_A": "30.02",
             "ra": "0.4", "ang": "45"}
    (r,), _ = read(tmp_path, blanks, [("A", cells)])
    assert r.client == "대한정밀" and not r.checks and r.pages[0]["X_A"] == "30.02" and r.pages[0]["ang"] == "45°"
    (r,), _ = read(tmp_path, blanks, [("AC", {**cells, "client": "대한정일", "X_A": "30.05"})])
    assert r.client == "대한정밀" and r.checks == ["A-X"]             # 자모 하나 차이·2등과 멂 → 채택, 범위 밖만
    (r,), _ = read(tmp_path, blanks, [("AC", {**cells, "client": "대명정일"})])
    assert r.client == "대한정밀" and r.checks == ["수신"]            # 어느 단계도 안 맞음 → 가장 가까운 이름 + [확인]


def test_measured_range_in_cells():
    b = D("57.15")
    for raw in ("+0.01~+0.03", "+0.03~+0.01", "0,01~0,03", "57.15+0.01~+0.03"):
        assert values.dev_value(raw, b, "57.15", False).text == "+0.01~+0.03"
        v = values.dev_value(raw, b, "57.15", True)
        assert v.text == "Ø57.15 +0.01~+0.03" and v.nums == (D("0.01"), D("0.03")) and not v.problem  # Ø 는 한 번만
    assert values.dev_value("0~0.03", b, "57.15", False).text == "+0~+0.03"
    assert values.dev_value("58.15+0.01~+0.03", b, "57.15", True).problem       # 칸에 적은 기준값이 다름
    assert values.dev_value("+0.01~+0.03", None, "", True).problem == "기준값 없음"
    v = values.num_value("+0.03~+0.01")
    assert v.text == "+0.01~+0.03" and v.nums == (D("0.01"), D("0.03")) and not v.problem
    assert values.num_value("0,01~0,03").text == "+0.01~+0.03"
    assert values.num_value("57.15+0.01~+0.03", b).text == "57.15 +0.01~+0.03"
    assert values.num_value("-0.01~+0.04").nums == (D("-0.01"), D("0.04"))


RANGE_PAGE = {**DATES, "client": "대한정밀", "item": "실린더", "spec": "Ø57.15 +0~+0.05", "qty": "3",
              **{f"{ax}_{c}": "+0.01~+0.03" for ax in "XY" for c in "ABC"}, "ra": "0.1", "ang": "N/A"}


def test_basic_form_range_cells_ra_and_na(tmp_path, blanks):
    (r,), _ = read(tmp_path, blanks, [("A", RANGE_PAGE)])
    p = r.pages[0]
    assert not r.checks and p["qty"] == "3"
    assert [p[f"{ax}_{c}"] for ax in "XY" for c in "ABC"] == ["+0.01~+0.03"] * 6
    assert p["ra"] == "Ra 0.1" and p["ang"] == "N/A"
    (r,), _ = read(tmp_path, blanks, [("A", {**RANGE_PAGE, "Y_B": "+0.03~+0.06", "X_C": "+0.02"})])
    assert r.checks == ["B-Y"] and r.pages[0]["X_C"] == "+0.02"           # 한쪽이 공차 밖 → 그 칸만, 단일 값과 섞여도
    (r,), _ = read(tmp_path, blanks, [("AC", {**RANGE_PAGE, "Y_B": "-0.01~+0.02", "ra": "0.2~0.1"})])
    assert r.checks == ["B-Y"] and r.pages[0]["ra"] == "Ra 0.1~0.2"


def test_basic_form_blank_ra_angle_become_na(tmp_path, blanks):
    cells = without(RANGE_PAGE, "ra", "ang")
    (r,), _ = read(tmp_path, blanks, [("AC", {**cells, "note": "Ra 0.1"})])
    p = r.pages[0]
    assert (p["ra"], p["ang"]) == ("N/A", "N/A") and not r.checks
    assert p["note"] == "Ra 0.1"                                        # 비고는 비고에, 조도 칸은 덮어쓰지 않음
    (r,), _ = read(tmp_path, blanks, [("A", {**cells, "ra": "Ra 0.4"})])
    assert (r.pages[0]["ra"], r.pages[0]["ang"]) == ("Ra 0.4", "N/A") and not r.checks


def test_mobase_range_cells_base_once(tmp_path, blanks):
    cells = {**DATES, "client": "대한정밀", "spec": "Ø57.15 +0~+0.05", "qty": "3",
             **{f"{ax}_{c}": "+0.01~+0.03" for ax in "XY" for c in "ABCD"}, "Y_D": "+0.02"}
    (r,), _ = read(tmp_path, blanks, [("M", cells)])
    p = r.pages[0]
    assert p["X_A"] == "Ø57.15 +0.01~+0.03" and p["X_B"] == "+0.01~+0.03" and p["Y_D"] == "+0.02"
    assert not r.checks and "ra" not in p and "ang" not in p
    (r,), _ = read(tmp_path, blanks, [("M", {**cells, "X_D": "-0.01~+0.03"})])
    assert r.checks == ["D-X"]


CERT_MASTER = (*MASTER, "(주)킨텍코리아", "에스티엠(STM)", "에스티엠", "주식회사 시디피", "주식회사 정진에어로스페이스",
               "한화에어로스페이스(주)", "경두정밀", "(주)도남엔지니어링", "주식회사 신원엔지니어링", "신명하이텍(주)")


def cert_master(*extra):
    """실제 목록처럼: 유진·경도정밀은 동명 규칙에 기본 쪽이 있고, 신명하이텍·에스티엠은 규칙 없이 둘."""
    rows = [(n, f"100-00-{i:05d}", 5, "2026-12-01" if n != "에스티엠" else "2026-09-03", None)
            for i, n in enumerate((*CERT_MASTER, *extra))]
    rows += [("신명하이텍", "200-00-00001", 0, None, None), ("유진엔지니어링", "200-00-00002", 1, "2026-03-05", None),
             ("유진엔지니어링(주)", "200-00-00003", 65, "2026-11-23", None), ("(주)경도정밀", "200-00-00004", 2, "2025-12-05", None),
             ("경도정밀", "200-00-00005", 10, "2026-11-10", None)]
    return watcher.ClientMaster(rows, {"한빛": "(주)한빛유압기계", "한화": "한화에어로스페이스(주)"}, DAY, homonyms={
        "유진엔지니어링": {"법인": "200-00-00003", "개인": "200-00-00002", "기본": "법인"},
        "경도정밀": {"법인": "200-00-00004", "개인": "200-00-00005", "기본": "개인"}})


def test_jamo_similarity():
    assert clients.jamo("킨텍") == "ㅋㅣㄴㅌㅔㄱ"
    assert clients.similar("윈텍코리아", "킨텍코리아") == pytest.approx(10 / 12)
    assert clients.similar("가", "가") == 1 and clients.similar("", "가") == 0


def test_client_match_stages():
    p = clients.Picker(cert_master(), month=["대한정밀", "태승기계"])
    hit = p.match("윈텍코리아")
    assert (hit.name, hit.sure, hit.line) == ("(주)킨텍코리아", True, "단골 목록 0.83 → (주)킨텍코리아")
    assert p.match("CDP") == clients.ClientHit("주식회사 시디피", True, "", "단골 목록 1.00 → 주식회사 시디피")
    for text in ("시디피 (CDP)", "㈜시디피", "시 디 피"):
        assert p.match(text).name == "주식회사 시디피" and p.match(text).sure
    hit = p.match("대안정말")                                          # 당월 탭: 자모 둘 차이
    assert (hit.name, hit.sure) == ("대한정밀", True) and hit.line.startswith("당월 탭 0.82")
    assert not clients.Picker(p.master).match("대안정말").sure         # 탭에 없으면 전체 0.90 에 못 미침
    hit = p.match("대한정일")                                          # 자모 하나 (0.909): 전체 단계
    assert clients.Picker(p.master).match("대한정일").line.startswith("전체 거래처 0.91") and hit.name == "대한정밀"
    hit = p.match("쿠쿠", "대한정밀")
    assert hit.name and not hit.sure and "쿠쿠" in hit.how and "가장 가까운 이름" in hit.line
    assert clients.Picker(p.master).match("").how == "수신 빈칸"
    assert clients.Picker(None, regular=[], exclude=[]).match("쿠쿠") == clients.ClientHit("쿠쿠", False, "거래처 목록 없음")
    assert clients.official(p.master, "해길상사") == "주식회사 해길상사"


@pytest.mark.parametrize("text,name", [("유진엔지니어링", "유진엔지니어링(주)"), ("유진엔지니어링(주)", "유진엔지니어링(주)"),
                                       ("도남엔지니어링", "(주)도남엔지니어링"), ("경도정밀", "경도정밀"), ("경두정밀", "경두정밀"),
                                       ("한빛", "(주)한빛유압기계"), ("에스티엠(STM)", "에스티엠(STM)")])
def test_client_written_exactly_beats_regulars(text, name):
    hit = clients.Picker(cert_master(), month=["태승기계"]).match(text)
    assert hit == clients.ClientHit(name, True, "", f"이름 일치 1.00 → {name}")


def test_client_same_name_takes_recent_one_and_asks():
    p = clients.Picker(cert_master())
    for text, name in (("신명하이텍", "신명하이텍(주)"), ("에스티엠", "에스티엠(STM)"), ("신명하이덱", "신명하이텍(주)")):
        hit = p.match(text)
        assert (hit.name, hit.sure) == (name, False) and "같은 이름" in hit.how, text
    hit = p.match("윈텍코리아", "신원엔지니어링")                      # AI 가 다른 후보를 고름
    assert (hit.name, hit.sure) == ("(주)킨텍코리아", False) and "AI" in hit.how


def test_excluded_client_is_never_taken():
    p = clients.Picker(cert_master(), month=["한화에어로스페이스(주)", "대한정밀"])
    assert not any("한화" in n for n in p.names) and "대한정밀" in p.names
    for text in ("한화에어로스페이스", "한화에어로스페이스(주)", "한하에어로스페이스", "한화"):
        hit = p.match(text, "한화에어로스페이스(주)")
        assert "한화" not in hit.name and "한화" not in hit.line and not hit.sure, text
    assert p.match("정진에어로스페이스").sure


def test_client_lists_yaml(monkeypatch, tmp_path):
    names, out = clients.lists()
    assert len(names) == 19 and {"신명하이텍", "시디피(CDP)", "페리만&티젠"} <= set(names) and out == ["한화에어로스페이스"]
    warned = []
    monkeypatch.setattr(watcher, "warn_once", warned.append)
    p = clients.Picker(master("(주)킨텍코리아", "킨텍"), ["(주)킨텍코리아", "대한정밀"], ["킨텍코리아", "탑드릴", "킨텍서울"])
    assert p.names == ["킨텍코리아", "탑드릴", "킨텍서울", "대한정밀"]        # 단골 먼저, 같은 거래처는 한 번
    assert p.label["킨텍코리아"] == "(주)킨텍코리아" and p.label["킨텍서울"] == "킨텍서울"     # 앞부분만 같은 곳에 안 이음
    assert len(warned) == 2 and "탑드릴" in warned[0]
    assert clients.lists(tmp_path / "none.yaml") == ([], [])


# ---------------------------------------------------------------- 품명 (기본 양식)
def test_item_name_rules(tmp_path, blanks):
    """또렷하면 그대로, 흐리면 후보 낱말 → 그 거래처 당월 품명, 아니면 빈칸. 어느 경우도 [확인] 없음."""
    items = [item("a" * 8, "대한정밀", "Ø99", "도파관 호닝"), item("b" * 8, "태승기계", "Ø98", "크랑크내경호닝")]
    base = {**DATES, "client": "대한정밀", "spec": "Ø30 +0~+0.03", "X_A": "30.02"}

    def one(text, conf, read_as=None):
        got = text if read_as is None else read_as
        (r,), fake = read(tmp_path, blanks, [("A", {**base, "item": text})], items=items, low={"item": conf},
                          wrong={"item": got}, fixed={"item": (got, conf)})
        assert not r.checks, r.checks
        return r.pages[0]["item"], next(t.note for t in r.tiles if t.label == "품명"), fake
    assert one("PISTON", 0.97)[:2] == ("PISTON", "")
    assert one("STO-401", 0.97)[:2] == ("STO-401", "")
    name, note, _ = one("실린더라이너", 0.5, "실린디라이니")
    assert name == "실린더라이너" and note.startswith("후보 낱말 0.8")
    assert one("도파관 호닝", 0.5, "도파판호닝")[0] == "도파관 호닝"
    assert one("크랑크내경호닝", 0.5)[0] == ""                          # 다른 거래처 품명은 안 씀
    assert one("STO-401", 0.5)[0] == ""
    name, _, fake = one("실린더", 0.5, "")
    assert name == ""
    content = fake.calls[0][2]["messages"][0]["content"]
    assert len(content) == 5 and "- 실린더라이너\n" in content[3]["text"] and "- 도파관 호닝" in content[3]["text"]
    assert "2026년 12월 16일" in content[4]["text"]
    (r,), _ = read(tmp_path, blanks, [("A", base)], wrong={"item": "실린더"}, fixed={"item": ("실린더", 0.9)})
    assert r.pages[0]["item"] == "" and not r.checks                    # 안 쓴 칸을 힌트로 지어낸 것


def test_item_name_not_replaced_by_sheet_and_not_compared_between_sheets(tmp_path, blanks):
    items = [item("ab12cd34", "대한정밀", "Ø30 +0~+0.03", "시린더호닝")]
    a = {**DATES, "client": "대한정밀", "item": "PISTON", "spec": "Ø30 +0~+0.03", "X_A": "30.02"}
    (r,), _ = read(tmp_path, blanks, [("A", a), ("A", {**a, "item": "피스톤"})], items=items)
    assert r.row_id == "ab12cd34" and r.pages[0]["item"] == "PISTON" and not r.checks


def test_item_hints_skip_numbers_and_long_memos():
    rows = [sheetrows.SheetItem("a", "가", "시린더호닝", "Ø30", m) for m in ("6.5", "라이너", "라이너", "긴 작업 메모 " * 6)]
    got = itemname.hints(rows)
    assert got == [*itemname.WORDS, "시린더호닝"]
    assert len(itemname.sheet_names(rows, "나")) == 0


def test_basic_form_sends_candidates_and_shows_stage(tmp_path, blanks):
    cells = {**DATES, "client": "윈텍코리아", "spec": "Ø30 +0~+0.03", "X_A": "30.02"}
    path = save_pdf(tmp_path / "s.pdf", [scan(blanks, "A", cells)])
    v, fake = vis(tmp_path, [cells], low={"client": 0.5}, fixed={"client": ("윈텍코리아", 0.6)}, pick="킨텍코리아")
    (r,) = reader.read_file(path, v, cert_master(), month=["대한정밀", "(주)킨텍코리아"])
    assert r.client == "(주)킨텍코리아" and not r.checks
    line = "단골 목록 0.83 → (주)킨텍코리아"
    assert [t.note for t in r.tiles if t.label == "수신"] == [line] and any(line in n for n in r.notes)
    head, again, table = fake.calls
    for _, ids, kw in (head, again):
        text = kw["messages"][0]["content"][2]["text"]
        assert "아닐 수도 있다" in text and text.index("- 킨텍코리아") < text.index("- 대한정밀") and "(주)킨텍코리아" not in text
        assert "client_pick" in kw["output_config"]["format"]["schema"]["required"] and "client" in ids
    assert len(table[2]["messages"][0]["content"]) == 2
    assert "client_pick" not in table[2]["output_config"]["format"]["schema"]["properties"]
    assert output.review_image(r).size[0] > 0
    v, _ = vis(tmp_path, [cells], pick="대한정밀")
    (r,) = reader.read_file(path, v, cert_master(), month=["대한정밀"])
    assert r.client == "(주)킨텍코리아" and r.checks == ["수신"]


def test_sinmyeong_form_is_taeseung_with_other_name(tmp_path, blanks):
    """S-v1: T-v3 칸 위치 JSON 을 같이 씀, 수신만 신명하이텍. 이어 번호·부호도 태승과 같음."""
    s, t = forms.load_layout("S"), forms.load_layout("T", "v3")
    assert (s["kind"], s["version"], s["qr"]) == ("S", "v1", t["qr"]) and not list(forms.LAYOUTS.glob("S*.json"))
    assert s["fields"].pop("client")["fixed"] == "신명하이텍" and t["fields"].pop("client")["fixed"] == "태승기계"
    assert s["fields"] == t["fields"]
    assert align.read_qr(blanks["S"]) == "SHHONE-CERT|form=S-v1"
    items = [item("ab12cd34", "신명하이텍(주)", "Ø57.15 +0~+0.03")]
    reports, fake = read(tmp_path, blanks, [("S", t_page(n=10)), ("T", t_page(n=1)), ("S", t_page(n=2, r1_tag="11"))],
                         cert_master(), items)
    one, two = reports
    assert (one.kind, one.client, one.source_pages, two.kind) == ("S", "신명하이텍", [1, 3], "T")
    assert one.report_no == "SH-S-20261216-AB12CD" and not one.checks and one.pages[1]["r2_tag"] == "#12"
    assert all(len(kw["messages"][0]["content"]) == 2 + ("insp_y" in ids) for _, ids, kw in fake.calls)  # 수신이 인쇄된 양식은 후보를 안 보냄 (날짜 안내만)
    (r,), _ = read(tmp_path, blanks, [("S", {**t_page(lo="-0.02"), "tol_hi": "0.03"})], cert_master())
    assert r.checks == ["공차 상한"] and r.pages[0]["tol_hi"] == "+0.03"
    (r,), _ = read(tmp_path, blanks, [("S", {**t_page(), "tol_hi": "0.03"})], cert_master())
    assert not r.checks and (r.pages[0]["tol_lo"], r.pages[0]["tol_hi"]) == ("+0", "+0.03")   # 0 과 짝이면 + 로 확실
    with pymupdf.open(output.write(one, tmp_path / "o")[0]) as d:
        text = d[0].get_text()
    assert "신명하이텍" in text and "태승" not in text and "SH-S-20261216-AB12CD" in text and len(one.pages) == 2


# ---------------------------------------------------------------- 기본 개별치수 (AM·ACM)
def am_page(**over):
    return t_page(**{"client": "대한정밀", "item": "실린더", **over})


@pytest.mark.parametrize("kind", ["AM", "ACM"])
def test_basic_tag_layout_is_taeseung_plus_client_and_item(tmp_path, blanks, kind):
    """칸 위치는 T-v3 그대로 — 수신이 손글씨 칸이고 품명 칸이 하나 더. QR·바닥글에 종류."""
    lay, t = forms.load_layout(kind), forms.load_layout("T", "v3")
    assert (lay["kind"], lay["version"], lay["qr"]) == (kind, "v1", t["qr"]) and (forms.LAYOUTS / f"{kind}.json").is_file()
    client, old = lay["fields"].pop("client"), t["fields"].pop("client")
    item_f = lay["fields"].pop("item")
    assert "fixed" not in client and "fixed" not in item_f and client["rect"] == old["rect"]
    assert lay["fields"] == t["fields"]
    x, top, w, h = item_f["rect"]
    assert x > client["rect"][0] + client["rect"][2] and top + h + 5 < lay["qr"][1]
    al = align.align(blanks[kind])
    assert align.read_qr(blanks[kind]) == f"SHHONE-CERT|form={kind}-v1" and (al.kind, al.version) == (kind, "v1")
    with pymupdf.open(forms.blank_pdf(tmp_path / "b.pdf", kind)) as d:
        text, words = d[0].get_text(), d[0].get_text("words")
        assert f"양식 {kind}-v1 · 현장 기록용" in text and "* 기본 양식 — 측정 위치 참고용 그림이며" in text
        assert "*Basic format — reference diagram" in text and "태승" not in text and len(d[0].get_images()) == 3   # 로고·도장·QR
        note = min(w[1] for w in words if w[4] == "양식" and w[1] < 400)
        marks = [w for w in words if w[4] in "ABC" and 340 < w[1] < note]
        assert len(marks) == 3 and max(w[3] for w in marks) < note + 2      # 측정 위치 글자가 각주와 안 겹침


def test_basic_tag_open_and_closed_drawings_differ(blanks):
    """막힌 쪽만 보어 끝에 벽이 있음."""
    a, b = (cv2.cvtColor(blanks[k], cv2.COLOR_BGR2GRAY)[round(88 * align.PX):round(126 * align.PX),
                                                        :round(178 * align.PX)] for k in ("AM", "ACM"))
    assert (cv2.absdiff(a, b) > 100).sum() > 500


@pytest.mark.parametrize("kind", ["AM", "ACM"])
def test_basic_tag_report(tmp_path, blanks, kind):
    items = [item("ab12cd34", "대한정밀", "Ø57.15 +0~+0.03", "시린더호닝")]
    (r,), fake = read(tmp_path, blanks, [(kind, am_page(client="대한 정밀", n=3))], items=items)
    p = r.pages[0]
    assert (r.kind, r.client, p["client"], p["item"]) == (kind, "대한정밀", "대한정밀", "실린더") and not r.checks
    assert r.report_no == f"SH-{kind}-20261216-AB12CD" and tags_of(p) == ["#1", "#2", "#3"]
    assert p["r1_X_A"] == "Ø57.15 +0.02" and p["r2_X_A"] == "+0.02"
    assert "대한정밀 | 실린더 Ø57.15 +0~+0.03" in r.meta
    assert len(fake.calls[0][2]["messages"][0]["content"]) == 5                  # 거래처 후보·품명 힌트·날짜
    with pymupdf.open(output.write(r, tmp_path / "o")[0]) as d:
        text = d[0].get_text()
    assert "대한정밀" in text and "실린더" in text and r.report_no in text and "현장 기록용" not in text


def test_basic_tag_client_matching(tmp_path, blanks):
    def one(name, **kw):
        (r,), _ = read(tmp_path, blanks, [("AM", am_page(client=name, n=1))], cert_master("대한정밀산업"), **kw)
        return r
    assert one("(주)킨텍코리아").client == "(주)킨텍코리아"                       # ⓪ 그대로 쓴 이름
    r = one("윈텍코리아")
    assert r.client == "(주)킨텍코리아" and not r.checks and any("단골 목록" in t.note for t in r.tiles)
    assert one("가나다라").checks == ["수신"]
    r = one("한화에어로스페이스")
    assert "한화" not in r.client and r.checks == ["수신"]                        # 제외 거래처


def test_basic_tag_item_never_asks(tmp_path, blanks):
    items = [item("b" * 8, "대한정밀", "Ø98", "도파관 호닝")]

    def one(text, got):
        (r,), _ = read(tmp_path, blanks, [("ACM", am_page(item=text, n=1))], items=items, low={"item": 0.5},
                       wrong={"item": got}, fixed={"item": (got, 0.5)})
        assert not r.checks
        return r.pages[0]["item"]
    assert one("실린더라이너", "실린디라이니") == "실린더라이너"                   # 후보 낱말
    assert one("도파관 호닝", "도파판호닝") == "도파관 호닝"                       # 당월 D/Y
    assert one("STO-401", "STO-401") == ""


@pytest.mark.parametrize("kind", ["AM", "ACM"])
def test_basic_tag_blank_ra_angle_na_and_no_default_tolerance(tmp_path, blanks, kind):
    cells = without(am_page(n=2), "r2_ra", "ang_hint")
    (r,), _ = read(tmp_path, blanks, [(kind, cells)])
    p = r.pages[0]
    assert (p["r1_ra"], p["r2_ra"], p["ang_hint"]) == ("Ra 0.3", "N/A", "N/A") and not r.checks
    assert "r3_ra" not in p                                                       # 안 쓴 줄은 빈칸 그대로
    (r,), _ = read(tmp_path, blanks, [(kind, without(am_page(n=1), "tol_base", "tol_lo", "tol_hi", "ra_lo", "ra_hi"))])
    p = r.pages[0]
    assert [p[k] for k in ("tol_base", "tol_lo", "tol_hi", "ra_lo", "ra_hi")] == [""] * 3 + ["N/A"] * 2
    assert "공차 기준값" in r.checks                                               # 태승과 같음: 기준값 없이는 자동 인쇄 안 함
    (r,), _ = read(tmp_path, blanks, [("T", without(t_page(n=1), "r1_ra", "ang_hint"))])
    assert (r.pages[0]["r1_ra"], r.pages[0]["ang_hint"]) == ("", "")               # 태승은 그대로


NONE_MARKS = ("N/A", "NA", "없음", "-", "X")


def test_none_marks():
    assert all(map(values.is_none, (*NONE_MARKS, "n/a", "x", "×", "—", "해당 없음")))
    assert not any(map(values.is_none, ("", "0", "-0.1", "0.2", "X1", "30")))


@pytest.mark.parametrize("mark", ["", *NONE_MARKS])
def test_basic_tag_no_requirement_prints_na_and_skips_range(tmp_path, blanks, mark):
    """AM·ACM: Tolerance 줄 Ra·각도가 비었거나 해당 없음 표시 → N/A, 표의 조도는 범위 검사 없이 쓴 그대로."""
    cells = am_page(n=3, ra_lo=mark, ra_hi=mark, ang_hint=mark, r1_ra="9.9", r2_ra="-")
    for kind in ("AM", "ACM"):
        (r,), fake = read(tmp_path, blanks, [(kind, cells)], low={"ra_lo": 0.5} if not mark else None)
        p = r.pages[0]
        assert not r.checks and [p[k] for k in ("ra_lo", "ra_hi", "ang_hint")] == ["N/A"] * 3
        assert [p[f"r{i}_ra"] for i in (1, 2, 3)] == ["Ra 9.9", "-", "Ra 0.3"]
        asked = fake.calls[0][2]["messages"][0]["content"][1]["text"]
        assert "해당 없음 표시" in next(ln for ln in asked.splitlines() if ln.startswith("ra_lo:"))
        assert "해당 없음 표시" not in next(ln for ln in asked.splitlines() if ln.startswith("tol_lo:"))


def test_basic_tag_ra_requirement_still_checked(tmp_path, blanks):
    (r,), _ = read(tmp_path, blanks, [("AM", am_page(n=2, r1_ra="9.9", r2_ra="-"))])
    assert r.checks == ["Ra #1", "Ra #2"]                                         # 요구가 있으면 지금처럼
    (r,), _ = read(tmp_path, blanks, [("AM", am_page(n=2, ra_lo="", r1_ra="9.9"))])
    assert r.checks == ["Ra #1"] and (r.pages[0]["ra_lo"], r.pages[0]["ra_hi"]) == ("", "0.4")     # 상한만
    (r,), _ = read(tmp_path, blanks, [("AM", am_page(n=1, ra_lo="-", ra_hi="-"))], low={"ra_lo": 0.5},
                   fixed={"ra_lo": ("-", 0.5)})
    assert r.checks == ["조도 하한"]                                              # 표시인지 숫자인지 확신이 없으면 사람이
    (r,), _ = read(tmp_path, blanks, [("AM", am_page(n=1))], wrong={"ang_hint": ""}, fixed={"ang_hint": ("", 0.9)})
    assert r.checks == ["각도 힌트"]                                              # 글씨가 있는데 못 읽음은 빈칸이 아님


@pytest.mark.parametrize("mark", ["", *NONE_MARKS])
def test_basic_form_no_requirement_marks_become_na(tmp_path, blanks, mark):
    cells = {**RANGE_PAGE, "spec": "Ø57.15 +0~+0.05 Ra0.1~0.2", "ra": mark, "ang": mark}
    for kind in ("A", "AC"):
        (r,), _ = read(tmp_path, blanks, [(kind, cells)], low={"ra": 0.5} if not mark else None)
        assert not r.checks and (r.pages[0]["ra"], r.pages[0]["ang"]) == ("N/A", "N/A")


@pytest.mark.parametrize("kind", ["T", "S"])
def test_taeseung_none_marks_unchanged(tmp_path, blanks, kind):
    (r,), fake = read(tmp_path, blanks, [(kind, t_page(n=1, ra_lo="-", ra_hi="X", ang_hint="없음", r1_ra="-"))])
    assert r.checks == ["조도 하한", "조도 상한", "각도 힌트", "Ra #1"]
    assert "해당 없음 표시" not in fake.calls[0][2]["messages"][0]["content"][1]["text"]
    (r,), _ = read(tmp_path, blanks, [(kind, t_page(n=1, ra_lo="", ra_hi="", ang_hint=""))])
    assert not r.checks and [r.pages[0][k] for k in ("ra_lo", "ra_hi", "ang_hint")] == [""] * 3


def test_basic_tag_sheets_are_independent(tmp_path, blanks):
    """여러 장: 장마다 한 쪽, TAG 는 쓴 그대로. 수신 글씨가 조금 달라도 같은 거래처면 한 묶음, 다른 거래처면 따로."""
    pages = [("AM", am_page(n=10)), ("AM", am_page(n=2, r1_tag="11", client="대한정일")),
             ("AM", am_page(n=2, r1_tag="K-7", r2_tag="K-9", client="태승기계")), ("ACM", am_page(n=1)),
             ("AM", without(am_page(n=1, r1_tag="21"), "client", "item"))]
    reports, _ = read(tmp_path, blanks, pages)
    assert [(r.kind, r.client, r.source_pages) for r in reports] == [
        ("AM", "대한정밀", [1, 2]), ("AM", "태승기계", [3, 5]), ("ACM", "대한정밀", [4])]
    one, two, _ = reports
    assert [tags_of(p) for p in one.pages] == [[f"#{i}" for i in range(1, 11)], ["#11", "#12"]] and not one.checks
    assert tags_of(two.pages[0]) == ["K-7", "K-9"] and tags_of(two.pages[1]) == ["#21"]      # 빈 수신은 앞 장 것
    with pymupdf.open(output.write(one, tmp_path / "o")[0]) as d:
        assert len(d) == 2 and all("대한정밀" in p.get_text() for p in d)


def test_basic_tag_scans_in_ten_minutes_are_numbered(env, blanks):
    pages = [am_page(n=1), am_page(n=1, r1_tag="11", client="대한정일"), am_page(n=1, client="태승기계")]
    w = env.watch(pages)
    w.now = datetime.now
    first = feed(env, w, blanks, "a.pdf", "AM", pages[0], 0)
    assert first.startswith("SH-AM-")
    assert feed(env, w, blanks, "b.pdf", "AM", pages[1], 5) == first + "-2"
    assert store.split_no(first)[0] not in feed(env, w, blanks, "c.pdf", "AM", pages[2], 6)


def test_blank_back_side_skipped_and_wrong_file(tmp_path, blanks):
    back = np.full_like(blanks["H"], 250)
    imgs = [scan(blanks, "H", {**HH, **h_rows(1)}), back]
    v, _ = vis(tmp_path, [{**HH, **h_rows(1)}])
    (r,) = reader.read_file(save_pdf(tmp_path / "a.pdf", imgs), v, master(*MASTER))
    assert r.source_pages == [1]
    with pytest.raises(CertError, match="빈 파일"):
        reader.read_file(save_pdf(tmp_path / "b.pdf", [back]), v)
    (tmp_path / "c.pdf").write_bytes(b"not a pdf")
    with pytest.raises(CertError, match="열기 실패"):
        reader.read_file(tmp_path / "c.pdf", v)


# ---------------------------------------------------------------- 나까조·해길 제빙기 파이프
def without(d, *keys):
    return {k: v for k, v in d.items() if k not in keys}


def test_blank_tolerance_bracket_uses_default_others_stay_blank(tmp_path, blanks):
    cells = without({**HH, **h_rows(2)}, "tol_hint", "ra_lo", "ra_hi", "ang_hint")
    (r,), _ = read(tmp_path, blanks, [("H", cells)])
    p = r.pages[0]
    assert p["tol_hint"] == "45.43 +0~+0.05" and (p["ra_lo"], p["ra_hi"], p["ang_hint"]) == ("", "", "")
    assert not r.checks and not r.mismatch
    (r,), _ = read(tmp_path, blanks, [("H", {**cells, "r2_tol": "+0.07"})])
    assert r.checks == ["공차 2행"]                                     # 기본값으로 범위 검사도 함
    (r,), _ = read(tmp_path, blanks, [("H", {**cells, "spec": "Ø47.5 +0~+0.05"})])
    assert r.pages[0]["tol_hint"] == "45.43 +0~+0.05" and r.checks == ["공차 힌트"]   # 규격과 다르면 사람이 봄


def test_unreadable_tolerance_bracket_is_not_defaulted(tmp_path, blanks):
    cells = {**HH, **h_rows(1)}
    (r,), _ = read(tmp_path, blanks, [("H", cells)], wrong={"tol_hint": ""}, fixed={"tol_hint": ("", 0.9)})
    assert r.pages[0]["tol_hint"] == "" and "공차 힌트" in r.checks


def test_other_forms_get_no_default(tmp_path, blanks):
    (r,), _ = read(tmp_path, blanks, [("T", without(t_page(), "tol_base"))])
    assert r.pages[0]["tol_base"] == "" and not r.mismatch


def test_partial_bracket_and_partial_roughness_stay_as_written(tmp_path, blanks):
    cells = without({**HH, **h_rows(2)}, "ra_hi", "r1_ra2", "r1_ra3", "r2_ra1", "r2_ra2", "r2_ra3")
    (r,), _ = read(tmp_path, blanks, [("H", cells)])
    p = r.pages[0]
    assert (p["ra_lo"], p["ra_hi"]) == ("1.7", "") and not r.checks and not r.mismatch
    assert [p.get(f"r{i}_ra{k}", "") for i in (1, 2) for k in (1, 2, 3)] == ["Ra 1.7", "", "", "", "", ""]
    with pymupdf.open(output.write(r, tmp_path / "o")[0]) as d:
        text = " ".join(d[0].get_text().split())
    assert "N/A" not in text and "2.0" not in text and "1.7" in text


@pytest.mark.parametrize("kind", ["P", "H"])
def test_first_row_angle_and_tolerance_fill_down(tmp_path, blanks, kind):
    ra = "ra" if kind == "P" else "ra1"
    one = {**HH, "ang_hint": "30", "ra_lo": "0.8", "ra_hi": "1.0", "r1_tol": "+0~+0.05", "r1_ang": "30",
           "r1_" + ra: "0.9", "r2_" + ra: "0.8", "r3_" + ra: "1.0"}
    two = {"r1_" + ra: "0.9"}                                         # 둘째 장(머리글 비움)까지 이어짐
    (r,), _ = read(tmp_path, blanks, [(kind, one), (kind, two)])
    cells = {k: v for p in r.pages for k, v in p.items() if k.endswith(("_ang", "_tol"))}
    assert set(cells.values()) == {"30°", "+0~+0.05"} and not r.checks and not r.mismatch
    n = sum(1 for p in r.pages for k in p if k.endswith("_ang"))
    assert n == 4                                                     # 쓴 줄만 — 빈 줄을 만들지 않음
    assert "2장째 각도 1행 (첫 줄과 같음)" in [t.label for t in r.tiles]


def test_fill_down_only_when_rest_is_blank_and_never_roughness(tmp_path, blanks):
    cells = without({**HH, **h_rows(3)}, "r3_ang", "r2_ra1", "r3_ra1")
    (r,), _ = read(tmp_path, blanks, [("H", cells)])
    p = r.pages[0]
    assert (p["r2_ang"], p["r3_ang"]) == ("25°", "") and p["r2_ra1"] == p["r3_ra1"] == ""
    cells = without({**HH, **h_rows(3), "r1_ang": "45"}, "r2_ang", "r3_ang")
    (r,), _ = read(tmp_path, blanks, [("H", cells)])
    assert r.pages[0]["r3_ang"] == "45°" and r.checks == ["각도 1행"]    # 범위 밖 알림은 첫 줄 한 번


def written(dia="45.43", angle="", ra=(None, None), spec="", note="", tol="+0~+0.05"):
    return products.Written(values.parse_tol(f"Ø{dia} {tol}"), angle, tuple(v and D(v) for v in ra), spec, note)


def test_product_table_loads():
    rows = products.load()
    assert len(rows) == 21 and all(p.tol.lo == 0 and p.tol.hi == D("0.05") and p.angles for p in rows)
    assert rows[4].ra == (D("1.6"), D("1.6")) and rows[6].angles == {D(15), D(30)}
    for p in rows:                                                   # 표의 모든 줄은 자기 자신과 맞음
        w = products.Written(p.tol, ",".join(map(str, p.angles)), p.ra, f"{p.type} {p.len}L")
        assert products.mismatch("P", w) == "", p


def test_product_mismatch_message():
    assert products.mismatch("P", written(angle="30", ra=("1.7", "2.0"))) == \
        "나까조 성적서 — 품목표와 불일치 (Ø45.43 / 각도 30° / Ra 1.7~2.0, 가장 가까운 TYPE: 70K)"
    ok = [written(), written(angle="30"), written(angle="15"), written(ra=("1.7", None)),
          written(angle="45", ra=("1.3", "1.5"), spec="STO401 × 300"),
          written(angle="30", ra=("0.8", "1.0"), spec="STO-401 (No.2)"), written("47.5", "40", ("1.6", None), "직선무늬 294")]
    assert [products.mismatch("H", w) for w in ok] == [""] * len(ok)
    bad = {"NF-G": written(angle="30", spec="NF-G"), "70K": written(angle="30", note="70K 300L"),
           "STO-401 135°": written(angle="30", spec="STO-401")}
    for name, w in bad.items():
        assert products.mismatch("H", w).endswith(f"가장 가까운 TYPE: {name})"), name
    assert "길이 300" in products.mismatch("H", bad["70K"])
    assert "Ø45.43 +0~+0.1" in products.mismatch("H", written(tol="+0~+0.1"))


def test_product_length():
    for s in ("Ø45.43 × 300", "300L", "L300", "L=300", "300mm", "Ø45.43 300"):
        assert products.find_length(s) == 300, s
    for s in ("Ø45.43 +0~+0.05", "135°", "500개", "300L 230L", "", "KS-401"):
        assert products.find_length(s) is None, s
    assert products.find_length("", "500") is None


# ---------------------------------------------------------------- 현황표 대조
def item(rid, client, spec, name=""):
    return sheetrows.SheetItem(rid, client, name, spec)


def test_sheet_reconcile(tmp_path, blanks):
    items = [item("ab12cd34", "주식회사 해길상사", "Ø45.43 +0.0~+0.05"), item("ffff0000", "태승기계", "Ø45.43 +0~+0.05")]
    (r,), _ = read(tmp_path, blanks, [("H", {**HH, **h_rows(1)})], items=items)
    assert r.pages[0]["spec"] == "Ø45.43 +0~+0.05" and r.report_no == "SH-H-20261216-AB12CD" and not r.checks
    assert r.pages[0]["qty"] == "500개"                                         # 수량은 손글씨 그대로
    (r,), _ = read(tmp_path, blanks, [("H", {**HH, "spec": "Ø45.48 +0~+0.05", **h_rows(1)})], items=items)
    assert r.pages[0]["spec"] == "Ø45.43 +0~+0.05" and r.checks == ["규격"]   # 숫자가 다르면 바꾸되 [확인]
    (r,), _ = read(tmp_path, blanks, [("H", {**HH, "spec": "모델 TX-9", **h_rows(1)})], items=items)
    assert r.pages[0]["spec"] == "모델 TX-9" and not r.row_id


def test_sheet_best_refuses_tie():
    items = [item("a" * 8, "가", "Ø30 +0~+0.02"), item("b" * 8, "가", "Ø30 +0~+0.03")]
    assert sheetrows.best(items, "가", "", "Ø30 +0~+0.0")[0] is None
    assert sheetrows.best(items, "가", "", "Ø30 +0~+0.03")[0].row_id == "b" * 8


def test_row_items_skip_shipped():
    scfg = watcher.load_config()["sheets"]["imgagong"]
    row = [""] * 25
    for name, v in (("main_msg", "시린더호닝"), ("spec_qty", "Ø30 +0.0~+0.03 / 720 × 2개"), ("row_id", "ab12cd34"),
                    ("shipped", "FALSE"), ("item_text", "시린더호닝")):
        row[scfg["columns"][name] - 1] = v
    (it,) = sheetrows.row_items(scfg, row, "대한정밀")
    assert it.row_id == "ab12cd34" and it.item == "시린더호닝" and "30" in it.spec and "2개" not in it.spec
    snap = {"imgagong": {"rows": [{"row": row, "client_resolved": "대한정밀"}]}}
    assert sheetrows.from_snapshots({"sheets": {"imgagong": scfg}}, snap) == [it]
    row[scfg["columns"]["shipped"] - 1] = "TRUE"
    assert sheetrows.row_items(scfg, row, "대한정밀") == []
    names = []
    assert sheetrows.from_snapshots({"sheets": {"imgagong": scfg}}, snap, names) == [] and names == ["대한정밀"]


def test_from_sheets_reads_current_tab_only():
    cfg = watcher.load_config()
    cfg = {"common": cfg["common"], "sheets": {"pipe": cfg["sheets"]["pipe"]}}
    n = max(cfg["sheets"]["pipe"]["columns"].values())

    def row(day, who, size, shipped, rid):
        r = [day, who, "H.P", size, "500", "3개", "TRUE", shipped] + [""] * (n - 8)
        r[cfg["sheets"]["pipe"]["columns"]["row_id"] - 1] = rid
        return r
    tabs = [SimpleNamespace(title=t, index=i, get_all_values=lambda t=t: [["날짜"] * n, row("12/1", "해길상사", "45x55", "FALSE", "a" * 8),
                                                                row("", "", "50x60", "FALSE", "b" * 8),
                                                                row("12/2", "태승기계", "30x40", "TRUE", "c" * 8)]
                            if t == "당월" else pytest.fail("다른 탭을 읽음")) for i, t in enumerate(("11월", "당월"))]
    got = sheetrows.from_sheets(cfg, master(*MASTER), lambda _id: SimpleNamespace(worksheets=lambda: tabs), names := [])
    assert names == ["주식회사 해길상사", "태승기계"]                 # 출고완료 행도 수신 후보
    assert [(i.row_id, i.client, i.spec) for i in got] == [("a" * 8, "주식회사 해길상사", "45x55 / 500L"),
                                                          ("b" * 8, "주식회사 해길상사", "50x60 / 500L")]


# ---------------------------------------------------------------- 감시
@pytest.fixture
def env(tmp_path, blanks):
    con = sqlite3.connect(":memory:")
    store.ensure_tables(con)
    inbox, done = tmp_path / "현장성적서", tmp_path / "완료성적서"
    inbox.mkdir()
    cfg = {"cert": {"enabled": True, "inbox": str(inbox), "done": str(done), "auto_print": False}, "sheets": {}}
    e = SimpleNamespace(con=con, inbox=inbox, done=done, cfg=cfg, t=[0.0], sms=[], tmp=tmp_path, printed=[])

    def watcher_for(pages, printer=None, **kw):
        v, e.fake = vis(tmp_path, pages, **kw)
        return watch.CertWatch(cfg, con, v, master(*MASTER), clock=lambda: e.t[0],
                               now=lambda: datetime(2026, 12, 16, 16, 0), notify=e.sms.append,
                               printer=printer or fake_printer(e.printed))
    e.watch = watcher_for
    return e


def fake_printer(printed, ready="", ok=True, notes=()):
    """진짜 CertPrinter + 가짜 대기열. printed 에 (파일 이름, PDF 글자)."""
    def start(pdf):
        printed.append((os.path.basename(pdf), pdf_text(pdf)))
    queue = SimpleNamespace(name="명세표", check_ready=lambda: ready, job_ids=set,
                            watch=lambda *a, **k: SimpleNamespace(ok=ok, reason="" if ok else "대기열에서 60초 넘게 안 빠짐",
                                                                  notes=list(notes)))
    return printing.CertPrinter({}, queue, SimpleNamespace(start=start, finish=lambda p: (0, "")))


def test_watch_waits_for_stable_size_then_processes(env, blanks):
    cells = {**HH, **h_rows(1)}
    w = env.watch([cells])
    path = env.inbox / "스캔1.pdf"
    path.write_bytes(b"%PDF part")
    assert w.tick() is None
    env.t[0] = 4
    save_pdf(path, [scan(blanks, "H", cells, 1.0)])      # 아직 쓰는 중 — 크기 바뀜
    assert w.tick() is None
    env.t[0] = 8.9
    assert w.tick() is None and not env.fake.calls
    env.t[0] = 9                                          # 크기가 5초 그대로
    assert w.tick() == path
    no, src, pdf, n = env.con.execute("SELECT report_no, source_path, result_path, n_check FROM certs").fetchone()
    assert src == str(env.inbox / "처리됨" / "2026-12" / "스캔1.pdf") and os.path.exists(src) and not path.exists()
    assert sorted(p.name for p in env.done.iterdir()) == [f"해길상사_20261216_{no}.pdf", f"해길상사_20261216_{no}_검토.jpg"]
    assert n == 0 and env.sms == ["성적서 해길상사 완료"] and os.path.exists(pdf)
    assert w.tick() is None and len(env.sms) == 1


def test_cert_read_redo_replaces_old_record_and_prints(env, blanks, monkeypatch):
    """cert read --redo: 이전 certs 행·완료성적서 파일을 지우고 다시 처리 (원본은 처리됨에 그대로, 중복 번호 아님, 자동 인쇄)."""
    cells = {**HH, **h_rows(1)}
    old = {**cells, "insp_y": "0026"}
    w = env.watch([old])
    path = save_pdf(env.inbox / "scan_2026-12-16_15-00-00.pdf", [scan(blanks, "H", old)])
    w.tick()
    env.t[0] = 9
    assert w.tick() == path
    src = env.inbox / "처리됨" / "2026-12" / path.name
    (first,) = env.con.execute("SELECT report_no FROM certs").fetchone()
    env.con.execute("UPDATE certs SET n_check=1, checks='검사일자'")            # 예전 규칙이 남긴 보류 기록인 척
    stale = env.done / f"해길상사_00261216_{first}_확인필요.pdf"
    (env.done / f"해길상사_20261216_{first}.pdf").rename(stale)
    env.con.execute("UPDATE certs SET result_path=?", (str(stale),))
    env.con.commit()
    v, _ = vis(env.tmp, [cells])
    cfg = {**env.cfg, "cert": {**env.cfg["cert"], "auto_print": True}}
    said = []
    assert cli.cmd_redo(str(src), env.con, cfg, vision=v, items=[], printer=fake_printer(env.printed),
                        notify=said.append) == 0
    rows = env.con.execute("SELECT report_no, source_path, n_check, printed_at FROM certs").fetchall()
    assert len(rows) == 1 and rows[0][1] == str(src) and rows[0][2] == 0 and rows[0][3]
    assert "-20261216-" in rows[0][0] and src.exists() and not list((env.inbox / "처리됨" / "2026-12").glob("* (2)*"))
    assert sorted(p.name for p in env.done.iterdir()) == [f"해길상사_20261216_{rows[0][0]}.pdf",
                                                          f"해길상사_20261216_{rows[0][0]}_검토.jpg"]
    assert len(env.printed) == 1 and len(said) == 1 and said[0].startswith("성적서 해길상사 완료")
    monkeypatch.setattr("gyeongri.web.headless_session", lambda: True)
    assert cli.cmd_redo(str(src), env.con, cfg) == 1                        # 화면 없는 세션은 desktop_run 안내, 아무것도 안 지움
    assert env.con.execute("SELECT COUNT(*) FROM certs").fetchone()[0] == 1


def feed(env, w, blanks, name, kind, cells, minute):
    """현장성적서에 minute 분에 들어온 파일 하나를 처리 → 새 보고서 번호."""
    had = {n for n, in env.con.execute("SELECT report_no FROM certs")}
    path = save_pdf(env.inbox / name, [scan(blanks, kind, cells)])
    at = datetime(2026, 12, 16, 15, 0).timestamp() + minute * 60
    os.utime(path, (at, at))
    w.tick()
    env.t[0] += 20
    assert w.tick() == path
    new = {n for n, in env.con.execute("SELECT report_no FROM certs")} - had
    return max(new, key=lambda n: store.split_no(n)[1])


def pdf_text(path):
    with pymupdf.open(path) as d:
        return "".join(p.get_text() for p in d)


def test_watch_bundles_scans_in_ten_minutes(env, blanks):
    pages = [t_page(n=1, r1_tag="#1"), t_page(n=1, r1_tag="11", hi="0.030"), t_page(n=1, r1_tag="21번"),
             t_page("25.4", n=1), t_page(n=1), t_page(n=1)]
    w = env.watch(pages)
    w.now = datetime.now
    first = feed(env, w, blanks, "a.pdf", "T", pages[0], 0)
    stem = store.split_no(first)[0]
    assert store.split_no(first)[1] == 0
    assert feed(env, w, blanks, "b.pdf", "T", pages[1], 9) == first + "-2"
    assert feed(env, w, blanks, "c.pdf", "T", pages[2], 18) == first + "-3"          # 앞 장에서 9분 — 잇달아
    assert stem not in feed(env, w, blanks, "d.pdf", "T", pages[3], 19)              # 다른 Tolerance
    assert stem not in feed(env, w, blanks, "e.pdf", "S", pages[4], 19)              # 다른 거래처
    assert stem not in feed(env, w, blanks, "f.pdf", "T", pages[5], 29)              # 11분 뒤
    got = {n: p for n, p in env.con.execute("SELECT report_no, result_path FROM certs") if stem in n}
    assert set(got) == {first + t for t in ("-1", "-2", "-3")}
    for (no, p), tag in zip(sorted(got.items()), ("#1", "#11", "#21")):               # 합치지 않고 장마다 한 파일
        text = pdf_text(p)
        assert no in text and tag in text.split() and no in os.path.basename(p)
    assert len(list(env.done.glob("*.pdf"))) == len(list(env.done.glob("*_검토.jpg"))) == 6
    assert store.get(env.con, first)["report_no"] == first + "-1" and store.exists(env.con, first)      # 옛 번호로도 찾음


def test_watch_bundle_leaves_first_when_file_is_gone_or_edited(env, blanks):
    cells = {**HH, **h_rows(1)}
    w = env.watch([cells] * 3)
    w.now = datetime.now
    first = feed(env, w, blanks, "a.pdf", "H", cells, 0)
    (pdf,) = env.done.glob("*.pdf")
    later = datetime.now().timestamp() + 3600
    os.utime(pdf, (later, later))                                                    # 사람이 고쳐 저장함
    assert feed(env, w, blanks, "b.pdf", "H", cells, 1) == first + "-2"
    assert pdf.exists() and store.get(env.con, first)["report_no"] == first
    pdf.unlink()
    from cert import cli
    assert cli.result_file(store.get(env.con, first), str(env.done)) is None         # -2 파일을 첫 장으로 착각하지 않음
    assert feed(env, w, blanks, "c.pdf", "H", cells, 2) == first + "-3"


def test_watch_bundle_first_restored_when_rename_fails(env, blanks, monkeypatch):
    cells = {**HH, **h_rows(1)}
    w = env.watch([cells] * 2)
    w.now = datetime.now
    first = feed(env, w, blanks, "a.pdf", "H", cells, 0)
    before = sorted(p.name for p in env.done.iterdir())
    monkeypatch.setattr(store, "rename", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    assert feed(env, w, blanks, "b.pdf", "H", cells, 1) == first + "-2"
    assert set(before) < {p.name for p in env.done.iterdir()} and len(list(env.done.iterdir())) == 4
    assert first in pdf_text(store.get(env.con, first)["result_path"])


def test_watch_check_file_name_and_no_mark_in_pdf(env, blanks):
    cells = {**HH, **h_rows(1), "r1_ang": "45"}
    w = env.watch([cells])
    save_pdf(env.inbox / "a.pdf", [scan(blanks, "H", cells)])
    w.tick()
    env.t[0] = 15
    w.tick()
    names = sorted(p.name for p in env.done.iterdir())
    assert names[0].endswith("_확인필요.pdf") and names[1].endswith("_확인필요_검토.jpg")
    with pymupdf.open(env.done / names[0]) as d:
        assert "확인" not in "".join(p.get_text() for p in d) and "45°" in d[0].get_text()
    im = np.asarray(Image.open(env.done / names[1]).convert("RGB")).astype(int)
    assert ((im[..., 0] > 190) & (im[..., 1] < 40) & (im[..., 2] < 40)).sum() > 3000        # 빨간 테두리
    assert env.sms == ["성적서 해길상사 — 확인 1칸(각도 1행)"]


def test_watch_product_mismatch_sends_one_more_sms(env, blanks, monkeypatch):
    cells = {**HH, **h_rows(1), "ang_hint": "30", "r1_ang": "30"}
    w = env.watch([cells, cells])
    save_pdf(env.inbox / "a.pdf", [scan(blanks, "H", cells)])
    w.tick()
    env.t[0] = 15
    w.tick()
    assert env.sms == ["성적서 해길상사 완료",
                       "해길상사 성적서 — 품목표와 불일치 (Ø45.43 / 각도 30° / Ra 1.7~2.0, 가장 가까운 TYPE: 70K)"]
    assert len(list(env.done.glob("*.pdf"))) == 1 and not list(env.done.glob("*확인필요*"))
    monkeypatch.setattr(products, "TYPES_YAML", env.tmp / "none.yaml")       # 표를 못 읽어도 성적서는 나옴
    save_pdf(env.inbox / "b.pdf", [scan(blanks, "H", cells)])
    w.tick()
    env.t[0] = 40
    w.tick()
    assert env.sms[2:] == ["성적서 해길상사 완료"] and len(list(env.done.glob("*.pdf"))) == 2


def test_watch_align_failure_goes_to_check_folder(env, blanks):
    w = env.watch([])
    bad = blanks["A"].copy()
    bad[:300, :300] = 255
    save_pdf(env.inbox / "b.pdf", [bad])
    w.tick()
    env.t[0] = 20
    w.tick()
    assert (env.inbox / "확인필요" / "b.pdf").exists() and not env.done.exists()
    assert len(env.sms) == 1 and "[정렬 실패]" in env.sms[0] and "b.pdf" in env.sms[0]


def test_watch_ai_outage_keeps_file_and_retries(env, blanks):
    w = env.watch([], fail=("claude-haiku-5-5", "claude-sonnet-5-5"))
    path = save_pdf(env.inbox / "c.pdf", [blanks["H"]])
    w.tick()
    env.t[0] = 15
    assert w.tick() is None and path.exists() and not env.sms
    n = len(env.fake.calls)
    env.t[0] = 30
    assert w.tick() is None and len(env.fake.calls) == n          # 2분 안에는 다시 안 부름
    env.t[0] = 140
    assert w.tick() is None and path.exists()
    env.t[0] = 270
    assert w.tick() == path and (env.inbox / "확인필요" / "c.pdf").exists() and "[판독 실패]" in env.sms[0]


def test_watch_db_failure_restores_original(env, blanks, monkeypatch):
    cells = {**HH, **h_rows(1)}
    w = env.watch([cells])
    save_pdf(env.inbox / "d.pdf", [scan(blanks, "H", cells)])
    w.tick()
    env.t[0] = 15
    monkeypatch.setattr(store, "add", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    w.tick()
    assert (env.inbox / "확인필요" / "d.pdf").exists() and not list(env.done.iterdir())
    assert "[처리 오류]" in env.sms[0]


def test_watch_disabled_touches_nothing(env):
    env.cfg["cert"]["enabled"] = False                 # 실제 설정 파일의 enabled 와 상관없이 꺼진 상태를 직접 검사
    w = env.watch([])
    (env.inbox / "x.pdf").write_bytes(b"x")
    assert w.tick() is None and not w.seen
    assert (env.inbox / "x.pdf").exists() and not env.done.exists() and not env.sms and not env.fake.calls
    real = watcher.load_config()["cert"]
    assert real["model"] == "claude-haiku-5-5" and real["fallback"] == "claude-sonnet-5-5"


def test_row_id_number_not_reused(env, blanks):
    """같은 행 성적서가 이미 있으면 난수 번호 (덮어쓰기 없음)."""
    items = [item("ab12cd34", "주식회사 해길상사", "Ø45.43 +0~+0.05")]
    pg = reader.Page(1, "H", forms.load_layout("H"), {**{k: "" for k in forms.load_layout("H")["fields"]}, **HH})
    pg.conf = dict.fromkeys(pg.text, 1.0)
    first = reader.Builder([pg], DAY, master(*MASTER), items).build()
    assert first.report_no == "SH-H-20261216-AB12CD"
    again = reader.Builder([pg], DAY, master(*MASTER), items, taken=lambda no: no == first.report_no).build()
    assert again.report_no != first.report_no and len(again.report_no) == len(first.report_no)


def test_cert_sms_follows_quiet_hours(tmp_path):
    from tests.test_notifier import make
    n, _, clock, post = make(tmp_path, now=datetime(2026, 12, 16, 20, 0))      # 조용 시간 → 이월
    n.cert_alert("성적서 해길상사 완료")
    assert not post.calls
    clock.t = datetime(2026, 12, 17, 7, 40)
    n.tick(summary=False)
    assert len(post.calls) == 1 and "성적서 해길상사 완료" in post.bodies[0]


# ---------------------------------------------------------------- 자동 인쇄 · 보류 안내문
def run_one(env, w, name, pages_imgs):
    path = save_pdf(env.inbox / name, pages_imgs)
    w.tick()
    env.t[0] += 6
    assert w.tick() == path
    return path


def test_auto_print_clean_report_once(env, blanks):
    env.cfg["cert"]["auto_print"] = True
    cells = {**HH, **h_rows(1)}
    w = env.watch([cells])
    run_one(env, w, "a.pdf", [scan(blanks, "H", cells)])
    no, at, err = env.con.execute("SELECT report_no, printed_at, print_error FROM certs").fetchone()
    assert len(env.printed) == 1 and env.printed[0][0].endswith(f"{no}.pdf") and no in env.printed[0][1]
    assert at == "2026-12-16T16:00:00" and err is None
    assert env.sms == ["성적서 해길상사 완료·인쇄"]
    r = store.get(env.con, no)
    rep = reader.Report("H", "해길상사", DAY, no, "", [{}], [], [1])
    assert w.print_reports([rep], env.done, 0) == ({}, "") and len(env.printed) == 1     # 같은 ReportNo 두 번 안 함
    assert r["printed_at"]


def test_auto_print_multi_page_report_prints_all_pages(env, blanks):
    env.cfg["cert"]["auto_print"] = True
    pages = [t_page(n=1, r1_tag="#1"), t_page(n=1, r1_tag="#11")]
    w = env.watch(pages)
    run_one(env, w, "a.pdf", [scan(blanks, "T", p) for p in pages])
    (rec,) = env.con.execute("SELECT report_no, pages, n_check FROM certs").fetchall()
    assert rec[1] == 2 and rec[2] == 0 and len(env.printed) == 1
    with pymupdf.open(store.get(env.con, rec[0])["result_path"]) as d:
        assert d.page_count == 2                                                    # 한 파일 = 모든 쪽이 한 번에


def test_auto_print_off_prints_nothing(env, blanks):
    cells = {**HH, **h_rows(1), "r1_ang": "45"}
    w = env.watch([cells])
    run_one(env, w, "a.pdf", [scan(blanks, "H", cells)])
    assert not env.printed and env.sms == ["성적서 해길상사 — 확인 1칸(각도 1행)"]


def test_check_cells_print_notice_not_report(env, blanks):
    env.cfg["cert"]["auto_print"] = True
    cells = {**HH, **h_rows(1), "r1_ang": "45"}
    w = env.watch([cells])
    path = run_one(env, w, "a.pdf", [scan(blanks, "H", cells)])
    assert env.con.execute("SELECT printed_at FROM certs").fetchone() == (None,)
    assert len(env.printed) == 1 and env.printed[0][0] == "성적서_확인필요_안내.pdf"
    text = env.printed[0][1]
    for line in ("성적서 확인 필요", "대표 또는 BENNY에게 문의하세요.", "Laporan inspeksi perlu dicek.",
                 "Silakan hubungi Bapak Jiho atau BENNY."):
        assert " ".join(line.split()) in " ".join(text.split()), line
    scanned = datetime.fromtimestamp((env.inbox / "처리됨" / "2026-12" / path.name).stat().st_mtime)
    assert f"해길상사 · 해길상사 양식 · {scanned:%H:%M} · 확인 1칸 (각도 1행)" in " ".join(text.split())
    assert env.sms == ["성적서 해길상사 — 확인 1칸(각도 1행)"]
    assert cli.cmd_status(env.con, env.cfg, DAY) == 0


def test_notice_pdf_big_centered_and_editable(tmp_path):
    lines = printing.notice_lines({"hold_notice": {"check": ["제목", "둘째 줄", "─────", "Baris tiga"]}}, False)
    assert lines == ["제목", "둘째 줄", "─────", "Baris tiga"]
    assert printing.notice_lines({}, True)[1].startswith("스캔을 다시 해 주세요")
    pdf = printing.notice_pdf(tmp_path / "n.pdf", printing.NOTICE["rescan"], "a.pdf · 09:15 · [정렬 실패]")
    with pymupdf.open(pdf) as d:
        assert d.page_count == 1 and round(d[0].rect.width) == 595 and round(d[0].rect.height) == 842
        spans = [s for b in d[0].get_text("dict")["blocks"] for ln in b.get("lines", []) for s in ln["spans"]]
    big = [s for s in spans if s["text"].strip() and "09:15" not in s["text"]]
    assert big and min(s["size"] for s in big) >= 24
    for s in big:                                                   # 가운데 정렬
        x0, _, x1, _ = s["bbox"]
        assert abs((x0 + x1) / 2 - 297.6) < 3, s["text"]
    assert any("09:15" in s["text"] and s["size"] < 24 for s in spans)


def test_align_failure_prints_rescan_notice(env, blanks):
    env.cfg["cert"]["auto_print"] = True
    w = env.watch([])
    bad = blanks["A"].copy()
    bad[:300, :300] = 255
    run_one(env, w, "b.pdf", [bad])
    assert (env.inbox / "확인필요" / "b.pdf").exists()
    assert len(env.printed) == 1
    text = " ".join(env.printed[0][1].split())
    assert "스캔을 다시 해 주세요 (종이를 왼쪽 위 모서리에 맞춰)" in text and "Silakan scan ulang" in text
    assert "b.pdf" in text and "[정렬 실패]" in text
    assert "네 모서리 검은 네모(■)가 모두 보여야 합니다" in text and "Keempat kotak hitam" in text
    assert len(env.sms) == 1 and "[정렬 실패]" in env.sms[0] and "안내문" not in env.sms[0]
    assert env.con.execute("SELECT reason, notice FROM cert_holds").fetchone()[1] == ""


def fixes_of(r):
    return printing.worker_fixes([r])


def test_worker_fix_reasons(tmp_path, blanks):
    """빈칸·부호 없음만 작업자용. 썼는데 못 읽음·확신 낮음·범위 밖은 사람이 판단."""
    def one(kind, cells, **kw):
        (r,), _ = read(tmp_path, blanks, [(kind, cells)], **kw)
        assert r.checks
        return fixes_of(r)
    no_base = without(t_page(n=1), "tol_base", "tol_lo", "tol_hi")
    assert one("T", no_base) == (["spec"], True)
    assert one("AM", {**no_base, "client": "대한정밀"}) == (["spec"], True)
    assert one("AM", no_base) == (["spec", "client"], True)
    assert one("M", {**DATES, "X_A": "+0.01"}) == (["spec"], True)
    assert one("T", {**t_page(lo="-0.02", n=1), "tol_hi": "0.03"}) == (["sign"], True)
    assert one("T", t_page(n=2, r1_tag="K-17")) == (["tag"], True)
    assert one("H", {**without({**HH, **h_rows(1)}, "tol_hint"), "spec": "Ø47.5 +0~+0.05"}) == (["spec"], True)
    assert one("T", t_page(n=1), wrong={"tol_base": ""}, fixed={"tol_base": ("", 0.9)}) == ([], False)     # 썼는데 못 읽음
    assert one("T", t_page(n=1), low={"tol_base": 0.5}, fixed={"tol_base": ("57.15", 0.5)}) == ([], False)
    assert one("T", t_page(n=1, r1_X_B="+0.09")) == ([], False)
    assert one("T", {**no_base, "r1_ra": "0.9"}) == (["spec"], False)                                    # 섞임


def test_notice_lines_with_reasons():
    ko, idn = printing.NOTICE["fix"]["spec"]
    assert (ko, idn) == ("규격(Ø·공차)을 적고 다시 스캔하세요", "Tulis ukuran (Ø·toleransi) lalu scan ulang")
    base = printing.NOTICE["check"]
    assert printing.notice_lines({}, False) == base
    assert printing.notice_lines({}, False, ["spec"], True) == [base[0], ko, base[2], base[3], idn]
    assert printing.notice_lines({}, False, ["spec"]) == [base[0], ko, base[1], base[2], base[3], idn, base[4]]
    conf = {"hold_notice": {"check": ["제목", "문의"], "fix": {"spec": ["가", "나"]}}}
    assert printing.notice_lines(conf, False, ["spec"], True) == ["제목", "가", "─────", "나"]
    assert watcher.load_config()["cert"]["hold_notice"]["fix"] == printing.NOTICE["fix"]


def test_notice_with_every_reason_fits_one_page(tmp_path):
    lines = printing.notice_lines({}, False, ["spec", "sign", "client", "tag"])
    with pymupdf.open(printing.notice_pdf(tmp_path / "n.pdf", lines, "맨 아래 작은 글씨 " * 12)) as d:
        spans = [s for b in d[0].get_text("dict")["blocks"] for ln in b.get("lines", []) for s in ln["spans"]]
        assert d.page_count == 1 and min(s["bbox"][1] for s in spans) > 20 and max(s["bbox"][3] for s in spans) < 822
        text = "".join(d[0].get_text().split())
    assert all("".join(x.split()) in text for x in lines if "─" not in x)


@pytest.mark.parametrize("kind", ["A", "AC", "AM", "ACM"])
def test_basic_forms_hold_blank_spec(env, blanks, kind):
    """기본 양식 4종: 규격(기준값)이 비면 성적서 대신 작업자용 안내문, 쓰면 인쇄."""
    env.cfg["cert"]["auto_print"] = True
    good = am_page(n=1) if kind in forms.BASIC_TAG else {**RANGE_PAGE}
    bad = without(good, "spec", "tol_base", "tol_lo", "tol_hi")
    w = env.watch([bad, good])
    run_one(env, w, "a.pdf", [scan(blanks, kind, bad)])
    text = " ".join(env.printed[0][1].split())
    assert len(env.printed) == 1 and "규격(Ø·공차)을 적고 다시 스캔하세요" in text and "BENNY" not in text
    assert "Tulis ukuran (Ø·toleransi) lalu scan ulang" in text
    assert env.con.execute("SELECT printed_at FROM certs").fetchall() == [(None,)]
    run_one(env, w, "b.pdf", [scan(blanks, kind, good)])
    assert len(env.printed) == 2 and env.printed[1][0] != "성적서_확인필요_안내.pdf"


def test_second_sheet_blank_spec_inherits(tmp_path, blanks):
    (r,), _ = read(tmp_path, blanks, [("A", RANGE_PAGE), ("A", without(RANGE_PAGE, "spec"))])
    assert not r.checks and r.source_pages == [1, 2]


def test_blank_spec_prints_worker_notice(env, blanks):
    env.cfg["cert"]["auto_print"] = True
    cells = without(t_page(n=1), "tol_base", "tol_lo", "tol_hi")
    w = env.watch([cells])
    run_one(env, w, "a.pdf", [scan(blanks, "T", cells)])
    text = " ".join(env.printed[0][1].split())
    assert len(env.printed) == 1 and "규격(Ø·공차)을 적고 다시 스캔하세요" in text
    assert "Tulis ukuran (Ø·toleransi) lalu scan ulang" in text and "BENNY" not in text


def test_printer_failure_is_recorded_and_texted(env, blanks):
    env.cfg["cert"]["auto_print"] = True
    cells = {**HH, **h_rows(1)}
    w = env.watch([cells, cells], printer=fake_printer(env.printed, ready="용지 없음"))
    run_one(env, w, "a.pdf", [scan(blanks, "H", cells)])
    no, at, err = env.con.execute("SELECT report_no, printed_at, print_error FROM certs").fetchone()
    assert at is None and err == "프린터 용지 없음" and not env.printed
    assert env.sms == [f"성적서 해길상사 완료 — 인쇄 실패(프린터 용지 없음) — cert print {no}"]
    w._printer = fake_printer(env.printed, notes=["용지 없음"])          # 대기열에서 빠졌어도 용지 없음이 보였으면 실패
    env.sms.clear()
    run_one(env, w, "b.pdf", [scan(blanks, "H", cells)])
    assert len(env.printed) == 1 and "인쇄 실패(용지 없음)" in env.sms[0]
    assert env.con.execute("SELECT COUNT(*) FROM certs WHERE printed_at IS NOT NULL").fetchone() == (0,)


def test_notice_print_failure_in_sms(env, blanks):
    env.cfg["cert"]["auto_print"] = True
    cells = {**HH, **h_rows(1), "r1_ang": "45"}
    w = env.watch([cells], printer=fake_printer(env.printed, ok=False))
    run_one(env, w, "a.pdf", [scan(blanks, "H", cells)])
    assert env.sms == ["성적서 해길상사 — 확인 1칸(각도 1행) · 안내문 인쇄 실패(대기열에서 60초 넘게 안 빠짐)"]
    bad = blanks["A"].copy()
    bad[:300, :300] = 255
    run_one(env, w, "b.pdf", [bad])
    assert env.sms[1].endswith("· 안내문 인쇄 실패(대기열에서 60초 넘게 안 빠짐)")


def test_cmd_print_no_double_print(env, capsys):
    r = reader.Report("H", "해길상사", DAY, "SH-H-20261216-AB12CD", "ab12cd34", [{"spec": "Ø45"}], [], [1])
    pdf, jpg = output.write(r, env.done)
    store.add(env.con, r, "원본.pdf", pdf, jpg, now=datetime(2026, 12, 16, 10))
    old = datetime(2026, 12, 16, 10).timestamp()
    os.utime(pdf, (old, old))
    store.mark_printed(env.con, r.report_no, datetime(2026, 12, 16, 10, 5))
    pr = fake_printer(env.printed)
    assert cli.cmd_print(env.con, r.report_no, env.cfg, printer=pr) == 1 and not env.printed
    assert "--force" in capsys.readouterr().out
    assert cli.cmd_print(env.con, r.report_no, env.cfg, printer=pr, force=True) == 0 and len(env.printed) == 1
    later = datetime.now().timestamp() + 60
    os.utime(pdf, (later, later))                                            # 사람이 고쳐 저장
    assert cli.cmd_print(env.con, r.report_no, env.cfg, printer=pr) == 0 and len(env.printed) == 2
    assert cli.cmd_print(env.con, r.report_no, env.cfg, printer=fake_printer(env.printed, ready="오프라인"), force=True) == 1
    assert store.get(env.con, r.report_no)["print_error"] == "프린터 오프라인"


def test_status_counts_printed_and_held(env, capsys):
    for no, checks, printed in (("SH-H-1", [], True), ("SH-H-2", [], False), ("SH-H-3", ["각도 1행"], False)):
        r = reader.Report("H", "해길상사", DAY, no, "", [{}], [reader.Tile(c, None, "", "x") for c in checks], [1])
        store.add(env.con, r, "s.pdf", "p.pdf", "j.jpg", now=datetime(2026, 12, 16, 10))
        if printed:
            store.mark_printed(env.con, no, datetime(2026, 12, 16, 10, 1))
    store.add_hold(env.con, "b.pdf", "[정렬 실패]", "", datetime(2026, 12, 16, 11))
    store.add_hold(env.con, "c.pdf", "[정렬 실패]", "", datetime(2026, 12, 15, 11))      # 어제
    assert store.print_counts(env.con, "2026-12-16") == (1, 2)
    cli.cmd_status(env.con, env.cfg, DAY)
    assert "오늘 인쇄 1건 · 보류 2건" in capsys.readouterr().out


def test_wait_and_watch_checks_inbox_every_poll():
    t, ticks = [0.0], []

    def wait(sec):
        t[0] += sec
        return t[0] >= 100                        # 100초에 중지 요청
    certw = SimpleNamespace(opts={"poll_sec": 5}, tick=lambda snap: ticks.append(t[0]), con=None)
    assert watch.wait_and_watch(certw, 12, {}, wait=wait, clock=lambda: t[0]) is False
    assert ticks == [5, 10] and t[0] == 12
    assert watch.wait_and_watch(None, 3, wait=lambda s: s == 3) is True
    t[0] = 90
    assert watch.wait_and_watch(certw, 30, {}, wait=wait, clock=lambda: t[0]) is True and ticks[-1] == 95


def test_defaults_print_and_settle_fast():
    assert watch.DEFAULTS["auto_print"] is True and watch.DEFAULTS["settle_sec"] == 5 and watch.DEFAULTS["poll_sec"] == 5


# ---------------------------------------------------------------- 명령
def test_cmd_read_only_reads(tmp_path, blanks, capsys, monkeypatch):
    db = tmp_path / "agent.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE clients(name TEXT, reg_no TEXT, n_statements INTEGER, last_date TEXT)")
    con.commit()
    con.close()
    before = db.read_bytes()
    monkeypatch.setattr(watcher, "ALIASES_YAML", tmp_path / "none.yaml")
    cells = {**HH, **h_rows(1), "r1_tol": "+0.09"}
    src = save_pdf(tmp_path / "s.pdf", [scan(blanks, "H", cells)])
    v, _ = vis(tmp_path, [cells])
    sent = len(notifier.sent)
    assert cli.cmd_read(str(src), str(db), vision=v, items=[]) == 0
    out = capsys.readouterr().out
    assert "공차 1행" in out and "[확인] 범위 밖 0~0.05" in out and "확인 1칸" in out
    made = [p for p in (cli.OUT / "read").rglob("*") if p.is_file()]
    assert sorted(p.suffix for p in made) == [".jpg", ".pdf"]
    assert src.exists() and db.read_bytes() == before and len(notifier.sent) == sent


def test_debug_saves_aligned_page_with_boxes(tmp_path, blanks, capsys):
    bad = np.full_like(blanks["A"], 250)
    bad[900:1500, 300:1500] = 0
    src = save_pdf(tmp_path / "스캔.pdf", [scan(blanks, "T", {}, 1.0), bad])
    cli.save_aligned(src, tmp_path / "o")
    assert [p.name for p in (tmp_path / "o").iterdir()] == ["스캔_정렬.jpg"]
    assert "T-v3" in (out := capsys.readouterr().out) and "2쪽 정렬 그림 없음: [정렬 실패]" in out
    im = np.asarray(Image.open(tmp_path / "o" / "스캔_정렬.jpg").convert("RGB")).astype(int)
    for fid in ("insp_y", "tol_hi", "r1_X_A", "r10_ra"):
        x, t, w, h = forms.load_layout("T")["fields"][fid]["rect"]
        edge = im[round((t + h) * align.PX) - 1:round((t + h) * align.PX) + 2, round((x + 1) * align.PX):round((x + w - 1) * align.PX)]
        assert ((edge[..., 0] > 180) & (edge[..., 1] < 110)).any(axis=0).mean() > 0.9, fid


def test_cmd_find_status_print(env, capsys):
    r = reader.Report("H", "해길상사", DAY, "SH-H-20261216-AB12CD", "ab12cd34", [{"spec": "Ø45"}],
                      [reader.Tile("공차 1행", None, "+0.09", "범위 밖")], [1])
    pdf, jpg = output.write(r, env.done)
    store.add(env.con, r, "원본.pdf", pdf, jpg, now=datetime(2026, 12, 16, 10))
    assert cli.cmd_find(env.con, "해길") == 0 and cli.cmd_find(env.con, "ab12cd") == 0 and cli.cmd_find(env.con, "없음") == 1
    assert cli.cmd_status(env.con, env.cfg, DAY) == 0
    assert "오늘 처리 1건 (확인 칸 있는 것 1건)" in capsys.readouterr().out
    renamed = pdf.rename(pdf.with_name("해길상사_SH-H-20261216-AB12CD.pdf"))      # 사람이 이름을 바꿈
    jobs = []
    queue = SimpleNamespace(name="명세표", check_ready=lambda: "", job_ids=set,
                            watch=lambda *a, **k: SimpleNamespace(ok=True, reason=""))
    sender = SimpleNamespace(start=jobs.append, finish=lambda p: (0, ""))
    assert cli.cmd_print(env.con, "sh-h-20261216-ab12cd", env.cfg, queue, sender) == 0
    assert jobs == [renamed] and "주의: 확인 1칸" in capsys.readouterr().out
    assert cli.cmd_print(env.con, "SH-X", env.cfg, queue, sender) == 1 and len(jobs) == 1


def test_schema_migrates_certs():
    import schema
    con = sqlite3.connect(":memory:")
    schema.migrate(con)
    assert {r[1] for r in con.execute("PRAGMA table_info(certs)")} == set(store.ALL)
    assert {r[1] for r in con.execute("PRAGMA table_info(cert_holds)")} == {"at", "source", "reason", "notice"}


def test_old_certs_table_gets_print_columns():
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE certs(" + ", ".join(store.COLS) + ")")
    con.execute("INSERT INTO certs(report_no) VALUES('SH-H-1')")
    store.ensure_tables(con)
    assert store.get(con, "SH-H-1")["printed_at"] is None
