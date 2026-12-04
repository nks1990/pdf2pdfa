"""Conservative PDF preflight for conversion planning.

The preflight deliberately reports features instead of mutating them. The
conversion layer can then choose a safe object-level normalization path or a
full rewrite backend.
"""

from __future__ import annotations

from collections import Counter
import io
import re
import struct
from pathlib import Path
from typing import Any, Iterable

from fontTools.encodings.StandardEncoding import StandardEncoding
from fontTools.misc import psLib
from fontTools.ttLib import TTFont, TTLibError
from fontTools.ttLib.sfnt import SFNTReader
import pikepdf
from pikepdf import Pdf

from .fonts import cid_widths, type1_program_with_space
from .model import PreflightReport, Severity
from .profiles import get_policy
from .security import open_pdf, validate_input_file


def _name(value: Any) -> str:
    try:
        return str(value)
    except Exception:
        return ""


def _iter_fields(fields: Iterable[Any], seen: set[tuple[int, int]] | None = None) -> Iterable[Any]:
    seen = set() if seen is None else seen
    for field in fields:
        # Fields are indirect objects; a /Kids cycle revisits the same objgen.
        if field.objgen != (0, 0):
            if field.objgen in seen:
                continue
            seen.add(field.objgen)
        yield field
        kids = field.get("/Kids")
        if kids:
            yield from _iter_fields(kids, seen)


_DEVICE_COLOR_SPACES = ("/DeviceRGB", "/DeviceCMYK", "/DeviceGray")
# Content operators that paint in an implicit device colour space.
_DEVICE_COLOR_OPERATORS = {
    "g": "/DeviceGray",
    "G": "/DeviceGray",
    "rg": "/DeviceRGB",
    "RG": "/DeviceRGB",
    "k": "/DeviceCMYK",
    "K": "/DeviceCMYK",
}
_SHOW_OPERATORS = ("Tj", "TJ", "'", '"')
# Action types PDF/A-1 and PDF/A-2 both permit (ISO 19005-1 6.6.1, 19005-2 6.5.1).
_PERMITTED_ACTIONS = {"/GoTo", "/GoToR", "/Thread", "/URI", "/SubmitForm", "/Named"}
_PERMITTED_NAMED_ACTIONS = {"/NextPage", "/PrevPage", "/FirstPage", "/LastPage"}
# Annotation flags Hidden (2) and NoView (32): PDF/A forbids them (19005-1 6.5.3,
# 19005-2 6.3.2) and clearing them would show what the page hides.
_ANNOT_HIDDEN_FLAGS = 2 | 32
# Annotation subtypes PDF/A permits (19005-1 6.5.2, 19005-2 6.3.1), measured
# one by one with veraPDF 1.26; any other subtype, including unknown ones, fails.
_ANNOT_SUBTYPES_1 = {
    "/Text", "/Link", "/FreeText", "/Line", "/Square", "/Circle", "/Highlight", "/Underline",
    "/Squiggly", "/StrikeOut", "/Stamp", "/Ink", "/Popup", "/Widget", "/PrinterMark", "/TrapNet",
}
_ANNOT_SUBTYPES_2 = _ANNOT_SUBTYPES_1 | {
    "/Polygon", "/PolyLine", "/Caret", "/FileAttachment", "/Watermark", "/Redact",
}


def collect_device_names(color_space: Any, found: set[str]) -> None:
    """Add every device family named anywhere inside an array colour space."""
    if isinstance(color_space, pikepdf.Name):
        if str(color_space) in _DEVICE_COLOR_SPACES:
            found.add(str(color_space))
    elif isinstance(color_space, pikepdf.Array):
        for item in color_space:
            collect_device_names(item, found)


def _collect_missing_colorants(color_space: Any, found: set[str], depth: int = 0) -> None:
    """Add the DeviceN spot colorants inside *color_space* that its /Colorants does not describe.

    19005-2 6.2.4.4 requires every spot colorant in /Colorants; veraPDF 1.26 exempts
    Cyan, Magenta, Yellow, Black and None (measured).
    """
    if not isinstance(color_space, pikepdf.Array) or depth > 4:
        return
    if len(color_space) >= 4 and _name(color_space[0]) == "/DeviceN" and isinstance(color_space[1], pikepdf.Array):
        attributes = color_space[4] if len(color_space) > 4 else None
        colorants = attributes.get("/Colorants") if isinstance(attributes, pikepdf.Dictionary) else None
        described = set(colorants.keys()) if isinstance(colorants, pikepdf.Dictionary) else set()
        found.update(
            str(name)[1:] for name in color_space[1]
            if _name(name) not in ("/Cyan", "/Magenta", "/Yellow", "/Black", "/None") and str(name) not in described
        )
    for item in color_space:
        _collect_missing_colorants(item, found, depth + 1)


def _optional_content_hides(pdf: Pdf) -> bool:
    """True when the default optional-content view may hide content (PDF 32000 8.11.4).

    Only then does deleting /OCProperties (PDF/A-1 forbids it) change what is shown.
    """
    properties = pdf.Root.get("/OCProperties")
    if properties is None:
        return False
    default = properties.get("/D")
    if default is not None and (
        default.get("/OFF") or _name(default.get("/BaseState")) == "/OFF" or default.get("/AS")
    ):
        return True
    # A membership dictionary can hide content even when every group is ON (/P /AllOff).
    return any(
        isinstance(obj, pikepdf.Dictionary) and _name(obj.get("/Type")) == "/OCMD"
        for obj in pdf.objects
    )


def note_device_color(operands: list[Any], op: str, found: set[str]) -> None:
    """Add the device family content operator *op* paints in, if any."""
    if op in _DEVICE_COLOR_OPERATORS:
        found.add(_DEVICE_COLOR_OPERATORS[op])
    elif op in ("cs", "CS") and operands:
        collect_device_names(operands[0], found)
    elif op == "INLINE IMAGE":
        collect_device_names(operands[0].obj.get("/ColorSpace"), found)


