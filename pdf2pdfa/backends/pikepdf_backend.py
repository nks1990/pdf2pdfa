"""Conservative object-level PDF/A normalization backend."""

from __future__ import annotations

import datetime as dt
import logging
import mimetypes
from pathlib import Path
import re

import pikepdf
from pikepdf import Array, Dictionary, Name, ObjectStreamMode, Pdf, String
from pikepdf.models.metadata import decode_pdf_date

from ..colorspace import normalize_resource_color_spaces
from ..fonts import embed_missing_fonts
from ..icc import DEFAULT_ICC_PROFILE, embed_icc_profile
from ..preflight import _draws_nothing, _inherited, _iter_embedded_files, _optional_content_hides
from .base import BackendResult, ConversionBackendError

logger = logging.getLogger(__name__)

# Built-in table only: the module-level guess also reads the Windows registry,
# which would make the stamped MIME type depend on the machine.
_MIME_TYPES = mimetypes.MimeTypes()
_MIME_PATTERN = re.compile(r"[-\w+.]+/[-\w+.]+")  # veraPDF 6.8-1
# XMP namespaces veraPDF 1.26 treats as predefined (19005-1 6.7.2.2, 19005-2 6.6.2.3);
# aux, crs and xmpDM measured as accepted at 2b but not at 1b.
_XMP_PREDEFINED_1 = frozenset({
    "http://purl.org/dc/elements/1.1/",
    "http://ns.adobe.com/xap/1.0/",
    "http://ns.adobe.com/xap/1.0/rights/",
    "http://ns.adobe.com/xap/1.0/mm/",
    "http://ns.adobe.com/xap/1.0/bj/",
    "http://ns.adobe.com/xap/1.0/t/pg/",
    "http://ns.adobe.com/pdf/1.3/",
    "http://ns.adobe.com/photoshop/1.0/",
    "http://ns.adobe.com/tiff/1.0/",
    "http://ns.adobe.com/exif/1.0/",
    "http://www.aiim.org/pdfa/ns/id/",
    "http://www.aiim.org/pdfa/ns/extension/",
})
_XMP_PREDEFINED_2 = _XMP_PREDEFINED_1 | {
    "http://ns.adobe.com/exif/1.0/aux/",
    "http://ns.adobe.com/camera-raw-settings/1.0/",
    "http://ns.adobe.com/xmp/1.0/DynamicMedia/",
}
# 19005-1 6.7.8 fixes the extension-schema prefixes, so a textual match is exact.
_DECLARED_NAMESPACE = re.compile(rb'pdfaSchema:namespaceURI(?:>|=")([^<"]+)')


def _repair_annotation_flags(pdf: Pdf, level: str) -> None:
    """Set Print and clear Invisible (and ToggleNoView from PDF/A-2 on).

    19005-1 6.5.3 / 19005-2 6.3.2. Print does not change the screen view;
    Invisible only affects non-standard annotation types and ToggleNoView only
    an interaction. Hidden/NoView are refused by preflight instead.
    """
    forbidden = 1 if level[0] == "1" else 1 | 256
    for page in pdf.pages:
        for annot in page.obj.get("/Annots") or []:
            # PDF/A-2/3 exempt Popup from the /F requirement (6.3.2-1).
            if "/F" not in annot and level[0] != "1" and annot.get("/Subtype") == Name.Popup:
                continue
            annot["/F"] = (int(annot.get("/F", 0)) | 4) & ~forbidden


def _repair_optional_content(pdf: Pdf) -> None:
    """19005-2 6.9: every configuration named uniquely, no /AS, all OCGs in /Order."""
    properties = pdf.Root.get("/OCProperties")
    if properties is None:
        return
    has_default = properties.get("/D") is not None
    configs = ([properties.D] if has_default else []) + list(properties.get("/Configs") or [])
    names = [str(config.get("/Name", "")) for config in configs]
    taken = set(names)
    kept: set[str] = set()
    for index, (config, name) in enumerate(zip(configs, names)):
        if name and name not in kept:
            kept.add(name)
        else:
            base = name or ("Default" if index == 0 and has_default else "Configuration")
            candidate, n = base, 2
            while candidate in taken:
                candidate, n = f"{base} ({n})", n + 1
            config["/Name"] = String(candidate)
            taken.add(candidate)
            kept.add(candidate)
        if "/AS" in config:
            del config["/AS"]  # event-driven state changes; the default ON/OFF state stays
        order = config.get("/Order")
        if order is None:
            config["/Order"] = order = Array()
        listed: set[tuple[int, int]] = set()
        pending = list(order)
        while pending:
            item = pending.pop()
            if isinstance(item, Array):
                pending.extend(item)
            elif isinstance(item, Dictionary):
                listed.add(item.objgen)
        for ocg in properties.get("/OCGs") or []:
            if ocg.objgen not in listed:
                order.append(ocg)


