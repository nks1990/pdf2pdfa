"""font_path must never be silently dropped by the Ghostscript full rewrite."""

from __future__ import annotations

from pathlib import Path

import pytest
from pikepdf import Pdf

from pdf2pdfa.backends import BackendResult, ConversionBackendError
from pdf2pdfa.orchestrator import ConversionError, ConversionOrchestrator


class _FakeFull:
    name = "ghostscript"

    def __init__(self):
        self.calls = 0

    def available(self):
        return True

    def convert(self, input_path, output_path, **kwargs):
        self.calls += 1
        Path(output_path).write_bytes(Path(input_path).read_bytes())
        return BackendResult(self.name, Path(output_path))


class _FailingFast:
    name = "pikepdf"

    def available(self):
        return True

    def convert(self, input_path, output_path, **kwargs):
        raise ConversionBackendError("simulated fast-path failure")


def _pdf(path: Path, content: bytes = b"") -> Path:
    pdf = Pdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(content)
    pdf.save(path)
    return path


@pytest.fixture
def font(tmp_path) -> Path:
    path = tmp_path / "user.ttf"
    path.write_bytes(b"not inspected by the fake backends")
    return path


def _orchestrator(backend: str) -> tuple[ConversionOrchestrator, _FakeFull]:
    # The fake rewrite copies a non-PDF/A input: nothing here is about validation.
    orchestrator = ConversionOrchestrator(backend=backend, validate=False)
    full = _FakeFull()
    orchestrator.full = full
    return orchestrator, full


def test_missing_font_file_is_refused_up_front(tmp_path):
    orchestrator, full = _orchestrator("auto")
    with pytest.raises(ConversionError, match="Font file does not exist"):
        orchestrator.convert(_pdf(tmp_path / "in.pdf"), tmp_path / "out.pdf",
                             font_path=tmp_path / "missing.ttf")
    assert full.calls == 0


def test_explicit_ghostscript_with_font_is_refused(tmp_path, font):
    orchestrator, full = _orchestrator("ghostscript")
    with pytest.raises(ConversionError, match="font_path"):
        orchestrator.convert(_pdf(tmp_path / "in.pdf"), tmp_path / "out.pdf", font_path=font)
    assert full.calls == 0
    assert not (tmp_path / "out.pdf").exists()


def test_auto_routing_to_full_rewrite_with_font_is_refused(tmp_path, font):
    # DeviceCMYK content with the default sRGB OutputIntent requires the rewrite.
    source = _pdf(tmp_path / "in.pdf", b"0 0 0 1 k 0 0 10 10 re f")
    orchestrator, full = _orchestrator("auto")
    with pytest.raises(ConversionError, match="font_path"):
        orchestrator.convert(source, tmp_path / "out.pdf", font_path=font)
    assert full.calls == 0


def test_fallback_after_fast_path_error_with_font_is_refused(tmp_path, font):
    orchestrator, full = _orchestrator("auto")
    orchestrator.fast = _FailingFast()
    with pytest.raises(ConversionError, match="font_path") as info:
        orchestrator.convert(_pdf(tmp_path / "in.pdf"), tmp_path / "out.pdf", font_path=font)
    assert full.calls == 0
    assert isinstance(info.value.__context__, ConversionBackendError)


def test_full_rewrite_without_font_still_runs(tmp_path):
    orchestrator, full = _orchestrator("ghostscript")
    result = orchestrator.convert(_pdf(tmp_path / "in.pdf"), tmp_path / "out.pdf")
    assert full.calls == 1
    assert result.backend == "ghostscript"
