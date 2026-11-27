"""Audit regressions for conservative font embedding (fonts.py / font_resolver.py).

Every font program used here is generated with fontTools inside the test, so the
results do not depend on which fonts the host has installed.
"""

from __future__ import annotations

from unittest.mock import patch

import pikepdf
import pytest
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.t2CharStringPen import T2CharStringPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from pikepdf import Array, Dictionary, Name

from pdf2pdfa.font_resolver import _SYSTEM_FONTS, resolve_font
from pdf2pdfa.fonts import UnsafeFontSubstitutionError, embed_missing_fonts

_GLYPHS = [".notdef", "space", "A"]
_ADVANCES = {".notdef": 500, "space": 250, "A": 600}


def _make_font(path, *, fs_type: int = 0, cff: bool = False):
    fb = FontBuilder(1000, isTTF=not cff)
    fb.setupGlyphOrder(_GLYPHS)
    fb.setupCharacterMap({0x20: "space", 0x41: "A"})
    if cff:
        charstrings = {}
        for name in _GLYPHS:
            pen = T2CharStringPen(_ADVANCES[name], None)
            charstrings[name] = pen.getCharString()
        fb.setupCFF("AuditTest", {"FullName": "AuditTest"}, charstrings, {})
    else:
        fb.setupGlyf({name: TTGlyphPen(None).glyph() for name in _GLYPHS})
    fb.setupHorizontalMetrics({name: (_ADVANCES[name], 0) for name in _GLYPHS})
    fb.setupHorizontalHeader(ascent=800, descent=-200)
    fb.setupNameTable({"familyName": "AuditTest", "styleName": "Regular"})
    fb.setupOS2(fsType=fs_type, sTypoAscender=800, sTypoDescender=-200, usWinAscent=800, usWinDescent=200)
    fb.setupPost()
    fb.save(str(path))
    return str(path)


@pytest.fixture
def ttf(tmp_path):
    return _make_font(tmp_path / "audit.ttf")


def _helv(pdf, *, indirect=True, base="/Helvetica"):
    font = Dictionary(
        Type=Name.Font, Subtype=Name.Type1, BaseFont=Name(base), Encoding=Name.WinAnsiEncoding
    )
    return pdf.make_indirect(font) if indirect else font


def _form(pdf, resources):
    form = pdf.make_stream(b"BT /F1 12 Tf 72 700 Td (A) Tj ET")
    form["/Type"] = Name.XObject
    form["/Subtype"] = Name.Form
    form["/BBox"] = Array([0, 0, 612, 792])
    form["/Resources"] = resources
    return form


def _one_page(pdf, resources=None, content=b"BT /F1 12 Tf 72 700 Td (A) Tj ET"):
    pdf.add_blank_page(page_size=(612, 792))
    page = pdf.pages[-1].obj
    page["/Contents"] = pdf.make_stream(content)
    if resources is not None:
        page["/Resources"] = resources
    return page


def _assert_embedded(font):
    descriptor = font.get("/FontDescriptor")
    assert descriptor is not None and "/FontFile2" in descriptor, f"{font.get('/BaseFont')} not embedded"


def _roundtrip(pdf, tmp_path):
    out = tmp_path / "out.pdf"
    pdf.save(out)
    return pikepdf.Pdf.open(out)


# ── A: every place a font resource can live ───────────────────────────


def _font_in_form(pdf):
    font = _helv(pdf)
    _one_page(pdf, Dictionary(XObject=Dictionary(X0=_form(pdf, Dictionary(Font=Dictionary(F1=font))))), b"/X0 Do")
    return font


def _font_in_nested_form(pdf):
    font = _helv(pdf)
    inner = _form(pdf, Dictionary(Font=Dictionary(F1=font)))
    outer = _form(pdf, Dictionary(XObject=Dictionary(X1=inner)))
    _one_page(pdf, Dictionary(XObject=Dictionary(X0=outer)), b"/X0 Do")
    return font


def _font_inherited_from_pages_tree(pdf):
    font = _helv(pdf)
    _one_page(pdf)
    del pdf.pages[0].obj["/Resources"]
    pdf.Root.Pages["/Resources"] = Dictionary(Font=Dictionary(F1=font))
    return font