def _repair_embedded_files(pdf: Pdf) -> None:
    """19005-3 6.8: /F and /UF, /AFRelationship, a MIME /Subtype, listed in an /AF array."""
    # An /AF entry must reference the same specification object (veraPDF 6.8-4).
    names = pdf.Root.get("/Names")
    if names is not None and names.get("/EmbeddedFiles") is not None:
        tree = pikepdf.NameTree(names.EmbeddedFiles)
        for key, spec in list(tree.items()):
            if isinstance(spec, Dictionary) and spec.objgen == (0, 0):
                tree[key] = pdf.make_indirect(spec)
    for page in pdf.pages:
        for annot in page.obj.get("/Annots") or []:
            spec = annot.get("/FS")
            if isinstance(spec, Dictionary) and spec.objgen == (0, 0):
                annot["/FS"] = pdf.make_indirect(spec)
    associated = {spec.objgen for spec in pdf.Root.get("/AF") or []}
    for page in pdf.pages:
        associated.update(spec.objgen for spec in page.obj.get("/AF") or [])
    for spec in _iter_embedded_files(pdf):
        # Preflight refuses a specification with neither name.
        if spec.get("/UF") is None:
            spec["/UF"] = spec.F
        if spec.get("/F") is None:
            spec["/F"] = spec.UF
        if spec.get("/AFRelationship") is None:
            spec["/AFRelationship"] = Name.Unspecified  # the input states no relationship
        for stream in spec.EF.values():
            subtype = stream.get("/Subtype")
            if subtype is None or not _MIME_PATTERN.fullmatch(str(subtype)[1:]):
                # 19005-3 6.8 prescribes application/octet-stream for an unknown
                # type; a compressed name (x.tar.gz) does not give the bytes' type.
                guessed, encoding = _MIME_TYPES.guess_type(str(spec.UF), strict=False)
                mime = guessed if guessed and encoding is None else "application/octet-stream"
                stream["/Subtype"] = Name("/" + mime)
        if spec.objgen not in associated:
            if "/AF" not in pdf.Root:
                pdf.Root["/AF"] = Array()
            pdf.Root.AF.append(spec)
            associated.add(spec.objgen)


def _repair_appearances(pdf: Pdf, level: str) -> None:
    """19005-1 6.5.3 / 19005-2 6.3.3: /AP holds only /N, a button's /N a state dictionary.

    Each /N stream also gets the /Subtype /Form a form XObject requires.
    """
    for page in pdf.pages:
        for annot in page.obj.get("/Annots") or []:
            if level[0] != "1" and _draws_nothing(annot):
                rect = [float(v) for v in annot.get("/Rect") or (0, 0, 0, 0)]
                blank = pdf.make_stream(b"")
                blank["/Type"], blank["/Subtype"] = Name.XObject, Name.Form
                blank["/BBox"] = Array([0, 0, abs(rect[2] - rect[0]), abs(rect[3] - rect[1])])
                annot["/AP"] = Dictionary(N=blank)
            appearance = annot.get("/AP")
            if not isinstance(appearance, Dictionary):
                continue
            for key in ("/D", "/R"):  # down/rollover: shown only while the pointer acts
                if key in appearance:
                    del appearance[key]
            normal = appearance.get("/N")
            states = [normal] if isinstance(normal, pikepdf.Stream) else (
                normal.values() if isinstance(normal, Dictionary) else ()
            )
            for stream in states:
                # An appearance is a form XObject (ISO 32000-1 12.5.5), which requires
                # /Subtype; Ghostscript 10.08 stops with /undefined without it (USCIS I-9).
                if isinstance(stream, pikepdf.Stream) and "/Subtype" not in stream:
                    stream["/Subtype"] = Name.Form
            if isinstance(normal, pikepdf.Stream) and _inherited(annot, "/FT") == Name.Btn:
                # One state showing the same stream: the page looks the same.
                state = annot.get("/AS") or _inherited(annot, "/V")
                state = state if isinstance(state, Name) else Name.Off
                appearance["/N"] = Dictionary({str(state): normal})
                annot["/AS"] = state


