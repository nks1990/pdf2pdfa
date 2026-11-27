"""Device colour that the pikepdf fast path cannot make PDF/A compliant.

PDF/A-1 6.2.3.3 (checked with veraPDF): DeviceRGB needs an RGB OutputIntent,
DeviceCMYK a CMYK one, DeviceGray is accepted with either.
"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path

import pikepdf
import pytest
from pikepdf import Array, Dictionary, Name, Pdf, String

from pdf2pdfa.backends import BackendUnavailableError, PikePDFBackend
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
    assert _requires_full_rewrite(report, output_intent_family="/DeviceRGB") is False


@pytest.mark.parametrize(
    ("content", "oi_family", "rewrite"),
    [
        (b"0 0 0 1 k 0 0 10 10 re f", "/DeviceRGB", True),
        (b"0 0 0 1 k 0 0 10 10 re f", "/DeviceCMYK", False),
        (b"1 0 0 rg 0 0 10 10 re f", "/DeviceRGB", False),
        (b"1 0 0 rg 0 0 10 10 re f", "/DeviceCMYK", True),
        (b"0.5 g 0 0 10 10 re f", "/DeviceRGB", False),
        (b"0.5 g 0 0 10 10 re f", "/DeviceCMYK", False),
    ],
)
def test_rewrite_only_when_device_family_differs_from_output_intent(
    tmp_path, content, oi_family, rewrite
):
    report = analyze_pdf(_page_pdf(tmp_path / "in.pdf", content), "1b")
    assert _requires_full_rewrite(report, output_intent_family=oi_family) is rewrite


def test_cmyk_content_with_rgb_intent_fails_without_ghostscript(tmp_path):
    source = _page_pdf(tmp_path / "in.pdf", b"0 0 0 1 k 0 0 10 10 re f")
    output = tmp_path / "out.pdf"
    orchestrator = ConversionOrchestrator(ghostscript_executable=str(tmp_path / "no-gs.exe"))
    with pytest.raises(BackendUnavailableError, match="ghostscript"):
        orchestrator.convert(source, output, level="1b")
    assert not output.exists()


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
