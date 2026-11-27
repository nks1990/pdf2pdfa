"""Conservative font embedding utilities.

The module intentionally refuses transformations that cannot preserve the
original PDF character-code -> glyph mapping.  Complex fonts must be handled
by a full rewrite backend instead of rewriting their dictionaries in place.
"""

from __future__ import annotations

import logging
from io import BytesIO
from pathlib import Path

from fontTools.ttLib import TTFont, TTLibError
from pikepdf import Array, Dictionary, Name, Pdf, Stream

from .font_resolver import _SUBSET_RE, resolve_font

logger = logging.getLogger(__name__)


class UnsafeFontSubstitutionError(RuntimeError):
    """Raised when in-place embedding could alter text or glyph mapping."""


_WIN_ANSI_TO_UNICODE: dict[int, int] = {
    128: 0x20AC, 129: 0x2022, 130: 0x201A, 131: 0x0192,
    132: 0x201E, 133: 0x2026, 134: 0x2020, 135: 0x2021,
    136: 0x02C6, 137: 0x2030, 138: 0x0160, 139: 0x2039,
    140: 0x0152, 141: 0x2022, 142: 0x017D, 143: 0x2022,
    144: 0x2022, 145: 0x2018, 146: 0x2019, 147: 0x201C,
    148: 0x201D, 149: 0x2022, 150: 0x2013, 151: 0x2014,
    152: 0x02DC, 153: 0x2122, 154: 0x0161, 155: 0x203A,
    156: 0x0153, 157: 0x2022, 158: 0x017E, 159: 0x0178,
}

_STANDARD14_SAFE = {
    "Helvetica", "Helvetica-Bold", "Helvetica-Oblique", "Helvetica-BoldOblique",
    "Times-Roman", "Times-Bold", "Times-Italic", "Times-BoldItalic",
    "Courier", "Courier-Bold", "Courier-Oblique", "Courier-BoldOblique",
}


def _embedded_descriptor(font) -> object | None:
    subtype = str(font.get("/Subtype", ""))
    if subtype == "/Type0":
        descendants = font.get("/DescendantFonts") or []
        if descendants:
            return descendants[0].get("/FontDescriptor")
        return None
    return font.get("/FontDescriptor")


def _is_embedded(font) -> bool:
    descriptor = _embedded_descriptor(font)
    return bool(
        descriptor and any(key in descriptor for key in ("/FontFile", "/FontFile2", "/FontFile3"))
    )


def _extract_metrics(tt: TTFont) -> dict[str, object]:
    upem = tt["head"].unitsPerEm
    ascent = tt["hhea"].ascent
    descent = tt["hhea"].descent
    bbox = [tt["head"].xMin, tt["head"].yMin, tt["head"].xMax, tt["head"].yMax]
    os2 = tt["OS/2"] if "OS/2" in tt else None
    cap_height = getattr(os2, "sCapHeight", ascent)
    italic_angle = tt["post"].italicAngle
    cmap = tt.getBestCmap()
    hmtx = tt["hmtx"].metrics
    widths: list[int] = []
    for code in range(32, 256):
        uni = _WIN_ANSI_TO_UNICODE.get(code, code)
        glyph = cmap.get(uni, ".notdef")
        advance = hmtx.get(glyph, hmtx.get(".notdef"))[0]
        widths.append(int(round(advance * 1000 / upem)))
    return {
        "bbox": [int(round(v * 1000 / upem)) for v in bbox],
        "ascent": int(round(ascent * 1000 / upem)),
        "descent": int(round(descent * 1000 / upem)),
        "cap_height": int(round(cap_height * 1000 / upem)),
        "italic_angle": italic_angle,
        "widths": widths,
    }


def _load_font(pdf: Pdf, font_path: str, cache: dict[str, tuple[Stream, dict]]) -> tuple[Stream, dict]:
    """Return the /FontFile2 stream and metrics for *font_path*, one stream per file."""
    if font_path in cache:
        return cache[font_path]
    data = Path(font_path).read_bytes()
    try:
        tt = TTFont(BytesIO(data), lazy=False)
    except TTLibError as exc:
        raise UnsafeFontSubstitutionError(
            f"{font_path}: not a TrueType font program ({exc})"
        ) from exc
    with tt:
        # /FontFile2 with /Subtype /TrueType is only valid for glyf-based programs;
        # CFF OpenType would need /FontFile3 /OpenType, which PDF/A-1 does not allow.
        if tt.sfntVersion not in ("\x00\x01\x00\x00", "true") or "glyf" not in tt:
            raise UnsafeFontSubstitutionError(
                f"{font_path}: only TrueType (glyf) font programs can be embedded, "
                f"got sfntVersion {tt.sfntVersion!r}"
            )
        fs_type = tt["OS/2"].fsType if "OS/2" in tt else 0
        # Restricted licence (usage bits == 0x0002) or bitmap-only embedding (0x0200).
        if (fs_type & 0x000F) == 0x0002 or fs_type & 0x0200:
            raise UnsafeFontSubstitutionError(
                f"{font_path}: OS/2 fsType {fs_type:#06x} forbids embedding the font outlines"
            )
        metrics = _extract_metrics(tt)
    cache[font_path] = (pdf.make_stream(data), metrics)
    return cache[font_path]


