"""Preflight coverage of PDF/A-forbidden features, cycles and Type3 fonts."""

from __future__ import annotations

from pathlib import Path

import pytest
from pikepdf import Array, Dictionary, Name, Pdf, String

from pdf2pdfa.orchestrator import _requires_full_rewrite
from pdf2pdfa.preflight import analyze_pdf


def _blank() -> Pdf:
    pdf = Pdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"")
    return pdf


def _codes(pdf: Pdf, path: Path, level: str = "1b") -> set[str]:
    pdf.save(path)
    return {issue.code for issue in analyze_pdf(path, level).errors}


def _link(pdf: Pdf, **entries) -> object:
    return pdf.make_indirect(
        Dictionary(Type=Name.Annot, Subtype=Name.Link, Rect=[0, 0, 10, 10], F=4, **entries)
    )


def test_page_transparency_group_is_transparency_at_1b(tmp_path):
    pdf = _blank()
    pdf.pages[0].obj["/Group"] = Dictionary(S=Name.Transparency, CS=Name.DeviceRGB)
    assert "transparency" in _codes(pdf, tmp_path / "in.pdf")


@pytest.mark.parametrize("bm", [Name.Multiply, Array([Name.Multiply, Name.Normal])])
def test_non_normal_blend_mode_is_transparency_at_1b(tmp_path, bm):
    pdf = _blank()
    pdf.pages[0].obj.Resources["/ExtGState"] = Dictionary(G0=Dictionary(BM=bm))
    assert "transparency" in _codes(pdf, tmp_path / "in.pdf")


@pytest.mark.parametrize("bm", [Name.Normal, Name.Compatible])
def test_normal_blend_modes_are_not_transparency(tmp_path, bm):
    pdf = _blank()
    pdf.pages[0].obj.Resources["/ExtGState"] = Dictionary(G0=Dictionary(BM=bm))
    assert "transparency" not in _codes(pdf, tmp_path / "in.pdf")


def _launch() -> Dictionary:
    return Dictionary(S=Name.Launch, F=String("calc.exe"))


@pytest.mark.parametrize(
    "build",
    [
        lambda pdf: pdf.pages[0].obj.__setitem__("/Annots", Array([_link(pdf, A=_launch())])),
        lambda pdf: pdf.Root.__setitem__("/OpenAction", _launch()),
        lambda pdf: pdf.pages[0].obj.__setitem__(
            "/Annots", Array([_link(pdf, A=Dictionary(S=Name.Named, N=Name.Print))])
        ),
        lambda pdf: pdf.pages[0].obj.__setitem__(
            "/Annots",
            Array([_link(pdf, A=Dictionary(S=Name.URI, URI=String("http://x"), Next=_launch()))]),
        ),
        lambda pdf: pdf.Root.__setitem__(
            "/AA", Dictionary(WC=Dictionary(S=Name.URI, URI=String("http://x")))
        ),
    ],
    ids=["annot-launch", "openaction-launch", "named-print", "next-chain", "catalog-aa"],
)
def test_forbidden_actions_are_reported_and_force_rewrite(tmp_path, build):
    pdf = _blank()
    build(pdf)
    path = tmp_path / "in.pdf"
    pdf.save(path)
    report = analyze_pdf(path, "1b")
    assert "forbidden_actions" in {issue.code for issue in report.errors}
    assert _requires_full_rewrite(report) is True


@pytest.mark.parametrize(
    "action",
    [
        Dictionary(S=Name.URI, URI=String("http://x")),
        Dictionary(S=Name.Named, N=Name.NextPage),
    ],
)
def test_permitted_actions_are_not_reported(tmp_path, action):
    pdf = _blank()
    pdf.pages[0].obj["/Annots"] = Array([_link(pdf, A=action)])
    assert "forbidden_actions" not in _codes(pdf, tmp_path / "in.pdf")


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_open_action_destination_is_not_an_action(tmp_path, level):
    # pdf.js quadpoints.pdf: [page /XYZ null null 0] was read as an action of type "None".
    pdf = _blank()
    pdf.Root["/OpenAction"] = Array([pdf.pages[0].obj, Name.XYZ, None, None, 0])
    path = tmp_path / "in.pdf"
    pdf.save(path)
    report = analyze_pdf(path, level)
    assert "forbidden_actions" not in {issue.code for issue in report.issues}
    assert _requires_full_rewrite(report) is False


