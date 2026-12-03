"""validate=None (default) validates when veraPDF is available and skips it when not."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner
from pikepdf import Dictionary, Name, Pdf

from pdf2pdfa import Converter
from pdf2pdfa.backends import GhostscriptBackend
from pdf2pdfa.cli import cli
from pdf2pdfa.orchestrator import ConversionError, ConversionOrchestrator
from pdf2pdfa.validator import ValidationResult, ValidatorUnavailableError, VeraPDFValidator
from tests.fixtures import blank_pdf


class _FakeValidator:
    def __init__(self, compliant: bool):
        self.compliant = compliant
        self.calls = 0

    def available(self):
        return True

    def validate(self, path, flavour):
        self.calls += 1
        return ValidationResult(compliant=self.compliant, flavour=flavour, failed_rules=("x-1",))


class _UnavailableBackend:
    name = "ghostscript"

    def available(self):
        return False


def _orchestrator(tmp_path, validate, validator=None) -> ConversionOrchestrator:
    orchestrator = ConversionOrchestrator(
        validate=validate, verapdf_executable=str(tmp_path / "no-verapdf.bat")
    )
    orchestrator.full = _UnavailableBackend()
    if validator is not None:
        orchestrator.validator = validator
    return orchestrator


def test_default_is_none():
    assert ConversionOrchestrator().validate_output is None
    assert Converter()._orchestrator.validate_output is None


def test_default_without_verapdf_publishes_unvalidated(tmp_path):
    output = tmp_path / "out.pdf"
    result = _orchestrator(tmp_path, None).convert(blank_pdf(tmp_path / "in.pdf"), output)
    assert result.validation is None
    assert output.is_file()


def test_default_with_verapdf_validates(tmp_path):
    validator = _FakeValidator(compliant=True)
    result = _orchestrator(tmp_path, None, validator).convert(
        blank_pdf(tmp_path / "in.pdf"), tmp_path / "out.pdf"
    )
    assert validator.calls == 1
    assert result.validation is not None and result.validation.compliant


def test_default_with_verapdf_refuses_noncompliant(tmp_path):
    output = tmp_path / "out.pdf"
    with pytest.raises(ConversionError, match="not compliant"):
        _orchestrator(tmp_path, None, _FakeValidator(compliant=False)).convert(
            blank_pdf(tmp_path / "in.pdf"), output
        )
    assert not output.exists()


def test_true_without_verapdf_raises(tmp_path):
    output = tmp_path / "out.pdf"
    with pytest.raises(ValidatorUnavailableError):
        _orchestrator(tmp_path, True).convert(blank_pdf(tmp_path / "in.pdf"), output)
    assert not output.exists()


def test_false_never_validates(tmp_path):
    validator = _FakeValidator(compliant=False)
    result = _orchestrator(tmp_path, False, validator).convert(
        blank_pdf(tmp_path / "in.pdf"), tmp_path / "out.pdf"
    )
    assert validator.calls == 0
    assert result.validation is None


@pytest.mark.parametrize("command", ["convert", "batch"])
@pytest.mark.parametrize(
    "flag, exit_code, note",
    [(None, 0, True), ("--no-validate", 0, False), ("--validate", 1, False)],
)
def test_cli_flag_pair(tmp_path, command, flag, exit_code, note):
    source = blank_pdf(tmp_path / "in.pdf")
    args = [command, str(source)] + ([str(tmp_path / "out.pdf")] if command == "convert" else [])
    args += ["--verapdf", str(tmp_path / "no-verapdf.bat"), "--ghostscript", str(tmp_path / "no-gs.exe")]
    args += [flag] if flag else []
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == exit_code, result.output
    assert ("not validated: veraPDF not found" in result.stderr) is note
    if exit_code == 0:
        assert "UNVERIFIED" in result.stdout


@pytest.mark.skipif(not VeraPDFValidator().available(), reason="needs veraPDF on PATH")
def test_default_does_not_publish_noncompliant_fast_path_output(tmp_path):
    # pikepdf keeps an image /OPI dictionary, which veraPDF rejects (1b 6.2.4-2).
    pdf = Pdf.new()
    pdf.add_blank_page()

    def image(**extra):
        img = pdf.make_stream(bytes([0, 0, 255] * 4))
        for key, value in dict(Type=Name.XObject, Subtype=Name.Image, Width=2, Height=2,
                               ColorSpace=Name.DeviceRGB, BitsPerComponent=8, **extra).items():
            img["/" + key] = value
        return img

    pdf.pages[0].obj["/Resources"] = Dictionary(
        XObject=Dictionary(X0=image(OPI=Dictionary({"/1.3": Dictionary(Type=Name.OPI, Version=1.3)})))
    )
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"q 200 0 0 200 100 100 cm /X0 Do Q")
    source = tmp_path / "in.pdf"
    pdf.save(source)

    output = tmp_path / "out.pdf"
    if GhostscriptBackend._discover() is None:  # no rewrite to fall back to: refused
        with pytest.raises(ConversionError, match="6.2.4-2"):
            Converter(level="1b").convert(source, output)
        assert not output.exists()
        return
    result = Converter(level="1b").convert(source, output)
    assert result.validation is not None and result.validation.compliant
    assert VeraPDFValidator().validate(output, "1b").compliant
    assert (result.backend, result.fallback_used) == ("ghostscript", True)
