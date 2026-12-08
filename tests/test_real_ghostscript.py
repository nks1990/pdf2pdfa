"""The Ghostscript full-rewrite route, run for real and judged by veraPDF.

Skipped unless both Ghostscript (gs/gswin*c) and veraPDF are found on PATH.
"""

from __future__ import annotations

from importlib.resources import files
import math
import os
from pathlib import Path
import subprocess
import sys

import pytest
from pikepdf import Array, Dictionary, Name, Pdf, String

import pdf2pdfa._process as process_module
from pdf2pdfa import Converter
from pdf2pdfa.backends import ConversionBackendError, GhostscriptBackend
from pdf2pdfa.fidelity import VisualFidelityChecker
from pdf2pdfa.icc import read_icc_profile
from pdf2pdfa.orchestrator import ConversionError
from pdf2pdfa.validator import VeraPDFValidator
from tests.fixtures import ARIAL, arial_type0_pdf

GS = GhostscriptBackend._discover()
pytestmark = pytest.mark.skipif(
    GS is None or not VeraPDFValidator().available(),
    reason="needs real Ghostscript and veraPDF on PATH",
)


def _page(path: Path, content: bytes, resources: Dictionary | None = None, build=None) -> Path:
    pdf = Pdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(content)
    pdf.pages[0].obj["/Resources"] = resources if resources is not None else Dictionary()
    if build is not None:
        build(pdf)
    pdf.save(path)
    return path


def _form(pdf: Pdf, content: bytes, bbox: list[int], resources: Dictionary | None = None):
    form = pdf.make_stream(content)
    form["/Type"] = Name.XObject
    form["/Subtype"] = Name.Form
    form["/BBox"] = Array(bbox)
    if resources is not None:
        form["/Resources"] = resources
    return form


def _assert_compliant(path: Path, level: str) -> None:
    result = VeraPDFValidator().validate(path, level)
    assert result.compliant, result.failed_rules


def _convert(tmp_path: Path, source: Path, level: str, **kwargs):
    output = tmp_path / f"out-{level}.pdf"
    result = Converter(level=level, **kwargs).convert(source, output)
    _assert_compliant(output, level)
    return result


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_cmyk_operator_with_srgb_intent(tmp_path, level):
    # Spec change: this used to need Ghostscript; /DefaultCMYK now covers it.
    source = _page(tmp_path / "in.pdf", b"0 0 0 1 k 100 100 200 200 re f")
    assert _convert(tmp_path, source, level, validate=False).backend == "pikepdf"


def _cmyk_everywhere(pdf):
    tint = Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0, 0], C1=[1, 0, 0, 0], N=1)
    shading = Dictionary(
        ShadingType=2, ColorSpace=Array([Name.Separation, Name("/Spot"), Name.DeviceCMYK, tint]),
        Coords=[0, 0, 200, 0], Function=Dictionary(FunctionType=2, Domain=[0, 1], C0=[0], C1=[1], N=1),
    )
    # No /Resources: the form inherits the page's, ExtGState included.
    form = _form(
        pdf,
        b"/G0 gs 0 1 0 0 K 0 0 m 50 50 l S BI /W 1 /H 1 /CS /CMYK /BPC 8 ID \x00\x00\xff\x00 EI",
        [0, 0, 50, 50],
    )
    pdf.pages[0].obj["/Resources"] = Dictionary(
        ExtGState=Dictionary(G0=Dictionary(OP=True, op=True, OPM=1)),
        Pattern=Dictionary(P0=Dictionary(PatternType=2, Shading=shading)),
        XObject=Dictionary(X0=form),
    )


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_cmyk_in_form_without_resources_shading_pattern_and_overprint(tmp_path, level):
    source = _page(
        tmp_path / "in.pdf",
        b"/Pattern cs /P0 scn 0 0 200 200 re f /X0 Do",
        build=_cmyk_everywhere,
    )
    result = _convert(tmp_path, source, level, validate=False)
    assert result.backend == "pikepdf"
    with Pdf.open(result.output_path) as out:
        assert out.pages[0].Resources.ExtGState.G0.OPM == 0


def _transparency_group(pdf):
    pdf.pages[0].obj["/Group"] = Dictionary(S=Name.Transparency, CS=Name.DeviceRGB)


