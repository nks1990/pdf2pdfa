"""CLI batch suffix handling and --font path validation."""

from __future__ import annotations

from click.testing import CliRunner

from pdf2pdfa.cli import cli
from tests.fixtures import blank_pdf


def test_batch_rejects_empty_suffix(tmp_path):
    source = blank_pdf(tmp_path / "a.pdf")
    original = source.read_bytes()

    result = CliRunner().invoke(cli, ["batch", str(source), "--suffix", "", "--backend", "pikepdf"])

    assert result.exit_code == 2
    assert "suffix" in result.output
    assert source.read_bytes() == original


def test_batch_skips_inputs_that_already_carry_the_suffix(tmp_path):
    first = blank_pdf(tmp_path / "a.pdf")
    previous_output = blank_pdf(tmp_path / "a_pdfa.pdf")

    result = CliRunner().invoke(
        cli, ["batch", str(first), str(previous_output), "--backend", "pikepdf"]
    )

    assert result.exit_code == 0, result.output
    assert not (tmp_path / "a_pdfa_pdfa.pdf").exists()
    assert f"SKIPPED {previous_output}" in result.output
    assert f"Converted {first}" in result.output


def test_convert_rejects_missing_font(tmp_path):
    source = blank_pdf(tmp_path / "a.pdf")

    result = CliRunner().invoke(
        cli, ["convert", str(source), str(tmp_path / "o.pdf"), "--font", str(tmp_path / "typo.ttf")]
    )

    assert result.exit_code == 2
    assert "does not exist" in result.output
    assert not (tmp_path / "o.pdf").exists()


def test_batch_rejects_missing_font(tmp_path):
    source = blank_pdf(tmp_path / "a.pdf")

    result = CliRunner().invoke(cli, ["batch", str(source), "--font", str(tmp_path / "typo.ttf")])

    assert result.exit_code == 2
    assert "does not exist" in result.output
    assert not (tmp_path / "a_pdfa.pdf").exists()
