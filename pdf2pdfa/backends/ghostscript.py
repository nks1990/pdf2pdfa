"""Ghostscript pdfwrite backend for difficult PDF/A repairs.

Ghostscript is an optional external executable. It is deliberately not
bundled with pdf2pdfa; callers are responsible for installing and licensing it
appropriately for their environment.
"""

from __future__ import annotations

from decimal import Decimal
from io import BytesIO
import mmap
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from fontTools.ttLib import TTFont, TTLibError
import pikepdf

from .._process import run_bounded
from ..fonts import sfnt_fixed_table_lengths
from ..icc import DEFAULT_ICC_PROFILE, read_icc_profile
from ..preflight import _forbidden_actions, _inherited, _iter_embedded_files, _iter_outline
from .base import BackendResult, BackendUnavailableError, ConversionBackendError
from .pikepdf_backend import _repair_embedded_files, repair_pdfa_objects


def _repair_font_tables(pdf: pikepdf.Pdf) -> None:
    """Repair the table directory of embedded TrueType programs for Ghostscript.

    cairo 1.16 subsets (measured: RFC 9110, RFC 9000) carry zero-length 'name',
    'OS/2', 'cvt ', 'fpgm' and 'prep' tables. With them Ghostscript 10.08 stops
    with /invalidfont when an annotation is drawn on a page using the font
    (caused by 'name'), and an empty 'OS/2' makes it write the font unembedded
    ("licensing restrictions"). A zero-length table holds no data at all, so
    dropping it changes no glyph, metric or name. Fixed-size tables declared
    longer than their format get their exact length (sfnt_fixed_table_lengths).
    """
    for descriptor in pdf.objects:
        program = descriptor.get("/FontFile2") if isinstance(descriptor, pikepdf.Dictionary) else None
        if not isinstance(program, pikepdf.Stream):
            continue
        data = program.read_bytes()
        if data[:4] not in (b"\x00\x01\x00\x00", b"true"):
            continue  # not a single TrueType program; Ghostscript judges it
        if sfnt_fixed_table_lengths(data) != data:
            data = sfnt_fixed_table_lengths(data)
            program.write(data)
            program["/Length1"] = len(data)
        try:
            font = TTFont(BytesIO(data))
        except TTLibError:
            continue  # unreadable table directory: left as is, Ghostscript stops on font errors
        empty = [tag for tag, entry in font.reader.tables.items() if not entry.length]
        if not empty:
            continue
        for tag in empty:
            del font[tag]
        repaired = BytesIO()
        font.save(repaired)
        program.write(repaired.getvalue())
        program["/Length1"] = len(repaired.getvalue())


def _strip_forbidden_actions(source: Path, target: Path, level: str) -> None:
    """Write *source* to *target* without the actions PDF/A forbids.

    Ghostscript 10.08 pdfwrite copies annotation /A and /AA actions verbatim
    (JavaScript, Named Print, Hide, ResetForm, ImportData, ...), so its PDF/A
    output failed veraPDF 6.6.1 / 6.5.1. An action entry is removed whole when
    its /Next chain holds any forbidden action, the same test preflight uses.
    """

    def forbidden(action) -> bool:
        found: set[str] = set()
        _forbidden_actions(action, found)
        return bool(found)

    with pikepdf.open(source) as pdf:
        holders = [obj for obj in pdf.objects if isinstance(obj, pikepdf.Dictionary)]
        for page in pdf.pages:  # direct annotation dictionaries are not in pdf.objects
            holders.extend(a for a in page.obj.get("/Annots", []) if a.objgen == (0, 0))
        for obj in holders:
            for key in ("/A", "/OpenAction"):
                if key in obj and forbidden(obj[key]):
                    del obj[key]
            aa = obj.get("/AA")
            if isinstance(aa, pikepdf.Dictionary):
                for trigger in list(aa.keys()):
                    if forbidden(aa[trigger]):
                        del aa[trigger]
        # Catalog /AA is forbidden by every part; page /AA from PDF/A-2 on.
        if "/AA" in pdf.Root:
            del pdf.Root["/AA"]
        if level[0] != "1":
            for page in pdf.pages:
                if "/AA" in page.obj:
                    del page.obj["/AA"]
        names = pdf.Root.get("/Names")
        if names is not None and "/JavaScript" in names:
            del names["/JavaScript"]
        # Ghostscript 10.08 writes a bookmark's /A as an empty object or a reference
        # to an unrelated one when it is an indirect object (veraPDF 6.1.8-1 /
        # 6.5.1-1, measured with /GoToR); a direct dictionary is copied intact.
        outlines = pdf.Root.get("/Outlines")
        for item in _iter_outline(outlines.get("/First"), set()) if outlines is not None else ():
            action = item.get("/A")
            if isinstance(action, pikepdf.Dictionary) and action.is_indirect:
                item["/A"] = pikepdf.Dictionary(dict(action.items()))
        # pdfwrite copies annotation flags, OC configurations and file
        # specifications verbatim, so they need the fast path's repairs too.
        repair_pdfa_objects(pdf, level)
        _repair_font_tables(pdf)
        pdf.save(target)