def test_page_that_would_become_an_image_is_refused_at_1b(tmp_path):
    # Ghostscript 10.08 writes a page that uses transparency as one 720 dpi image.
    source = _page(
        tmp_path / "in.pdf",
        b"/G0 gs 1 0 0 rg 100 100 200 200 re f 0 0 1 rg 200 200 200 200 re f",
        Dictionary(ExtGState=Dictionary(G0=Dictionary(BM=Name.Multiply, ca=0.5))),
        _transparency_group,
    )
    with pytest.raises(ConversionBackendError, match="convert to 2b"):
        Converter(level="1b", validate=False).convert(source, tmp_path / "out.pdf")
    assert not (tmp_path / "out.pdf").exists()
    assert _convert(tmp_path, source, "2b").backend == "pikepdf"


def test_transparency_group_without_transparent_drawing_converts_at_1b(tmp_path):
    # Preflight flags the group; Ghostscript keeps the page as drawing commands
    # (measured: a blend state in /ExtGState makes it an image even when unused).
    source = _page(tmp_path / "in.pdf", b"1 0 0 rg 100 100 200 200 re f", build=_transparency_group)
    result = _convert(tmp_path, source, "1b")
    assert result.backend == "ghostscript"
    with Pdf.open(result.output_path) as out:
        assert b" re" in out.pages[0].obj.Contents.read_bytes()


def test_separation_mid_tint_keeps_its_colour_through_ghostscript(tmp_path):
    # pdfwrite's own linear RGB alternate drew tint 0.875 of K about 9/255 too dark.
    black = Array([
        Name.Separation, Name("/Black"), Name.DeviceCMYK,
        Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0, 0], C1=[0, 0, 0, 1], N=1),
    ])
    source = _page(
        tmp_path / "in.pdf",
        b"/K cs 0.875 scn 0 0 612 792 re f",
        Dictionary(ColorSpace=Dictionary(K=black)),
        _transparency_group,
    )
    result = _convert(tmp_path, source, "1b")
    assert result.backend == "ghostscript"
    assert VisualFidelityChecker(max_mean_error=2).compare(source, result.output_path).passed


def _link(pdf: Pdf, **entries):
    appearance = _form(pdf, b"1 0 0 rg 0 0 100 100 re f", [0, 0, 100, 100])
    return pdf.make_indirect(
        Dictionary(
            Type=Name.Annot, Subtype=Name.Link, Rect=[350, 350, 450, 450], F=4,
            Border=[0, 0, 0], AP=Dictionary(N=appearance), **entries,
        )
    )


def _outline(pdf: Pdf, action) -> None:
    root = pdf.make_indirect(Dictionary(Type=Name.Outlines, Count=1))
    item = pdf.make_indirect(Dictionary(Title=String("o"), Parent=root, A=action))
    root["/First"] = root["/Last"] = item
    pdf.Root["/Outlines"] = root


_JS = Dictionary(S=Name.JavaScript, JS=String("app.alert(1)"))
_PRINT = Dictionary(S=Name.Named, N=Name.Print)
_URI = Dictionary(S=Name.URI, URI=String("http://example.invalid"))


@pytest.mark.parametrize("level", ["1b", "2b"])
@pytest.mark.parametrize(
    "build",
    [
        lambda pdf: pdf.pages[0].obj.__setitem__("/Annots", Array([_link(pdf, A=_JS)])),
        lambda pdf: pdf.pages[0].obj.__setitem__("/Annots", Array([_link(pdf, A=_PRINT)])),
        lambda pdf: pdf.pages[0].obj.__setitem__(
            "/Annots", Array([_link(pdf, A=_URI, AA=Dictionary(E=_JS))])
        ),
        lambda pdf: _outline(pdf, _JS),
        lambda pdf: _outline(pdf, _PRINT),
    ],
    ids=["link-js", "link-named-print", "link-aa-js", "outline-js", "outline-named-print"],
)
def test_forbidden_actions_are_removed(tmp_path, build, level):
    # Ghostscript 10.08 copies these actions verbatim (veraPDF 6.6.1 / 6.5.1).
    source = _page(tmp_path / "in.pdf", b"0.5 g 100 100 200 200 re f", build=build)
    assert _convert(tmp_path, source, level).backend == "ghostscript"


