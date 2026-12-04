from __future__ import annotations

import pikepdf
import pytest
from pikepdf import Dictionary, Name

from pdf2pdfa.orchestrator import _requires_full_rewrite
from pdf2pdfa.preflight import analyze_pdf
from pdf2pdfa.profiles import get_policy

from tests.fixtures import ARIAL, arial_type0_pdf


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


@pytest.mark.skipif(not ARIAL.is_file(), reason="needs a local TrueType font (arial.ttf)")
@pytest.mark.parametrize(
    ("level", "kwargs", "defects"),
    [
        ("2b", {}, 0),
        ("1b", {}, 0),
        ("2b", {"base_font": "/ABCDEF+ArialMT"}, 0),
        ("2b", {"widths": False}, 1),  # /DW 1000 against the program widths
        ("2b", {"cids": [0, 43]}, 1),  # CID 0 is .notdef
        ("2b", {"cids": [43, 60000]}, 1),  # past the last glyph
    ],
)
def test_type0_font_the_fast_path_cannot_keep_is_a_font_defect(tmp_path, level, kwargs, defects):
    report = analyze_pdf(arial_type0_pdf(tmp_path / "in.pdf", **kwargs), level)
    assert report.features["type0_fonts"] == 1
    assert report.features["font_defects"] == defects


@pytest.mark.skipif(not ARIAL.is_file(), reason="needs a local TrueType font (arial.ttf)")
@pytest.mark.parametrize(("identity_map", "defects"), [(True, 0), (False, 1)])
def test_1b_subset_is_kept_only_when_its_cidset_follows_from_the_program(tmp_path, identity_map, defects):
    # Spec change: every 1b subset was a defect. With /CIDToGIDMap /Identity the fast path writes its /CIDSet.
    source = arial_type0_pdf(tmp_path / "in.pdf", base_font="/ABCDEF+ArialMT")
    if not identity_map:
        with pikepdf.Pdf.open(source, allow_overwriting_input=True) as pdf:
            descendant = pdf.pages[0].Resources.Font.F1.DescendantFonts[0]
            descendant.CIDToGIDMap = pdf.make_stream(b"".join(gid.to_bytes(2, "big") for gid in range(4000)))
            pdf.save(source)
    assert analyze_pdf(source, "1b").features["font_defects"] == defects


@pytest.mark.skipif(not ARIAL.is_file(), reason="needs a local TrueType font (arial.ttf)")
@pytest.mark.parametrize("level", ["1b", "2b"])
def test_cidfonttype2_without_cidtogidmap_is_read_through_the_identity_default(tmp_path, level):
    # Spec change: an absent /CIDToGIDMap was a defect; PDF 32000 Table 117 makes it /Identity.
    report = analyze_pdf(arial_type0_pdf(tmp_path / "in.pdf", base_font="/ABCDEF+ArialMT", cid_to_gid=False), level)
    assert report.features["font_defects"] == 0


@pytest.mark.skipif(not ARIAL.is_file(), reason="needs a local TrueType font (arial.ttf)")
def test_truncated_post_table_is_a_font_defect_not_a_crash(tmp_path):
    # pdf.js issue7074_reduced: fontTools raised struct.error out of analyze_pdf.
    source = arial_type0_pdf(tmp_path / "in.pdf")
    with pikepdf.Pdf.open(source, allow_overwriting_input=True) as pdf:
        program = pdf.pages[0].Resources.Font.F1.DescendantFonts[0].FontDescriptor.FontFile2
        data = bytearray(program.read_bytes())
        for record in range(12, 12 + 16 * int.from_bytes(data[4:6], "big"), 16):
            if data[record:record + 4] == b"post":  # as issue7074: format 2.0, but only its 32-byte header
                offset = int.from_bytes(data[record + 8:record + 12], "big")
                data[offset:offset + 4] = b"\x00\x02\x00\x00"
                data[record + 12:record + 16] = (32).to_bytes(4, "big")
        program.write(bytes(data))
        pdf.save(source)
    assert analyze_pdf(source, "2b").features["font_defects"] == 1