def _repair_resources(pdf: Pdf, level: str) -> None:
    """Interpolate false, no image /Alternates (19005-1 6.2.4, 19005-2 6.2.8); drop no-op TR/TR2 and, 2b+, /HTP.

    Preflight refuses transfer functions that are not Identity.
    """
    for obj in pdf.objects:
        if isinstance(obj, pikepdf.Stream) and obj.get("/Subtype") == Name.Image:
            if obj.get("/Interpolate"):
                obj["/Interpolate"] = False  # a rendering hint; the samples are unchanged
            if "/Alternates" in obj:
                # 19005-1 6.2.4 / 19005-2 6.2.8 forbid the key (veraPDF 6.2.4-1, 6.2.8-1); the base image is the
                # one displayed, and Ghostscript's rewrite drops the alternates too.
                logger.warning("Dropping /Alternates of image %s: PDF/A forbids alternate images", obj.objgen)
                del obj["/Alternates"]
        if not isinstance(obj, (Dictionary, pikepdf.Stream)):
            continue
        resources = obj.get("/Resources")
        states = resources.get("/ExtGState") if isinstance(resources, Dictionary) else None
        for state in states.values() if isinstance(states, Dictionary) else ():
            if not isinstance(state, Dictionary):
                continue
            if state.get("/TR") == Name.Identity:
                del state["/TR"]
            if state.get("/TR2") == Name.Identity:
                del state["/TR2"]
            if level[0] != "1" and "/HTP" in state:
                del state["/HTP"]


def _content_key(obj) -> bytes:
    if isinstance(obj, pikepdf.Stream):
        return obj.read_raw_bytes() + obj.stream_dict.unparse(resolved=True)
    return obj.unparse(resolved=True)


def _separations(value, depth: int = 0):
    """Separation arrays in a colour space value, including an Indexed base."""
    if isinstance(value, Array) and depth < 4:
        if len(value) == 4 and value[0] == Name.Separation:
            yield value
        for item in value:
            yield from _separations(item, depth + 1)


def _repair_separations(pdf: Pdf) -> None:
    """19005-2 6.2.4.4: Separation arrays with one name share alternate and tint transform.

    A file that defines one ink name twice (measured: a Pantone as Lab and as
    CMYK) keeps both colours: the later definition gets a numbered name, so
    every page paints as before. /Colorants of DeviceN spaces are not covered.
    """
    definitions: dict[str, list[bytes]] = {}
    for obj in pdf.objects:
        if isinstance(obj, Array):
            spaces = [obj]
        elif isinstance(obj, (Dictionary, pikepdf.Stream)):
            resources = obj.get("/Resources")
            spaces = [obj.get("/ColorSpace"), resources.get("/ColorSpace") if isinstance(resources, Dictionary) else None]
            spaces = [v for s in spaces for v in (s.values() if isinstance(s, Dictionary) else [s])]
        else:
            continue
        for space in spaces:
            for separation in _separations(space):
                name = str(separation[1])
                if name in ("/All", "/None"):
                    continue
                key = _content_key(separation[2]) + b"|" + _content_key(separation[3])
                known = definitions.setdefault(name, [])
                if key not in known:
                    known.append(key)
                if known.index(key):
                    separation[1] = Name(f"{name} ({known.index(key) + 1})")


def _remove_embedded_files(pdf: Pdf) -> None:
    """PDF/A-1 and -2 forbid attachments; preflight refuses the ones shown on a page."""
    names = pdf.Root.get("/Names")
    if names is not None and "/EmbeddedFiles" in names:
        del names["/EmbeddedFiles"]
    for obj in pdf.objects:
        if isinstance(obj, (Dictionary, pikepdf.Stream)) and "/AF" in obj:
            del obj["/AF"]


def repair_pdfa_objects(pdf: Pdf, level: str) -> None:
    """Object-level repairs both backends need; Ghostscript copies these objects through."""
    if level[0] != "3":
        _remove_embedded_files(pdf)
    _repair_annotation_flags(pdf, level)
    _repair_appearances(pdf, level)
    _repair_resources(pdf, level)
    if level[0] == "1" and "/OCProperties" in pdf.Root and not _optional_content_hides(pdf):
        del pdf.Root["/OCProperties"]  # 19005-1 6.1.13; nothing was hidden, nothing changes
    if level[0] != "1":
        _repair_optional_content(pdf)
        _repair_separations(pdf)
    if level[0] == "3":
        _repair_embedded_files(pdf)