def test_launch_link_keeps_its_appearance(tmp_path):
    """Ghostscript drops a Launch link whole, appearance included; we drop only the action."""
    launch = Dictionary(S=Name.Launch, F=String("calc.exe"))
    source = _page(
        tmp_path / "in.pdf",
        b"0.5 g 100 100 200 200 re f",
        build=lambda pdf: pdf.pages[0].obj.__setitem__("/Annots", Array([_link(pdf, A=launch)])),
    )
    result = _convert(tmp_path, source, "1b", fidelity="strict")
    assert result.fidelity.passed
    with Pdf.open(result.output_path) as out:
        (link,) = out.pages[0].Annots
        assert "/A" not in link and "/AP" in link


def _text_page(path: Path, line_20_word: bytes = b"quick") -> Path:
    lines = [b"(The %s brown fox jumps over the lazy dog, line %d.) '" % (line_20_word if i == 20 else b"quick", i)
             for i in range(40)]
    body = b"BT /F1 10 Tf 12 TL 72 740 Td " + b" ".join(lines) + b" ET"
    # Hairlines and small skewed text: the 120 dpi rasteriser moves these by a
    # pixel between source and output (the old check failed this page at 0.031).
    extra = (b" 0.3 w 60.3 60.7 490.2 690.1 re S 0 w 66.1 66.4 478.3 1.2 re S"
             b" BT 0.83 0 0.21 0.79 80.37 90.61 Tm /F1 7.3 Tf (Small skewed text 0123456789) Tj ET")
    font = Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica)
    return _page(path, body + extra, Dictionary(Font=Dictionary(F1=font)))


def test_unchanged_text_page_passes_strict_fidelity(tmp_path):
    result = _convert(tmp_path, _text_page(tmp_path / "in.pdf"), "2b", fidelity="strict")
    assert result.backend == "ghostscript" and result.fidelity.passed


def test_fidelity_fails_when_one_word_is_missing(tmp_path):
    source = _text_page(tmp_path / "in.pdf")
    missing = _text_page(tmp_path / "missing.pdf", line_20_word=b"     ")
    report = VisualFidelityChecker().compare(source, missing)
    assert not report.passed


def test_reference_render_uses_the_font_the_fast_path_embedded(tmp_path):
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.ttGlyphPen import TTGlyphPen

    box = TTGlyphPen(None)  # 'A' is a solid block: nothing like Ghostscript's own fonts
    box.moveTo((50, 0)), box.lineTo((50, 700)), box.lineTo((550, 700)), box.lineTo((550, 0))
    box.closePath()
    fb = FontBuilder(1000, isTTF=True)
    fb.setupGlyphOrder([".notdef", "space", "A"])
    fb.setupCharacterMap({0x20: "space", 0x41: "A"})
    fb.setupGlyf({".notdef": TTGlyphPen(None).glyph(), "space": TTGlyphPen(None).glyph(), "A": box.glyph()})
    fb.setupHorizontalMetrics({".notdef": (500, 0), "space": (250, 0), "A": (600, 50)})
    fb.setupHorizontalHeader(ascent=800, descent=-200)
    fb.setupNameTable({"familyName": "Box", "styleName": "Regular"})
    fb.setupOS2(sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200)
    fb.setupPost()
    font = tmp_path / "a dir (x)" / "box.ttf"  # spaces and parentheses reach the font map
    font.parent.mkdir()
    fb.save(str(font))

    def page(path, *base_fonts):
        fonts = {
            f"/F{i}": Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name(base_font),
                                 Encoding=Name.WinAnsiEncoding)
            for i, base_font in enumerate(base_fonts)
        }
        text = b"".join(b"BT /F%d 36 Tf 72 %d Td (AA AAA) Tj ET " % (i, 600 - 60 * i)
                        for i in range(len(base_fonts)))
        return _page(tmp_path / path, text, Dictionary(Font=Dictionary(fonts)))

    # Every name Fontmap.GS also maps: Ghostscript 10.08 drew Helvetica-Bold
    # with its own Nimbus when the map merely listed the name next to Fontmap.GS.
    source = page("in.pdf", "/Times-Roman", "/Helvetica", "/Helvetica-Bold", "/Courier")
    result = Converter(level="2b", validate=False, fidelity="strict").convert(
        source, tmp_path / "out.pdf", font_path=font
    )
    assert result.backend == "pikepdf" and result.fidelity.passed
    # Mapping one name leaves every other unembedded font drawn as before.
    helvetica = page("helvetica.pdf", "/Helvetica")
    report = VisualFidelityChecker().compare(helvetica, helvetica, {"/Times-Roman": str(font)})
    assert report.pages[0].max_error == 0


