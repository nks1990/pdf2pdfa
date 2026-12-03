"""Command line interface for pdf2pdfa."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import click

logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")

_LEVEL = click.Choice(["1b", "2b", "3b"], case_sensitive=False)
_BACKEND = click.Choice(["auto", "pikepdf", "ghostscript"], case_sensitive=False)
_FIDELITY = click.Choice(["off", "warn", "strict"], case_sensitive=False)
# With no --validate/--no-validate flag, validation silently depends on veraPDF being found.
_NOT_VALIDATED = "NOTE: output not validated: veraPDF not found ({})"


@click.group()
@click.option("--verbose", "-v", is_flag=True, help="Enable debug logging")
def cli(verbose: bool) -> None:
    """Convert PDFs to PDF/A with preflight, adaptive backends and validation."""
    if verbose:
        logging.getLogger("pdf2pdfa").setLevel(logging.DEBUG)
        logging.getLogger().setLevel(logging.DEBUG)


def _password(password_file: str | None) -> str | None:
    from .security import read_password_file

    if password_file:
        return read_password_file(password_file)
    return os.environ.get("PDF2PDFA_PASSWORD")


def _max_bytes(max_input_mib: int | None) -> int | None:
    return max_input_mib * 1024 * 1024 if max_input_mib is not None else None


def _converter(
    *,
    level: str,
    icc: str | None,
    backend: str,
    validate: bool | None,
    fidelity: str,
    allow_signature_invalidation: bool,
    ghostscript: str | None,
    verapdf: str,
    max_input_mib: int | None,
):
    from .converter import Converter

    return Converter(
        icc_path=icc,
        level=level,
        backend=backend.lower(),
        validate=validate,
        fidelity=fidelity.lower(),
        allow_signature_invalidation=allow_signature_invalidation,
        ghostscript_executable=ghostscript,
        verapdf_executable=verapdf,
        max_input_bytes=_max_bytes(max_input_mib),
    )


def _fidelity_label(result) -> str:
    report = result.fidelity
    if report is None:
        return "FIDELITY-OFF"
    if not report.available:
        return "FIDELITY-UNAVAILABLE"
    return "FIDELITY-PASS" if report.passed else "FIDELITY-WARN"


@cli.command("preflight")
@click.argument("input", type=click.Path(exists=True, dir_okay=False))
@click.option("--level", type=_LEVEL, default="1b", show_default=True)
@click.option("--json-output", is_flag=True, help="Emit machine-readable JSON")
@click.option(
    "--password-file",
    type=click.Path(exists=True, dir_okay=False),
    help="Read PDF password from a file; alternatively set PDF2PDFA_PASSWORD",
)
@click.option(
    "--max-input-mib",
    type=click.IntRange(min=1),
    default=None,
    help="Reject inputs larger than this size",
)
def preflight_cmd(
    input: str,
    level: str,
    json_output: bool,
    password_file: str | None,
    max_input_mib: int | None,
) -> None:
    """Inspect INPUT without modifying it."""
    from .preflight import analyze_pdf

    try:
        report = analyze_pdf(
            input,
            level,
            password=_password(password_file),
            max_input_bytes=_max_bytes(max_input_mib),
        )
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    if json_output:
        payload = {
            "level": report.level,
            "features": report.features,
            "issues": [
                {
                    "code": issue.code,
                    "severity": issue.severity.value,
                    "message": issue.message,
                    "repairable": issue.repairable,
                    "context": issue.context,
                }
                for issue in report.issues
            ],
        }
        click.echo(json.dumps(payload, indent=2, sort_keys=True))
        return

    click.echo(f"PDF/A-{report.level} preflight: {input}")
    if not report.issues:
        click.echo("  no conversion blockers detected")
    for issue in report.issues:
        click.echo(f"  {issue.severity.value.upper():7} {issue.code}: {issue.message}")


@cli.command()
@click.argument("input", type=click.Path(exists=True, dir_okay=False))
@click.argument("output", type=click.Path(dir_okay=False))
@click.option("--icc", type=click.Path(dir_okay=False), default=None, help="OutputIntent ICC profile")
@click.option(
    "--font",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help="Explicit font override for safe simple-font embedding",
)
@click.option("--level", type=_LEVEL, default="1b", show_default=True, help="PDF/A conformance level")
@click.option("--backend", type=_BACKEND, default="auto", show_default=True)
@click.option(
    "--validate/--no-validate",
    default=None,
    help="Require veraPDF compliance before publishing OUTPUT, or skip it "
    "[default: validate when veraPDF is found]",
)
@click.option(
    "--fidelity",
    type=_FIDELITY,
    default="off",
    show_default=True,
    help="Visual comparison: warn reports drift; strict blocks publication",
)
@click.option(
    "--allow-signature-invalidation",
    is_flag=True,
    help="Explicitly allow conversion of signed PDFs",
)
@click.option(
    "--ghostscript",
    type=click.Path(dir_okay=False),
    default=None,
    help="Ghostscript executable override",
)
@click.option("--verapdf", default="verapdf", show_default=True, help="veraPDF executable")
@click.option(
    "--password-file",
    type=click.Path(exists=True, dir_okay=False),
    help="Read PDF password from a file; alternatively set PDF2PDFA_PASSWORD",
)
@click.option(
    "--max-input-mib",
    type=click.IntRange(min=1),
    default=None,
    help="Reject inputs larger than this size",
)
def convert(
    input: str,
    output: str,
    icc: str | None,
    font: str | None,
    level: str,
    backend: str,
    validate: bool | None,
    fidelity: str,
    allow_signature_invalidation: bool,
    ghostscript: str | None,
    verapdf: str,
    password_file: str | None,
    max_input_mib: int | None,
) -> None:
    """Convert INPUT PDF to PDF/A OUTPUT."""
    conv = _converter(
        level=level,
        icc=icc,
        backend=backend,
        validate=validate,
        fidelity=fidelity,
        allow_signature_invalidation=allow_signature_invalidation,
        ghostscript=ghostscript,
        verapdf=verapdf,
        max_input_mib=max_input_mib,
    )
    try:
        result = conv.convert(
            input,
            output,
            font_path=font,
            password=_password(password_file),
        )
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc

    status = "VERIFIED" if result.validation is not None else "UNVERIFIED"
    fallback = ", fallback" if result.fallback_used else ""
    encrypted = ", decrypted" if result.source_was_encrypted else ""
    click.echo(
        f"Converted {input} -> {output} "
        f"(PDF/A-{result.level}, {result.backend}{fallback}{encrypted}, "
        f"{status}, {_fidelity_label(result)})"
    )
    for issue in result.preflight.issues:
        if issue.code == "embedded_files_removed":
            click.echo(f"NOTE: {issue.message}", err=True)
    if validate is None and result.validation is None:
        click.echo(_NOT_VALIDATED.format(verapdf), err=True)


@cli.command()
@click.argument("inputs", nargs=-1, type=click.Path(exists=True, dir_okay=False))
@click.option("--suffix", default="_pdfa", show_default=True, help="Suffix for output files")
@click.option("--icc", type=click.Path(dir_okay=False), default=None, help="OutputIntent ICC profile")
@click.option("--font", type=click.Path(exists=True, dir_okay=False), default=None)
@click.option("--level", type=_LEVEL, default="1b", show_default=True)
@click.option("--backend", type=_BACKEND, default="auto", show_default=True)
@click.option(
    "--validate/--no-validate",
    default=None,
    help="Require veraPDF compliance for every output, or skip it "
    "[default: validate when veraPDF is found]",
)
@click.option("--fidelity", type=_FIDELITY, default="off", show_default=True)
@click.option("--allow-signature-invalidation", is_flag=True)
@click.option("--ghostscript", type=click.Path(dir_okay=False), default=None)
@click.option("--verapdf", default="verapdf", show_default=True)
@click.option(
    "--password-file",
    type=click.Path(exists=True, dir_okay=False),
    help="Password shared by encrypted batch inputs; alternatively set PDF2PDFA_PASSWORD",
)
@click.option("--max-input-mib", type=click.IntRange(min=1), default=None)
def batch(
    inputs: tuple[str, ...],
    suffix: str,
    icc: str | None,
    font: str | None,
    level: str,
    backend: str,
    validate: bool | None,
    fidelity: str,
    allow_signature_invalidation: bool,
    ghostscript: str | None,
    verapdf: str,
    password_file: str | None,
    max_input_mib: int | None,
) -> None:
    """Convert multiple PDFs; return non-zero if any file fails."""
    if not inputs:
        raise click.UsageError("No input files specified.")
    if not suffix:
        raise click.BadParameter("must not be empty (it would overwrite the inputs)", param_hint="--suffix")

    conv = _converter(
        level=level,
        icc=icc,
        backend=backend,
        validate=validate,
        fidelity=fidelity,
        allow_signature_invalidation=allow_signature_invalidation,
        ghostscript=ghostscript,
        verapdf=verapdf,
        max_input_mib=max_input_mib,
    )
    password = _password(password_file)
    failures = 0
    unvalidated = False
    for inp in inputs:
        source = Path(inp)
        if source.stem.endswith(suffix):
            # Most likely an output of a previous batch run matched by the same glob.
            click.echo(f"SKIPPED {source}: name already ends with suffix '{suffix}'", err=True)
            continue
        output = source.with_stem(source.stem + suffix)
        try:
            result = conv.convert(source, output, font_path=font, password=password)
            status = "VERIFIED" if result.validation else "UNVERIFIED"
            unvalidated = unvalidated or result.validation is None
            click.echo(
                f"Converted {source} -> {output} "
                f"[{result.backend}, {status}, {_fidelity_label(result)}]"
            )
        except Exception as exc:
            failures += 1
            click.echo(f"FAILED {source}: {exc}", err=True)

    if validate is None and unvalidated:
        click.echo(_NOT_VALIDATED.format(verapdf), err=True)

    if failures:
        raise click.ClickException(f"{failures} conversion(s) failed")


if __name__ == "__main__":
    cli()