def _scan_content(owner: Any, state: dict[str, Any], resources: Any) -> None:
    """Record device colour, interpolated inline images and the codes each font shows."""
    fonts = resources.get("/Font") if isinstance(resources, pikepdf.Dictionary) else None
    font, mode, saved = None, 0, []  # Tf and Tr are graphics state: q/Q save them
    for operands, operator in pikepdf.parse_content_stream(owner):
        op = str(operator)
        note_device_color(operands, op, state["content_device_colors"])
        if op == "q":
            saved.append((font, mode))
        elif op == "Q" and saved:
            font, mode = saved.pop()
        elif op == "Tf" and operands:
            font = fonts.get(str(operands[0])) if fonts is not None else None
        elif op == "Tr" and operands:
            mode = int(operands[0])
        elif op in _SHOW_OPERATORS and font is not None and mode != 3:  # mode 3 draws nothing
            strings = operands[0] if op == "TJ" else operands[-1:]
            key = font.objgen if font.is_indirect else font.unparse()
            codes = state["used_fonts"].setdefault(key, (font, set()))[1]
            two_byte = _name(font.get("/Subtype")) == "/Type0"  # read as Identity-H: a code is a CID
            for item in strings:
                if isinstance(item, pikepdf.String):
                    data = bytes(item)
                    if two_byte:  # -1 marks an odd trailing byte
                        codes.update(int.from_bytes(data[i:i + 2], "big") if i + 1 < len(data) else -1
                                     for i in range(0, len(data), 2))
                    else:
                        codes.update(data)
                        if min(data, default=32) < 32 <= max(data, default=0):
                            state["mixed_low_codes"].add(key)
        elif op == "INLINE IMAGE":
            image = operands[0].obj
            # pikepdf 10.3 expands the abbreviated key /I to /Indexed.
            if image.get("/Interpolate") or image.get("/I") or image.get("/Indexed"):
                state["inline_interpolate"] = True


def _forbidden_actions(action: Any, found: set[str]) -> None:
    """Collect forbidden action types from *action* and its /Next chain."""
    pending = [action]
    seen: set[tuple[int, int]] = set()
    while pending:
        current = pending.pop()
        if isinstance(current, pikepdf.Array):
            pending.extend(current)
            continue
        if not isinstance(current, pikepdf.Dictionary) or "/S" not in current:
            continue  # e.g. an /OpenAction destination array element, page dictionary included
        if current.objgen != (0, 0):
            if current.objgen in seen:
                continue
            seen.add(current.objgen)
        kind = _name(current.get("/S"))
        if kind and kind not in _PERMITTED_ACTIONS:
            found.add(kind)
        elif kind == "/Named" and _name(current.get("/N")) not in _PERMITTED_NAMED_ACTIONS:
            found.add(f"/Named {_name(current.get('/N'))}")
        if current.get("/Next") is not None:
            pending.append(current.get("/Next"))


def _scan_actions(obj: Any, found: set[str]) -> None:
    action = obj.get("/A")
    if action is not None:
        _forbidden_actions(action, found)
    aa = obj.get("/AA")
    if aa:
        for candidate in aa.values():
            _forbidden_actions(candidate, found)


def _inherited(field: Any, key: str) -> Any:
    """A form field attribute, looked up through /Parent (PDF 32000 12.7.3.1)."""
    seen: set[tuple[int, int]] = set()
    while isinstance(field, pikepdf.Dictionary) and field.objgen not in seen:
        if key in field:
            return field[key]
        seen.add(field.objgen)
        field = field.get("/Parent")
    return None


def _draws_nothing(annot: Any) -> bool:
    """A widget without /AP for which a viewer paints nothing: an empty appearance is faithful.

    That is a text field with no value or a pushbutton, with no border,
    background, caption or icon in /MK (measured: blank tax-form fields).
    """
    if "/AP" in annot or _name(annot.get("/Subtype")) != "/Widget":
        return False
    decoration = annot.get("/MK")
    if decoration is not None and any(key in decoration for key in ("/BC", "/BG", "/CA", "/I")):
        return False
    field_type = _name(_inherited(annot, "/FT"))
    if field_type == "/Tx":
        value = _inherited(annot, "/V")
        return value is None or str(value) == ""
    return field_type == "/Btn" and bool(int(_inherited(annot, "/Ff") or 0) & 65536)


def _iter_outline(item: Any, seen: set[tuple[int, int]]) -> Iterable[Any]:
    """Outline items depth-first; a /Next or /First cycle revisits an objgen."""
    while isinstance(item, pikepdf.Dictionary):
        if item.objgen != (0, 0):
            if item.objgen in seen:
                return
            seen.add(item.objgen)
        yield item
        yield from _iter_outline(item.get("/First"), seen)
        item = item.get("/Next")


def _iter_embedded_files(pdf: Pdf) -> Iterable[Any]:
    """File specifications carrying an embedded file (/EF), wherever PDF puts them.

    The EmbeddedFiles name tree, catalog and page /AF arrays, and
    FileAttachment annotations (/FS) are all checked by veraPDF clause 6.8.
    """
    candidates: list[Any] = []
    names = pdf.Root.get("/Names")
    if names is not None and names.get("/EmbeddedFiles") is not None:
        candidates.extend(value for _, value in pikepdf.NameTree(names.EmbeddedFiles).items())
    candidates.extend(pdf.Root.get("/AF") or [])
    for page in pdf.pages:
        candidates.extend(page.obj.get("/AF") or [])
        candidates.extend(annot.get("/FS") for annot in page.obj.get("/Annots") or [])
    for filespec in candidates:
        if isinstance(filespec, pikepdf.Dictionary) and filespec.get("/EF") is not None:
            yield filespec


def _has_javascript_action(obj: Any) -> bool:
    if obj is None:
        return False
    try:
        action = obj.get("/A")
        if action is not None and _name(action.get("/S")) == "/JavaScript":
            return True
        aa = obj.get("/AA")
        if aa:
            for candidate in aa.values():
                if candidate is not None and _name(candidate.get("/S")) == "/JavaScript":
                    return True
    except Exception:
        return False
    return False


_FONT_FILES = ("/FontFile", "/FontFile2", "/FontFile3")
_TRUETYPE_ENCODINGS = ("/MacRomanEncoding", "/WinAnsiEncoding")