@pytest.mark.parametrize("level", ["1b", "2b"])
@pytest.mark.parametrize("backend", ["pikepdf", "ghostscript"])
def test_embedded_files_are_left_out_below_3b(tmp_path, level, backend, caplog):
    def attach(pdf):
        pdf.attachments["a.txt"] = b"hello"
        pdf.Root["/AF"] = Array([pdf.Root.Names.EmbeddedFiles.Names[1]])
        if backend == "ghostscript":
            _outline(pdf, _JS)  # JavaScript routes to the rewrite

    source = _page(tmp_path / "in.pdf", b"0.5 g 100 100 200 200 re f", build=attach)
    assert _convert(tmp_path, source, level).backend == backend
    assert "a.txt" in caplog.text  # the user is told which file is gone
    with Pdf.open(tmp_path / f"out-{level}.pdf") as pdf:
        assert not pdf.attachments and "/AF" not in pdf.Root
    with Pdf.open(source) as pdf:
        assert "a.txt" in pdf.attachments  # the input is untouched


def test_info_strings_that_are_a_bare_bom_survive_ghostscript_at_1b(tmp_path):
    # pdf.js vertical.pdf: /Title <FEFF>; veraPDF read it as "þÿ" against Ghostscript's empty dc:title.
    def empty_info(pdf):
        for key in ("/Title", "/Author", "/Subject", "/Keywords"):
            pdf.docinfo[key] = String(b"\xfe\xff")

    source = _page(tmp_path / "in.pdf", b"0.5 g 100 100 200 200 re f", build=empty_info)
    GhostscriptBackend().convert(source, tmp_path / "out.pdf", level="1b")
    _assert_compliant(tmp_path / "out.pdf", "1b")


@pytest.mark.skipif(not ARIAL.is_file(), reason="needs a local TrueType font (arial.ttf)")
def test_type0_cid_font(tmp_path):
    # No /W: /DW 1000 disagrees with the program widths, which the fast path cannot keep.
    source = arial_type0_pdf(tmp_path / "in.pdf", widths=False)
    assert _convert(tmp_path, source, "2b", validate=False).backend == "ghostscript"


_ASCII_CMAP = b"""/CIDInit /ProcSet findresource begin 12 dict begin begincmap
/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> def
/CMapName /Ascii-H def /CMapType 1 def
1 begincodespacerange <00> <FF> endcodespacerange
1 begincidrange <20> <7E> 3 endcidrange
endcmap CMapName currentdict /CMap defineresource pop end end
"""


@pytest.mark.skipif(not ARIAL.is_file(), reason="needs a local TrueType font (arial.ttf)")
@pytest.mark.parametrize("level", ["1b", "2b"])
def test_embedded_cmap_keeps_the_cidfont_character_collection(tmp_path, level):
    # Ghostscript 10.08 writes this CMap with an empty Registry and Ordering (veraPDF 6.3.3.1-1, 6.2.11.3.1-1).
    source = arial_type0_pdf(tmp_path / "in.pdf", widths=False)
    with Pdf.open(source, allow_overwriting_input=True) as pdf:
        font = pdf.pages[0].Resources.Font.F1
        font.Encoding = pdf.make_stream(
            _ASCII_CMAP, Type=Name.CMap, CMapName=Name("/Ascii-H"),
            CIDSystemInfo=Dictionary(Registry=String("Adobe"), Ordering=String("Identity"), Supplement=0),
        )
        pdf.pages[0].Contents = pdf.make_stream(b"BT /F1 36 Tf 72 600 Td (Hello CID) Tj ET")  # ASCII -> Arial GID
        pdf.save(source)
    assert _convert(tmp_path, source, level, validate=False).backend == "ghostscript"


