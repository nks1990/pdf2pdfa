"""Conservative font embedding utilities.

The module intentionally refuses transformations that cannot preserve the
original PDF character-code -> glyph mapping.  Complex fonts must be handled
by a full rewrite backend instead of rewriting their dictionaries in place.
"""

from __future__ import annotations

import logging
import re
import struct
from io import BytesIO
from pathlib import Path

from fontTools.cffLib import CFFFontSet
from fontTools.misc import eexec, psLib
from fontTools.misc.psCharStrings import T1CharString, T2WidthExtractor
from fontTools.ttLib import TTFont, TTLibError
from pikepdf import Array, DataDecodingError, Dictionary, Name, Pdf, Stream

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


_CHARSTRINGS = re.compile(rb"/CharStrings\s+(\d+)(\s+dict\s+dup\s+begin\s*)")
_GLYPH_ENTRY = re.compile(rb"/[^\s/]+\s+(\d+)\s+(\S+) ")  # /name length RD <binary>


def _suck_type1(program: bytes) -> dict:
    try:
        return psLib.suckfont(program)
    except psLib.PSError as exc:
        raise ValueError(f"unparsable Type1 program: {exc}") from exc


def type1_program_with_space(font) -> bytes:
    """The /FontFile of a Type1 font dict with an empty /space glyph added.

    The glyph is ``0 w hsbw endchar``, w the /Widths entry for code 32
    (Adobe Type 1 Font Format 6.4: eexec key 55665, charstring key 4330, lenIV).
    The caller sets /Length2 from the returned length. Raises ValueError for any
    program outside the layout this edit understands: binary eexec, a 1/1000
    FontMatrix, an integer width, one /CharStrings dict.
    """
    stream = font.FontDescriptor.FontFile
    first, widths = int(font.get("/FirstChar", 256)), font.get("/Widths") or []
    if not first <= 32 < first + len(widths) or "/Length1" not in stream or "/Length2" not in stream:
        raise ValueError("no /Widths entry for code 32 or no /Length1 /Length2")
    width = float(widths[32 - first])
    program, length1, length2 = stream.read_bytes(), int(stream.Length1), int(stream.Length2)
    clear, encrypted = program[:length1], program[length1:length1 + length2]
    parsed = _suck_type1(program)
    if (
        not width.is_integer()
        or not re.search(rb"eexec\s*$", clear)
        or re.fullmatch(rb"[0-9A-Fa-f]{4}", encrypted[:4])  # hex eexec (Type 1 spec 7.2)
        or [float(v) for v in parsed.get("FontMatrix", [])] != [0.001, 0, 0, 0.001, 0, 0]
    ):
        raise ValueError("Type1 program layout not supported for adding /space")
    plain, _ = eexec.decrypt(encrypted, 55665)
    dictionary = _CHARSTRINGS.search(plain)
    entry = _GLYPH_ENTRY.match(plain, dictionary.end()) if dictionary else None
    if entry is None:
        raise ValueError("no /CharStrings entries found")
    rd = entry.group(2)
    nd = plain[entry.end() + int(entry.group(1)):].split(None, 1)[0]
    charstring = T1CharString(program=[0, int(width), "hsbw", "endchar"])
    charstring.compile()
    len_iv = int(parsed.get("Private", {}).get("lenIV", 4))
    code = eexec.encrypt(b"\0" * len_iv + charstring.bytecode, 4330)[0] if len_iv >= 0 else charstring.bytecode
    plain = (
        plain[:dictionary.start(1)] + b"%d" % (int(dictionary.group(1)) + 1) + dictionary.group(2)
        + b"/space %d %s " % (len(code), rd) + code + b" " + nd + b"\n" + plain[dictionary.end():]
    )
    result = clear + eexec.encrypt(plain, 55665)[0] + program[length1 + length2:]
    if set(_suck_type1(result)["CharStrings"]) != set(parsed["CharStrings"]) | {"space"}:
        raise ValueError("adding /space did not yield exactly one new glyph")
    return result


_FIXED_TABLE_SIZES = {b"head": {b"\x00\x01\x00\x00": 54}, b"hhea": {b"\x00\x01\x00\x00": 36},
                      b"maxp": {b"\x00\x01\x00\x00": 32, b"\x00\x00\x50\x00": 6}}


