"""Repairs found on ordinary documents (tax forms, a brochure with spot colours)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pikepdf import Array, Dictionary, Name, Pdf, String

from pdf2pdfa import Converter
from pdf2pdfa.backends.pikepdf_backend import repair_pdfa_objects
from pdf2pdfa.preflight import analyze_pdf


def _widget_pdf(path: Path, **field) -> Path:
    pdf = Pdf.new()
    pdf.add_blank_page()
    widget = pdf.make_indirect(Dictionary(
        Type=Name.Annot, Subtype=Name.Widget, Rect=Array([10, 10, 110, 30]), F=4, T=String("f"), **field
    ))
    pdf.pages[0].obj["/Annots"] = Array([widget])
    pdf.Root["/AcroForm"] = Dictionary(Fields=Array([widget]))
    pdf.save(path)
    return path


@pytest.mark.parametrize("field", [dict(FT=Name.Tx), dict(FT=Name.Tx, V=String("")), dict(FT=Name.Btn, Ff=65536)])
def test_widget_that_draws_nothing_gets_an_empty_appearance(tmp_path, field):
    source = _widget_pdf(tmp_path / "in.pdf", **field)
    assert "missing_appearances" not in [issue.code for issue in analyze_pdf(source, "2b").issues]
    Converter(level="2b", backend="pikepdf", validate=False).convert(source, tmp_path / "out.pdf")
    with Pdf.open(tmp_path / "out.pdf") as pdf:
        normal = pdf.pages[0].Annots[0].AP.N
        stream = normal if "/BBox" in normal else next(iter(normal.values()))  # a button's /N is a state dictionary
        assert stream.read_bytes() == b"" and list(stream.BBox) == [0, 0, 100, 20]


@pytest.mark.parametrize("field", [
    dict(FT=Name.Tx, V=String("typed")),  # the value would not be shown
    dict(FT=Name.Tx, MK=Dictionary(BC=Array([0]))),  # the border would not be shown
    dict(FT=Name.Btn),  # a checkbox
])
def test_widget_that_draws_something_is_still_refused(tmp_path, field):
    report = analyze_pdf(_widget_pdf(tmp_path / "in.pdf", **field), "2b")
    assert "missing_appearances" in [issue.code for issue in report.issues]


def test_ink_defined_twice_keeps_both_colours_under_two_names(tmp_path):
    pdf = Pdf.new()
    pdf.add_blank_page()

    def ink(*c1):
        tint = Dictionary(FunctionType=2, Domain=Array([0, 1]), C0=Array([0, 0, 0, 0]), C1=Array(list(c1)), N=1)
        return pdf.make_indirect(Array([Name.Separation, Name("/Spot"), Name.DeviceCMYK, tint]))

    def sampled(data):  # a tint transform stored as a stream
        tint = pdf.make_stream(data, FunctionType=0, Domain=Array([0, 1]), Range=Array([0, 1] * 4), Size=Array([2]), BitsPerSample=8)
        return pdf.make_indirect(Array([Name.Separation, Name("/Spot"), Name.DeviceCMYK, tint]))

    spaces = Dictionary(A=ink(1, 0, 0, 0), B=ink(1, 0, 0, 0), C=ink(0, 1, 0, 0), D=sampled(bytes(8)), E=sampled(bytes(8)))
    pdf.pages[0].obj["/Resources"] = Dictionary(ColorSpace=spaces)
    repair_pdfa_objects(pdf, "2b")
    names = [str(spaces[key][1]) for key in ("/A", "/B", "/C", "/D", "/E")]
    assert names == ["/Spot", "/Spot", "/Spot (2)", "/Spot (3)", "/Spot (3)"]
