"""Conservative object-level PDF/A normalization backend."""

from __future__ import annotations

import datetime as dt
import logging
import mimetypes
from pathlib import Path
import re
from xml.etree import ElementTree as ET

import pikepdf
from pikepdf import Array, Dictionary, Name, ObjectStreamMode, Pdf, String
from pikepdf.models.metadata import decode_pdf_date

from ..colorspace import normalize_resource_color_spaces
from ..fonts import embed_missing_fonts
from ..icc import DEFAULT_ICC_PROFILE, embed_icc_profile
from ..preflight import _draws_nothing, _inherited, _iter_embedded_files, _optional_content_hides, _type1_space_repairs
from .base import BackendResult, ConversionBackendError

logger = logging.getLogger(__name__)

# Built-in table only: the module-level guess also reads the Windows registry,
# which would make the stamped MIME type depend on the machine.
_MIME_TYPES = mimetypes.MimeTypes()
_MIME_PATTERN = re.compile(r"[-\w+.]+/[-\w+.]+")  # veraPDF 6.8-1
# The PDF/A predefined XMP properties and their value types, copied from veraPDF 1.26.5
# (bin/greenfield-apps-1.26.5.jar): the org.verapdf.model.tools.xmp.XMPConstants arrays that
# SchemasDefinitionCreator.createBasicSchemasDefinition (common) and
# createPredefinedPDFA_1/_2_3SchemasDefinition (per part) register. A type starting with "^"
# is a restricted field's own pattern. Properties whose type _xmp_value_ok cannot check
# (structures, GPS coordinates, closed seq choices) are left out, so they are dropped.
_XMP_COMMON = {
    "http://www.aiim.org/pdfa/ns/id/": {
        "part": "integer", "amd": "text",
    },
    "http://purl.org/dc/elements/1.1/": {
        "contributor": "bag propername", "coverage": "text", "creator": "seq propername",
        "date": "seq date", "description": "lang alt", "format": "mimetype", "identifier": "text",
        "language": "bag locale", "publisher": "bag propername", "relation": "bag text",
        "rights": "lang alt", "source": "text", "subject": "bag text", "title": "lang alt",
        "type": "bag text",
    },
    "http://ns.adobe.com/xap/1.0/": {
        "Advisory": "bag text", "BaseURL": "url", "CreateDate": "date", "CreatorTool": "agentname",
        "Identifier": "bag text", "MetadataDate": "date", "ModifyDate": "date", "Nickname": "text",
    },
    "http://ns.adobe.com/xap/1.0/rights/": {
        "Certificate": "url", "Marked": "boolean", "Owner": "bag propername",
        "UsageTerms": "lang alt", "WebStatement": "url",
    },
    "http://ns.adobe.com/xap/1.0/mm/": {
        "DocumentID": "uri", "InstanceID": "uri", "Manager": "agentname", "ManageTo": "uri",
        "ManageUI": "uri", "ManagerVariant": "text", "RenditionClass": "renditionclass",
        "RenditionParams": "text", "VersionID": "text", "LastURL": "url", "SaveID": "integer",
    },
    "http://ns.adobe.com/xap/1.0/t/pg/": {
        "NPages": "integer",
    },
    "http://ns.adobe.com/pdf/1.3/": {
        "Keywords": "text", "PDFVersion": "text", "Producer": "agentname",
    },
    "http://ns.adobe.com/photoshop/1.0/": {
        "AuthorsPosition": "text", "CaptionWriter": "propername", "Category": "text",
        "City": "text", "Country": "text", "Credit": "text", "DateCreated": "date",
        "Headline": "text", "Instructions": "text", "Source": "text", "State": "text",
        "TransmissionReference": "text", "Urgency": "integer",
    },
    "http://ns.adobe.com/tiff/1.0/": {
        "ImageWidth": "integer", "ImageLength": "integer", "BitsPerSample": "seq integer",
        "SamplesPerPixel": "integer", "XResolution": "rational", "YResolution": "rational",
        "TransferFunction": "seq integer", "WhitePoint": "seq rational",
        "PrimaryChromaticities": "seq rational", "YCbCrCoefficients": "seq rational",
        "ReferenceBlackWhite": "seq rational", "DateTime": "date", "ImageDescription": "lang alt",
        "Make": "propername", "Model": "propername", "Software": "agentname",
        "Artist": "propername", "Copyright": "lang alt", "Compression": "^[16]$",
        "PhotometricInterpretation": "^[26]$", "Orientation": "^[1-8]$",
        "PlanarConfiguration": "^[12]$", "YCbCrPositioning": "^[12]$", "ResolutionUnit": "^[23]$",
    },
    "http://ns.adobe.com/exif/1.0/": {
        "CompressedBitsPerPixel": "rational", "PixelXDimension": "integer",
        "PixelYDimension": "integer", "UserComment": "lang alt", "RelatedSoundFile": "text",
        "DateTimeOriginal": "date", "DateTimeDigitized": "date", "ExposureTime": "rational",
        "FNumber": "rational", "SpectralSensitivity": "text", "ISOSpeedRatings": "seq integer",
        "ShutterSpeedValue": "rational", "ApertureValue": "rational",
        "BrightnessValue": "rational", "ExposureBiasValue": "rational",
        "MaxApertureValue": "rational", "SubjectDistance": "rational", "FocalLength": "rational",
        "SubjectArea": "seq integer", "FlashEnergy": "rational",
        "FocalPlaneXResolution": "rational", "FocalPlaneYResolution": "rational",
        "SubjectLocation": "seq integer", "ExposureIndex": "rational",
        "DigitalZoomRatio": "rational", "FocalLengthIn35mmFilm": "integer",
        "ImageUniqueID": "text", "GPSVersionID": "text", "GPSAltitude": "rational",
        "GPSTimeStamp": "date", "GPSSatellites": "text", "GPSDOP": "rational",
        "GPSSpeed": "rational", "GPSTrack": "rational", "GPSImgDirection": "rational",
        "GPSMapDatum": "text", "GPSDestBearing": "rational", "GPSDestDistance": "rational",
        "GPSProcessingMethod": "text", "GPSAreaInformation": "text", "ExposureProgram": "^[0-8]$",
        "MeteringMode": "^([0-6]|255)$", "FocalPlaneResolutionUnit": "^[23]$",
        "SensingMethod": "^[1-8]$", "FileSource": "^3$", "SceneType": "^1$",
        "CustomRendered": "^[01]$", "ExposureMode": "^[0-2]$", "WhiteBalance": "^[01]$",
        "SceneCaptureType": "^[0-3]$", "GainControl": "^[0-4]$", "Contrast": "^[0-2]$",
        "Saturation": "^[0-2]$", "Sharpness": "^[0-2]$", "SubjectDistanceRange": "^[0-3]$",
        "GPSAltitudeRef": "^[01]$", "GPSStatus": "^[AV]$", "GPSSpeedRef": "^[KMN]$",
        "GPSTrackRef": "^[TM]$", "GPSImgDirectionRef": "^[TM]$", "GPSDestBearingRef": "^[TM]$",
        "GPSDestDistanceRef": "^[KMN]$", "GPSDifferential": "^[01]$",
    },
}
_XMP_ONLY_1 = {
    "http://ns.adobe.com/photoshop/1.0/": {
        "SupplementalCategories": "text",
    },
    "http://ns.adobe.com/exif/1.0/": {
        "MakerNote": "text", "ExifVersion": "^0210$", "FlashpixVersion": "^0100$",
        "ColorSpace": "^1|-32786$", "LightSource": "^[0-3]|1[7-9]|2[0-2]|255$",
        "GPSMeasureMode": "^[23]$",
    },
    "http://www.aiim.org/pdfa/ns/id/": {
        "conformance": "^[AB]$",
    },
}
_XMP_ONLY_2 = {
    "http://www.aiim.org/pdfa/ns/id/": {
        "corr": "text", "conformance": "^[AUB]$",
    },
    "http://ns.adobe.com/xap/1.0/": {
        "Label": "text", "Rating": "real",
    },
    "http://ns.adobe.com/xap/1.0/t/pg/": {
        "PlateNames": "seq text",
    },
    "http://ns.adobe.com/xmp/1.0/DynamicMedia/": {
        "videoFrameRate": "text", "videoPixelAspectRatio": "rational",
        "videoAlphaUnityIsTransparent": "boolean", "videoCompressor": "text",
        "audioSampleRate": "integer", "audioCompressor": "text", "speakerPlacement": "text",
        "fileDataRate": "rational", "tapeName": "text", "altTapeName": "text", "scene": "text",
        "shotName": "text", "shotDate": "date", "shotLocation": "text", "logComment": "text",
        "absPeakAudioFilePath": "uri", "relativePeakAudioFilePath": "uri", "videoModDate": "date",
        "audioModDate": "date", "metadataModDate": "date", "artist": "text", "album": "text",
        "trackNumber": "integer", "genre": "text", "copyright": "text", "releaseDate": "date",
        "composer": "text", "engineer": "text", "tempo": "real", "instrument": "text",
        "loop": "boolean", "numberOfBeats": "real",
        "videoPixelDepth": "^(8Int|16Int|32Int|32Float)$",
        "videoColorSpace": "^(sRGB|CCIR-601|CCIR-709)$",
        "videoAlphaMode": "^(straight|pre-multiplied)$",
        "videoFieldOrder": "^(Upper|Lower|Progressive)$",
        "pullDown": "^(WSSW|SSWWW|SWWWS|WWWSS|WWSSW)(_24p)?$",
        "audioSampleType": "^(8Int|16Int|32Int|32Float)$",
        "audioChannelType": "^(Mono|Stereo|5\\.1|7\\.1)$", "key": "^([ACDFG]#?|[BE])$",
        "stretchMode": "^(Fixed length|Time-Scale|Resample|Beat Splice|Hybrid)$",
        "timeSignature": "^([2-57]/4|[69]/8|12/8|other)$",
        "scaleType": "^(Major|Minor|Both|Neither)$",
    },
    "http://ns.adobe.com/photoshop/1.0/": {
        "SupplementalCategories": "bag text",
    },
    "http://ns.adobe.com/camera-raw-settings/1.0/": {
        "AutoBrightness": "boolean", "AutoContrast": "boolean", "AutoExposure": "boolean",
        "AutoShadows": "boolean", "BlueHue": "integer", "BlueSaturation": "integer",
        "Brightness": "integer", "CameraProfile": "text", "ChromaticAberrationB": "integer",
        "ChromaticAberrationR": "integer", "ColorNoiseReduction": "integer", "Contrast": "integer",
        "CropTop": "real", "CropLeft": "real", "CropBottom": "real", "CropRight": "real",
        "CropAngle": "real", "CropWidth": "real", "CropHeight": "real", "CropUnits": "integer",
        "Exposure": "real", "GreenHue": "integer", "GreenSaturation": "integer",
        "HasCrop": "boolean", "HasSettings": "boolean", "LuminanceSmoothing": "integer",
        "RawFileName": "text", "RedHue": "integer", "RedSaturation": "integer",
        "Saturation": "integer", "Shadows": "integer", "ShadowTint": "integer",
        "Sharpness": "integer", "Temperature": "integer", "Tint": "integer",
        "ToneCurveName": "text", "Version": "text", "VignetteAmount": "integer",
        "VignetteMidpoint": "integer",
        "WhiteBalance": "^(As Shot|Auto|Daylight|Cloudy|Shade|Tungsten|Fluorescent|Flash|Custom)$",
    },
    "http://ns.adobe.com/exif/1.0/": {
        "ExifVersion": "text", "FlashpixVersion": "text", "GPSMeasureMode": "text",
        "ColorSpace": "^1|65535$", "LightSource": "^[0-4]|9|1[0-5]|1[7-9]|2[0-4]|255$",
    },
    "http://ns.adobe.com/exif/1.0/aux/": {
        "Lens": "text", "SerialNumber": "text",
    },
}
_XMP_PREDEFINED_1 = {
    f"{{{ns}}}{name}": kind
    for table in (_XMP_COMMON, _XMP_ONLY_1) for ns, props in table.items() for name, kind in props.items()
}
_XMP_PREDEFINED_2 = {
    f"{{{ns}}}{name}": kind
    for table in (_XMP_COMMON, _XMP_ONLY_2) for ns, props in table.items() for name, kind in props.items()
}
# veraPDF SimpleTypeValidator patterns; the other simple types accept any simple value.
_XMP_PATTERNS = {
    "boolean": re.compile(r"^True$|^False$"),
    "integer": re.compile(r"^[+-]?\d+$", re.ASCII),
    "real": re.compile(r"^[+-]?\d+\.?\d*|[+-]?\d*\.?\d+$", re.ASCII),
    "mimetype": re.compile(r"^[-\w+\.]+/[-\w+\.]+$", re.ASCII),
    # veraPDF parses dates with XMPDateTimeFactory.createFromISO; this is a subset of it.
    "date": re.compile(
        r"\d{4}(-(0[1-9]|1[0-2])(-(0[1-9]|[12]\d|3[01])"
        r"(T([01]\d|2[0-3]):[0-5]\d(:[0-5]\d(\.\d+)?)?(Z|[+-]([01]\d|2[0-3]):[0-5]\d)?)?)?)?",
        re.ASCII,
    ),
}
_RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
_XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
_PDFA_EXTENSION = "http://www.aiim.org/pdfa/ns/extension/"
# 19005-1 6.7.8 fixes the extension-schema prefixes, so a textual match is exact.
_DECLARED_NAMESPACE = re.compile(rb'pdfaSchema:namespaceURI(?:>|=")([^<"]+)')