def _separations(pdf: pikepdf.Pdf) -> list[pikepdf.Array]:
    """Every Separation colour space array in *pdf* whose alternate is not DeviceRGB."""
    found = []

    def walk(obj) -> None:
        if isinstance(obj, pikepdf.Array):
            if len(obj) == 4 and obj[0] == pikepdf.Name.Separation and obj[2] != pikepdf.Name.DeviceRGB:
                found.append(obj)
                return
            children = list(obj)
        elif isinstance(obj, (pikepdf.Dictionary, pikepdf.Stream)):
            children = list(obj.values())
        else:
            return
        for child in children:
            # Indirect objects are visited from pdf.objects; numbers arrive as Python ints.
            if isinstance(child, pikepdf.Object) and not child.is_indirect:
                walk(child)

    for obj in pdf.objects:
        walk(obj)
    return found


def _repair_output_embedded_files(path: Path) -> None:
    """Redo the 19005-3 6.8 repair on Ghostscript's own output.

    Ghostscript 10.08 writes an embedded file's MIME /Subtype text/plain as
    /text#232?plain (measured with both #2f and #2F input escapes), failing
    veraPDF 6.8-1, and leaves a FileAttachment annotation's file out of /AF.
    """
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        if next(_iter_embedded_files(pdf), None) is None:
            return
        _repair_embedded_files(pdf)
        pdf.save(path)


def _repair_output_cmap_system_info(path: Path) -> None:
    """Give each embedded CMap the CIDSystemInfo of its CIDFont (19005-1 6.3.3.1, 19005-2 6.2.11.3.1).

    Ghostscript 10.08 writes an embedded CMap's /CIDSystemInfo with empty Registry and
    Ordering when the input CMap program defines it as a dictionary literal or reference
    (measured), and relabels a name-keyed CFF CIDFont Adobe-Identity while keeping its
    CMap's original collection. The entry only labels the collection; no glyph changes.
    """
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        changed = False
        for obj in pdf.objects:
            if not isinstance(obj, pikepdf.Dictionary) or obj.get("/Subtype") != pikepdf.Name.Type0:
                continue
            cmap, descendants = obj.get("/Encoding"), obj.get("/DescendantFonts")
            if not isinstance(cmap, pikepdf.Stream) or not isinstance(descendants, pikepdf.Array) or not descendants:
                continue
            font_info, cmap_info = descendants[0].get("/CIDSystemInfo"), cmap.get("/CIDSystemInfo")
            if not isinstance(font_info, pikepdf.Dictionary):
                continue
            if isinstance(cmap_info, pikepdf.Dictionary) and all(
                str(cmap_info.get(key, "")) == str(font_info.get(key, "")) for key in ("/Registry", "/Ordering")
            ) and int(cmap_info.get("/Supplement", -1)) >= int(font_info.get("/Supplement", 0)):
                continue
            cmap["/CIDSystemInfo"] = pikepdf.Dictionary(dict(font_info.items()))
            changed = True
        if changed:
            pdf.save(path)