def sfnt_fixed_table_lengths(data: bytes) -> bytes:
    """*data* with each 'head', 'hhea' and 'maxp' directory length cut to the size its version fixes.

    Bytes past that size belong to no field. pdf.js issue10402 declares each of the three
    one byte longer: fontTools rejects the tables, and after Ghostscript 10.08 veraPDF
    reports the font as not embedded (19005-1 6.3.4-1, 19005-2 6.2.11.4.1-1, measured).
    """
    if data[:4] not in (b"\x00\x01\x00\x00", b"true") or len(data) < 12:
        return data
    fixed = bytearray(data)
    for record in range(12, min(12 + 16 * int.from_bytes(data[4:6], "big"), len(data) - 15), 16):
        offset, length = int.from_bytes(data[record + 8:record + 12], "big"), int.from_bytes(data[record + 12:record + 16], "big")
        size = _FIXED_TABLE_SIZES.get(data[record:record + 4], {}).get(data[offset:offset + 4])
        if size is not None and length > size:
            fixed[record + 12:record + 16] = size.to_bytes(4, "big")
    return bytes(fixed)


def cid_widths(descendant, cids: set[int]) -> dict[int, float]:
    """Width in 1/1000 em of each CID in *cids* that the embedded CIDFont program has a glyph for.

    CID 0 and CIDs that reach glyph 0 (.notdef) are left out. Reads a
    CIDFontType2 /FontFile2 through its /CIDToGIDMap (absent means Identity) or
    a CIDFontType0 /CIDFontType0C program through its charset. Raises ValueError
    for any other program kind or a program that does not parse.
    """
    subtype, descriptor = str(descendant.get("/Subtype")), descendant.get("/FontDescriptor") or Dictionary()
    try:
        if subtype == "/CIDFontType2" and "/FontFile2" in descriptor:
            # Read as Ghostscript gets it; the fast path keeps the bytes, which veraPDF reads alike.
            tt = TTFont(BytesIO(sfnt_fixed_table_lengths(descriptor.FontFile2.read_bytes())), lazy=True)
            count, metrics, order = tt["maxp"].numGlyphs, tt["hmtx"].metrics, tt.getGlyphOrder()
            mapping = descendant.get("/CIDToGIDMap")
            data = mapping.read_bytes() if isinstance(mapping, Stream) else None
            widths = {}
            for cid in cids:
                gid = int.from_bytes(data[2 * cid:2 * cid + 2], "big") if data is not None else cid
                if 0 < gid < count and (data is None or 2 * cid + 2 <= len(data)):
                    widths[cid] = metrics[order[gid]][0] * 1000 / tt["head"].unitsPerEm
            return widths
        program = descriptor.get("/FontFile3") if subtype == "/CIDFontType0" else None
        if program is None or program.get("/Subtype") != Name("/CIDFontType0C"):
            raise ValueError(f"{subtype} program kind not checked")
        cff = CFFFontSet()
        cff.decompile(BytesIO(program.read_bytes()), None)
        top = cff[cff.fontNames[0]]
        # fontTools names a CID-keyed glyph "cid%05d", except GID 0 (.notdef)
        names = {int(name[3:]) if hasattr(top, "ROS") else gid: name for gid, name in enumerate(top.charset) if gid}
        widths = {}
        for cid in cids & names.keys():
            charstring, fd = top.CharStrings.getItemAndSelector(names[cid])
            private = top.FDArray[fd].Private if fd is not None else top.Private
            extractor = T2WidthExtractor(
                getattr(private, "Subrs", []), charstring.globalSubrs, private.nominalWidthX, private.defaultWidthX
            )
            extractor.execute(charstring)
            # A font dict matrix is concatenated with the top dict one (CFF spec 5176, FDArray)
            scale = top.FontMatrix[0]
            if fd is not None and hasattr(top.FDArray[fd], "FontMatrix"):
                scale *= top.FDArray[fd].FontMatrix[0]
            widths[cid] = extractor.width * scale * 1000
        return widths
    except (DataDecodingError, TTLibError, KeyError, AttributeError, ValueError, IndexError, EOFError, AssertionError,
            struct.error) as exc:  # struct.error: a truncated table, e.g. 'post' in pdf.js issue7074_reduced
        raise ValueError(f"unreadable CIDFont program: {exc}") from exc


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


def embed_missing_fonts(pdf: Pdf, font_path: str | None = None) -> dict[str, str]:
    """Embed only fonts whose code mapping can be preserved conservatively.

    This fast path supports WinAnsi-encoded simple fonts.  Type0/CID, custom
    encodings and symbolic fonts are rejected so the orchestrator can select a
    full rewrite backend rather than silently changing document semantics.

    Returns each substituted /BaseFont, as a PDF name token, mapped to the
    font file embedded for it.
    """
    programs: dict[str, tuple[Stream, dict]] = {}
    descriptors: dict[tuple[str, str], object] = {}
    substituted: dict[str, str] = {}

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
        if isinstance(font.get("/BaseFont"), Name):
            substituted[font.BaseFont.unparse().decode("ascii")] = resolved  # qpdf #-escapes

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
    return substituted