def _simple_font_defect(font: Any, level: str) -> bool:
    """True when an embedded Type1/TrueType font dictionary breaks a PDF/A rule.

    Dictionary-level rules only, each one measured with veraPDF on a real file
    (19005-1 6.3.2, 6.3.4, 6.3.5, 6.3.7; the same rules exist in 19005-2 6.2.11).
    A font program that is itself broken is only visible to a validator.
    """
    subtype = _name(font.get("/Subtype"))
    descriptor = font.get("/FontDescriptor")
    if subtype not in ("/Type1", "/MMType1", "/TrueType") or descriptor is None:
        return False
    programs = [descriptor[key] for key in _FONT_FILES if key in descriptor]
    if not programs:
        return False  # not embedded: reported as unembedded_fonts
    try:
        # Decoded length: an empty program still has a few bytes of Flate framing.
        if any(len(program.read_bytes()) == 0 for program in programs):
            return True
    except pikepdf.PdfError:
        return True  # a font program that cannot be decoded is not embedded
    if any(key not in font for key in ("/FirstChar", "/LastChar", "/Widths")):
        return True
    base = _name(font.get("/BaseFont")) or ""
    if level == "1b" and subtype == "/Type1" and re.match(r"/[A-Z]{6}\+", base) and "/CharSet" not in descriptor:
        return True
    if subtype == "/TrueType":
        encoding = font.get("/Encoding")
        symbolic = bool(int(descriptor.get("/Flags", 0)) & 4)
        if symbolic and encoding is not None:
            return True
        if not symbolic and isinstance(encoding, pikepdf.Dictionary):
            # PDF/A-2 allows some /Differences, but only against the font's
            # cmap, which this dictionary check does not read.
            if "/Differences" in encoding or _name(encoding.get("/BaseEncoding")) not in _TRUETYPE_ENCODINGS:
                return True
        elif not symbolic and _name(encoding) not in _TRUETYPE_ENCODINGS:
            return True
        if "/FontFile2" in descriptor:
            # The cmap subtables veraPDF 1.26 counts (19005-1 6.3.7-3, 19005-2 6.2.11.6-1/-4).
            try:
                program = TTFont(io.BytesIO(descriptor.FontFile2.read_bytes()), lazy=True)
                tables = program["cmap"].tables if "cmap" in program else []
            except (TTLibError, AssertionError, struct.error):
                return False  # not an sfnt: a broken program is only visible to a validator
            count, has_30 = len(tables), any((t.platformID, t.platEncID) == (3, 0) for t in tables)
            if not symbolic:
                return level != "1b" and count <= (1 if has_30 else 0)
            return count != 1 and (level == "1b" or not has_30)
    return False


def _type1_missing_glyphs(font: Any, codes: set[int], programs: dict[tuple[int, int], Any]) -> dict[int, str]:
    """The codes among ``codes`` (with their glyph names) that have no glyph in the embedded Type1 program.

    19005-2 6.2.11.4.1 (veraPDF 6.2.11.4.1-2), measured on a pdfTeX subset that
    shows code 32 while its program has no /space. Codes whose name comes
    from a named base encoding other than StandardEncoding are not checked.
    ``programs`` caches parsed programs: pdfTeX files repeat one program under many font dicts.
    """
    descriptor = font.get("/FontDescriptor")
    if _name(font.get("/Subtype")) != "/Type1" or descriptor is None or "/FontFile" not in descriptor:
        return {}
    key = descriptor.FontFile.objgen
    if key not in programs:
        try:
            programs[key] = psLib.suckfont(descriptor.FontFile.read_bytes())
        except (pikepdf.PdfError, psLib.PSError):
            programs[key] = {}  # unreadable program: not this measured defect; _simple_font_defect covers undecodable streams
    program = programs[key]
    glyphs = program.get("CharStrings")
    if glyphs is None:
        return {}
    encoding = font.get("/Encoding")
    base = _name(encoding.get("/BaseEncoding")) if isinstance(encoding, pikepdf.Dictionary) else _name(encoding)
    if base in ("", "None"):  # no base encoding named: the program's built-in one (PDF 32000 9.6.6.1)
        builtin = program.get("Encoding")
        names = dict(enumerate(StandardEncoding if isinstance(builtin, str) else builtin or []))
    elif base == "/StandardEncoding":
        names = dict(enumerate(StandardEncoding))
    else:
        names = {}  # ponytail: WinAnsi/MacRoman/MacExpert tables not built in; add them if a file needs it
    if isinstance(encoding, pikepdf.Dictionary):
        code = 0
        for item in encoding.get("/Differences") or []:
            if isinstance(item, pikepdf.Name):
                names[code] = str(item)[1:]
                code += 1
            else:
                code = int(item)
    return {code: names[code] for code in codes if code in names and names[code] not in glyphs}


def _type1_space_repairs(pdf: Pdf) -> dict[tuple[int, int], tuple[bytes, list[Any]]]:
    """/FontFile objgen -> (program with /space added, its font dicts), for each Type1
    program lacking the /space its font dicts map code 32 to.

    A program is left out when the edit raises ValueError or its font dicts
    give code 32 different widths: one glyph cannot match both.
    """
    programs: dict[tuple[int, int], Any] = {}
    candidates: dict[tuple[int, int], list[Any]] = {}
    for obj in pdf.objects:
        if isinstance(obj, pikepdf.Dictionary) and _type1_missing_glyphs(obj, {32}, programs) == {32: "space"}:
            candidates.setdefault(obj.FontDescriptor.FontFile.objgen, []).append(obj)
    repairs = {}
    for key, fonts in candidates.items():
        try:
            edited = {type1_program_with_space(font) for font in fonts}  # identical bytes for equal widths
        except ValueError:
            continue
        if len(edited) == 1:
            repairs[key] = (edited.pop(), fonts)
    return repairs


def _truncated_post_table(font: Any) -> bool:
    """True when an embedded TrueType program ends inside its 'post' 2.0 glyph index.

    veraPDF then reports the font as not embedded (19005-1 6.3.4, 19005-2
    6.2.11.4.1), on the fast path and after Ghostscript, which copies the table;
    measured on pdf.js issue7074, where rewriting only the post version made the
    output compliant. A short table length alone, with data after it, passes veraPDF.
    """
    if _name(font.get("/Subtype")) == "/Type0":
        font = (font.get("/DescendantFonts") or [pikepdf.Dictionary()])[0]
    descriptor = font.get("/FontDescriptor")
    if descriptor is None or "/FontFile2" not in descriptor:
        return False
    try:
        data = descriptor.FontFile2.read_bytes()
        tables = SFNTReader(io.BytesIO(data)).tables
    except (pikepdf.PdfError, TTLibError):
        return False  # not an sfnt: the dictionary check and Ghostscript handle it
    post, maxp = tables.get("post"), tables.get("maxp")
    if post is None or maxp is None or post.length < 4 or maxp.length < 6:
        return False
    if data[post.offset:post.offset + 4] != b"\x00\x02\x00\x00":
        return False
    glyphs = int.from_bytes(data[maxp.offset + 4:maxp.offset + 6], "big")
    return post.offset + 34 + 2 * glyphs > len(data)  # 32-byte header, numGlyphs, one index per glyph