def _content(page) -> bytes:
    contents = page.obj.get("/Contents")
    if contents is None:
        return b""
    parts = contents if isinstance(contents, pikepdf.Array) else [contents]
    return b" ".join(part.read_bytes() for part in parts)


_ONE_IMAGE = re.compile(rb"\s*q [-\d. ]+ cm\s+q [-\d. ]+ cm\s+/\S+ Do\s+Q\s+Q\s*")
_DRAWING = {"Tj", "TJ", "'", '"', "f", "F", "f*", "B", "B*", "b", "b*", "S", "s", "sh"}


def _draws_text_or_paths(content, resources, seen: set) -> bool:
    """True when a page or form paints anything other than images."""
    xobjects = resources.get("/XObject") if resources is not None else None
    for operands, operator in pikepdf.parse_content_stream(content):
        if str(operator) in _DRAWING:
            return True
        if str(operator) == "Do" and xobjects is not None:
            form = xobjects.get(operands[0])
            if (
                form is not None
                and form.get("/Subtype") == pikepdf.Name.Form
                and form.objgen not in seen
            ):
                seen.add(form.objgen)
                if _draws_text_or_paths(form, form.get("/Resources"), seen):
                    return True
    return False


def _rasterized_pages(source: Path, output: Path) -> list[int]:
    """Pages (1-based) that Ghostscript replaced by one picture of the page.

    PDF/A-1 forbids transparency. Ghostscript 10.08 writes a page that uses it
    as a single 720 dpi image (measured: content "q .1 0 0 .1 0 0 cm q W 0 0
    -H 0 H cm /R Do Q Q"), so its text can no longer be selected or searched.
    """
    with pikepdf.open(source) as before, pikepdf.open(output) as after:
        return [
            number
            for number, (old, new) in enumerate(zip(before.pages, after.pages), 1)
            if _ONE_IMAGE.fullmatch(_content(new))
            and _draws_text_or_paths(old, _inherited(old.obj, "/Resources"), set())
        ]


def _pages_over_number_limit(output: Path) -> list[int]:
    """1-based pages whose content holds a number beyond the PDF/A-1 limit of 32767.

    19005-1 6.1.12 (veraPDF 6.1.12-2). Measured: Ghostscript 10.08 rewrote a line
    of the USCIS I-9 with x = 64441.
    """
    with pikepdf.open(output) as pdf:
        return [
            number
            for number, page in enumerate(pdf.pages, 1)
            # ponytail: form XObjects are not scanned; pdfwrite inlined them in every measured output
            if any(
                abs(operand) > 32767
                for operands, _ in pikepdf.parse_content_stream(page)
                for operand in operands
                if isinstance(operand, (int, Decimal))
            )
        ]


def _declares_pdfa(path: Path) -> bool:
    """True when the file carries the PDF/A identification in plain XMP.

    With -dPDFACompatibilityPolicy=1 Ghostscript exits 0 after "reverting to
    normal PDF output" (measured: a Separation ink name that is not UTF-8, a
    CID font it had to substitute) and writes XMP without pdfaid. PDF/A
    forbids a filter on the metadata stream, so the marker is visible as bytes.
    """
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
        return data.find(b"pdfaid:part") != -1


def _ps_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _ps_ascii_text(value: str) -> str:
    """Literal string body for a display label: non-printable-ASCII becomes '_'."""
    return _ps_escape(re.sub(r"[^\x20-\x7e]", "_", value))


def _ps_hex_path(path: Path) -> str:
    # A hex string keeps PDFA_def.ps pure ASCII and hands Ghostscript exactly the
    # UTF-8 bytes of the path, the same encoding it uses for argv file names.
    return "<" + str(path).encode("utf-8").hex() + ">"


