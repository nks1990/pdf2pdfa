"""Conservative color-resource normalization for PDF/A conversion."""

from __future__ import annotations

import logging
from importlib.resources import files
from pathlib import Path
from typing import Any

from pikepdf import Array, Dictionary, Name, Pdf, Stream, parse_content_stream

from .icc import make_icc_stream, read_icc_profile
from .preflight import note_device_color

logger = logging.getLogger(__name__)


class ColorProfileMismatchError(ValueError):
    pass


def _stream_components(stream: Stream) -> int:
    try:
        return int(stream.stream_dict.get("/N", 0))
    except Exception:
        return 0


def _bundled_profile(pdf: Pdf, filename: str, expected_components: int) -> Stream:
    path = Path(str(files("pdf2pdfa").joinpath(f"data/{filename}")))
    profile = read_icc_profile(path)
    if profile.components != expected_components:
        raise ColorProfileMismatchError(
            f"Bundled {filename} has N={profile.components}, expected {expected_components}"
        )
    return make_icc_stream(pdf, profile)


def normalize_resource_color_spaces(
    pdf: Pdf,
    *,
    rgb_icc_stream: Stream | None = None,
    cmyk_icc_stream: Stream | None = None,
    output_intent_profile: Stream | None = None,
) -> None:
    """Characterize every DeviceRGB/DeviceCMYK use not covered by the OutputIntent.

    The device family matching *output_intent_profile* (by /N) is left as is:
    PDF/A already characterizes it through the OutputIntent.  Device names in
    resources, including bases and alternates nested in array colour spaces, are
    retagged with an ICC profile.  Device colour painted by content operators or
    inline images gets a /DefaultRGB or /DefaultCMYK colour space (ISO 32000-1
    8.6.5.6) in every resource dictionary, so no content stream is rewritten.
    """
    rgb = rgb_icc_stream or _bundled_profile(pdf, "sRGB.icc.b64", 3)
    cmyk = cmyk_icc_stream or _bundled_profile(pdf, "CMYK.icc.b64", 4)
    if _stream_components(rgb) != 3:
        raise ColorProfileMismatchError("RGB replacement profile must have /N 3")
    if _stream_components(cmyk) != 4:
        raise ColorProfileMismatchError("CMYK replacement profile must have /N 4")

    rgb_cs = Array([Name("/ICCBased"), rgb])
    cmyk_cs = Array([Name("/ICCBased"), cmyk])
    # A transparency group's /CS is a blending space that content is converted
    # into, so its profile needs a B2A transform. The bundled CMYK profile is
    # input-only ('scnr', A2B0 only): Ghostscript 10.08 drops content blended in it.
    # The output profile is embedded only in a file that has such a group.
    blend_cmyk_cs: Array | None = None if cmyk_icc_stream is None else cmyk_cs
    seen: set[tuple[int, int]] = set()
    covered = None
    if output_intent_profile is not None:
        covered = {3: Name("/DeviceRGB"), 4: Name("/DeviceCMYK")}.get(
            _stream_components(output_intent_profile)
        )
    resource_dicts: list[Any] = []
    resourceless: list[Stream] = []  # content streams without a /Resources entry
    painted: set[str] = set()  # device families content operators paint in

    def replace(value: Any) -> Any:
        # A device base or alternate inside an Indexed, Separation, DeviceN or
        # Pattern colour space, or in DeviceN attributes (/Colorants, /Process).
        if isinstance(value, Array):
            for index, item in enumerate(value):
                value[index] = replace(item)
            return value
        if isinstance(value, Dictionary):
            for key in list(value.keys()):
                value[key] = replace(value[key])
            return value
        if covered is not None and value == covered:
            return value
        if value == Name("/DeviceRGB"):
            return rgb_cs
        if value == Name("/DeviceCMYK"):
            return cmyk_cs
        return value

    def fix_owner(owner: Any, parent_resources: Any = None) -> None:
        """A content stream: form, tiling pattern, appearance or soft-mask group."""
        nonlocal blend_cmyk_cs
        # Key the cycle guard on the indirect owner: its /Resources may be a
        # direct dictionary with objgen (0, 0).
        if owner.objgen != (0, 0):
            if owner.objgen in seen:
                return
            seen.add(owner.objgen)
        group = owner.get("/Group")
        if group is not None and group.get("/CS") is not None:
            if group.get("/CS") == Name("/DeviceCMYK") and covered != Name("/DeviceCMYK"):
                if blend_cmyk_cs is None:
                    blend = _bundled_profile(pdf, "SWOP_TR005.icc.b64", 4)
                    blend_cmyk_cs = Array([Name("/ICCBased"), blend])
                group["/CS"] = blend_cmyk_cs
            else:
                group["/CS"] = replace(group.get("/CS"))
        if owner.get("/Resources") is None and parent_resources is not None:
            # PDF 1.1 resource inheritance made explicit: veraPDF neither accepts
            # it (19005-2 6.2.2) nor looks up a default colour space through it.
            owner["/Resources"] = parent_resources
        fix_resources(owner.get("/Resources"))
        if isinstance(owner, Stream):
            if owner.get("/Resources") is None:
                resourceless.append(owner)
            for operands, operator in parse_content_stream(owner):
                note_device_color(operands, str(operator), painted)

    def fix_resources(resources: Any) -> None:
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
        resource_dicts.append(resources)

        color_spaces = resources.get("/ColorSpace")
        if color_spaces:
            for key in list(color_spaces.keys()):
                color_spaces[key] = replace(color_spaces[key])

        ext_gstates = resources.get("/ExtGState")
        if ext_gstates:
            for ext_gstate in ext_gstates.values():
                # Overprint mode 1 applies to DeviceCMYK only (ISO 32000-1
                # 8.6.7); PDF/A forbids it once CMYK is ICC-characterized.
                if covered != Name("/DeviceCMYK") and ext_gstate.get("/OPM") == 1:
                    ext_gstate["/OPM"] = 0
                soft_mask = ext_gstate.get("/SMask")
                if isinstance(soft_mask, Dictionary) and soft_mask.get("/G") is not None:
                    fix_owner(soft_mask.G)

        xobjects = resources.get("/XObject")
        if xobjects:
            for xobj in xobjects.values():
                if xobj.get("/ColorSpace") is not None:
                    xobj["/ColorSpace"] = replace(xobj.get("/ColorSpace"))
                if xobj.get("/Subtype") == Name("/Form"):
                    fix_owner(xobj, resources)

        patterns = resources.get("/Pattern")
        if patterns:
            for pattern in patterns.values():
                if isinstance(pattern, Stream):
                    fix_owner(pattern, resources)
                elif isinstance(pattern, Dictionary) and pattern.get("/Shading") is not None:
                    # veraPDF applies no default colour space to a shading pattern.
                    pattern.Shading["/ColorSpace"] = replace(pattern.Shading.get("/ColorSpace"))

        shadings = resources.get("/Shading")
        if shadings:
            for shading in shadings.values():
                if shading.get("/ColorSpace") is not None:
                    shading["/ColorSpace"] = replace(shading.get("/ColorSpace"))

    for page in pdf.pages:
        if page.obj.get("/Resources") is None:
            page.obj["/Resources"] = Dictionary()
        fix_owner(page.obj)
        for operands, operator in parse_content_stream(page):
            note_device_color(operands, str(operator), painted)
        for annot in page.get("/Annots") or []:
            for appearance in (annot.get("/AP") or {}).values():
                states = appearance.values() if isinstance(appearance, Dictionary) else [appearance]
                for state in states:
                    if isinstance(state, Stream):
                        fix_owner(state)

    defaults = {"/DeviceRGB": ("/DefaultRGB", rgb_cs), "/DeviceCMYK": ("/DefaultCMYK", cmyk_cs)}
    # DeviceGray needs no default: PDF/A allows it with every OutputIntent.
    needed = [family for family in defaults if family in painted and Name(family) != covered]
    if needed:
        # An appearance or soft-mask group without resources has nothing to inherit.
        for owner in resourceless:
            owner["/Resources"] = Dictionary()
            resource_dicts.append(owner.Resources)
    for family in needed:
        key, space = defaults[family]
        for resources in resource_dicts:
            color_spaces = resources.get("/ColorSpace")
            if color_spaces is None:
                color_spaces = resources["/ColorSpace"] = Dictionary()
            existing = color_spaces.get(key)
            # Keep a default the input already characterizes with an ICC profile.
            if not (
                isinstance(existing, Array)
                and len(existing) == 2
                and existing[0] == Name("/ICCBased")
                and _stream_components(existing[1]) == _stream_components(space[1])
            ):
                color_spaces[key] = space

    logger.debug("Normalized device colour spaces; defaults for %s", sorted(painted))
