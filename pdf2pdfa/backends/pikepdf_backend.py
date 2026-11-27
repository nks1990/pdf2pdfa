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
from ..preflight import _iter_embedded_files
from .base import BackendResult, ConversionBackendError

logger = logging.getLogger(__name__)

# Built-in table only: the module-level guess also reads the Windows registry,
# which would make the stamped MIME type depend on the machine.
_MIME_TYPES = mimetypes.MimeTypes()
_MIME_PATTERN = re.compile(r"[-\w+.]+/[-\w+.]+")  # veraPDF 6.8-1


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


def repair_pdfa_objects(pdf: Pdf, level: str) -> None:
    """Object-level repairs both backends need; Ghostscript copies these objects through."""
    _repair_annotation_flags(pdf, level)
    if level[0] != "1":
        _repair_optional_content(pdf)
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
            now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()

            # On exit pikepdf rewrites Info from XMP and drops Info keys with no
            # XMP counterpart, so every Info value to keep must be in XMP.
            # set_pikepdf_as_editor=False: our Producer/MetadataDate must stick.
            with pdf.open_metadata(set_pikepdf_as_editor=False) as md:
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
