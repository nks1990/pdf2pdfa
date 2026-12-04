"""Ghostscript backend: output path, non-ASCII paths and timeouts.

Real Ghostscript is not required: a stand-in executable records its argv and
the generated PDFA_def.ps, and writes a placeholder PDF to -sOutputFile.
"""

from __future__ import annotations

from importlib.resources import files
import json
import os
from pathlib import Path
import sys
import tempfile
import time

import pikepdf
import pytest

from pdf2pdfa.backends.base import ConversionBackendError
from pdf2pdfa.backends.ghostscript import GhostscriptBackend
from pdf2pdfa.icc import read_icc_profile

# The backend opens a PDF/A output to repair it, so that placeholder is a real one-page PDF.
_PDFA_OUTPUT = (b"%PDF-1.7 fake pdfaid:part\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
                b"2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
                b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 1 1]>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n")

_FAKE_GS = r'''
import json, pathlib, sys
args = sys.argv[1:]
FAKE_OUTPUT = b"%PDF-1.7 fake" if "plain" in pathlib.Path(sys.argv[0]).parent.name else PDFA_OUTPUT
out = next(a.split("=", 1)[1] for a in args if a.startswith("-sOutputFile="))
ps = next(a for a in args if a.endswith("PDFA_def.ps"))
pathlib.Path(sys.argv[0]).with_name("record.json").write_text(
    json.dumps({"args": args, "ps": pathlib.Path(ps).read_bytes().decode("latin-1")}),
    encoding="utf-8",
)
# pdfaid:part is what marks an output that Ghostscript kept PDF/A.
pathlib.Path(out).write_bytes(FAKE_OUTPUT)
'''


def _fake_gs(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "fake_gs.py"
    script.write_text(f"PDFA_OUTPUT = {_PDFA_OUTPUT!r}\n" + _FAKE_GS, encoding="utf-8")
    if os.name == "nt":
        launcher = directory / "gs.bat"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="mbcs")
    else:
        launcher = directory / "gs"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(0o755)
    return launcher


def _record(launcher: Path) -> dict:
    return json.loads(launcher.with_name("record.json").read_text(encoding="utf-8"))


def _source(tmp_path: Path) -> Path:
    # A parseable PDF: the backend strips forbidden actions with pikepdf first.
    source = tmp_path / "in.pdf"
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page()
    pdf.save(source)
    return source


def _ps_hex_string(ps: str, key: str) -> bytes:
    line = next(l for l in ps.splitlines() if l.startswith(f"/{key} "))
    return bytes.fromhex(line[line.index("<") + 1 : line.index(">")])


def test_ghostscript_writes_directly_to_requested_output(tmp_path):
    launcher = _fake_gs(tmp_path / "bin")
    output = tmp_path / "dest" / "out.pdf"

    result = GhostscriptBackend(str(launcher)).convert(
        _source(tmp_path), output, level="2b"
    )

    assert f"-sOutputFile={output.resolve()}" in _record(launcher)["args"]
    assert result.output_path == output.resolve()
    assert output.read_bytes() == _PDFA_OUTPUT


@pytest.mark.skipif(os.name != "nt", reason="UNC admin share is Windows-only")
def test_ghostscript_output_on_another_volume(tmp_path):
    # \\localhost\C$\... is a different volume for MoveFileEx: os.replace from
    # %TEMP% to it fails with WinError 17, exactly like a D: or network target.
    drive, rest = os.path.splitdrive(str(tmp_path))
    unc_dir = Path(rf"\\localhost\{drive[0]}${rest}")
    if not unc_dir.is_dir():
        pytest.skip("administrative share \\\\localhost\\C$ not reachable")
    launcher = _fake_gs(tmp_path / "bin")
    output = unc_dir / "out.pdf"

    GhostscriptBackend(str(launcher)).convert(_source(tmp_path), output, level="2b")

    assert (tmp_path / "out.pdf").read_bytes() == _PDFA_OUTPUT


def test_non_ascii_temp_dir_and_icc_name(tmp_path, monkeypatch):
    launcher = _fake_gs(tmp_path / "bin")
    temp_root = tmp_path / "tmp-\u00e8"
    temp_root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_root))
    srgb = read_icc_profile(Path(str(files("pdf2pdfa").joinpath("data/sRGB.icc.b64"))))
    icc = tmp_path / "profilo_\u00e8 (v2).icc"
    icc.write_bytes(srgb.data)

    GhostscriptBackend(str(launcher)).convert(
        _source(tmp_path), tmp_path / "out.pdf", level="2b", icc_profile=icc
    )

    record = _record(launcher)
    ps = record["ps"]
    ps.encode("ascii")  # the definition file must stay pure ASCII
    icc_arg = next(a for a in record["args"] if a.startswith("--permit-file-read="))
    materialized = icc_arg.split("=", 1)[1]
    assert "tmp-\u00e8" in materialized
    # The PostScript string carries exactly the UTF-8 bytes of the path that is
    # also passed on the command line.
    assert _ps_hex_string(ps, "ICCProfile") == materialized.encode("utf-8")
    assert "/OutputConditionIdentifier (profilo__ \\(v2\\))" in ps


def _slow_tool(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        launcher = directory / "slow.bat"
        # ping is a grandchild of the cmd.exe that subprocess starts.
        launcher.write_text("@echo off\nping -n 8 127.0.0.1 >nul\n", encoding="ascii")
    else:
        launcher = directory / "slow"
        launcher.write_text("#!/bin/sh\nsleep 8\n")
        launcher.chmod(0o755)
    return launcher


def test_ghostscript_timeout_kills_wrapper_children(tmp_path):
    backend = GhostscriptBackend(str(_slow_tool(tmp_path / "bin")), timeout=1)

    started = time.monotonic()
    with pytest.raises(ConversionBackendError, match="timed out after 1s"):
        backend.convert(_source(tmp_path), tmp_path / "out.pdf", level="2b")
    assert time.monotonic() - started < 4