class PikePDFBackend:
    """Fast path for PDFs whose preflight proves object-level repair is safe."""

    name = "pikepdf"

    def available(self) -> bool:
        return True

    def convert(
        self,
        input_path: str | Path,
        output_path: str | Path,
        *,
        level: str,
        icc_profile: str | Path | None = None,
        font_path: str | Path | None = None,
    ) -> BackendResult:
        input_path = Path(input_path)
        output_path = Path(output_path)
        profile = str(icc_profile or DEFAULT_ICC_PROFILE)

        try:
            pdf = Pdf.open(str(input_path))
        except Exception as exc:
            raise ConversionBackendError(f"pikepdf could not open {input_path}: {exc}") from exc

        try:
            embed_missing_fonts(pdf, str(font_path) if font_path else None)
            output_intent_profile = embed_icc_profile(pdf, profile)
            normalize_resource_color_spaces(pdf, output_intent_profile=output_intent_profile)
            repair_pdfa_objects(pdf, level)

            info = pdf.docinfo or Dictionary()
            title = str(info.get(Name.Title, ""))
            author = str(info.get(Name.Author, ""))
            subject = str(info.get(Name.Subject, ""))
            keywords = str(info.get(Name.Keywords, ""))
            creator = str(info.get(Name.Creator, ""))
            creation_date = str(info.get(Name.CreationDate, ""))
            metadata = pdf.Root.get("/Metadata")
            declared = {
                uri.decode("utf-8", "replace")
                for uri in _DECLARED_NAMESPACE.findall(
                    metadata.read_bytes() if isinstance(metadata, pikepdf.Stream) else b""
                )
            }
            allowed = (_XMP_PREDEFINED_1 if level[0] == "1" else _XMP_PREDEFINED_2) | declared
            for obj in pdf.objects:
                # veraPDF checks every metadata stream against the XMP schemas; one of
                # an image (Illustrator xmpMM:History) failed. Not drawn, so not kept.
                if isinstance(obj, (Dictionary, pikepdf.Stream)) and "/Metadata" in obj and obj.objgen != pdf.Root.objgen:
                    logger.warning("Dropping XMP metadata of object %s: only the document XMP is kept", obj.objgen)
                    del obj["/Metadata"]
            now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()

            # On exit pikepdf rewrites Info from XMP and drops Info keys with no
            # XMP counterpart, so every Info value to keep must be in XMP.
            # set_pikepdf_as_editor=False: our Producer/MetadataDate must stick.
            with pdf.open_metadata(set_pikepdf_as_editor=False) as md:
                for key in list(md):
                    if key[1:].partition("}")[0] not in allowed:
                        # 19005-1 6.7.9: an undeclared schema fails; Ghostscript drops it too.
                        logger.warning("Dropping XMP property %s: no PDF/A extension schema", key)
                        del md[key]
                md["pdfaid:part"] = level[0]
                md["pdfaid:conformance"] = level[1].upper()
                md["dc:format"] = "application/pdf"
                if title and not md.get("dc:title"):
                    md["dc:title"] = title
                if author and not md.get("dc:creator"):
                    md["dc:creator"] = [author]
                if subject and not md.get("dc:description"):
                    md["dc:description"] = subject
                if keywords and not md.get("pdf:Keywords"):
                    md["pdf:Keywords"] = keywords
                if not md.get("xmp:CreatorTool"):
                    md["xmp:CreatorTool"] = creator or "pdf2pdfa"
                if creation_date and not md.get("xmp:CreateDate"):
                    try:
                        md["xmp:CreateDate"] = decode_pdf_date(creation_date).isoformat()
                    except ValueError:
                        # Not representable in XMP; PDF/A forbids an Info date
                        # that disagrees with XMP, so it cannot be kept.
                        logger.warning("Dropping malformed /CreationDate %r", creation_date)
                md["xmp:ModifyDate"] = now
                md["xmp:MetadataDate"] = now
                md["pdf:Producer"] = f"pikepdf {pikepdf.__version__} (pdf2pdfa)"

            save_kwargs: dict[str, object] = {
                "force_version": "1.4" if level.startswith("1") else "1.7",
                "encryption": False,
            }
            if level.startswith("1"):
                save_kwargs["object_stream_mode"] = ObjectStreamMode.disable

            # The package requires pikepdf >= 10.3, where these save controls
            # are part of the supported API. Do not silently retry without
            # force_version/object-stream controls: that could turn a backend
            # compatibility error into an invalid PDF/A-1 candidate.
            pdf.save(str(output_path), **save_kwargs)
        except Exception as exc:
            if isinstance(exc, ConversionBackendError):
                raise
            raise ConversionBackendError(f"pikepdf fast path failed: {exc}") from exc
        finally:
            pdf.close()

        logger.info("pikepdf fast path wrote PDF/A-%s candidate to %s", level, output_path)
        return BackendResult(backend=self.name, output_path=output_path)