def _font_in_annotation_appearance(pdf):
    font = _helv(pdf)
    page = _one_page(pdf, Dictionary(), b"")
    on = _form(pdf, Dictionary(Font=Dictionary(F1=font)))
    off = _form(pdf, Dictionary())
    annot = Dictionary(
        Type=Name.Annot, Subtype=Name.Widget, Rect=Array([0, 0, 10, 10]),
        AP=Dictionary(N=Dictionary(On=on, Off=off)),
    )
    page["/Annots"] = Array([pdf.make_indirect(annot)])
    return font


def _font_in_tiling_pattern(pdf):
    font = _helv(pdf)
    pattern = pdf.make_stream(b"BT /F1 12 Tf (A) Tj ET")
    pattern["/Type"] = Name.Pattern
    pattern["/PatternType"] = 1
    pattern["/PaintType"] = 1
    pattern["/TilingType"] = 1
    pattern["/BBox"] = Array([0, 0, 10, 10])
    pattern["/XStep"] = 10
    pattern["/YStep"] = 10
    pattern["/Resources"] = Dictionary(Font=Dictionary(F1=font))
    _one_page(pdf, Dictionary(Pattern=Dictionary(P0=pattern)), b"/Pattern cs /P0 scn 0 0 10 10 re f")
    return font


def _font_in_type3_resources(pdf):
    font = _helv(pdf)
    glyph = pdf.make_stream(b"0 0 d0 BT /F1 1 Tf (A) Tj ET")
    type3 = pdf.make_indirect(Dictionary(
        Type=Name.Font, Subtype=Name.Type3, FontBBox=Array([0, 0, 1, 1]),
        FontMatrix=Array([0.001, 0, 0, 0.001, 0, 0]), CharProcs=Dictionary(a=glyph),
        Encoding=Dictionary(Type=Name.Encoding, Differences=Array([65, Name.a])),
        FirstChar=65, LastChar=65, Widths=Array([1000]),
        Resources=Dictionary(Font=Dictionary(F1=font)),
    ))
    _one_page(pdf, Dictionary(Font=Dictionary(T3=type3)), b"BT /T3 12 Tf (A) Tj ET")
    return font


def _font_in_self_referencing_form(pdf):
    font = _helv(pdf)
    form = _form(pdf, Dictionary(Font=Dictionary(F1=font)))
    form = pdf.make_indirect(form)
    form.Resources["/XObject"] = Dictionary(Self=form)
    _one_page(pdf, Dictionary(XObject=Dictionary(X0=form)), b"/X0 Do")
    return font


@pytest.mark.parametrize(
    "build",
    [
        _font_in_form,
        _font_in_nested_form,
        _font_inherited_from_pages_tree,
        _font_in_annotation_appearance,
        _font_in_tiling_pattern,
        _font_in_type3_resources,
        _font_in_self_referencing_form,
    ],
    ids=lambda f: f.__name__.lstrip("_"),
)
def test_font_outside_page_font_resources_is_embedded(build, ttf):
    pdf = pikepdf.Pdf.new()
    font = build(pdf)

    embed_missing_fonts(pdf, ttf)

    _assert_embedded(font)


def test_inherited_resources_are_not_shadowed_by_empty_page_resources(ttf, tmp_path):
    pdf = pikepdf.Pdf.new()
    _font_inherited_from_pages_tree(pdf)

    embed_missing_fonts(pdf, ttf)

    assert "/Resources" not in pdf.pages[0].obj


# ── B: direct font dictionaries are distinct fonts ───────────────────


def test_direct_font_dictionaries_on_every_page_are_embedded(ttf, tmp_path):
    pdf = pikepdf.Pdf.new()
    for _ in range(2):
        _one_page(pdf, Dictionary(Font=Dictionary(F1=_helv(pdf, indirect=False))))

    embed_missing_fonts(pdf, ttf)

    out = _roundtrip(pdf, tmp_path)
    for page in out.pages:
        _assert_embedded(page.obj.Resources.Font.F1)


# ── C: one font program stream per resolved file ─────────────────────


