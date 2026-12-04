from __future__ import annotations

import pikepdf
import pytest
from pikepdf import Dictionary, Name

from pdf2pdfa.orchestrator import _requires_full_rewrite
from pdf2pdfa.preflight import analyze_pdf
from pdf2pdfa.profiles import get_policy


def test_profile_differences():
    assert get_policy("1b").allow_transparency is False
    assert get_policy("2b").allow_transparency is True
    assert get_policy("2b").allow_embedded_files is False
    assert get_policy("3b").allow_embedded_files is True


def test_preflight_clean_blank_pdf(tmp_path):
    path = tmp_path / "blank.pdf"
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page()
    pdf.save(path)

    report = analyze_pdf(path, "1b")
    assert report.level == "1b"
    assert report.features["encrypted"] is False
    assert report.features["signed"] is False
    assert report.features["javascript"] is False
    assert report.features["attachments"] is False


def test_pdfa1_transparency_is_error(tmp_path):
    path = tmp_path / "transparent.pdf"
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    gs = Dictionary({"/Type": Name("/ExtGState"), "/ca": 0.5})
    page.Resources["/ExtGState"] = Dictionary({"/GS0": gs})
    pdf.save(path)

    report_1b = analyze_pdf(path, "1b")
    report_2b = analyze_pdf(path, "2b")
    assert any(issue.code == "transparency" for issue in report_1b.errors)
    assert not any(issue.code == "transparency" for issue in report_2b.errors)


@pytest.mark.parametrize(
    ("name", "levels"),
    [
        (Name("/" + "a" * 127), set()),
        (Name("/" + "a" * 128), {"1b", "2b"}),  # 19005-1 6.1.12, 19005-2 6.1.13
        (pikepdf.Object.parse(b"/A#BB"), {"2b"}),  # 19005-2 6.1.8: not UTF-8
    ],
)
def test_names_pdfa_forbids_need_a_full_rewrite(tmp_path, name, levels):
    path = tmp_path / "in.pdf"
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/PieceInfo"] = Dictionary(X=name)
    pdf.save(path)
    for level in ("1b", "2b"):
        report = analyze_pdf(path, level)
        assert ("invalid_names" in [issue.code for issue in report.issues]) == (level in levels)
        assert _requires_full_rewrite(report) == (level in levels)