def _xmp_value_ok(value: ET.Element | str, kind: str) -> bool:
    """Whether a property value (element, or attribute text) has the predefined type.

    Mirrors veraPDF's validators: a simple type needs a simple value matching its
    pattern; bag/seq/alt need that rdf container with items of the item type; a
    language alternative is an rdf:Alt whose items all carry xml:lang.
    """
    if isinstance(value, ET.Element):
        if kind.startswith("^") or " " not in kind:
            if len(value) or value.get(_RDF + "resource") is not None or value.get(_RDF + "parseType") is not None:
                return False  # an array or structure, not a simple value
            value = value.text or ""
        else:
            array, _, item_kind = kind.partition(" ")
            container = value[0] if len(value) == 1 else None
            if container is None or container.tag != _RDF + ("Alt" if array in ("alt", "lang") else array.capitalize()):
                return False
            return all(
                item.tag == _RDF + "li"
                and (item.get(_XML_LANG) is not None if array == "lang" else True)
                and _xmp_value_ok(item, "text" if array == "lang" else item_kind)
                for item in container
            )
    elif " " in kind and not kind.startswith("^"):
        return False  # an attribute holds only a simple value
    pattern = re.compile(kind, re.ASCII) if kind.startswith("^") else _XMP_PATTERNS.get(kind)
    return pattern is None or pattern.fullmatch(value) is not None