@pytest.mark.skipif(not ARIAL.is_file(), reason="needs a local TrueType font (arial.ttf)")
@pytest.mark.parametrize("level", ["1b", "2b"])
def test_cidfont_without_type_keeps_its_program(tmp_path, level):
    # Without /Type /Font Ghostscript 10.08 substituted a .notdef-only Type1 (1b, 6.3.5-2) or dropped the text (2b).
    source = arial_type0_pdf(tmp_path / "in.pdf")
    with Pdf.open(source, allow_overwriting_input=True) as pdf:
        del pdf.pages[0].Resources.Font.F1.DescendantFonts[0]["/Type"]
        pdf.save(source)
    assert _convert(tmp_path, source, level, validate=False).backend == "ghostscript"
    with Pdf.open(tmp_path / f"out-{level}.pdf") as pdf:
        (font,) = pdf.pages[0].Resources.Font.values()
        assert "/FontFile2" in font.DescendantFonts[0].FontDescriptor
        assert b"Tj" in pdf.pages[0].Contents.read_bytes() or b"TJ" in pdf.pages[0].Contents.read_bytes()


@pytest.mark.skipif(not ARIAL.is_file(), reason="needs a local TrueType font (arial.ttf)")
@pytest.mark.parametrize(
    ("level", "base_font", "backend"),
    [
        ("2b", "/ABCDEF+ArialMT", "pikepdf"),  # the wrong /CIDSet is removed
        ("1b", "/ArialMT", "pikepdf"),  # 19005-1 6.3.5 asks a /CIDSet of subsets only
    ],
)
def test_embedded_type0_font_takes_the_fast_path_when_it_can_keep_it(tmp_path, level, base_font, backend):
    # Spec change: an embedded Type0 font used to send every file to Ghostscript.
    source = arial_type0_pdf(tmp_path / "in.pdf", base_font=base_font, cid_set=b"\x80")
    assert _convert(tmp_path, source, level, validate=False).backend == backend


@pytest.mark.skipif(not ARIAL.is_file(), reason="needs a local TrueType font (arial.ttf)")
def test_identity_mapped_subset_gets_a_cidset_of_every_glyph_on_the_fast_path_at_1b(tmp_path):
    # Spec change: such a subset went to Ghostscript at 1b. pdf.js issue9940: strict 13.0 there, 0 failures now.
    from fontTools.ttLib import TTFont

    source = arial_type0_pdf(tmp_path / "in.pdf", base_font="/ABCDEF+ArialMT", cid_set=b"\x80")
    assert _convert(tmp_path, source, "1b", validate=False).backend == "pikepdf"
    count = TTFont(str(ARIAL))["maxp"].numGlyphs
    with Pdf.open(tmp_path / "out-1b.pdf") as pdf:
        (font,) = pdf.pages[0].Resources.Font.values()
        cid_set = font.DescendantFonts[0].FontDescriptor.CIDSet.read_bytes()
    assert len(cid_set) == math.ceil(count / 8)
    assert sum(bin(byte).count("1") for byte in cid_set) == count


@pytest.mark.skipif(not ARIAL.is_file(), reason="needs a local TrueType font (arial.ttf)")
@pytest.mark.parametrize("level", ["1b", "2b"])
def test_cidfonttype2_without_cidtogidmap_keeps_the_fast_path_with_the_default_written(tmp_path, level):
    # pdf.js issue11549_reduced: Ghostscript 10.08 renders such a font blank and its output failed strict (124.1).
    source = arial_type0_pdf(tmp_path / "in.pdf", base_font="/ABCDEF+ArialMT", cid_to_gid=False)
    assert _convert(tmp_path, source, level, validate=False).backend == "pikepdf"
    with Pdf.open(tmp_path / f"out-{level}.pdf") as pdf:
        (font,) = pdf.pages[0].Resources.Font.values()
        assert font.DescendantFonts[0].CIDToGIDMap == Name.Identity


