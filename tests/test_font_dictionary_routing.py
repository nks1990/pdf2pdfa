"""Embedded simple fonts whose dictionary PDF/A rejects go to the full rewrite.

Each case is the dictionary of a real file that the fast path used to stamp
PDF/A although veraPDF rejected it (pdf.js corpus: issue11150_reduced,
bug866395, issue8229, bug1132849).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pikepdf import Array, Dictionary, Name, Pdf

from pdf2pdfa.backends.base import ConversionBackendError
from pdf2pdfa.backends.ghostscript import GhostscriptBackend
from pdf2pdfa.orchestrator import _requires_full_rewrite
from pdf2pdfa.preflight import analyze_pdf
from tests.test_audit_ghostscript_paths import _fake_gs, _source

WIN = Name.WinAnsiEncoding


def _font_pdf(path: Path, *, subtype="TrueType", file_key="FontFile2", program=b"font", flags=32,
              base="Arial", encoding=WIN, widths=True, charset=False) -> Path:
    pdf = Pdf.new()
    pdf.add_blank_page()
    descriptor = Dictionary(Type=Name.FontDescriptor, FontName=Name("/" + base), Flags=flags)
    descriptor["/" + file_key] = pdf.make_stream(program)
    if charset:
        descriptor["/CharSet"] = "/a"
    font = Dictionary(Type=Name.Font, Subtype=Name("/" + subtype), BaseFont=Name("/" + base),
                      FontDescriptor=pdf.make_indirect(descriptor))
    if widths:
        font.update(Dictionary(FirstChar=65, LastChar=65, Widths=Array([600])))
    if encoding is not None:
        font["/Encoding"] = encoding
    pdf.pages[0].obj["/Resources"] = Dictionary(Font=Dictionary(F0=font))
    pdf.save(path)
    return path


DEFECTS = {
    "no_widths": dict(subtype="Type1", file_key="FontFile", flags=4, encoding=None, widths=False),
    "empty_program": dict(subtype="Type1", file_key="FontFile3", program=b""),
    "symbolic_truetype_with_encoding": dict(flags=4),
    "truetype_without_encoding": dict(encoding=None),
    "truetype_differences": dict(encoding=Dictionary(BaseEncoding=WIN, Differences=Array([65, Name.A]))),
    "truetype_no_base_encoding": dict(encoding=Dictionary(Type=Name.Encoding)),
}


@pytest.mark.parametrize("case", DEFECTS)
@pytest.mark.parametrize("level", ["1b", "2b"])
def test_font_dictionary_defect_forces_rewrite(tmp_path, case, level):
    report = analyze_pdf(_font_pdf(tmp_path / "in.pdf", **DEFECTS[case]), level)
    assert report.features["font_defects"] == 1
    assert "font_dictionary" in [issue.code for issue in report.issues]
    assert _requires_full_rewrite(report)


@pytest.mark.parametrize("level,expected", [("1b", 1), ("2b", 0)])
def test_type1_subset_without_charset_is_a_defect_only_at_1b(tmp_path, level, expected):
    subset = dict(subtype="Type1", file_key="FontFile", base="ABCDEF+Optima")
    assert analyze_pdf(_font_pdf(tmp_path / "in.pdf", **subset), level).features["font_defects"] == expected
    with_charset = _font_pdf(tmp_path / "ok.pdf", charset=True, **subset)
    assert analyze_pdf(with_charset, level).features["font_defects"] == 0


@pytest.mark.parametrize("kwargs", [
    dict(),  # non-symbolic TrueType, WinAnsi
    dict(encoding=Dictionary(BaseEncoding=Name.MacRomanEncoding)),
    dict(flags=4, encoding=None),  # symbolic TrueType
    dict(subtype="Type1", file_key="FontFile", flags=4, encoding=None),
])
def test_sound_font_dictionaries_stay_on_the_fast_path(tmp_path, kwargs):
    report = analyze_pdf(_font_pdf(tmp_path / "in.pdf", **kwargs), "1b")
    assert report.features["font_defects"] == 0
    assert not _requires_full_rewrite(report)


def test_ghostscript_output_that_is_not_pdfa_is_refused(tmp_path):
    # Policy 1 lets Ghostscript exit 0 after "reverting to normal PDF output".
    output = tmp_path / "out.pdf"
    with pytest.raises(ConversionBackendError, match="ordinary PDF"):
        GhostscriptBackend(str(_fake_gs(tmp_path / "plain"))).convert(_source(tmp_path), output, level="2b")
    assert not output.exists()