class GhostscriptBackend:
    name = "ghostscript"

    def __init__(self, executable: str | None = None, timeout: int = 300) -> None:
        self.executable = executable or self._discover()
        self.timeout = timeout

    @staticmethod
    def _discover() -> str | None:
        for candidate in ("gs", "gswin64c", "gswin32c"):
            resolved = shutil.which(candidate)
            if resolved:
                return resolved
        return None

    def available(self) -> bool:
        return bool(
            self.executable
            and (shutil.which(self.executable) or Path(self.executable).is_file())
        )

    @staticmethod
    def _definition(profile_path: Path, components: int, identifier: str) -> str:
        profile = _ps_hex_path(profile_path.resolve())
        ident = _ps_ascii_text(identifier)
        return f"""%!
% Generated by pdf2pdfa. Based on Ghostscript's documented PDFA_def.ps pattern.
/ICCProfile {profile} def
[/_objdef {{icc_PDFA}} /type /stream /OBJ pdfmark
[{{icc_PDFA}} << /N {components} >> /PUT pdfmark
[{{icc_PDFA}} ICCProfile (r) file /PUT pdfmark
[/_objdef {{OutputIntent_PDFA}} /type /dict /OBJ pdfmark
[{{OutputIntent_PDFA}} <<
  /Type /OutputIntent
  /S /GTS_PDFA1
  /DestOutputProfile {{icc_PDFA}}
  /RegistryName (http://www.color.org)
  /OutputConditionIdentifier ({ident})
  /Info ({ident})
>> /PUT pdfmark
[{{Catalog}} <</OutputIntents [ {{OutputIntent_PDFA}} ]>> /PUT pdfmark
"""

    def _sample_separations(self, pdf_path: Path, tempdir: Path) -> None:
        """Give each Separation a DeviceRGB alternate sampled by Ghostscript at 256 tints.

        With ColorConversionStrategy=RGB, pdfwrite 10.08 replaces a non-RGB alternate by a
        linear function between the converted colours of tint 0 and tint 1 (VectorDevices.rst;
        measured with Type 0, 2 and 4 tint transforms): a /Black over DeviceCMYK ramp came out
        up to 9/255 darker in the mid-tones. A DeviceRGB alternate with a sampled function is
        copied unchanged, so the samples come from Ghostscript rendering each tint itself.
        """
        with pikepdf.open(pdf_path, allow_overwriting_input=True) as pdf:
            spaces = _separations(pdf)
            if not spaces:
                return
            distinct = list({bytes(space.unparse(resolved=True)): space for space in spaces}.values())
            # copy_foreign needs an indirect object; save() drops it as unreferenced.
            holder = pdf.make_indirect(pikepdf.Array(distinct))
            probe = pikepdf.new()
            copied = probe.copy_foreign(holder)
            # Row r, column t: a 2x2 pt square of space r at tint t/255; read at 72 dpi.
            content = "\n".join(
                f"/C{row} cs {tint / 255:.6f} scn {2 * tint} {2 * row} 2 2 re f"
                for row in range(len(distinct))
                for tint in range(256)
            )
            probe.pages.append(pikepdf.Page(pikepdf.Dictionary(
                Type=pikepdf.Name.Page,
                MediaBox=[0, 0, 512, 2 * len(distinct)],
                Contents=probe.make_stream(content.encode()),
                Resources=pikepdf.Dictionary(
                    ColorSpace=pikepdf.Dictionary({f"/C{row}": copied[row] for row in range(len(distinct))})
                ),
            )))
            probe_path, raster = tempdir / "separations.pdf", tempdir / "separations.ppm"
            probe.save(probe_path)
            cmd = [
                str(self.executable), "-dSAFER", "-dBATCH", "-dNOPAUSE", "-dQUIET", "-dPDFSTOPONERROR",
                "-sDEVICE=ppmraw", "-r72", f"-sOutputFile={raster}", str(probe_path),
            ]
            try:
                completed = run_bounded(cmd, self.timeout)
            except subprocess.TimeoutExpired as exc:
                raise ConversionBackendError(f"Ghostscript timed out after {self.timeout}s") from exc
            if completed.returncode != 0 or not raster.is_file():
                raise ConversionBackendError(
                    f"Ghostscript could not render the Separation colours (exit {completed.returncode}): "
                    f"{(completed.stdout + completed.stderr).strip()[-2000:]}"
                )
            data = raster.read_bytes()
            header = re.match(rb"P6\s+(?:#[^\n]*\n\s*)*(\d+)\s+(\d+)\s+255\s", data)  # gs writes a comment line
            if header is None or int(header[1]) != 512:
                raise ConversionBackendError("Unexpected Ghostscript raster for the Separation colours")
            pixels, height = data[header.end():], int(header[2])

            def rgb(row: int, tint: int) -> bytes:
                y = height - 1 - (2 * row + 1)  # PDF y grows upwards, raster rows downwards
                offset = 3 * (y * 512 + 2 * tint + 1)
                return pixels[offset:offset + 3]

            functions = {
                key: pdf.make_stream(
                    b"".join(rgb(row, tint) for tint in range(256)),
                    FunctionType=0, Domain=[0, 1], Range=[0, 1, 0, 1, 0, 1], Size=[256], BitsPerSample=8,
                )
                for row, key in enumerate(bytes(s.unparse(resolved=True)) for s in distinct)
            }
            for space in spaces:
                function = functions[bytes(space.unparse(resolved=True))]
                space[2], space[3] = pikepdf.Name.DeviceRGB, function
            pdf.save(pdf_path)

    def convert(
        self,
        input_path: str | Path,
        output_path: str | Path,
        *,
        level: str,
        icc_profile: str | Path | None = None,
        font_path: str | Path | None = None,
    ) -> BackendResult:
        del font_path  # Ghostscript performs its own font resolution/embedding.
        if not self.available():
            raise BackendUnavailableError(
                "Ghostscript is required for the full-rewrite fallback but no gs/gswin*c executable was found"
            )

        input_path = Path(input_path).resolve()
        output_path = Path(output_path).resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        source_profile = Path(str(icc_profile or DEFAULT_ICC_PROFILE))
        # The orchestrator has already required an OutputIntent-class profile.
        profile = read_icc_profile(source_profile)
        if profile.components not in (3, 4):
            raise ConversionBackendError(
                "Ghostscript PDF/A fallback currently requires an RGB or CMYK OutputIntent profile"
            )
        if profile.components == 4 and not profile.tags.intersection(
            {"B2A0", "B2A1", "B2A2"}
        ):
            raise ConversionBackendError(
                "A CMYK Ghostscript OutputIntent must provide a B2A transform for conversion into the target CMYK space"
            )

        color_strategy = "RGB" if profile.components == 3 else "CMYK"
        part = level[0]
        compatibility = "1.4" if part == "1" else "1.7"

        with tempfile.TemporaryDirectory(prefix="pdf2pdfa-gs-") as tempdir_name:
            # resolve(): on macOS the temp dir is a symlink (/var -> /private/var)
            # and -dSAFER matches --permit-file-read against the real path.
            tempdir = Path(tempdir_name).resolve()
            materialized_icc = tempdir / "output-intent.icc"
            materialized_icc.write_bytes(profile.data)
            definition = tempdir / "PDFA_def.ps"
            definition.write_text(
                self._definition(
                    materialized_icc,
                    profile.components,
                    source_profile.stem,
                ),
                encoding="ascii",
            )
            sanitized = tempdir / "input.pdf"
            try:
                _strip_forbidden_actions(input_path, sanitized, level)
                if color_strategy == "RGB":
                    # ponytail: CMYK strategy keeps pdfwrite's linear alternate; it would need a CMYK probe device
                    self._sample_separations(sanitized, tempdir)
            except pikepdf.PdfError as exc:
                raise ConversionBackendError(
                    f"Could not prepare {input_path} for Ghostscript: {exc}"
                ) from exc

            # Write straight to output_path: moving a file out of the system temp
            # dir fails across volumes (WinError 17 / EXDEV). The orchestrator
            # already passes a private temp path next to the final output.
            cmd = [
                str(self.executable),
                f"-dPDFA={part}",
                "-dBATCH",
                "-dNOPAUSE",
                "-dSAFER",
                "-dPDFACompatibilityPolicy=1",
                # Without this Ghostscript ignores an error inside a page and writes the
                # page without the content it could not process (measured: /invalidfont
                # on a cairo TrueType font, four blank pages, veraPDF compliant).
                "-dPDFSTOPONERROR",
                "-sDEVICE=pdfwrite",
                f"-dCompatibilityLevel={compatibility}",
                f"-sColorConversionStrategy={color_strategy}",
                "-dEmbedAllFonts=true",
                "-dSubsetFonts=true",
                "-dCompressFonts=true",
                "-dDetectDuplicateImages=true",
                "-dPreserveAnnots=true",
                # Keep each page's orientation: by default pdfwrite adds /Rotate 90
                # to pages whose text mostly runs sideways.
                "-dAutoRotatePages=/None",
                # Keep lossless images lossless: by default pdfwrite re-encodes
                # photo-like Flate images as JPEG, with visible artefacts.
                "-dAutoFilterColorImages=false",
                "-dColorImageFilter=/FlateEncode",
                "-dAutoFilterGrayImages=false",
                "-dGrayImageFilter=/FlateEncode",
                f"--permit-file-read={materialized_icc}",
                f"-sOutputFile={output_path}",
                str(definition),
                str(sanitized),
            ]
            try:
                completed = run_bounded(cmd, self.timeout)
            except subprocess.TimeoutExpired as exc:
                raise ConversionBackendError(
                    f"Ghostscript timed out after {self.timeout}s"
                ) from exc
            except OSError as exc:
                raise BackendUnavailableError(
                    f"Could not execute Ghostscript: {exc}"
                ) from exc

            if (
                completed.returncode != 0
                or not output_path.is_file()
                or output_path.stat().st_size == 0
            ):
                # Ghostscript reports the PostScript error on stdout, the summary on stderr.
                diagnostic = (completed.stdout.strip() + "\n" + completed.stderr.strip()).strip()
                raise ConversionBackendError(
                    f"Ghostscript PDF/A conversion failed (exit {completed.returncode}): {diagnostic[-4000:]}"
                )
            if not _declares_pdfa(output_path):
                output_path.unlink()
                raise ConversionBackendError(
                    f"Ghostscript could not keep the file PDF/A-{level} and wrote an ordinary PDF: "
                    f"{completed.stderr.strip()[-2000:]}"
                )
            try:
                _repair_output_cmap_system_info(output_path)
            except pikepdf.PdfError as exc:
                raise ConversionBackendError(f"Could not repair CMaps in Ghostscript output: {exc}") from exc
            if part == "1":
                try:
                    rasterized = _rasterized_pages(sanitized, output_path)
                    over_limit = _pages_over_number_limit(output_path)
                except pikepdf.PdfError as exc:
                    output_path.unlink()
                    raise ConversionBackendError(
                        f"Could not check the Ghostscript output against PDF/A-1 limits: {exc}"
                    ) from exc
                if rasterized:
                    output_path.unlink()
                    shown = ", ".join(map(str, rasterized[:10])) + (", ..." if len(rasterized) > 10 else "")
                    raise ConversionBackendError(
                        f"PDF/A-1 forbids transparency and the only way to keep {len(rasterized)} "
                        f"page(s) ({shown}) is to turn them into images; convert to 2b, "
                        "which allows transparency and keeps the text."
                    )
                if over_limit:
                    output_path.unlink()
                    raise ConversionBackendError(
                        "PDF/A-1 limits numbers to 32767 and Ghostscript wrote a larger coordinate on "
                        f"page(s) {', '.join(map(str, over_limit[:10]))}; convert to 2b, which has no such limit."
                    )
            if part == "3":
                try:
                    _repair_output_embedded_files(output_path)
                except pikepdf.PdfError as exc:
                    raise ConversionBackendError(
                        f"Could not repair embedded files in Ghostscript output: {exc}"
                    ) from exc

            return BackendResult(
                backend=self.name,
                output_path=output_path,
                stdout=completed.stdout,
                stderr=completed.stderr,
            )
