"""Orchestrator guards: in-place conversion, early validator check, metadata."""

from __future__ import annotations

from pathlib import Path

import pikepdf
import pytest
from pikepdf import Name, Pdf

from pdf2pdfa.backends import PikePDFBackend
from pdf2pdfa.orchestrator import ConversionError, ConversionOrchestrator
from pdf2pdfa.validator import ValidatorUnavailableError


def _source(path: Path, **docinfo: str) -> Path:
    pdf = Pdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"")
    for key, value in docinfo.items():
        pdf.docinfo[Name("/" + key)] = value
    pdf.save(path)
    return path


def test_output_equal_to_input_is_refused_and_input_untouched(tmp_path):
    source = _source(tmp_path / "a.pdf")
    original = source.read_bytes()
    with pytest.raises(ConversionError, match="same file"):
        ConversionOrchestrator().convert(source, tmp_path / "sub" / ".." / "a.pdf")
    assert source.read_bytes() == original


def test_validate_without_verapdf_fails_before_running_a_backend(tmp_path):
    source = _source(tmp_path / "a.pdf")
    orchestrator = ConversionOrchestrator(
        validate=True, verapdf_executable=str(tmp_path / "no-verapdf.bat")
    )

    class Spy(PikePDFBackend):
        calls = 0

        def convert(self, *args, **kwargs):
            Spy.calls += 1
            return super().convert(*args, **kwargs)

    orchestrator.fast = Spy()
    with pytest.raises(ValidatorUnavailableError):
        orchestrator.convert(source, tmp_path / "out.pdf")
    assert Spy.calls == 0
    assert not (tmp_path / "out.pdf").exists()


def test_fast_path_keeps_creation_date_creator_and_records_producer(tmp_path):
    source = _source(
        tmp_path / "a.pdf",
        CreationDate="D:20200102030405+01'00'",
        Creator="Original Writer 1.0",
    )
    output = tmp_path / "out.pdf"
    PikePDFBackend().convert(source, output, level="1b")

    with Pdf.open(output) as pdf:
        info = pdf.docinfo
        assert str(info[Name.CreationDate]).startswith("D:20200102030405")
        assert str(info[Name.Creator]) == "Original Writer 1.0"
        assert "pdf2pdfa" in str(info[Name.Producer])
        meta = pdf.open_metadata()
        assert meta["xmp:CreateDate"].startswith("2020-01-02T03:04:05")
        assert meta["xmp:CreatorTool"] == "Original Writer 1.0"
        assert "pdf2pdfa" in meta["pdf:Producer"]
        assert meta.get("xmp:MetadataDate")