def _cmap_maps_outside_codespace(cmap: Any) -> bool:
    """True when an embedded CMap maps a code that none of its codespace ranges contains (PDF 32000 9.7.6.2).

    Which glyph such a code shows is up to the reader. pdf.js issue11768_reduced maps <e0>
    inside the 3-byte range <e08080> <efbfbf>; Ghostscript 10.08 then shows .notdef with a
    width /W does not give (veraPDF 6.3.6-1, 6.2.11.5-1) and the fast path a .notdef (6.2.11.8-1).
    """
    if not isinstance(cmap, pikepdf.Stream):
        return False
    try:
        data = cmap.read_bytes()
    except pikepdf.PdfError:
        return False  # undecodable: not this measured defect

    def codes(operator: bytes) -> list[bytes]:
        found = []
        for chunk in re.findall(rb"begin" + operator + rb"(.*?)end" + operator, data, re.S):
            found += [bytes.fromhex(h.decode()) for h in (re.sub(rb"\s", b"", h) for h in re.findall(rb"<([0-9A-Fa-f\s]*)>", chunk))
                      if len(h) % 2 == 0]
        return found

    spaces = codes(b"codespacerange")
    if not spaces:
        return False  # ranges inherited through usecmap are not read
    ranges = list(zip(spaces[0::2], spaces[1::2]))
    return any(
        not any(len(low) == len(code) and all(a <= c <= b for a, c, b in zip(low, code, high)) for low, high in ranges)
        for code in codes(b"cidchar") + codes(b"cidrange") + codes(b"notdefrange")
    )


def _type0_defect(font: Any, cids: set[int], level: str) -> str | None:
    """Why the fast path cannot keep Type0 *font* that shows *cids* as it is, or None.

    It keeps only an embedded Identity-H font that passes what veraPDF 1.26 checks
    (19005-2 6.2.11, 19005-1 6.3): /Type /Font, a program it reads, a glyph other than .notdef for every CID shown, program and
    dictionary widths within 1 unit, and at 1b no /W array over 8191 elements and no subset
    other than a CIDFontType2 with /CIDToGIDMap /Identity.
    """
    descendants = font.get("/DescendantFonts")
    if _name(font.get("/Encoding")) != "/Identity-H" or not isinstance(descendants, pikepdf.Array) or len(descendants) != 1:
        return "a CMap other than /Identity-H"
    descendant = descendants[0]
    if _name(font.get("/Type")) != "/Font" or _name(descendant.get("/Type")) != "/Font":
        return "no /Type /Font"
    names = (descendant.get("/BaseFont"), (descendant.get("/FontDescriptor") or {}).get("/FontName"))
    # With /CIDToGIDMap /Identity the fast path writes the /CIDSet from the program's glyph count.
    # An absent map is that default (PDF 32000 Table 117); repair_pdfa_objects writes it.
    identity_map = (_name(descendant.get("/Subtype")) == "/CIDFontType2"
                    and _name(descendant.get("/CIDToGIDMap", pikepdf.Name.Identity)) == "/Identity")
    if level == "1b" and not identity_map and any(isinstance(n, pikepdf.Name) and re.match(rb"/[A-Z]{6}\+", n.unparse()) for n in names):
        return "a subset, whose /CIDSet (19005-1 6.3.5) the fast path does not compute"
    try:
        program = cid_widths(descendant, cids)
    except ValueError as exc:
        return str(exc)
    if cids - program.keys():
        return "a CID shown without a glyph"
    entries, widths, i = list(descendant.get("/W") or []), {}, 0
    if level == "1b" and any(isinstance(e, pikepdf.Array) and len(e) > 8191 for e in [descendant.get("/W"), *entries]):
        return "a /W array over 8191 elements"
    try:  # c [w1 w2 ...] or c_first c_last w (PDF 1.7, 9.7.4.3)
        while i < len(entries):
            if isinstance(entries[i + 1], pikepdf.Array):
                widths.update((int(entries[i]) + k, float(w)) for k, w in enumerate(entries[i + 1]))
                i += 2
            else:
                widths.update((cid, float(entries[i + 2])) for cid in cids if int(entries[i]) <= cid <= int(entries[i + 1]))
                i += 3
    except (IndexError, TypeError, ValueError):
        return "a malformed /W"
    default = float(descendant.get("/DW", 1000))
    if any(abs(width - widths.get(cid, default)) > 1 for cid, width in program.items()):
        return "program widths that differ from /W"
    return None