@pytest.mark.skipif(not ARIAL.is_file(), reason="needs a local TrueType font (arial.ttf)")
@pytest.mark.parametrize(("level", "base_font", "backend"), [("1b", "/ABCDEF+ArialMT", "ghostscript"), ("2b", "/ArialMT", "pikepdf")])
def test_truetype_tables_declared_one_byte_long_keep_the_font_embedded(tmp_path, level, base_font, backend):
    # pdf.js issue10402: 'head', 'hhea' and 'maxp' each one byte longer than their format.
    # Before: Ghostscript's output failed 6.3.4-1 / 6.2.11.4.1-1 (font not embedded).
    source = arial_type0_pdf(tmp_path / "in.pdf", base_font=base_font)
    with Pdf.open(source, allow_overwriting_input=True) as pdf:
        program = pdf.pages[0].Resources.Font.F1.DescendantFonts[0].FontDescriptor.FontFile2
        data = bytearray(program.read_bytes())
        for record in range(12, 12 + 16 * int.from_bytes(data[4:6], "big"), 16):
            if data[record:record + 4] in (b"head", b"hhea", b"maxp"):
                data[record + 12:record + 16] = (int.from_bytes(data[record + 12:record + 16], "big") + 1).to_bytes(4, "big")
        program.write(bytes(data))
        pdf.save(source)
    # Forced: at 1b this subset now takes the fast path too; a forced pikepdf still refuses a rewrite preflight asks for.
    assert _convert(tmp_path, source, level, validate=False, backend=backend).backend == backend


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_unembedded_helvetica_in_form_falls_back_to_ghostscript(tmp_path, level):
    def helvetica_form(pdf):
        font = pdf.make_indirect(Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica))
        form = _form(
            pdf, b"BT /F1 24 Tf 72 700 Td (Hello form) Tj ET", [0, 0, 612, 792],
            Dictionary(Font=Dictionary(F1=font)),
        )
        pdf.pages[0].obj["/Resources"] = Dictionary(XObject=Dictionary(X0=form))

    source = _page(tmp_path / "in.pdf", b"/X0 Do", build=helvetica_form)
    result = _convert(tmp_path, source, level)
    assert (result.backend, result.fallback_used) == ("ghostscript", True)


def test_non_ascii_input_temp_dir_and_icc_paths(tmp_path, monkeypatch):
    folder = tmp_path / "città é"
    folder.mkdir()
    temp = tmp_path / "temp città é"
    temp.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp))  # PDFA_def.ps and ICC copy land here
    icc = folder / "profilo città é.icc"
    icc.write_bytes(read_icc_profile(Path(str(files("pdf2pdfa").joinpath("data/sRGB.icc.b64")))).data)
    # JavaScript routes to Ghostscript, which reads the ICC and temp paths.
    source = _page(folder / "città é.pdf", b"0.5 g 100 100 200 200 re f", build=lambda pdf: _outline(pdf, _JS))
    output = folder / "uscita é.pdf"
    result = Converter(level="2b").convert(source, output, icc_profile=icc)
    assert result.backend == "ghostscript"
    _assert_compliant(output, "2b")


def test_validate_falls_back_from_noncompliant_fast_path(tmp_path):
    # An image /OPI dictionary: preflight lets it through, pikepdf keeps it,
    # veraPDF rejects it (6.2.4-2), Ghostscript's rewrite drops it.
    def opi(pdf):
        def image(**extra):
            img = pdf.make_stream(bytes([0, 0, 255] * 4))
            for key, value in dict(Type=Name.XObject, Subtype=Name.Image, Width=2, Height=2,
                                   ColorSpace=Name.DeviceRGB, BitsPerComponent=8, **extra).items():
                img["/" + key] = value
            return img

        pdf.pages[0].obj["/Resources"] = Dictionary(
            XObject=Dictionary(X0=image(OPI=Dictionary({"/1.3": Dictionary(Type=Name.OPI, Version=1.3)})))
        )

    source = _page(tmp_path / "in.pdf", b"q 200 0 0 200 100 100 cm /X0 Do Q", build=opi)
    fast = tmp_path / "fast.pdf"
    Converter(level="1b", backend="pikepdf", validate=False).convert(source, fast)
    assert "6.2.4-2" in VeraPDFValidator().validate(fast, "1b").failed_rules

    result = _convert(tmp_path, source, "1b", validate=True, fidelity="strict")
    assert (result.backend, result.fallback_used) == ("ghostscript", True)
    assert result.validation.compliant and result.fidelity.passed


