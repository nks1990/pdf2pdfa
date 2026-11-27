"""Audit regressions for OutputIntent ICC validation (icc.py).

The accepted device classes and colour spaces mirror veraPDF PDF/A-1 rule
6.2.2-1: (deviceClass == "prtr" || deviceClass == "mntr") &&
(colorSpace == "RGB " || colorSpace == "CMYK" || colorSpace == "GRAY").
"""

from __future__ import annotations

import base64
from importlib.resources import files
from pathlib import Path

import pikepdf
import pytest

from pdf2pdfa.icc import InvalidICCProfileError, embed_icc_profile, make_icc_stream, read_icc_profile


def _bundled(name: str) -> bytes:
    return base64.b64decode(Path(str(files("pdf2pdfa").joinpath(f"data/{name}.icc.b64"))).read_text())


def _patched(tmp_path, source: str, *, cls: bytes | None = None, space: bytes | None = None, extra=b""):
    data = bytearray(_bundled(source))
    if cls:
        data[12:16] = cls
    if space:
        data[16:20] = space
    path = tmp_path / f"{source}-{(cls or b'same').decode()}-{(space or b'same').decode().strip()}.icc"
    path.write_bytes(bytes(data) + extra)
    return path


@pytest.mark.parametrize(
    "source, cls, space",
    [
        ("sRGB", b"spac", b"XYZ "),
        ("sRGB", b"scnr", None),
        ("sRGB", b"abst", None),
        ("sRGB", None, b"Lab "),
        ("CMYK", None, None),  # bundled CMYK is an input ('scnr') profile
    ],
)
def test_output_intent_rejects_profiles_verapdf_rejects(tmp_path, source, cls, space):
    path = _patched(tmp_path, source, cls=cls, space=space)
    pdf = pikepdf.Pdf.new()

    with pytest.raises(InvalidICCProfileError, match="OutputIntent"):
        embed_icc_profile(pdf, path)
    assert "/OutputIntents" not in pdf.Root


@pytest.mark.parametrize(
    "source, cls",
    [("sRGB", None), ("sRGB", b"prtr"), ("CMYK", b"prtr")],
)
def test_output_intent_accepts_monitor_and_printer_profiles(tmp_path, source, cls):
    path = _patched(tmp_path, source, cls=cls)
    pdf = pikepdf.Pdf.new()

    embed_icc_profile(pdf, path)

    assert len(pdf.Root.OutputIntents) == 1


def test_bundled_cmyk_input_profile_still_usable_as_colour_space_profile():
    profile = read_icc_profile(Path(str(files("pdf2pdfa").joinpath("data/CMYK.icc.b64"))))
    assert profile.profile_class == "scnr"
    pdf = pikepdf.Pdf.new()
    stream = make_icc_stream(pdf, profile)
    assert int(stream.stream_dict["/N"]) == 4


def test_bytes_beyond_declared_profile_size_are_not_embedded(tmp_path):
    declared = len(_bundled("sRGB"))
    path = _patched(tmp_path, "sRGB", extra=b"X" * 5000)

    assert len(read_icc_profile(path).data) == declared
    pdf = pikepdf.Pdf.new()
    stream = embed_icc_profile(pdf, path)
    assert bytes(stream.read_bytes()) == _bundled("sRGB")
