"""E: 인쇄 여백 — gyeongri.print_margin_mm 평행이동(pypdf), 눈금 시험지 PDF."""
from pypdf import PdfReader

from gyeongri import printer as p


def test_margin_offset_directions():
    assert p.margin_offset(None) == (0, 0)
    assert p.margin_offset({"top": 0, "bottom": 0, "left": 0, "right": 0}) == (0, 0)
    assert p.margin_offset({"left": 3, "top": 2}) == (3, -2)    # 오른쪽으로 3, 아래로 2
    assert p.margin_offset({"right": 1.5, "bottom": 1}) == (-1.5, 1)


def test_test_pdf_one_page_a4(tmp_path):
    pdf = p.margin_test_pdf(tmp_path / "t.pdf")
    r = PdfReader(str(pdf))
    assert len(r.pages) == 1 and p.pdf_pages(pdf) == 1
    box = r.pages[0].mediabox
    assert round(float(box.width) / p.MM) == 210 and round(float(box.height) / p.MM) == 297


def test_apply_margin_zero_is_original_and_shift_makes_copy(tmp_path):
    pdf = p.margin_test_pdf(tmp_path / "t.pdf")
    assert p.apply_margin(pdf, {"top": 0}) == pdf
    out = p.apply_margin(pdf, {"left": 3, "top": 2}, tmp_path / "tmp")
    assert out != pdf and out.exists() and pdf.exists()
    lines = PdfReader(str(out)).pages[0].get_contents().get_data()[:60].splitlines()
    head = lines[1].split()   # 'q' 다음 줄: 1 0 0 1 dx dy cm
    assert head[-1] == b"cm"
    assert round(float(head[4]), 3) == round(3 * p.MM, 3) and round(float(head[5]), 3) == round(-2 * p.MM, 3)
