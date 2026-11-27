"""Inputs that pikepdf used to stamp PDF/A while veraPDF rejected them.

Each case runs with validate=False, so compliance must come from preflight and
routing alone: the output is either veraPDF-compliant or refused with no file.
"""

from __future__ import annotations

import pytest
from pikepdf import Array, Dictionary, Name, Pdf, String

from pdf2pdfa import Converter
from pdf2pdfa.backends import GhostscriptBackend
from pdf2pdfa.orchestrator import ConversionError
from pdf2pdfa.validator import VeraPDFValidator

pytestmark = pytest.mark.skipif(not VeraPDFValidator().available(), reason="needs veraPDF on PATH")

XMP_CUSTOM = b"""<?xpacket begin="\xef\xbb\xbf" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:acme="http://example.com/acme/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/">
<acme:Department>Archive</acme:Department>
<dc:title><rdf:Alt><rdf:li xml:lang="x-default">T</rdf:li></rdf:Alt></dc:title>
</rdf:Description></rdf:RDF></x:xmpmeta>
<?xpacket end="w"?>"""


def _form(pdf, content=b"0 0 1 rg 0 0 20 20 re f"):
    form = pdf.make_stream(content)
    form["/Type"] = Name.XObject
    form["/Subtype"] = Name.Form
    form["/BBox"] = Array([0, 0, 20, 20])
    return form


def _annot(pdf, **entries):
    pdf.pages[0].obj["/Annots"] = Array([pdf.make_indirect(Dictionary(
        Type=Name.Annot, Rect=Array([100, 100, 120, 120]), F=4, **entries))])


def ap_down(pdf):
    _annot(pdf, Subtype=Name.Square, AP=Dictionary(N=_form(pdf), D=_form(pdf, b"1 0 0 rg 0 0 20 20 re f")))


def ap_rollover(pdf):
    _annot(pdf, Subtype=Name.Square, AP=Dictionary(N=_form(pdf), R=_form(pdf, b"1 0 0 rg 0 0 20 20 re f")))


def sound(pdf):
    clip = pdf.make_stream(b"\x00" * 100)
    clip["/R"] = 8000
    _annot(pdf, Subtype=Name.Sound, Sound=clip, AP=Dictionary(N=_form(pdf)))


def polygon(pdf):  # permitted from PDF/A-2 on, not in PDF/A-1
    _annot(pdf, Subtype=Name.Polygon, AP=Dictionary(N=_form(pdf)))


def no_subtype(pdf):
    _annot(pdf, AP=Dictionary(N=_form(pdf)))


def interpolate(pdf):
    img = pdf.make_stream(bytes([0, 0, 255, 255, 0, 0, 0, 255, 0, 255, 255, 255]))
    for key, value in dict(Type=Name.XObject, Subtype=Name.Image, Width=2, Height=2,
                           ColorSpace=Name.DeviceRGB, BitsPerComponent=8, Interpolate=True).items():
        img["/" + key] = value
    pdf.pages[0].obj["/Resources"] = Dictionary(XObject=Dictionary(Im0=img))
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"q 200 0 0 200 100 100 cm /Im0 Do Q")


def interpolate_inline(pdf):
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(
        b"q 200 0 0 200 100 100 cm BI /W 2 /H 2 /CS /G /BPC 8 /I true ID \x00\xff\xff\x00 EI Q")


def xmp_custom(pdf):
    md = pdf.make_stream(XMP_CUSTOM)
    md["/Type"] = Name.Metadata
    md["/Subtype"] = Name.XML
    pdf.Root["/Metadata"] = md


def checkbox_stream(pdf):
    widget = pdf.make_indirect(Dictionary(
        Type=Name.Annot, Subtype=Name.Widget, FT=Name.Btn, T=String("cb"), F=4, V=Name("/Yes"),
        Rect=Array([100, 100, 120, 120]), AP=Dictionary(N=_form(pdf))))
    pdf.pages[0].obj["/Annots"] = Array([widget])
    pdf.Root["/AcroForm"] = Dictionary(Fields=Array([widget]))


def annotation_opacity(pdf):
    _annot(pdf, Subtype=Name.Square, CA=0.5, AP=Dictionary(N=_form(pdf)))


def need_appearances(pdf):
    widget = pdf.make_indirect(Dictionary(
        Type=Name.Annot, Subtype=Name.Widget, FT=Name.Btn, T=String("cb"), F=4, V=Name("/Yes"),
        AS=Name("/Yes"), Rect=Array([100, 100, 120, 120]),
        AP=Dictionary(N=Dictionary(Yes=_form(pdf), Off=_form(pdf, b"")))))
    pdf.pages[0].obj["/Annots"] = Array([widget])
    pdf.Root["/AcroForm"] = Dictionary(Fields=Array([widget]), NeedAppearances=True)


def gstate(**entries):
    def build(pdf):
        pdf.pages[0].obj["/Resources"] = Dictionary(ExtGState=Dictionary(G0=Dictionary(**entries)))
        pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"/G0 gs 0.5 g 100 100 200 200 re f")
    return build


INVERT = Dictionary(FunctionType=2, Domain=Array([0, 1]), C0=Array([1]), C1=Array([0]), N=1)