def test_font_program_is_embedded_once_per_resolved_file(ttf, tmp_path):
    pdf = pikepdf.Pdf.new()
    for _ in range(20):
        _one_page(pdf, Dictionary(Font=Dictionary(F1=_helv(pdf))))
    _one_page(pdf, Dictionary(Font=Dictionary(F1=_helv(pdf, base="/Helvetica-Bold"))))

    embed_missing_fonts(pdf, ttf)

    out = _roundtrip(pdf, tmp_path)
    fonts = [page.obj.Resources.Font.F1 for page in out.pages]
    for font in fonts:
        _assert_embedded(font)
    programs = {font.FontDescriptor.FontFile2.objgen for font in fonts}
    assert len(programs) == 1
    helvetica_descriptors = {font.FontDescriptor.objgen for font in fonts[:20]}
    assert len(helvetica_descriptors) == 1
    # A descriptor's /FontName must name its own font, so a different BaseFont gets its own.
    assert fonts[20].FontDescriptor.objgen not in helvetica_descriptors
    assert fonts[20].FontDescriptor.FontName == Name("/Helvetica-Bold")


# ── D: no silent substitution ────────────────────────────────────────


def test_missing_font_path_is_an_error_not_a_system_font_substitution(ttf, tmp_path):
    pdf = pikepdf.Pdf.new()
    _one_page(pdf, Dictionary(Font=Dictionary(F1=_helv(pdf, base="/FuturaCondensed-Bold"))))
    missing = tmp_path / "missing.ttf"
    system = {("sans", "bold", "roman"): ttf}

    with patch("pdf2pdfa.font_resolver._current_platform", return_value="win32"), \
         patch.dict(_SYSTEM_FONTS, {"win32": system}):
        with pytest.raises(FileNotFoundError, match="missing.ttf"):
            embed_missing_fonts(pdf, str(missing))
        with pytest.raises(FileNotFoundError, match="missing.ttf"):
            resolve_font("/FuturaCondensed-Bold", str(missing))


@pytest.mark.parametrize("fs_type", [0x0002, 0x0200, 0x0204])
def test_font_whose_licence_forbids_outline_embedding_is_refused(fs_type, tmp_path):
    restricted = _make_font(tmp_path / "restricted.ttf", fs_type=fs_type)
    pdf = pikepdf.Pdf.new()
    _one_page(pdf, Dictionary(Font=Dictionary(F1=_helv(pdf))))

    with pytest.raises(UnsafeFontSubstitutionError, match="fsType"):
        embed_missing_fonts(pdf, restricted)


@pytest.mark.parametrize("fs_type", [0x0000, 0x0004, 0x0008, 0x000A])
def test_font_whose_licence_allows_embedding_is_embedded(fs_type, tmp_path):
    allowed = _make_font(tmp_path / "allowed.ttf", fs_type=fs_type)
    pdf = pikepdf.Pdf.new()
    _one_page(pdf, Dictionary(Font=Dictionary(F1=_helv(pdf))))

    embed_missing_fonts(pdf, allowed)

    _assert_embedded(pdf.pages[0].obj.Resources.Font.F1)


@pytest.mark.parametrize(
    "base_font, available",
    [
        ("/Helvetica-Oblique", [("sans", "normal", "roman"), ("sans", "bold", "roman")]),
        ("/Courier-Bold", [("sans", "normal", "roman"), ("sans", "bold", "roman")]),
        ("/Times-Italic", [("sans", "normal", "roman")]),
    ],
)
def test_resolver_never_substitutes_a_different_style_or_family(base_font, available, ttf):
    system = {key: ttf for key in available}
    with patch("pdf2pdfa.font_resolver._current_platform", return_value="win32"), \
         patch.dict(_SYSTEM_FONTS, {"win32": system}):
        assert resolve_font(base_font) is None


# ── fonts.py:171-187: only TrueType (glyf) programs may become /FontFile2 ──


def test_cff_opentype_program_is_refused(tmp_path):
    otf = _make_font(tmp_path / "cff.otf", cff=True)
    pdf = pikepdf.Pdf.new()
    _one_page(pdf, Dictionary(Font=Dictionary(F1=_helv(pdf))))

    with pytest.raises(UnsafeFontSubstitutionError, match="TrueType"):
        embed_missing_fonts(pdf, otf)


def test_non_sfnt_program_is_refused(tmp_path):
    pfb = tmp_path / "type1.pfb"
    pfb.write_bytes(b"\x80\x01" + b"%!PS-AdobeFont-1.0: Fake 001.000\n" * 4)
    pdf = pikepdf.Pdf.new()
    _one_page(pdf, Dictionary(Font=Dictionary(F1=_helv(pdf))))

    with pytest.raises(UnsafeFontSubstitutionError, match="type1.pfb"):
        embed_missing_fonts(pdf, str(pfb))
