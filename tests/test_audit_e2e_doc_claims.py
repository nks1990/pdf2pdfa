"""Back the docs/TESTING.md atomicity and security claims with real conversions."""

from __future__ import annotations

import pikepdf
import pytest

from pdf2pdfa.converter import Converter
from pdf2pdfa.fidelity import FidelityReport
from pdf2pdfa.orchestrator import ConversionError
from pdf2pdfa.security import PasswordRequiredError
from tests.fixtures import blank_pdf

SENTINEL = b"existing-output"


class _FailingFidelityChecker:
    def compare(self, source, candidate, source_fonts=None):
        return FidelityReport(
            passed=False,
            available=True,
            source_pages=1,
            candidate_pages=1,
            pages_compared=1,
            dpi=72,
            pixel_tolerance=0,
            max_mean_error=0.0,
            max_changed_pixel_ratio=0.0,
            reason="simulated drift",
        )


def test_strict_fidelity_failure_preserves_existing_output(tmp_path):
    source = blank_pdf(tmp_path / "source.pdf")
    output = tmp_path / "output.pdf"
    output.write_bytes(SENTINEL)

    conv = Converter(backend="pikepdf", fidelity="strict")
    conv._orchestrator.fidelity_checker = _FailingFidelityChecker()

    with pytest.raises(ConversionError, match="Visual fidelity check failed: simulated drift"):
        conv.convert(source, output)
    assert output.read_bytes() == SENTINEL


def test_wrong_password_fails_clearly_and_preserves_existing_output(tmp_path):
    source = tmp_path / "encrypted.pdf"
    with pikepdf.new() as pdf:
        pdf.add_blank_page()
        pdf.save(source, encryption=pikepdf.Encryption(owner="owner-secret", user="secret", R=6))
    output = tmp_path / "output.pdf"
    output.write_bytes(SENTINEL)

    with pytest.raises(PasswordRequiredError, match="missing or incorrect"):
        Converter(backend="pikepdf").convert(source, output, password="wrong")
    assert output.read_bytes() == SENTINEL