def _scan_resources(resources: Any, state: dict[str, Any], seen: set[tuple[int, int]]) -> None:
    if resources is None:
        return
    try:
        objgen = resources.objgen
        if objgen != (0, 0):
            if objgen in seen:
                return
            seen.add(objgen)
    except Exception:
        pass

    fonts = resources.get("/Font")
    if fonts:
        for font in fonts.values():
            if _simple_font_defect(font, state["level"]):
                state["font_defects"] += 1
            subtype = _name(font.get("/Subtype"))
            base = _name(font.get("/BaseFont"))
            descriptor = font.get("/FontDescriptor")
            embedded = bool(
                descriptor
                and any(k in descriptor for k in ("/FontFile", "/FontFile2", "/FontFile3"))
            )
            if subtype == "/Type0":
                descendants = font.get("/DescendantFonts") or []
                if descendants:
                    descendant = descendants[0]
                    descendant_descriptor = descendant.get("/FontDescriptor")
                    embedded = bool(
                        descendant_descriptor
                        and any(
                            k in descendant_descriptor
                            for k in ("/FontFile", "/FontFile2", "/FontFile3")
                        )
                    )
            state["fonts_total"] += 1
            # Type3 glyph procedures live in the PDF itself: nothing to embed.
            if not embedded and subtype != "/Type3":
                state["fonts_unembedded"] += 1
            if subtype == "/Type0":
                state["type0_fonts"] += 1
            if subtype in ("/Type3", "/CIDFontType0", "/CIDFontType2"):
                state["complex_fonts"] += 1
            state["font_subtypes"][subtype or "unknown"] += 1
            if base:
                state["font_names"].add(base)

    def note_color_space(value: Any) -> None:
        # A bare device name is a resource; a device base/alternate inside an
        # array colour space is reported with the device colour content paints.
        value_name = _name(value)
        if value_name in _DEVICE_COLOR_SPACES:
            state["device_color_spaces"][value_name] += 1
        elif isinstance(value, pikepdf.Array) and value:
            state["color_space_families"][_name(value[0])] += 1
            collect_device_names(value, state["content_device_colors"])
            _collect_missing_colorants(value, state["missing_colorants"])

    color_spaces = resources.get("/ColorSpace")
    if color_spaces:
        for value in color_spaces.values():
            note_color_space(value)

    ext_gstate = resources.get("/ExtGState")
    if ext_gstate:
        for graphic_state in ext_gstate.values():
            try:
                if float(graphic_state.get("/ca", 1)) < 1 or float(graphic_state.get("/CA", 1)) < 1:
                    state["transparency"] = True
                soft_mask = graphic_state.get("/SMask")
                if soft_mask is not None and _name(soft_mask) != "/None":
                    state["transparency"] = True
            except Exception:
                pass
            blend = graphic_state.get("/BM")
            blend_modes = blend if isinstance(blend, pikepdf.Array) else [blend]
            if blend is not None and any(
                _name(mode) not in ("/Normal", "/Compatible") for mode in blend_modes
            ):
                state["transparency"] = True
            # 19005-1 6.2.8 / 19005-2 6.2.5. Identity TR/TR2 are no-ops the
            # backends delete; any other transfer function changes the colours.
            if _name(graphic_state.get("/TR", "/Identity")) != "/Identity" or _name(
                graphic_state.get("/TR2", "/Default")
            ) not in ("/Identity", "/Default"):
                state["transfer_functions"] = True

    shadings = resources.get("/Shading")
    if shadings:
        for shading in shadings.values():
            note_color_space(shading.get("/ColorSpace"))

    patterns = resources.get("/Pattern")
    if patterns:
        for pattern in patterns.values():
            if isinstance(pattern, pikepdf.Stream):  # tiling pattern
                _scan_form(pattern, state, seen)
            elif pattern.get("/Shading") is not None:
                collect_device_names(
                    pattern.Shading.get("/ColorSpace"), state["content_device_colors"]
                )
                _collect_missing_colorants(pattern.Shading.get("/ColorSpace"), state["missing_colorants"])

    xobjects = resources.get("/XObject")
    if xobjects:
        for xobject in xobjects.values():
            subtype = _name(xobject.get("/Subtype"))
            note_color_space(xobject.get("/ColorSpace"))
            if xobject.get("/SMask") is not None:
                state["transparency"] = True
            group = xobject.get("/Group")
            if group and _name(group.get("/S")) == "/Transparency":
                state["transparency"] = True
            if subtype == "/Form":
                _scan_form(xobject, state, seen)


def _scan_form(form: Any, state: dict[str, Any], seen: set[tuple[int, int]]) -> None:
    """Scan a form-like content stream (form XObject, appearance, tiling pattern).

    Streams are always indirect, so their objgen is a reliable cycle key even
    when their /Resources dictionary is direct.
    """
    if form.objgen in seen:
        return
    seen.add(form.objgen)
    _scan_resources(form.get("/Resources"), state, seen)
    _scan_content(form, state, form.get("/Resources"))


def _invalid_names(pdf: Pdf, level: str) -> int:
    """Names over 127 bytes (19005-1 6.1.12, 19005-2 6.1.13) and, from 2b, names that are
    not UTF-8 (19005-2 6.1.8). The fast path copies them; Ghostscript rewrites the file.
    """
    count = 0

    def visit(obj: Any, top: bool = False) -> None:
        nonlocal count
        if isinstance(obj, pikepdf.Name):
            raw = re.sub(rb"#([0-9A-Fa-f]{2})", lambda m: bytes.fromhex(m[1].decode()), obj.unparse())[1:]
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError:
                count += level[0] != "1"
            count += len(raw) > 127
        elif isinstance(obj, (pikepdf.Dictionary, pikepdf.Array)) and (top or not obj.is_indirect):
            if isinstance(obj, pikepdf.Dictionary):
                try:
                    count += sum(len(key.encode()) > 128 for key in obj.keys())
                except UnicodeDecodeError:  # a key that is not UTF-8
                    count += 1
            for value in obj.values() if isinstance(obj, pikepdf.Dictionary) else obj:
                visit(value)

    for obj in pdf.objects:
        visit(obj.stream_dict if isinstance(obj, pikepdf.Stream) else obj, True)
    return count