def _xmp_properties_to_drop(xmp: str, predefined: dict[str, str], declared: set[str]) -> set[str]:
    """Top-level XMP properties neither predefined with a valid value nor declared."""
    undeclared = set()
    for rdf in ET.fromstring(xmp).iter(_RDF + "RDF"):
        for description in rdf.findall(_RDF + "Description"):
            properties = [*description.attrib.items(), *((child.tag, child) for child in description)]
            for name, value in properties:
                namespace = name[1:].partition("}")[0] if name.startswith("{") else ""
                if namespace in ("", _RDF[1:-1], _XML_LANG[1:].partition("}")[0], _PDFA_EXTENSION):
                    continue  # RDF/XML syntax and the extension schemas themselves
                if namespace in declared:
                    continue  # veraPDF checks it against the document's own extension schema
                kind = predefined.get(name)
                if kind is None or not _xmp_value_ok(value, kind):
                    undeclared.add(name)
    return undeclared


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
    """Interpolate false, no image /Alternates (19005-1 6.2.4, 19005-2 6.2.8), no form /PS or /OPI; drop no-op TR/TR2 and, 2b+, /HTP.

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
        if isinstance(obj, pikepdf.Stream) and obj.get("/Subtype") == Name.Form:
            # 19005-1 6.2.5, 19005-2 6.2.9: PostScript and OPI data are for PostScript output only;
            # the form's content stream, which is what is rendered, is kept.
            for key in ("/PS", "/OPI"):
                if key in obj:
                    del obj[key]
            if obj.get("/Subtype2") == Name.PS:
                del obj["/Subtype2"]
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


def _repair_type1_space(pdf: Pdf) -> None:
    """19005-2 6.2.11.4.1: add the /space a Type1 program lacks (veraPDF 6.2.11.4.1-2, pdfTeX subsets).

    Preflight refuses every other missing glyph and every program this edit cannot handle.
    """
    for key, (program, fonts) in _type1_space_repairs(pdf).items():
        stream = pdf.get_object(key)
        stream.Length2 = int(stream.Length2) + len(program) - len(stream.read_bytes())
        stream.write(program)
        for descriptor in {font.FontDescriptor.objgen: font.FontDescriptor for font in fonts}.values():
            # 19005-2 6.2.11.4.2: a /CharSet lists every glyph of the program.
            if "/CharSet" in descriptor and "space" not in str(descriptor.CharSet).split("/"):
                descriptor.CharSet = String(str(descriptor.CharSet) + "/space")


def _remove_embedded_files(pdf: Pdf) -> None:
    """PDF/A-1 and -2 forbid attachments; preflight refuses the ones shown on a page."""
    names = pdf.Root.get("/Names")
    if names is not None and "/EmbeddedFiles" in names:
        del names["/EmbeddedFiles"]
    for obj in pdf.objects:
        if isinstance(obj, (Dictionary, pikepdf.Stream)) and "/AF" in obj:
            del obj["/AF"]


def _remove_cid_sets(pdf: Pdf) -> None:
    """19005-2 6.2.11.4.2: a /CIDSet is optional, and one that is kept must list every CID of the program."""
    for obj in pdf.objects:
        if isinstance(obj, Dictionary) and obj.get("/Type") == Name.FontDescriptor and "/CIDSet" in obj:
            del obj["/CIDSet"]


def _write_cid_sets(pdf: Pdf) -> None:
    """19005-1 6.3.5: give each CIDFontType2 with /CIDToGIDMap /Identity a /CIDSet of every CID its program has.

    With the identity map CID n is glyph n, so the program has CIDs 0 to numGlyphs - 1. veraPDF 1.26.5
    accepted this set at 2b (6.2.11.4.2) and rejected a producer's set of only the CIDs shown (pdf.js issue9940).
    """
    for obj in pdf.objects:
        descriptor = obj.get("/FontDescriptor") if isinstance(obj, Dictionary) else None
        if (obj.get("/Subtype") if isinstance(obj, Dictionary) else None) != Name.CIDFontType2 \
                or obj.get("/CIDToGIDMap") != Name.Identity or not isinstance(descriptor, Dictionary) \
                or not isinstance(descriptor.get("/FontFile2"), pikepdf.Stream):
            continue
        data = descriptor.FontFile2.read_bytes()
        records = [data[at:at + 16] for at in range(12, 12 + 16 * int.from_bytes(data[4:6], "big"), 16)]
        maxp = next((int.from_bytes(r[8:12], "big") for r in records if r[:4] == b"maxp"), None)
        if maxp is None or len(data) < maxp + 6:
            continue  # no glyph count to list; preflight sends a shown font like this to Ghostscript
        count = int.from_bytes(data[maxp + 4:maxp + 6], "big")
        bits = bytearray(b"\xff" * ((count + 7) // 8))
        if count % 8:
            bits[-1] = 0xFF << (8 - count % 8) & 0xFF
        descriptor.CIDSet = pdf.make_stream(bytes(bits))


def _repair_cid_font_type(pdf: Pdf) -> None:
    """Add the required /Type /Font to CIDFonts (PDF 32000 9.7.4), and to a CIDFontType2 its default
    /CIDToGIDMap /Identity (Table 117), which 19005-1 6.3.3.2 and 19005-2 6.2.11.3.2 require written.

    Without /Type Ghostscript 10.08 does not load the CIDFont and drops or substitutes the text (measured).
    """
    for obj in pdf.objects:
        if isinstance(obj, Dictionary) and obj.get("/Subtype") == Name.Type0:
            for descendant in obj.get("/DescendantFonts") or []:
                if isinstance(descendant, Dictionary) and "/Type" not in descendant:
                    descendant.Type = Name.Font
                if isinstance(descendant, Dictionary) and descendant.get("/Subtype") == Name.CIDFontType2 \
                        and "/CIDToGIDMap" not in descendant:
                    descendant.CIDToGIDMap = Name.Identity


def _drop_bom_only_info(pdf: Pdf) -> None:
    """Delete Info text entries that are a bare UTF-16 BOM, i.e. empty strings.

    Ghostscript 10.08 copies them and writes an empty XMP property; veraPDF 1.26
    reads the bare BOM as PDFDocEncoding "þÿ" and fails 19005-1 6.7.3 (measured).
    """
    info = pdf.trailer.get("/Info")
    if isinstance(info, Dictionary):
        for key in list(info.keys()):
            if isinstance(info[key], pikepdf.String) and bytes(info[key]) == b"\xfe\xff":
                del info[key]


def repair_pdfa_objects(pdf: Pdf, level: str) -> None:
    """Object-level repairs both backends need; Ghostscript copies these objects through."""
    _drop_bom_only_info(pdf)
    _repair_cid_font_type(pdf)
    if level[0] != "3":
        _remove_embedded_files(pdf)
    _repair_annotation_flags(pdf, level)
    _repair_appearances(pdf, level)
    _repair_resources(pdf, level)
    _repair_type1_space(pdf)
    if level[0] == "1" and "/OCProperties" in pdf.Root and not _optional_content_hides(pdf):
        del pdf.Root["/OCProperties"]  # 19005-1 6.1.13; nothing was hidden, nothing changes
    if level[0] != "1":
        _repair_optional_content(pdf)
        _repair_separations(pdf)
        _remove_cid_sets(pdf)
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
            substituted_fonts = embed_missing_fonts(pdf, str(font_path) if font_path else None)
            output_intent_profile = embed_icc_profile(pdf, profile)
            normalize_resource_color_spaces(pdf, output_intent_profile=output_intent_profile)
            repair_pdfa_objects(pdf, level)
            if level[0] == "1":
                _write_cid_sets(pdf)  # Ghostscript writes its own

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
                predefined = _XMP_PREDEFINED_1 if level[0] == "1" else _XMP_PREDEFINED_2
                for key in sorted(_xmp_properties_to_drop(str(md), predefined, declared)):
                    # 19005-1 6.7.9 / 19005-2 6.6.2.3.1: a property must be predefined with
                    # its value type, or declared by an extension schema.
                    logger.warning(
                        "Dropping XMP property %s: not predefined with this value type, no extension schema", key
                    )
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
        return BackendResult(
            backend=self.name, output_path=output_path, substituted_fonts=substituted_fonts
        )
