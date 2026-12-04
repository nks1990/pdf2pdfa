"""Device colour painted in content and how the pikepdf fast path characterizes it.

PDF/A-1 6.2.3.3 (checked with veraPDF): DeviceRGB needs an RGB OutputIntent,
DeviceCMYK a CMYK one, DeviceGray is accepted with either.  Any other device
family gets an ICC profile: retagged in resources, or a /DefaultRGB or
/DefaultCMYK colour space for content operators and inline images.
"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, Pdf, String

from pdf2pdfa.backends import PikePDFBackend
from pdf2pdfa.colorspace import normalize_resource_color_spaces
from pdf2pdfa.icc import read_icc_profile
from pdf2pdfa.orchestrator import ConversionOrchestrator, _requires_full_rewrite
from pdf2pdfa.preflight import analyze_pdf

BUNDLED_CMYK = Path(str(files("pdf2pdfa").joinpath("data/CMYK.icc.b64")))


@pytest.fixture
def cmyk_output_profile(tmp_path) -> Path:
    """The bundled CMYK profile relabelled as an output (prtr) profile."""
    data = bytearray(read_icc_profile(BUNDLED_CMYK).data)
    data[12:16] = b"prtr"
    path = tmp_path / "cmyk-prtr.icc"
    path.write_bytes(bytes(data))
    return path


def _page_pdf(path: Path, content: bytes, resources: Dictionary | None = None) -> Path:
    pdf = Pdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(content)
    pdf.pages[0].obj["/Resources"] = resources if resources is not None else Dictionary()
    pdf.save(path)
    return path


def _image(pdf: Pdf, color_space) -> pikepdf.Stream:
    img = pdf.make_stream(b"\x00" * 4)
    img["/Type"] = Name.XObject
    img["/Subtype"] = Name.Image
    img["/Width"] = 1
    img["/Height"] = 1
    img["/BitsPerComponent"] = 8
    img["/ColorSpace"] = color_space
    return img


def _content_colors(path: Path) -> list[str]:
    return analyze_pdf(path, "1b").features["content_device_colors"]


@pytest.mark.parametrize(
    ("content", "family"),
    [
        (b"0 0 0 1 k 0 0 10 10 re f", "/DeviceCMYK"),
        (b"0 1 0 0 K 0 0 m 10 10 l S", "/DeviceCMYK"),
        (b"1 0 0 rg 0 0 10 10 re f", "/DeviceRGB"),
        (b"0.5 G 0 0 m 10 10 l S", "/DeviceGray"),
        (b"/DeviceCMYK cs 0 0 0 1 sc 0 0 10 10 re f", "/DeviceCMYK"),
        (b"BI /W 1 /H 1 /CS /CMYK /BPC 8 ID \x00\x00\x00\x00 EI", "/DeviceCMYK"),
    ],
)
def test_preflight_detects_device_colour_in_page_content(tmp_path, content, family):
    assert _content_colors(_page_pdf(tmp_path / "in.pdf", content)) == [family]


def test_preflight_detects_device_colour_in_form_content(tmp_path):
    pdf = Pdf.new()
    pdf.add_blank_page()
    form = pdf.make_stream(b"0 0 0 1 k 0 0 10 10 re f")
    form["/Type"] = Name.XObject
    form["/Subtype"] = Name.Form
    form["/BBox"] = Array([0, 0, 10, 10])
    pdf.pages[0].obj["/Resources"] = Dictionary(XObject=Dictionary(X0=form))
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"/X0 Do")
    path = tmp_path / "form.pdf"
    pdf.save(path)
    assert _content_colors(path) == ["/DeviceCMYK"]


def test_preflight_detects_device_bases_inside_array_colour_spaces(tmp_path):
    pdf = Pdf.new()
    pdf.add_blank_page()
    indexed = Array([Name.Indexed, Name.DeviceCMYK, 0, String(b"\x00\x00\x00\xff")])
    separation = Array(
        [
            Name.Separation,
            Name("/Spot"),
            Name.DeviceRGB,
            Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0], C1=[1, 0, 0], N=1),
        ]
    )
    resources = Dictionary(
        XObject=Dictionary(Im0=_image(pdf, indexed)),
        ColorSpace=Dictionary(CS0=separation),
    )
    pdf.pages[0].obj["/Resources"] = resources
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"/Im0 Do")
    path = tmp_path / "arrays.pdf"
    pdf.save(path)
    assert _content_colors(path) == ["/DeviceCMYK", "/DeviceRGB"]


def test_bare_device_resource_names_stay_on_fast_path(tmp_path):
    """A bare /DeviceCMYK image is retagged by the fast path; no rewrite needed."""
    pdf = Pdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/Resources"] = Dictionary(XObject=Dictionary(Im0=_image(pdf, Name.DeviceCMYK)))
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"/Im0 Do")
    path = tmp_path / "bare.pdf"
    pdf.save(path)
    report = analyze_pdf(path, "1b")
    assert report.features["content_device_colors"] == []
    assert _requires_full_rewrite(report) is False


@pytest.mark.parametrize(
    "content",
    [b"0 0 0 1 k 0 0 10 10 re f", b"1 0 0 rg 0 0 10 10 re f", b"0.5 g 0 0 10 10 re f"],
)
def test_device_colour_content_alone_never_requires_a_rewrite(tmp_path, content):
    # Spec change: it used to force Ghostscript whenever the family differed
    # from the OutputIntent's; the fast path now adds a default colour space.
    report = analyze_pdf(_page_pdf(tmp_path / "in.pdf", content), "1b")
    assert report.features["content_device_colors"]
    assert _requires_full_rewrite(report) is False


def test_cmyk_content_with_rgb_intent_uses_fast_path(tmp_path):
    source = _page_pdf(tmp_path / "in.pdf", b"0 0 0 1 k 0 0 10 10 re f")
    output = tmp_path / "out.pdf"
    orchestrator = ConversionOrchestrator(ghostscript_executable=str(tmp_path / "no-gs.exe"))
    result = orchestrator.convert(source, output, level="1b")
    assert result.backend == "pikepdf"
    with Pdf.open(output) as out:
        default = out.pages[0].Resources.ColorSpace.DefaultCMYK
        assert default[0] == Name.ICCBased and int(default[1].N) == 4


def test_cmyk_content_with_cmyk_intent_uses_fast_path(tmp_path, cmyk_output_profile):
    source = _page_pdf(tmp_path / "in.pdf", b"0 0 0 1 k 0 0 10 10 re f")
    output = tmp_path / "out.pdf"
    orchestrator = ConversionOrchestrator(ghostscript_executable=str(tmp_path / "no-gs.exe"))
    result = orchestrator.convert(source, output, level="1b", icc_profile=cmyk_output_profile)
    assert result.backend == "pikepdf"


def test_normalize_handles_self_referencing_form_with_direct_resources():
    pdf = Pdf.new()
    pdf.add_blank_page()
    form = pdf.make_stream(b"/X0 Do")
    form["/Type"] = Name.XObject
    form["/Subtype"] = Name.Form
    form["/BBox"] = Array([0, 0, 1, 1])
    form["/Resources"] = Dictionary(
        XObject=Dictionary(X0=form), ColorSpace=Dictionary(CS0=Name.DeviceCMYK)
    )
    pdf.pages[0].obj["/Resources"] = Dictionary(XObject=Dictionary(X0=form))
    normalize_resource_color_spaces(pdf)
    assert form.Resources.ColorSpace.CS0[0] == Name.ICCBased


def test_fast_path_keeps_device_family_matching_cmyk_output_intent(tmp_path, cmyk_output_profile):
    pdf = Pdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/Resources"] = Dictionary(
        XObject=Dictionary(
            ImC=_image(pdf, Name.DeviceCMYK),
            ImR=_image(pdf, Name.DeviceRGB),
        )
    )
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"/ImC Do /ImR Do")
    source = tmp_path / "in.pdf"
    pdf.save(source)
    output = tmp_path / "out.pdf"

    PikePDFBackend().convert(source, output, level="1b", icc_profile=cmyk_output_profile)

    with Pdf.open(output) as out:
        xobjects = out.pages[0].Resources.XObject
        # DeviceCMYK is covered by the CMYK OutputIntent: left untouched.
        assert xobjects.ImC.ColorSpace == Name.DeviceCMYK
        # DeviceRGB is not: it gets an ICCBased RGB profile.
        rgb = xobjects.ImR.ColorSpace
        assert rgb[0] == Name.ICCBased and int(rgb[1].N) == 3
        oi_profile = out.Root.OutputIntents[0].DestOutputProfile
        assert oi_profile.read_bytes() == read_icc_profile(cmyk_output_profile).data
        # Only one CMYK profile in the file: the OutputIntent's.
        cmyk_profiles = [
            obj for obj in out.objects
            if isinstance(obj, pikepdf.Stream) and obj.get("/N") == 4
        ]
        assert len(cmyk_profiles) == 1


def _intent(pdf: Pdf, components: int) -> pikepdf.Stream:
    """normalize_resource_color_spaces reads only /N of the OutputIntent profile."""
    return pdf.make_stream(b"", N=components)


def _form(pdf: Pdf, content: bytes, resources: Dictionary | None = None) -> pikepdf.Stream:
    form = pdf.make_stream(content, Type=Name.XObject, Subtype=Name.Form, BBox=[0, 0, 9, 9])
    if resources is not None:
        form["/Resources"] = resources
    return form


def _is_icc(space, components: int) -> bool:
    return space[0] == Name.ICCBased and int(space[1].N) == components


def test_default_cmyk_reaches_every_resource_dictionary():
    pdf = Pdf.new()
    pdf.add_blank_page()
    page = pdf.pages[0].obj
    form = _form(pdf, b"0 0 0 1 k 0 0 9 9 re f", Dictionary())
    tiling = pdf.make_stream(
        b"0 0 5 5 re f", PatternType=1, PaintType=1, TilingType=1, BBox=[0, 0, 9, 9],
        XStep=9, YStep=9, Resources=Dictionary(),
    )
    group = _form(pdf, b"0 g 0 0 9 9 re f", Dictionary())
    page["/Resources"] = Dictionary(
        XObject=Dictionary(X0=form),
        Pattern=Dictionary(P0=tiling),
        ExtGState=Dictionary(G0=Dictionary(SMask=Dictionary(S=Name.Luminosity, G=group))),
    )
    page["/Contents"] = pdf.make_stream(b"/X0 Do")
    with_resources = _form(pdf, b"0 0 9 9 re f", Dictionary())
    without_resources = _form(pdf, b"0 0 9 9 re f")
    page["/Annots"] = Array([pdf.make_indirect(Dictionary(
        Type=Name.Annot, Subtype=Name.Square, Rect=[0, 0, 9, 9],
        AP=Dictionary(N=Dictionary(On=with_resources, Off=without_resources)),
    ))])

    normalize_resource_color_spaces(pdf, output_intent_profile=_intent(pdf, 3))

    for owner in (page, form, tiling, group, with_resources, without_resources):
        spaces = owner.Resources.ColorSpace
        assert _is_icc(spaces.DefaultCMYK, 4)
        assert "/DefaultRGB" not in spaces


@pytest.mark.parametrize(
    ("components", "defaults"),
    [
        (3, {"/DefaultCMYK"}),
        (4, {"/DefaultRGB"}),
        (1, {"/DefaultCMYK", "/DefaultRGB"}),
    ],
)
def test_defaults_only_for_families_the_output_intent_does_not_cover(components, defaults):
    pdf = Pdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(
        b"1 0 0 rg 0 0 9 9 re f 0 0 0 1 k 0 0 9 9 re f 0.5 g 0 0 9 9 re f"
    )
    normalize_resource_color_spaces(pdf, output_intent_profile=_intent(pdf, components))
    spaces = pdf.pages[0].Resources.get("/ColorSpace") or Dictionary()
    assert set(spaces.keys()) == defaults


def test_no_default_without_device_colour_outside_the_output_intent():
    pdf = Pdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"1 0 0 rg 0 0 9 9 re f 0.5 g")
    normalize_resource_color_spaces(pdf, output_intent_profile=_intent(pdf, 3))
    assert "/ColorSpace" not in pdf.pages[0].Resources


def test_existing_icc_default_is_kept():
    pdf = Pdf.new()
    pdf.add_blank_page()
    own = pdf.make_stream(b"", N=4)
    form = _form(pdf, b"0 0 0 1 k", Dictionary())
    pdf.pages[0].obj["/Resources"] = Dictionary(
        ColorSpace=Dictionary(DefaultCMYK=Array([Name.ICCBased, own])),
        XObject=Dictionary(X0=form),
    )
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"/X0 Do")
    normalize_resource_color_spaces(pdf, output_intent_profile=_intent(pdf, 3))
    assert pdf.pages[0].Resources.ColorSpace.DefaultCMYK[1].objgen == own.objgen
    assert form.Resources.ColorSpace.DefaultCMYK[1].objgen != own.objgen


def test_device_spaces_nested_in_array_colour_spaces_are_retagged():
    pdf = Pdf.new()
    pdf.add_blank_page()
    tint = Dictionary(FunctionType=2, Domain=[0, 1], C0=[0, 0, 0, 0], C1=[0, 1, 0, 0], N=1)
    separation = Array([Name.Separation, Name("/Spot"), Name.DeviceCMYK, tint])
    devicen = Array([
        Name.DeviceN, Array([Name("/Spot")]), Name.DeviceCMYK, tint,
        Dictionary(Colorants=Dictionary(Spot=Array([Name.Separation, Name("/Spot"), Name.DeviceCMYK, tint]))),
    ])
    indexed = Array([Name.Indexed, Name.DeviceCMYK, 0, String(b"\x00\x00\x00\xff")])
    shading = Dictionary(ShadingType=2, ColorSpace=Name.DeviceCMYK, Coords=[0, 0, 9, 0], Function=tint)
    pdf.pages[0].obj["/Resources"] = Dictionary(
        ColorSpace=Dictionary(CS0=separation, CS1=devicen),
        XObject=Dictionary(Im0=_image(pdf, indexed)),
        Pattern=Dictionary(P0=Dictionary(PatternType=2, Shading=shading)),
    )
    normalize_resource_color_spaces(pdf, output_intent_profile=_intent(pdf, 3))
    resources = pdf.pages[0].Resources
    assert _is_icc(resources.ColorSpace.CS0[2], 4)
    assert _is_icc(resources.ColorSpace.CS1[2], 4)
    assert _is_icc(resources.ColorSpace.CS1[4].Colorants.Spot[2], 4)
    assert _is_icc(resources.XObject.Im0.ColorSpace[1], 4)
    assert _is_icc(resources.Pattern.P0.Shading.ColorSpace, 4)


@pytest.mark.parametrize(("components", "opm"), [(3, 0), (4, 1)])
def test_overprint_mode_1_cleared_only_when_cmyk_is_icc_characterized(components, opm):
    pdf = Pdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/Resources"] = Dictionary(
        ExtGState=Dictionary(G0=Dictionary(OP=True, op=True, OPM=1))
    )
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"/G0 gs 0 0 0 1 k 0 0 9 9 re f")
    normalize_resource_color_spaces(pdf, output_intent_profile=_intent(pdf, components))
    assert pdf.pages[0].Resources.ExtGState.G0.OPM == opm


def test_form_without_resources_gets_the_resources_it_inherited():
    pdf = Pdf.new()
    pdf.add_blank_page()
    form = _form(pdf, b"/G0 gs 0 0 0 1 K 0 0 m 9 9 l S")
    pdf.pages[0].obj["/Resources"] = Dictionary(
        ExtGState=Dictionary(G0=Dictionary(LW=3)), XObject=Dictionary(X0=form)
    )
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"/X0 Do")
    normalize_resource_color_spaces(pdf, output_intent_profile=_intent(pdf, 3))
    assert form.Resources.ExtGState.G0.LW == 3
    assert _is_icc(form.Resources.ColorSpace.DefaultCMYK, 4)
