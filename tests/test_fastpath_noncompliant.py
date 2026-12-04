"""Inputs the converter used to stamp PDF/A with validate=False although veraPDF rejected them.

Broken embedded font programs are refused (no backend repairs them without
changing the text), except a missing /space, which gets an empty glyph; image /Alternates and object-level XMP are dropped by the
fast path. Cases from doc30 (pdfTeX subsets, Illustrator image XMP) and pdf.js
issue7074 (truncated 'post' table).
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from fontTools.fontBuilder import FontBuilder
from fontTools.misc import eexec, psLib
from fontTools.misc.psCharStrings import T1CharString
from fontTools.pens.t2CharStringPen import T2CharStringPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib.sfnt import SFNTReader
from pikepdf import Array, Dictionary, Name, Pdf

from pdf2pdfa import Converter
from pdf2pdfa.backends.pikepdf_backend import PikePDFBackend
from pdf2pdfa.orchestrator import ConversionError
from pdf2pdfa.preflight import analyze_pdf
from pdf2pdfa.validator import VeraPDFValidator


def _type1() -> tuple[bytes, int, int]:
    """Type1 program with the built-in StandardEncoding and glyphs .notdef and A only (no /space)."""
    def glyph(name: bytes) -> bytes:
        charstring, _ = eexec.encrypt(b"\0\0\0\0" + bytes([139, 248, 136, 13, 14]), 4330)  # 0 500 hsbw endchar
        return b"/%s %d RD " % (name, len(charstring)) + charstring + b" ND\n"

    clear = (b"%!PS-AdobeFont-1.0: TestFont 001\n12 dict begin\n/FontName /TestFont def\n/FontType 1 def\n"
             b"/PaintType 0 def\n/FontMatrix [0.001 0 0 0.001 0 0] readonly def\n"
             b"/FontBBox {0 0 500 700} readonly def\n/Encoding StandardEncoding def\ncurrentdict end\n"
             b"currentfile eexec\n")
    private = (b"dup /Private 8 dict dup begin\n/RD{string currentfile exch readstring pop}executeonly def\n"
               b"/ND{noaccess def}executeonly def\n/NP{noaccess put}executeonly def\n/lenIV 4 def\n"
               b"/BlueValues [] def\n/MinFeature{16 16} def\n/password 5839 def\n"
               b"2 index /CharStrings 2 dict dup begin\n" + glyph(b".notdef") + glyph(b"A") +
               b"end\nend\nreadonly put\nnoaccess put\ndup /FontName get exch definefont pop\n"
               b"mark currentfile closefile\n")
    encrypted, _ = eexec.encrypt(b"\0\0\0\0" + private, 55665)
    trailer = (b"0" * 64 + b"\n") * 8 + b"cleartomark\n"
    return clear + encrypted + trailer, len(clear), len(encrypted)


TYPE1, TYPE1_CLEAR, TYPE1_ENCRYPTED = _type1()


def _text_pdf(path: Path, make_font, program: bytes, text: bytes) -> Path:
    pdf = Pdf.new()
    pdf.add_blank_page()
    font = make_font(pdf.make_stream(program))
    font["/FontDescriptor"] = pdf.make_indirect(font.FontDescriptor)
    pdf.pages[0].obj["/Resources"] = Dictionary(Font=Dictionary(F0=pdf.make_indirect(font)))
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"BT /F0 24 Tf 100 700 Td (" + text + b") Tj ET")
    pdf.save(path)
    return path


def _type1_font(program) -> Dictionary:
    descriptor = Dictionary(Type=Name.FontDescriptor, FontName=Name("/ABCDEF+TestFont"), Flags=4,
                            FontBBox=Array([0, 0, 500, 700]), ItalicAngle=0, Ascent=700, Descent=0,
                            CapHeight=700, StemV=80, CharSet="/A")
    program.update(Dictionary(Length1=TYPE1_CLEAR, Length2=TYPE1_ENCRYPTED, Length3=len(TYPE1) - TYPE1_CLEAR - TYPE1_ENCRYPTED))
    descriptor["/FontFile"] = program
    return Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name("/ABCDEF+TestFont"),
                      FirstChar=32, LastChar=65, Widths=Array([250] + [0] * 32 + [500]), FontDescriptor=descriptor)


def _codes(path: Path, level: str) -> list[str]:
    return [issue.code for issue in analyze_pdf(path, level).issues]


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_type1_program_missing_the_shown_space_gets_an_empty_space(tmp_path, level):
    # Code 32 is /space in the built-in encoding; the program has no /space (veraPDF 6.2.11.4.1-2).
    # doc30 (pdfTeX): Ghostscript drops the rest of the string, so the fast path adds the glyph.
    source = _text_pdf(tmp_path / "in.pdf", _type1_font, TYPE1, b"A A")
    assert "broken_font_program" not in _codes(source, level)
    result = Converter(level=level, validate=False).convert(source, tmp_path / "out.pdf")
    assert result.backend == "pikepdf"
    with Pdf.open(tmp_path / "out.pdf") as out:
        font = out.pages[0].Resources.Font.F0
        program = font.FontDescriptor.FontFile
        data = program.read_bytes()
        assert int(program.Length1) + int(program.Length2) + int(program.Length3) == len(data)
        glyphs = psLib.suckfont(data)["CharStrings"]
        assert set(glyphs) == {".notdef", "A", "space"}
        space = T1CharString(eexec.decrypt(glyphs["space"], 4330)[0][4:])  # lenIV 4
        space.decompile()
        assert space.program == [0, 250, "hsbw", "endchar"]  # /Widths entry for code 32
        assert str(font.FontDescriptor.CharSet) == "/A/space"
    validator = VeraPDFValidator()
    if validator.available():
        report = validator.validate(tmp_path / "out.pdf", level)
        assert report.compliant, report.failed_rules


def test_type1_program_missing_another_shown_glyph_is_refused(tmp_path):
    # An empty glyph is only right for a space: a missing /B (code 66) stays refused, with or without the space.
    source = _text_pdf(tmp_path / "in.pdf", _type1_font, TYPE1, b"A B")
    assert "broken_font_program" in _codes(source, "2b")
    with pytest.raises(ConversionError, match="ABCDEF\\+TestFont lacks a glyph"):
        Converter(level="2b", validate=False).convert(source, tmp_path / "out.pdf")
    assert not (tmp_path / "out.pdf").exists()


def test_type1_program_with_every_shown_glyph_passes(tmp_path):
    source = _text_pdf(tmp_path / "in.pdf", _type1_font, TYPE1, b"AA")
    assert "broken_font_program" not in _codes(source, "2b")


def _truetype(truncate_post: bool) -> bytes:
    fb = FontBuilder(1000, isTTF=True)
    fb.setupGlyphOrder([".notdef", "A"])
    fb.setupCharacterMap({65: "A"})
    pen = TTGlyphPen(None)
    pen.moveTo((0, 0)), pen.lineTo((500, 700)), pen.lineTo((500, 0)), pen.closePath()
    fb.setupGlyf({".notdef": TTGlyphPen(None).glyph(), "A": pen.glyph()})
    fb.setupHorizontalMetrics({".notdef": (500, 0), "A": (500, 0)})
    fb.setupHorizontalHeader(ascent=700, descent=0)
    fb.setupNameTable({"familyName": "Test", "styleName": "Regular"})
    fb.setupOS2()
    fb.setupPost(keepGlyphNames=True)  # format 2.0
    out = io.BytesIO()
    fb.save(out)
    data = bytearray(out.getvalue())
    if truncate_post:  # issue7074: the program ends after the 32-byte 'post' 2.0 header
        tables = SFNTReader(io.BytesIO(bytes(data))).tables
        post = tables["post"]
        assert post.offset == max(table.offset for table in tables.values())  # last table: cutting it cuts nothing else
        entry = 12 + 16 * list(tables).index("post")
        data[entry + 12:entry + 16] = (32).to_bytes(4, "big")
        del data[post.offset + 32:]
    return bytes(data)


def _truetype_font(program) -> Dictionary:
    descriptor = Dictionary(Type=Name.FontDescriptor, FontName=Name("/ABCDEF+Test"), Flags=32,
                            FontBBox=Array([0, 0, 500, 700]), ItalicAngle=0, Ascent=700, Descent=0,
                            CapHeight=700, StemV=80)
    descriptor["/FontFile2"] = program
    return Dictionary(Type=Name.Font, Subtype=Name.TrueType, BaseFont=Name("/ABCDEF+Test"),
                      FirstChar=65, LastChar=65, Widths=Array([500]), Encoding=Name.WinAnsiEncoding,
                      FontDescriptor=descriptor)


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_truetype_program_with_truncated_post_table_is_refused(tmp_path, level):
    # veraPDF reports the font not embedded (6.3.4-1 / 6.2.11.4.1-1); Ghostscript copies the table.
    source = _text_pdf(tmp_path / "in.pdf", _truetype_font, _truetype(truncate_post=True), b"A")
    assert "broken_font_program" in _codes(source, level)
    with pytest.raises(ConversionError, match="truncated 'post' table"):
        Converter(level=level, validate=False).convert(source, tmp_path / "out.pdf")
    assert not (tmp_path / "out.pdf").exists()


def test_truetype_program_with_complete_post_table_passes(tmp_path):
    source = _text_pdf(tmp_path / "in.pdf", _truetype_font, _truetype(truncate_post=False), b"A")
    assert "broken_font_program" not in _codes(source, "2b")


def _cid_type0_pdf(path: Path, program: bytes) -> Path:
    pdf = Pdf.new()
    pdf.add_blank_page()
    cid_font = _type1_font(pdf.make_stream(program))
    cid_font.Subtype = Name.CIDFontType0
    del cid_font["/FirstChar"], cid_font["/LastChar"], cid_font["/Widths"]
    cid_font["/CIDSystemInfo"] = Dictionary(Registry="Adobe", Ordering="Identity", Supplement=0)
    font = Dictionary(Type=Name.Font, Subtype=Name.Type0, BaseFont=Name("/ABCDEF+TestFont"),
                      Encoding=Name("/Identity-H"), DescendantFonts=Array([pdf.make_indirect(cid_font)]))
    pdf.pages[0].obj["/Resources"] = Dictionary(Font=Dictionary(F0=pdf.make_indirect(font)))
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"BT /F0 24 Tf 100 700 Td <0001> Tj ET")
    pdf.save(path)
    return path


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_cidfonttype0_with_a_type1_program_is_refused(tmp_path, level):
    # pdf.js issue11740: Ghostscript writes a substitute font; 1b fails 6.3.5-2, 2b loses the text.
    source = _cid_type0_pdf(tmp_path / "in.pdf", TYPE1)
    assert "broken_font_program" in _codes(source, level)
    with pytest.raises(ConversionError, match="CIDFontType0 with a Type 1 /FontFile program"):
        Converter(level=level, validate=False).convert(source, tmp_path / "out.pdf")
    assert not (tmp_path / "out.pdf").exists()


def test_cidfonttype0_with_a_cff_program_under_fontfile_is_not_refused(tmp_path):
    # pdf.js issue5751: a bare CFF under /FontFile; Ghostscript reads it and the output renders identically.
    fb = FontBuilder(1000, isTTF=False)
    fb.setupGlyphOrder([".notdef"])
    fb.setupCFF("TestFont", {}, {".notdef": T2CharStringPen(500, None).getCharString()}, {})
    cff = fb.font["CFF "].compile(fb.font)
    assert cff[:1] == b"\x01"  # CFF header, major version 1
    assert "broken_font_program" not in _codes(_cid_type0_pdf(tmp_path / "in.pdf", cff), "2b")


def _embedded_cmap_pdf(path: Path, mappings: bytes) -> Path:
    pdf = Pdf.new()
    pdf.add_blank_page()
    cmap = pdf.make_stream(b"begincmap 2 begincodespacerange <00> <7f> <e08080> <efbfbf> endcodespacerange "
                           + mappings + b" endcmap")
    cmap.update(Dictionary(Type=Name.CMap, CMapName=Name("/Test-H"), WMode=0,
                           CIDSystemInfo=Dictionary(Registry="Adobe", Ordering="Japan1", Supplement=6)))
    cid_font = Dictionary(Type=Name.Font, Subtype=Name.CIDFontType2, BaseFont=Name.TestFont,
                          CIDSystemInfo=Dictionary(Registry="Adobe", Ordering="Japan1", Supplement=6))
    font = Dictionary(Type=Name.Font, Subtype=Name.Type0, BaseFont=Name.TestFont, Encoding=cmap,
                      DescendantFonts=Array([pdf.make_indirect(cid_font)]))
    pdf.pages[0].obj["/Resources"] = Dictionary(Font=Dictionary(F0=pdf.make_indirect(font)))
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"BT /F0 24 Tf 100 700 Td <e0e0> Tj ET")
    pdf.save(path)
    return path


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_cmap_mapping_a_code_outside_its_codespace_is_refused(tmp_path, level):
    # pdf.js issue11768_reduced: <e0> lies in no 1-byte range; Ghostscript showed .notdef (6.3.6-1, 6.2.11.5-1).
    source = _embedded_cmap_pdf(tmp_path / "in.pdf", b"1 begincidchar <e0> 151 endcidchar")
    with pytest.raises(ConversionError, match="CMap that maps codes outside its codespace ranges"):
        Converter(level=level, validate=False).convert(source, tmp_path / "out.pdf")
    assert not (tmp_path / "out.pdf").exists()


def test_cmap_mapping_codes_inside_its_codespace_is_not_refused(tmp_path):
    source = _embedded_cmap_pdf(tmp_path / "in.pdf", b"1 begincidchar <41> 34 endcidchar 1 begincidrange <e08080> <e080bf> 100 endcidrange")
    assert "broken_font_program" not in _codes(source, "2b")


def _helvetica_pdf(path: Path, *texts: bytes) -> Path:
    pdf = Pdf.new()
    pdf.add_blank_page()
    font = Dictionary(Type=Name.Font, Subtype=Name.Type1, BaseFont=Name.Helvetica, Encoding=Name.WinAnsiEncoding)
    pdf.pages[0].obj["/Resources"] = Dictionary(Font=Dictionary(F0=pdf.make_indirect(font)))
    shows = b"".join(b"<" + text.hex().encode() + b"> Tj " for text in texts)
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"BT /F0 24 Tf 100 700 Td " + shows + b"ET")
    pdf.save(path)
    return path


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_unembedded_winansi_font_showing_codes_below_32_is_refused(tmp_path, level):
    # pdf.js issue18059 shows 2-byte strings in Helvetica: every other code is 0, which WinAnsi leaves undefined.
    source = _helvetica_pdf(tmp_path / "in.pdf", b"\x00D\x00E")
    with pytest.raises(ConversionError, match="codes below 32.*Helvetica"):
        Converter(level=level, validate=False).convert(source, tmp_path / "out.pdf")
    assert not (tmp_path / "out.pdf").exists()


def test_unembedded_winansi_font_showing_printable_codes_is_not_refused(tmp_path):
    assert "undefined_codes" not in _codes(_helvetica_pdf(tmp_path / "in.pdf", b"DE"), "2b")


def test_codes_below_32_in_strings_of_their_own_go_to_ghostscript_at_part_2(tmp_path):
    # pdf.js standard_fonts shows each code 0..31 alone: Ghostscript draws nothing there and keeps the text at
    # 2b, but fails 6.3.5-2 at 1b (measured).
    source = _helvetica_pdf(tmp_path / "in.pdf", b"\x00\x01", b"DE")
    report = analyze_pdf(source, "2b")
    assert "undefined_codes" not in [issue.code for issue in report.issues]
    assert report.features["font_defects"] == 1
    assert "undefined_codes" in _codes(source, "1b")


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_simple_font_with_a_stream_as_encoding_is_refused(tmp_path, level):
    # pdf.js issue14821 points a TrueType /Encoding at a content stream: Ghostscript draws other glyphs (strict 75.8).
    source = _helvetica_pdf(tmp_path / "in.pdf", b"DE")
    with Pdf.open(source, allow_overwriting_input=True) as pdf:
        font = pdf.pages[0].Resources.Font.F0
        font.Encoding = pdf.make_stream(b"BT ET")
        pdf.save(source)
    # The font is not embedded: the message must not call it an embedded program.
    with pytest.raises(ConversionError, match="Font\\(s\\) that PDF/A rejects.*Helvetica has a stream, not a name or dictionary, as its /Encoding"):
        Converter(level=level, validate=False).convert(source, tmp_path / "out.pdf")
    assert not (tmp_path / "out.pdf").exists()


def _utf16_cid_pdf(path: Path, text: str) -> Path:
    pdf = Pdf.new()
    pdf.add_blank_page()
    descendant = Dictionary(
        Type=Name.Font, Subtype=Name.CIDFontType2, BaseFont=Name("/PMingLiU"),
        CIDSystemInfo=Dictionary(Registry=b"Adobe", Ordering=b"CNS1", Supplement=4),
        FontDescriptor=Dictionary(Type=Name.FontDescriptor, FontName=Name("/PMingLiU"), Flags=4,
                                  FontBBox=[0, -200, 1000, 800], ItalicAngle=0, Ascent=800, Descent=-200,
                                  CapHeight=700, StemV=80),
    )
    font = Dictionary(Type=Name.Font, Subtype=Name.Type0, BaseFont=Name("/PMingLiU"),
                      Encoding=Name("/UniCNS-UTF16-H"), DescendantFonts=[descendant])
    pdf.pages[0].obj["/Resources"] = Dictionary(Font=Dictionary(F0=pdf.make_indirect(font)))
    hexed = text.encode("utf-16-be").hex().encode()
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"BT /F0 24 Tf 100 700 Td <" + hexed + b"> Tj ET")
    pdf.save(path)
    return path


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_unembedded_utf16_font_showing_private_use_code_points_is_refused(tmp_path, level):
    # pdf.js issue19182 shows U+E687 in unembedded PMingLiU: Ghostscript renders nothing and embeds a glyph.
    source = _utf16_cid_pdf(tmp_path / "in.pdf", "胡")
    with pytest.raises(ConversionError, match="private-use.*PMingLiU"):
        Converter(level=level, validate=False).convert(source, tmp_path / "out.pdf")
    assert not (tmp_path / "out.pdf").exists()


def test_unembedded_utf16_font_showing_assigned_code_points_is_not_refused(tmp_path):
    assert "private_use_codes" not in _codes(_utf16_cid_pdf(tmp_path / "in.pdf", "胡駿"), "2b")


def _devicen_pdf(path: Path, names: list[str], colorants: bool) -> Path:
    pdf = Pdf.new()
    pdf.add_blank_page()
    tint = pdf.make_stream(b"{" + b" dup" * 4 + b" pop}", FunctionType=4, Domain=Array([0, 1] * len(names)),
                           Range=Array([0, 1] * 4))
    space = Array([Name.DeviceN, Array([Name("/" + n) for n in names]), Name.DeviceCMYK, tint])
    if colorants:
        separation = Array([Name.Separation, Name("/" + names[0]), Name.DeviceCMYK, tint])
        space.append(Dictionary(Colorants=Dictionary({"/" + names[0]: separation})))
    # pdf.js issue9940 puts it under an Indexed image space; this nests it the same way.
    pdf.pages[0].obj["/Resources"] = Dictionary(ColorSpace=Dictionary(CS0=Array([Name.Indexed, space, 0, b"\x80"])))
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"/CS0 cs 0 scn 0 0 10 10 re f")
    pdf.save(path)
    return path


def test_devicen_spot_colorant_without_colorants_is_refused_at_2b(tmp_path):
    # veraPDF 6.2.4.4-1 on both backends; the Colorants entry cannot be derived without guessing.
    source = _devicen_pdf(tmp_path / "in.pdf", ["Spot"], colorants=False)
    assert "missing_colorants" not in _codes(source, "1b")
    with pytest.raises(ConversionError, match="Spot"):
        Converter(level="2b", validate=False).convert(source, tmp_path / "out.pdf")
    assert not (tmp_path / "out.pdf").exists()


@pytest.mark.parametrize("names, colorants", [(["Spot"], True), (["Cyan", "None"], False)])
def test_devicen_with_described_or_process_colorants_is_not_refused(tmp_path, names, colorants):
    assert "missing_colorants" not in _codes(_devicen_pdf(tmp_path / "in.pdf", names, colorants), "2b")


def _image(pdf: Pdf, **extra):
    img = pdf.make_stream(bytes([0, 0, 255] * 4))
    for key, value in dict(Type=Name.XObject, Subtype=Name.Image, Width=2, Height=2,
                           ColorSpace=Name.DeviceRGB, BitsPerComponent=8, **extra).items():
        img["/" + key] = value
    return img


def _image_pdf(path: Path, build) -> Path:
    pdf = Pdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/Resources"] = Dictionary(XObject=Dictionary(X0=build(pdf)))
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"q 200 0 0 200 100 100 cm /X0 Do Q")
    pdf.save(path)
    return path


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_fast_path_drops_image_alternates(tmp_path, level):
    # veraPDF 6.2.4-1 (1b) / 6.2.8-1 (2b) reject the key; the base image is the one displayed.
    source = _image_pdf(tmp_path / "in.pdf",
                        lambda pdf: _image(pdf, Alternates=Array([Dictionary(Image=_image(pdf))])))
    PikePDFBackend().convert(source, tmp_path / "out.pdf", level=level)
    with Pdf.open(tmp_path / "out.pdf") as out:
        image = out.pages[0].Resources.XObject.X0
        assert "/Alternates" not in image and image.Width == 2


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_fast_path_drops_postscript_and_opi_from_forms(tmp_path, level):
    # pdf.js issue9940: veraPDF 6.2.9-1 (2b) rejects the keys; the form content is what is drawn.
    def build(pdf):
        return pdf.make_stream(b"0 0 1 1 re f", Type=Name.XObject, Subtype=Name.Form, BBox=Array([0, 0, 1, 1]),
                               PS=pdf.make_stream(b"0 0 moveto"), Subtype2=Name.PS,
                               OPI=Dictionary({"/1.3": Dictionary(Type=Name.OPI, Version=1.3)}))

    PikePDFBackend().convert(_image_pdf(tmp_path / "in.pdf", build), tmp_path / "out.pdf", level=level)
    with Pdf.open(tmp_path / "out.pdf") as out:
        form = out.pages[0].Resources.XObject.X0
        assert not {"/PS", "/Subtype2", "/OPI"} & set(form.keys())
        assert form.read_bytes() == b"0 0 1 1 re f"


def test_fast_path_keeps_only_the_document_xmp(tmp_path):
    # doc30: an Illustrator image XMP (xmpMM:History, OriginalDocumentID) failed veraPDF 6.6.2.3.1-1/-2.
    def build(pdf):
        image = _image(pdf)
        image["/Metadata"] = pdf.make_stream(b"<x:xmpmeta xmlns:x='adobe:ns:meta/'/>",
                                             Type=Name.Metadata, Subtype=Name.XML)
        return image

    PikePDFBackend().convert(_image_pdf(tmp_path / "in.pdf", build), tmp_path / "out.pdf", level="2b")
    with Pdf.open(tmp_path / "out.pdf") as out:
        assert "/Metadata" not in out.pages[0].Resources.XObject.X0
        assert "/Metadata" in out.Root