def test_timeout_kills_real_ghostscript(tmp_path, monkeypatch):
    pdf = Pdf.new()
    rects = b" ".join(b"%d %d 5 5 re f" % (i % 3000, (i * 7) % 3000) for i in range(3000))
    for _ in range(300):
        pdf.add_blank_page(page_size=(3000, 3000))
        pdf.pages[-1].obj["/Contents"] = pdf.make_stream(b"0 0 0 1 k " + rects)
    source = tmp_path / "heavy.pdf"
    pdf.save(source)

    pids: list[int] = []

    class RecordingPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if args[0][0] == GS:  # the timeout's own taskkill is a Popen too
                pids.append(self.pid)

    monkeypatch.setattr(process_module.subprocess, "Popen", RecordingPopen)
    with pytest.raises(ConversionBackendError, match="timed out after 1s"):
        GhostscriptBackend(GS, timeout=1).convert(source, tmp_path / "out.pdf", level="1b")
    monkeypatch.undo()

    (pid,) = pids
    if os.name == "nt":
        listing = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True, text=True, check=True,
        ).stdout
        assert f'"{pid}"' not in listing
    else:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_cli_convert_with_ghostscript_and_validate(tmp_path):
    source = _page(tmp_path / "in.pdf", b"0 0 0 1 k 100 100 200 200 re f")
    output = tmp_path / "out.pdf"
    completed = subprocess.run(
        [sys.executable, "-m", "pdf2pdfa", "convert", str(source), str(output),
         "--level", "2b", "--ghostscript", GS, "--validate"],
        capture_output=True, text=True,
    )
    assert completed.returncode == 0, completed.stderr
    _assert_compliant(output, "2b")


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_bookmark_into_another_file_survives_ghostscript(tmp_path, level):
    # Ghostscript 10.08 replaces an indirect action with an unrelated object (veraPDF 6.1.8-1 / 6.5.1-1).
    action = Dictionary(S=Name.GoToR, F=String("other.pdf"), D=Array([0, Name.Fit]))
    source = _page(
        tmp_path / "in.pdf", b"0.5 g 100 100 200 200 re f",
        build=lambda pdf: _outline(pdf, pdf.make_indirect(action)),
    )
    assert _convert(tmp_path, source, level, backend="ghostscript").backend == "ghostscript"
    with Pdf.open(tmp_path / f"out-{level}.pdf") as pdf:
        assert pdf.Root.Outlines.First.A.F == "other.pdf"


def test_page_ghostscript_cannot_fully_draw_is_refused(tmp_path):
    # Ghostscript reports an error inside the page (here an XObject that does not
    # exist). By default it carries on and exits 0; measured on RFC 9110, an
    # /invalidfont error left four pages blank in a veraPDF-compliant output.
    source = _page(tmp_path / "in.pdf", b"0.5 g 100 100 200 200 re f /Nope Do 300 300 100 100 re f")
    with pytest.raises(ConversionBackendError, match="exit 1"):
        GhostscriptBackend(GS).convert(source, tmp_path / "out.pdf", level="2b")


def test_number_beyond_the_pdfa1_limit_is_refused_at_1b(tmp_path):
    # USCIS I-9: Ghostscript rescales a line stroked under a narrow matrix and
    # writes x = 36400 here; PDF/A-1 allows 32767 at most (veraPDF 6.1.12-2).
    source = _page(tmp_path / "in.pdf", b"q 0.04 0 0 1 0 0 cm 2 w 2500 100 m 7000 100 l S Q")
    with pytest.raises(ConversionBackendError, match="convert to 2b"):
        GhostscriptBackend(GS).convert(source, tmp_path / "out.pdf", level="1b")
    assert not (tmp_path / "out.pdf").exists()
    GhostscriptBackend(GS).convert(source, tmp_path / "out.pdf", level="2b")


def test_widget_appearance_without_subtype_converts(tmp_path):
    # USCIS I-9: widget /AP /N streams lack /Subtype /Form; Ghostscript 10.08
    # stopped with /undefined while drawing them.
    def widget(pdf):
        appearance = pdf.make_stream(b"0 0 1 rg 0 0 100 20 re f", BBox=[0, 0, 100, 20])
        field = pdf.make_indirect(
            Dictionary(
                Type=Name.Annot, Subtype=Name.Widget, FT=Name.Tx, T=String("name"),
                Rect=[100, 600, 200, 620], F=4, AP=Dictionary(N=appearance), P=pdf.pages[0].obj,
            )
        )
        pdf.pages[0].obj["/Annots"] = Array([field])
        pdf.Root["/AcroForm"] = Dictionary(Fields=Array([field]))

    source = _page(tmp_path / "in.pdf", b"", build=widget)
    GhostscriptBackend(GS).convert(source, tmp_path / "out.pdf", level="2b")
    _assert_compliant(tmp_path / "out.pdf", "2b")