def analyze_pdf(
    path: str | Path,
    level: str = "1b",
    *,
    password: str | bytes | None = None,
    max_input_bytes: int | None = None,
) -> PreflightReport:
    """Inspect *path* and return a profile-aware, non-mutating report.

    Passwords are consumed only by pikepdf in-process. They are never logged or
    handed to a conversion subprocess.
    """
    policy = get_policy(level)
    source = validate_input_file(path, max_bytes=max_input_bytes)
    report = PreflightReport(level=policy.level)
    state: dict[str, Any] = {
        "fonts_total": 0,
        "fonts_unembedded": 0,
        "type0_fonts": 0,
        "font_defects": 0,
        "level": policy.level,
        "complex_fonts": 0,
        "font_subtypes": Counter(),
        "font_names": set(),
        "device_color_spaces": Counter(),
        "color_space_families": Counter(),
        # Device families painted by content operators, inline images, shading
        # patterns, or nested in array colour spaces.
        "content_device_colors": set(),
        "transparency": False,
        "inline_interpolate": False,
        "transfer_functions": False,
        "missing_colorants": set(),
        "used_fonts": {},  # font key -> (font, codes shown)
        "mixed_low_codes": set(),  # keys of simple fonts with a string mixing codes < 32 and >= 32
    }
    forbidden_actions: set[str] = set()

    with open_pdf(source, password=password) as pdf:
        root = pdf.Root
        encrypted = bool(getattr(pdf, "is_encrypted", False))
        names = root.get("/Names")
        embedded_files = list(_iter_embedded_files(pdf))
        attachments = (
            bool(names and names.get("/EmbeddedFiles")) or bool(root.get("/AF")) or bool(embedded_files)
        )
        attachment_names = sorted({str(spec.get("/UF") or spec.get("/F") or "") for spec in embedded_files} - {""})
        attachments_on_view = "/Collection" in root or any(
            _name(annot.get("/Subtype")) == "/FileAttachment"
            for page in pdf.pages for annot in page.obj.get("/Annots") or []
        )
        # 19005-3 6.8 requires a file name in both /F and /UF; with neither there
        # is no name to copy, and inventing one would misdescribe the file.
        unnamed_files = sum(
            1 for spec in embedded_files if spec.get("/F") is None and spec.get("/UF") is None
        )
        javascript = bool(names and names.get("/JavaScript")) or _has_javascript_action(root)

        open_action = root.get("/OpenAction")
        # A destination array has no /S; pikepdf 10.3.0 raises on Array.get with a name.
        if isinstance(open_action, pikepdf.Dictionary) and _name(open_action.get("/S")) == "/JavaScript":
            javascript = True
        if open_action is not None:
            _forbidden_actions(open_action, forbidden_actions)
        if root.get("/AA") is not None:
            # ISO 19005-1 6.6.2 / 19005-2 6.5.2: no catalog additional-actions.
            forbidden_actions.add("catalog /AA")
        outlines = root.get("/Outlines")
        if isinstance(outlines, pikepdf.Dictionary):
            for item in _iter_outline(outlines.get("/First"), set()):
                _scan_actions(item, forbidden_actions)

        acroform = root.get("/AcroForm")
        signed = False
        if acroform and acroform.get("/Fields"):
            for field in _iter_fields(acroform.get("/Fields")):
                _scan_actions(field, forbidden_actions)
                if field.get("/AA") is not None:
                    forbidden_actions.add("form field /AA")
                if _name(field.get("/FT")) == "/Sig" and field.get("/V") is not None:
                    signed = True
        need_appearances = bool(acroform and acroform.get("/NeedAppearances"))
        hidden_optional_content = policy.level == "1b" and _optional_content_hides(pdf)

        annotations = 0
        hidden_annotations = 0
        missing_appearances = 0
        translucent_annotations = 0
        forbidden_subtypes: set[str] = set()
        permitted_subtypes = _ANNOT_SUBTYPES_1 if policy.level == "1b" else _ANNOT_SUBTYPES_2
        seen: set[tuple[int, int]] = set()
        for page in pdf.pages:
            _scan_resources(page.get("/Resources"), state, seen)
            _scan_content(page, state, page.get("/Resources"))
            group = page.get("/Group")
            if group and _name(group.get("/S")) == "/Transparency":
                state["transparency"] = True
            if _has_javascript_action(page):
                javascript = True
            _scan_actions(page, forbidden_actions)
            if page.get("/AA") is not None and policy.level != "1b":
                # Page additional-actions are permitted by PDF/A-1 only.
                forbidden_actions.add("page /AA")
            annots = page.get("/Annots") or []
            annotations += len(annots)
            for annot in annots:
                if _has_javascript_action(annot):
                    javascript = True
                _scan_actions(annot, forbidden_actions)
                subtype = _name(annot.get("/Subtype")) if "/Subtype" in annot else "(no /Subtype)"
                if subtype == "/Widget" and annot.get("/AA") is not None:
                    forbidden_actions.add("widget /AA")
                if int(annot.get("/F", 0)) & _ANNOT_HIDDEN_FLAGS:
                    hidden_annotations += 1
                if subtype and subtype not in permitted_subtypes:
                    forbidden_subtypes.add(subtype)
                if policy.level == "1b" and float(annot.get("/CA", 1)) < 1:
                    translucent_annotations += 1
                appearance = annot.get("/AP")
                rect = [float(v) for v in annot.get("/Rect") or (0, 0, 0, 0)]
                # veraPDF 6.3.3-1 exempts Popup, Link and zero-size annotations.
                if (
                    policy.level != "1b"
                    and appearance is None
                    and subtype not in ("/Popup", "/Link")
                    and not _draws_nothing(annot)
                    and not (rect[0] == rect[2] and rect[1] == rect[3])
                ):
                    missing_appearances += 1
                if appearance:
                    for value in appearance.values():
                        streams = [value] if isinstance(value, pikepdf.Stream) else (
                            value.values() if isinstance(value, pikepdf.Dictionary) else []
                        )
                        for stream in streams:
                            if isinstance(stream, pikepdf.Stream):
                                _scan_form(stream, state, seen)

        # Neither backend repairs these: Ghostscript copies a truncated post table and,
        # measured with 10.08, drops the rest of a string after a missing glyph.
        # The one exception: a missing /space at code 32, which repair_pdfa_objects adds.
        broken_font_programs: set[str] = set()
        programs: dict[tuple[int, int], Any] = {}
        space_repairs = None
        undefined_code_fonts: set[str] = set()
        identity_cid_fonts: set[str] = set()
        private_use_fonts: set[str] = set()
        for key, (font, codes) in state["used_fonts"].items():
            descriptor = font.get("/FontDescriptor")
            if (_name(font.get("/Subtype")) in ("/Type1", "/TrueType") and _name(font.get("/Encoding")) == "/WinAnsiEncoding"
                    and not (isinstance(descriptor, pikepdf.Dictionary) and any(k in descriptor for k in _FONT_FILES))
                    and any(code < 32 for code in codes)):
                # Ghostscript 10.08 (measured): at part 1 its output fails 6.3.5-2; at part 2+ it draws
                # nothing for these codes and keeps the text, unless one string mixes them with others,
                # where the text is lost. The fast path draws .notdef, which PDF/A rejects.
                if state["level"].startswith("1") or key in state["mixed_low_codes"]:
                    undefined_code_fonts.add(_name(font.get("/BaseFont"))[1:])
                else:
                    state["font_defects"] += 1
            if _name(font.get("/Subtype")) != "/Type0" and isinstance(font.get("/Encoding"), pikepdf.Stream):
                # PDF 32000 Table 111: a name or a dictionary. pdf.js issue14821 points it at a content stream;
                # Ghostscript 10.08 renders and rewrites such a font with different glyphs (measured).
                broken_font_programs.add(f"{_name(font.get('/BaseFont'))[1:]} has a stream, not a name or dictionary, as its /Encoding")
            if _name(font.get("/Subtype")) == "/Type0":
                for descendant in font.get("/DescendantFonts") or []:
                    descriptor = descendant.get("/FontDescriptor") if isinstance(descendant, pikepdf.Dictionary) else None
                    info = descendant.get("/CIDSystemInfo") if isinstance(descendant, pikepdf.Dictionary) else None
                    if (isinstance(info, pikepdf.Dictionary) and str(info.get("/Ordering", "")) == "Identity"
                            and not (isinstance(descriptor, pikepdf.Dictionary) and any(k in descriptor for k in _FONT_FILES))):
                        identity_cid_fonts.add(_name(font.get("/BaseFont"))[1:])
                    # Under a UCS-2/UTF-16 CMap a 2-byte code is a UTF-16 unit: U+E000..U+F8FF is private use,
                    # whose glyph only the font it was agreed with defines (Unicode 3.13).
                    if (any(form in _name(font.get("/Encoding")) for form in ("-UCS2-", "-UTF16-"))
                            and not (isinstance(descriptor, pikepdf.Dictionary) and any(k in descriptor for k in _FONT_FILES))
                            and any(0xE000 <= code <= 0xF8FF for code in codes)):
                        private_use_fonts.add(_name(font.get("/BaseFont"))[1:])
                if _type0_defect(font, codes, state["level"]):
                    state["font_defects"] += 1
                if _cmap_maps_outside_codespace(font.get("/Encoding")):
                    broken_font_programs.add(f"{_name(font.get('/BaseFont'))[1:]} has a CMap that maps codes outside its codespace ranges")
                # PDF 32000 Table 126: a CIDFontType0 program is CFF. Given a Type 1 program, Ghostscript
                # 10.08 writes a substitute font and the text is lost (measured); a CFF program under
                # the /FontFile key it reads correctly (measured), so the bytes decide, not the key.
                for descendant in font.get("/DescendantFonts") or []:
                    descriptor = descendant.get("/FontDescriptor") if isinstance(descendant, pikepdf.Dictionary) else None
                    program = descriptor.get("/FontFile") if isinstance(descriptor, pikepdf.Dictionary) else None
                    if _name(descendant.get("/Subtype")) != "/CIDFontType0" or not isinstance(program, pikepdf.Stream):
                        continue
                    try:
                        head = program.read_bytes()[:2]
                    except pikepdf.PdfError:
                        continue  # undecodable: not this measured defect
                    if head in (b"%!", b"\x80\x01"):  # Type 1, as text or PFB segments
                        broken_font_programs.add(f"{_name(font.get('/BaseFont'))[1:]} is a CIDFontType0 with a Type 1 /FontFile program")
            missing = _type1_missing_glyphs(font, codes, programs)
            if missing == {32: "space"}:
                space_repairs = _type1_space_repairs(pdf) if space_repairs is None else space_repairs
                if font.FontDescriptor.FontFile.objgen in space_repairs:
                    missing = {}
            if missing:
                broken_font_programs.add(f"{_name(font.get('/BaseFont'))[1:]} lacks a glyph the content shows")
            if _truncated_post_table(font):
                broken_font_programs.add(f"{_name(font.get('/BaseFont'))[1:]} has a truncated 'post' table")

        invalid_names = _invalid_names(pdf, policy.level)
        existing_claim: dict[str, str] = {}
        try:
            with pdf.open_metadata() as metadata:
                if metadata.get("pdfaid:part"):
                    existing_claim["part"] = str(metadata.get("pdfaid:part"))
                if metadata.get("pdfaid:conformance"):
                    existing_claim["conformance"] = str(metadata.get("pdfaid:conformance"))
        except Exception:
            pass

        report.features = {
            "encrypted": encrypted,
            "signed": signed,
            "javascript": javascript,
            "attachments": attachments,
            "transparency": bool(state["transparency"]),
            "inline_image_interpolate": bool(state["inline_interpolate"]),
            "annotations": annotations,
            "fonts_total": state["fonts_total"],
            "fonts_unembedded": state["fonts_unembedded"],
            "type0_fonts": state["type0_fonts"],
            "font_defects": state["font_defects"],
            "complex_fonts": state["complex_fonts"],
            "font_subtypes": dict(state["font_subtypes"]),
            "font_names": sorted(state["font_names"]),
            "device_color_spaces": dict(state["device_color_spaces"]),
            "color_space_families": dict(state["color_space_families"]),
            "content_device_colors": sorted(state["content_device_colors"]),
            "forbidden_actions": sorted(forbidden_actions),
            "has_output_intent": bool(root.get("/OutputIntents")),
            "existing_pdfa_claim": existing_claim,
            "input_bytes": source.stat().st_size,
        }

    if encrypted and not policy.allow_encryption:
        report.add("encryption", "PDF/A does not permit encryption.", Severity.ERROR, repairable=True)
    if javascript and not policy.allow_javascript:
        report.add("javascript", "JavaScript/actions must be removed for PDF/A.", Severity.ERROR, repairable=True)
    if forbidden_actions:
        report.add(
            "forbidden_actions",
            f"Actions not permitted by PDF/A-{policy.level}: {', '.join(sorted(forbidden_actions))}.",
            Severity.ERROR,
            repairable=True,
            actions=sorted(forbidden_actions),
        )
    if state["content_device_colors"]:
        families = ", ".join(sorted(state["content_device_colors"]))
        report.add(
            "device_color_content",
            f"Device colour ({families}) is painted directly; where the OutputIntent family "
            "differs, the fast path characterizes it with an ICC default colour space.",
            Severity.INFO,
            repairable=True,
            families=sorted(state["content_device_colors"]),
        )
    if attachments and not policy.allow_embedded_files:
        if attachments_on_view:
            # A portfolio is its attachments and an attachment annotation is drawn
            # on the page: removing either changes what the reader sees.
            report.add(
                "embedded_files",
                f"Embedded files are not permitted by PDF/A-{policy.level}.",
                Severity.ERROR,
                repairable=False,
            )
        else:
            report.add(
                "embedded_files_removed",
                f"Embedded files are not permitted by PDF/A-{policy.level} and are left out of the output"
                f" ({', '.join(attachment_names) or 'unnamed'}); convert to 3b to keep them.",
                Severity.WARNING,
                repairable=True,
                names=attachment_names,
            )
    if unnamed_files and policy.allow_embedded_files:
        report.add(
            "unnamed_embedded_files",
            f"{unnamed_files} embedded file(s) have no file name (/F or /UF), "
            f"which PDF/A-{policy.level} requires.",
            Severity.ERROR,
            repairable=False,
            count=unnamed_files,
        )
    if hidden_annotations:
        report.add(
            "hidden_annotations",
            f"{hidden_annotations} annotation(s) are flagged Hidden or NoView; PDF/A forbids "
            "these flags and clearing them would display what the page hides.",
            Severity.ERROR,
            repairable=False,
            count=hidden_annotations,
        )
    if missing_appearances:
        report.add(
            "missing_appearances",
            f"{missing_appearances} annotation(s) have no appearance stream (/AP), which "
            f"PDF/A-{policy.level} requires; one cannot be generated faithfully.",
            Severity.ERROR,
            repairable=False,
            count=missing_appearances,
        )
    if forbidden_subtypes:
        report.add(
            "forbidden_annotations",
            f"Annotation types not permitted by PDF/A-{policy.level}: "
            f"{', '.join(sorted(forbidden_subtypes))}; removing them would delete content.",
            Severity.ERROR,
            repairable=False,
            subtypes=sorted(forbidden_subtypes),
        )
    if translucent_annotations:
        report.add(
            "annotation_transparency",
            f"{translucent_annotations} annotation(s) have a constant opacity (/CA) below 1, "
            "which PDF/A-1 forbids; making them opaque can cover page content. "
            "PDF/A-2b permits it.",
            Severity.ERROR,
            repairable=False,
            count=translucent_annotations,
        )
    if need_appearances:
        report.add(
            "need_appearances",
            "The form sets /NeedAppearances, which PDF/A forbids; its stored field "
            "appearances may not show the field values, and the full rewrite deletes the form.",
            Severity.ERROR,
            repairable=False,
        )
    if state["transfer_functions"]:
        report.add(
            "transfer_functions",
            f"A graphics state uses a transfer function (/TR or /TR2), which PDF/A-{policy.level} "
            "forbids; removing it changes the rendered colours.",
            Severity.ERROR,
            repairable=False,
        )
    if state["missing_colorants"] and policy.level[0] != "1":
        report.add(
            "missing_colorants",
            f"A DeviceN colour space has spot colorants that its /Colorants does not describe, which "
            f"PDF/A-{policy.level} requires: {', '.join(sorted(state['missing_colorants']))}. Describing them "
            "would mean inventing how each one looks on its own.",
            Severity.ERROR,
            repairable=False,
        )
    if hidden_optional_content:
        report.add(
            "hidden_optional_content",
            "Optional content is hidden in the default view; PDF/A-1 forbids optional "
            "content and removing it would show the hidden layers. PDF/A-2b permits it.",
            Severity.ERROR,
            repairable=False,
        )
    if state["transparency"] and not policy.allow_transparency:
        report.add(
            "transparency",
            "Transparency must be flattened for PDF/A-1.",
            Severity.ERROR,
            repairable=True,
        )
    if signed:
        report.add(
            "digital_signature",
            "Conversion changes the byte stream and can invalidate existing signatures.",
            Severity.ERROR,
            repairable=False,
        )
    if undefined_code_fonts:
        # pdf.js issue18059: the embedded font gives these codes .notdef with a width the
        # dictionary does not have; Ghostscript fails 1b 6.3.5-2 and changes the text at 2b (measured).
        report.add(
            "undefined_codes",
            "Unembedded font(s) show codes below 32, for which WinAnsiEncoding defines no glyph; "
            "an embedded font would draw .notdef there, which PDF/A rejects, and any other glyph would be a guess: "
            f"{', '.join(sorted(undefined_code_fonts))}.",
            Severity.ERROR,
            repairable=False,
            fonts=sorted(undefined_code_fonts),
        )
    if identity_cid_fonts:
        # pdf.js issue5244 and 22 more local files: Ghostscript 10.08 draws them with DroidSansFallback's glyph
        # of the same index and writes its widths, which differed for 310 of the 354 CIDs measured at 2b.
        report.add(
            "unembedded_identity_cid_fonts",
            "Unembedded CIDFont(s) with the Identity character collection: their CIDs index glyphs of a font "
            "program the file does not carry, so any glyph and width embedded for them would be a guess: "
            f"{', '.join(sorted(identity_cid_fonts))}.",
            Severity.ERROR,
            repairable=False,
            fonts=sorted(identity_cid_fonts),
        )
    if private_use_fonts:
        # pdf.js issue19182: Ghostscript 10.08 renders U+E687 in PMingLiU as nothing and embeds a glyph for it.
        report.add(
            "private_use_codes",
            "Unembedded font(s) show Unicode private-use code points, whose glyphs only the original font "
            f"defines, so any glyph embedded for them would be a guess: {', '.join(sorted(private_use_fonts))}.",
            Severity.ERROR,
            repairable=False,
            fonts=sorted(private_use_fonts),
        )
    if state["fonts_unembedded"]:
        report.add(
            "unembedded_fonts",
            f"Found {state['fonts_unembedded']} unembedded font resource(s).",
            Severity.WARNING,
            repairable=True,
            count=state["fonts_unembedded"],
        )
    if state["font_defects"]:
        report.add(
            "font_dictionary",
            f"Found {state['font_defects']} font(s) whose dictionary or program the fast path cannot keep; they need a full rewrite.",
            Severity.WARNING,
            repairable=True,
            count=state["font_defects"],
        )
    if invalid_names:
        report.add(
            "invalid_names",
            f"Found {invalid_names} name(s) over 127 bytes or, from PDF/A-2, not UTF-8; they need a full rewrite.",
            Severity.WARNING,
            repairable=True,
            count=invalid_names,
        )
    if broken_font_programs:
        report.add(
            "broken_font_program",
            f"Embedded font program(s) that PDF/A rejects and neither backend repairs: "
            f"{'; '.join(sorted(broken_font_programs))}.",
            Severity.ERROR,
            repairable=False,
            fonts=sorted(broken_font_programs),
        )
    if state["type0_fonts"]:
        report.add(
            "type0_fonts",
            "Type0/CID fonts require glyph-preserving handling; unsafe dictionary substitution is forbidden.",
            Severity.WARNING,
            repairable=True,
            count=state["type0_fonts"],
        )

    return report