def layers(off: bool):
    def build(pdf):
        layer = pdf.make_indirect(Dictionary(Type=Name.OCG, Name=String("L")))
        default = Dictionary(Order=Array([layer]))
        if off:
            default["/OFF"] = Array([layer])
        pdf.Root["/OCProperties"] = Dictionary(OCGs=Array([layer]), D=default)
        pdf.pages[0].obj["/Resources"] = Dictionary(Properties=Dictionary(oc1=layer))
        pdf.pages[0].obj["/Contents"] = pdf.make_stream(
            b"0.5 g 100 100 200 200 re f /OC /oc1 BDC 1 0 0 rg 300 300 100 100 re f EMC")
    return build


# (id, builder, level, expected backend or "refused"); every pair below was
# stamped non-compliant by the fast path before this change (veraPDF rule in the comment).
CASES = [
    ("a-AP-D", ap_down, "1b", "pikepdf"),                         # 6.5.3-4
    ("a-AP-D", ap_down, "2b", "pikepdf"),                         # 6.3.3-2
    ("a-AP-R", ap_rollover, "1b", "pikepdf"),                     # 6.5.3-4
    ("a-AP-R", ap_rollover, "2b", "pikepdf"),                     # 6.3.3-2
    ("b-Sound", sound, "1b", "refused"),                          # 6.5.2-1
    ("b-Sound", sound, "2b", "refused"),                          # 6.3.1-1
    ("b-Polygon", polygon, "1b", "refused"),                      # 6.5.2-1
    ("b-no-Subtype", no_subtype, "2b", "refused"),                # 6.3.1-1
    ("c-Interpolate", interpolate, "1b", "pikepdf"),              # 6.2.4-3
    ("c-Interpolate", interpolate, "2b", "pikepdf"),              # 6.2.8-3
    ("c-Interpolate-inline", interpolate_inline, "1b", "ghostscript"),  # 6.2.4-3
    ("c-Interpolate-inline", interpolate_inline, "2b", "ghostscript"),  # 6.2.8-3
    ("d-XMP-custom", xmp_custom, "1b", "pikepdf"),                # 6.7.9-2
    ("d-XMP-custom", xmp_custom, "2b", "pikepdf"),                # 6.6.2.3.1-1
    ("e-checkbox-N-stream", checkbox_stream, "1b", "pikepdf"),    # 6.5.3-5
    ("e-checkbox-N-stream", checkbox_stream, "2b", "pikepdf"),    # 6.3.3-3
    ("f-CA-0.5", annotation_opacity, "1b", "refused"),            # 6.5.3-1
    ("g-NeedAppearances", need_appearances, "1b", "refused"),     # 6.9-1
    ("g-NeedAppearances", need_appearances, "2b", "refused"),     # 6.4.1-3
    ("h-TR-Identity", gstate(TR=Name.Identity), "1b", "pikepdf"),   # 6.2.8-1
    ("h-TR-Identity", gstate(TR=Name.Identity), "2b", "pikepdf"),   # 6.2.5-1
    ("h-TR2-Identity", gstate(TR2=Name.Identity), "1b", "pikepdf"),  # 6.2.8-2
    ("h-TR2-Identity", gstate(TR2=Name.Identity), "2b", "pikepdf"),  # 6.2.5-2
    ("h-TR-function", gstate(TR=INVERT), "1b", "refused"),          # 6.2.8-1
    ("h-TR-function", gstate(TR=INVERT), "2b", "refused"),          # 6.2.5-1
    ("h-HTP", gstate(HTP=Array([1])), "2b", "pikepdf"),             # 6.2.5-3
    ("i-OC-allON", layers(off=False), "1b", "pikepdf"),             # 6.1.13-1
    ("i-OC-OFF", layers(off=True), "1b", "refused"),                # 6.1.13-1
]


@pytest.mark.parametrize("build, level, expected", [c[1:] for c in CASES],
                         ids=[f"{c[0]}-{c[2]}" for c in CASES])
def test_output_is_compliant_or_refused_without_validation(tmp_path, build, level, expected):
    if expected == "ghostscript" and GhostscriptBackend._discover() is None:
        pytest.skip("needs Ghostscript on PATH")
    pdf = Pdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"0.5 g 100 100 200 200 re f")
    pdf.pages[0].obj["/Resources"] = Dictionary()
    build(pdf)
    source, output = tmp_path / "in.pdf", tmp_path / "out.pdf"
    pdf.save(source)

    converter = Converter(level=level, validate=False)
    if expected == "refused":
        with pytest.raises(ConversionError, match="cannot be made PDF/A"):
            converter.convert(source, output)
        assert not output.exists()
        return
    result = converter.convert(source, output)
    report = VeraPDFValidator().validate(output, level)
    assert report.compliant, report.failed_rules
    assert result.backend == expected


def test_checkbox_repair_keeps_the_field(tmp_path):
    pdf = Pdf.new()
    pdf.add_blank_page()
    checkbox_stream(pdf)
    source, output = tmp_path / "in.pdf", tmp_path / "out.pdf"
    pdf.save(source)
    Converter(level="2b", validate=False).convert(source, output)
    with Pdf.open(output) as out:
        (field,) = out.Root.AcroForm.Fields
        assert field.T == "cb" and field.AS == "/Yes"
        assert set(field.AP.N.keys()) == {"/Yes"}
