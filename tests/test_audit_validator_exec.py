"""veraPDF execution: .bat resolution on Windows, real timeout, real run."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import time

import pytest

from pdf2pdfa.orchestrator import ConversionOrchestrator
from pdf2pdfa.validator import ValidationExecutionError, VeraPDFValidator
from tests.fixtures import blank_pdf

_XML = "<report><validationReport isCompliant='true'><details passedChecks='7' failedChecks='0'/></validationReport></report>"


@pytest.mark.skipif(os.name != "nt", reason="the .bat lookup problem is Windows-only")
def test_bat_wrapper_found_on_path_is_executed(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "verapdf.bat").write_text(f"@echo off\necho {_XML.replace('<', '^<').replace('>', '^>')}\n", encoding="ascii")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF")

    result = VeraPDFValidator().validate(pdf, "2b")

    assert result.compliant is True
    assert result.passed_checks == 7


def test_timeout_kills_wrapper_children(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    if os.name == "nt":
        tool = bindir / "verapdf.bat"
        tool.write_text("@echo off\nping -n 8 127.0.0.1 >nul\necho ^<x/^>\n", encoding="ascii")
    else:
        tool = bindir / "verapdf"
        tool.write_text("#!/bin/sh\nsleep 8\necho '<x/>'\n")
        tool.chmod(0o755)
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF")

    started = time.monotonic()
    with pytest.raises(ValidationExecutionError, match="timed out after 1s"):
        VeraPDFValidator(str(tool), timeout=1).validate(pdf, "1b")
    assert time.monotonic() - started < 4


@pytest.mark.skipif(shutil.which("verapdf") is None, reason="veraPDF not on PATH")
def test_real_verapdf_validates_converted_sample(tmp_path):
    output = tmp_path / "out.pdf"
    ConversionOrchestrator(backend="pikepdf").convert(
        blank_pdf(tmp_path / "in.pdf"), output, level="2b"
    )

    result = VeraPDFValidator().validate(output, "2b")

    assert result.compliant is True, result.failed_rules
    assert result.failed_checks == 0
    assert result.passed_checks > 0