def _safe_simple_font(font, base_font: str, explicit_override: bool) -> None:
    subtype = str(font.get("/Subtype", ""))
    if subtype == "/Type3":
        return
    if subtype == "/Type0" or font.get("/DescendantFonts") is not None:
        raise UnsafeFontSubstitutionError(
            f"{base_font}: Type0/CID font requires a glyph-preserving rewrite backend"
        )
    if subtype not in ("/Type1", "/TrueType", ""):
        raise UnsafeFontSubstitutionError(
            f"{base_font}: unsupported font subtype {subtype or '<missing>'}"
        )
    encoding = str(font.get("/Encoding", ""))
    if encoding != "/WinAnsiEncoding":
        raise UnsafeFontSubstitutionError(
            f"{base_font}: only explicit WinAnsiEncoding is safe for in-place embedding"
        )
    plain = _SUBSET_RE.sub("", base_font.lstrip("/"))
    if plain in ("Symbol", "ZapfDingbats"):
        raise UnsafeFontSubstitutionError(
            f"{base_font}: symbolic encodings must not be replaced with a Latin font"
        )
    if not explicit_override and plain not in _STANDARD14_SAFE:
        raise UnsafeFontSubstitutionError(
            f"{base_font}: arbitrary font substitution is disabled; use a rewrite backend"
        )


def _values(container) -> list:
    return list(container.values()) if isinstance(container, Dictionary) else []


def _first_visit(obj, seen: set[tuple[int, int]]) -> bool:
    # Direct objects form a tree and are reached once; indirect ones can be shared or cyclic.
    objgen = obj.objgen
    if objgen == (0, 0):
        return True
    if objgen in seen:
        return False
    seen.add(objgen)
    return True


def _page_resources(page) -> object | None:
    """The page's /Resources, inherited through /Parent when the page has none."""
    node, visited = page, set()
    while isinstance(node, Dictionary) and _first_visit(node, visited):
        if "/Resources" in node:
            return node["/Resources"]
        node = node.get("/Parent")
    return None


def _reachable_fonts(pdf: Pdf) -> list:
    """Every font dictionary reachable from page content, each indirect one once.

    Walks page resources (inherited through /Parent), annotation appearance
    streams, and recursively the resources of Form XObjects (soft-mask groups
    included), tiling patterns and Type3 fonts.
    """
    seen: set[tuple[int, int]] = set()
    fonts: list = []
    pending: list = []  # resource dictionaries still to scan

    def push_stream(obj) -> None:
        if isinstance(obj, Stream) and _first_visit(obj, seen):
            pending.append(obj.get("/Resources"))

    for page in pdf.pages:
        pending.append(_page_resources(page.obj))
        for annot in page.obj.get("/Annots") or []:
            if not isinstance(annot, Dictionary):
                continue
            for appearance in _values(annot.get("/AP")):  # /N, /R, /D
                if isinstance(appearance, Stream):
                    push_stream(appearance)
                else:
                    for state in _values(appearance):  # e.g. /On, /Off
                        push_stream(state)

    while pending:
        resources = pending.pop()
        if not isinstance(resources, Dictionary) or not _first_visit(resources, seen):
            continue
        for font in _values(resources.get("/Font")):
            if isinstance(font, Dictionary) and _first_visit(font, seen):
                fonts.append(font)
                if font.get("/Subtype") == Name.Type3:
                    pending.append(font.get("/Resources"))
        for xobject in _values(resources.get("/XObject")):
            if isinstance(xobject, Stream) and xobject.get("/Subtype") == Name.Form:
                push_stream(xobject)
        for pattern in _values(resources.get("/Pattern")):
            if isinstance(pattern, Stream) and pattern.get("/PatternType") == 1:
                push_stream(pattern)
        for gstate in _values(resources.get("/ExtGState")):
            if isinstance(gstate, Dictionary) and isinstance(gstate.get("/SMask"), Dictionary):
                push_stream(gstate.SMask.get("/G"))
    return fonts


def embed_missing_fonts(pdf: Pdf, font_path: str | None = None) -> None:
    """Embed only fonts whose code mapping can be preserved conservatively.

    This fast path supports WinAnsi-encoded simple fonts.  Type0/CID, custom
    encodings and symbolic fonts are rejected so the orchestrator can select a
    full rewrite backend rather than silently changing document semantics.
    """
    programs: dict[str, tuple[Stream, dict]] = {}
    descriptors: dict[tuple[str, str], object] = {}

    for font in _reachable_fonts(pdf):
        if _is_embedded(font):
            continue
        if str(font.get("/Subtype", "")) == "/Type3":
            # Type3 glyph programs live in the PDF itself; do not rewrite them.
            continue

        base_font = str(font.get("/BaseFont", "/Unknown"))
        _safe_simple_font(font, base_font, explicit_override=font_path is not None)
        resolved = resolve_font(base_font, font_path)
        if resolved is None:
            raise UnsafeFontSubstitutionError(f"No embeddable font program found for {base_font}")
        stream, metrics = _load_font(pdf, resolved, programs)

        # /FontName must equal the font's /BaseFont, so a descriptor is shared
        # only between fonts with the same name and the same program.
        descriptor_key = (resolved, base_font)
        if descriptor_key not in descriptors:
            descriptors[descriptor_key] = pdf.make_indirect(Dictionary(
                {
                    "/Type": Name("/FontDescriptor"),
                    "/FontName": font.get("/BaseFont", Name("/Unknown")),
                    "/Flags": 32,
                    "/FontBBox": Array(metrics["bbox"]),
                    "/Ascent": metrics["ascent"],
                    "/Descent": metrics["descent"],
                    "/CapHeight": metrics["cap_height"],
                    "/ItalicAngle": metrics["italic_angle"],
                    "/StemV": 80,
                    "/FontFile2": stream,
                }
            ))
        font["/Subtype"] = Name("/TrueType")
        font["/FontDescriptor"] = descriptors[descriptor_key]
        font["/FirstChar"] = 32
        font["/LastChar"] = 255
        font["/Widths"] = Array(metrics["widths"])
        # Encoding is intentionally preserved, never overwritten.
        logger.debug("Conservatively embedded %s using %s", base_font, resolved)