def _unembedded_cid_font(pdf: Pdf, ordering: str) -> None:
    descriptor = Dictionary(Type=Name.FontDescriptor, FontName=Name("/TimesNewRoman,Bold"), Flags=32,
                            FontBBox=[0, 0, 1000, 1000], ItalicAngle=0, Ascent=900, Descent=-200, CapHeight=700, StemV=80)
    descendant = Dictionary(Type=Name.Font, Subtype=Name.CIDFontType2, BaseFont=Name("/TimesNewRoman,Bold"),
                            CIDSystemInfo=Dictionary(Registry=String("Adobe"), Ordering=String(ordering), Supplement=0),
                            FontDescriptor=pdf.make_indirect(descriptor))
    font = Dictionary(Type=Name.Font, Subtype=Name.Type0, BaseFont=Name("/TimesNewRoman,Bold"),
                      Encoding=Name("/Identity-H"), DescendantFonts=Array([pdf.make_indirect(descendant)]))
    pdf.pages[0].obj.Resources = Dictionary(Font=Dictionary(F1=pdf.make_indirect(font)))
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"BT /F1 12 Tf 72 700 Td <0104> Tj ET")


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_unembedded_identity_cid_font_is_refused(tmp_path, level):
    # pdf.js issue5244: Ghostscript drew its CIDs with another font's glyphs and widths (strict 108.3).
    pdf = _blank()
    _unembedded_cid_font(pdf, "Identity")
    assert "unembedded_identity_cid_fonts" in _codes(pdf, tmp_path / "in.pdf", level)


def test_unembedded_cid_font_of_a_named_collection_is_not_refused(tmp_path):
    pdf = _blank()
    _unembedded_cid_font(pdf, "Japan1")
    assert "unembedded_identity_cid_fonts" not in _codes(pdf, tmp_path / "in.pdf", "2b")


def test_page_additional_actions_forbidden_only_from_pdfa2(tmp_path):
    pdf = _blank()
    pdf.pages[0].obj["/AA"] = Dictionary(
        O=Dictionary(S=Name.GoTo, D=Array([pdf.pages[0].obj, Name.Fit]))
    )
    path = tmp_path / "in.pdf"
    pdf.save(path)
    assert "forbidden_actions" not in {i.code for i in analyze_pdf(path, "1b").errors}
    assert "forbidden_actions" in {i.code for i in analyze_pdf(path, "2b").errors}


def test_self_referencing_form_with_direct_resources_does_not_recurse(tmp_path):
    pdf = _blank()
    form = pdf.make_stream(b"/X0 Do")
    form["/Type"] = Name.XObject
    form["/Subtype"] = Name.Form
    form["/BBox"] = Array([0, 0, 1, 1])
    form["/Resources"] = Dictionary(XObject=Dictionary(X0=form))
    pdf.pages[0].obj["/Resources"] = Dictionary(XObject=Dictionary(X0=form))
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"/X0 Do")
    path = tmp_path / "cyclic_form.pdf"
    pdf.save(path)
    assert analyze_pdf(path, "1b").features["transparency"] is False


def test_self_referencing_field_kids_do_not_recurse(tmp_path):
    pdf = _blank()
    field = pdf.make_indirect(Dictionary(T=String("a")))
    field["/Kids"] = Array([field])
    pdf.Root["/AcroForm"] = Dictionary(Fields=Array([field]))
    path = tmp_path / "cyclic_fields.pdf"
    pdf.save(path)
    assert analyze_pdf(path, "1b").features["signed"] is False


def test_type3_font_is_not_counted_as_unembedded(tmp_path):
    pdf = _blank()
    pdf.pages[0].obj.Resources["/Font"] = Dictionary(
        F9=pdf.make_indirect(
            Dictionary(
                Type=Name.Font,
                Subtype=Name.Type3,
                FontBBox=[0, 0, 1, 1],
                FontMatrix=[1, 0, 0, 1, 0, 0],
                CharProcs=Dictionary(),
                Encoding=Dictionary(Differences=[]),
                FirstChar=0,
                LastChar=0,
                Widths=[0],
            )
        )
    )
    path = tmp_path / "t3.pdf"
    pdf.save(path)
    report = analyze_pdf(path, "1b")
    assert report.features["fonts_total"] == 1
    assert report.features["fonts_unembedded"] == 0
    assert "unembedded_fonts" not in {issue.code for issue in report.issues}