def test_truetype_with_empty_tables_stays_embedded(tmp_path):
    # cairo 1.16 subsets (RFC 9110, RFC 9000) carry zero-length 'name' and 'OS/2'
    # tables: Ghostscript 10.08 stopped with /invalidfont drawing an annotation on
    # a page using the font, and with 'name' alone repaired it left the font
    # unembedded ("licensing restrictions").
    ttlib = pytest.importorskip("fontTools.ttLib")
    from fontTools.ttLib.tables.DefaultTable import DefaultTable

    ttf = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "arial.ttf"
    if not ttf.is_file():
        pytest.skip("needs a local TrueType font (arial.ttf)")
    font = ttlib.TTFont(str(ttf))
    for tag in [t for t in font.keys() if t not in {"GlyphOrder", "head", "hhea", "maxp", "loca", "glyf", "hmtx", "cmap"}]:
        del font[tag]
    for tag in ("name", "OS/2"):
        font[tag] = DefaultTable(tag)
        font[tag].data = b""
    program = tmp_path / "cairo-like.ttf"
    font.save(str(program))

    def truetype(pdf):
        descriptor = Dictionary(
            Type=Name.FontDescriptor, FontName=Name("/ArialMT"), Flags=32,
            FontBBox=[-665, -325, 2000, 1040], ItalicAngle=0, Ascent=905,
            Descent=-212, CapHeight=716, StemV=80, FontFile2=pdf.make_stream(program.read_bytes()),
        )
        widths = [font["hmtx"][font.getBestCmap()[c]][0] * 1000 // 2048 for c in range(32, 127)]
        pdf.pages[0].obj["/Resources"] = Dictionary(Font=Dictionary(F1=pdf.make_indirect(Dictionary(
            Type=Name.Font, Subtype=Name.TrueType, BaseFont=Name("/ArialMT"), FirstChar=32, LastChar=126,
            Widths=widths, Encoding=Name.WinAnsiEncoding, FontDescriptor=pdf.make_indirect(descriptor),
        ))))
        pdf.pages[0].obj["/Annots"] = Array([_link(pdf, A=Dictionary(S=Name.URI, URI=String("https://example.org")))])

    source = _page(tmp_path / "in.pdf", b"BT /F1 24 Tf 72 600 Td (Hello) Tj ET", build=truetype)
    GhostscriptBackend(GS).convert(source, tmp_path / "out.pdf", level="2b")
    _assert_compliant(tmp_path / "out.pdf", "2b")


def test_ghostscript_keeps_page_orientation_and_lossless_images(tmp_path):
    # Measured on 25 ordinary documents: pdfwrite added /Rotate 90 to pages of
    # sideways text and re-encoded photo-like Flate images as JPEG.
    lines = b" ".join(b"(Sideways text that runs up the page, line %d.) '" % i for i in range(40))
    content = b"BT /F1 10 Tf 12 TL 0 1 -1 0 100 72 Tm " + lines + b" ET q 256 0 0 256 300 400 cm /Im Do Q"
    font = Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica)

    def photo(pdf):
        # Smooth waves: pdfwrite classes this as a photo (verified: DCTDecode by default).
        pixels = bytes(int(127 + 60 * math.sin(x / 9) + 60 * math.cos(y / 13)) for y in range(256) for x in range(256) for _ in "rgb")
        pdf.pages[0].Resources["/XObject"] = Dictionary(Im=pdf.make_stream(
            pixels, Type=Name.XObject, Subtype=Name.Image, Width=256, Height=256,
            ColorSpace=Name.DeviceRGB, BitsPerComponent=8,
        ))

    source = _page(tmp_path / "in.pdf", content, Dictionary(Font=Dictionary(F1=font)), photo)
    GhostscriptBackend(GS).convert(source, tmp_path / "out.pdf", level="2b")
    with Pdf.open(tmp_path / "out.pdf") as pdf:
        rotation = pdf.pages[0].get("/Rotate", 0)
        (image,) = pdf.pages[0].Resources.XObject.values()  # get_images needs a newer pikepdf than the oldest supported
        assert (rotation, image.Filter) == (0, Name.FlateDecode)
