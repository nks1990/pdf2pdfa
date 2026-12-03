"""Adaptive PDF/A conversion orchestration.

The orchestrator is deliberately conservative: it preserves already-valid
files, uses pikepdf only for object-level repairs proven safe by preflight, and
falls back to a full Ghostscript rewrite for features that require rendering or
reconstruction. Validation runs by default when veraPDF is available
(``validate=None``); when validation or strict fidelity checking is in force,
no candidate is published until those gates pass.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path
import shutil
import tempfile
from typing import Literal

from .backends import (
    BackendUnavailableError,
    ConversionBackendError,
    GhostscriptBackend,
    PikePDFBackend,
)
from .fidelity import (
    FidelityError,
    FidelityMode,
    FidelityReport,
    FidelityUnavailableError,
    VisualFidelityChecker,
)
from .icc import DEFAULT_ICC_PROFILE, read_output_intent_profile
from .model import PreflightReport
from .preflight import analyze_pdf
from .profiles import get_policy
from .security import decrypt_to_file, validate_input_file
from .validator import ValidationResult, ValidatorUnavailableError, VeraPDFValidator

BackendChoice = Literal["auto", "pikepdf", "ghostscript"]

logger = logging.getLogger(__name__)


class ConversionError(RuntimeError):
    pass


class SignatureInvalidationError(ConversionError):
    pass


@dataclass(frozen=True, slots=True)
class ConversionResult:
    output_path: Path
    level: str
    backend: str
    preflight: PreflightReport
    validation: ValidationResult | None
    fidelity: FidelityReport | None = None
    fallback_used: bool = False
    source_was_already_compliant: bool = False
    source_was_encrypted: bool = False


def _claim_matches(report: PreflightReport, level: str) -> bool:
    claim = report.features.get("existing_pdfa_claim") or {}
    return (
        str(claim.get("part", "")) == level[0]
        and str(claim.get("conformance", "")).upper() == level[1].upper()
    )


# Preflight findings neither backend can repair without losing or exposing content.
_UNREPAIRABLE = {
    "unnamed_embedded_files",
    "hidden_annotations",
    "missing_appearances",
    "forbidden_annotations",
    "annotation_transparency",
    "need_appearances",
    "transfer_functions",
    "hidden_optional_content",
    "broken_font_program",
}

_ICC_DEVICE_FAMILY = {"RGB ": "/DeviceRGB", "CMYK": "/DeviceCMYK", "GRAY": "/DeviceGray"}


def _requires_full_rewrite(
    report: PreflightReport, *, output_intent_family: str | None = "/DeviceRGB"
) -> bool:
    """*output_intent_family* defaults to that of the bundled sRGB OutputIntent."""
    repair_codes = {
        "javascript",
        "forbidden_actions",
        "transparency",
        "digital_signature",
    }
    if any(issue.code in repair_codes for issue in report.issues):
        return True
    # PDF/A (19005-1 6.2.3.3, checked with veraPDF): a device colour space is
    # only allowed when the OutputIntent has the same family; DeviceGray is
    # allowed with any OutputIntent.
    allowed = {output_intent_family, "/DeviceGray"}
    if set(report.features.get("content_device_colors") or ()) - allowed:
        return True
    if int(report.features.get("type0_fonts", 0) or 0) > 0:
        return True
    if int(report.features.get("complex_fonts", 0) or 0) > 0:
        return True
    # The fast path keeps embedded fonts as they are; Ghostscript re-embeds them.
    if int(report.features.get("font_defects", 0) or 0) > 0:
        return True
    # pikepdf cannot edit an inline image in place; Ghostscript rewrites it.
    if report.features.get("inline_image_interpolate"):
        return True
    return False


class ConversionOrchestrator:
    def __init__(
        self,
        *,
        backend: BackendChoice = "auto",
        validate: bool | None = None,
        fidelity: FidelityMode = "off",
        allow_signature_invalidation: bool = False,
        ghostscript_executable: str | None = None,
        verapdf_executable: str = "verapdf",
        timeout: int = 300,
        max_input_bytes: int | None = None,
        fidelity_dpi: int = 120,
        fidelity_pixel_tolerance: int = 96,
        fidelity_max_mean_error: float = 10.0,
        fidelity_max_changed_pixel_ratio: float = 0.05,
    ) -> None:
        if backend not in ("auto", "pikepdf", "ghostscript"):
            raise ValueError("backend must be one of: auto, pikepdf, ghostscript")
        if fidelity not in ("off", "warn", "strict"):
            raise ValueError("fidelity must be one of: off, warn, strict")
        if max_input_bytes is not None and max_input_bytes <= 0:
            raise ValueError("max_input_bytes must be positive when provided")
        self.backend = backend
        self.validate_output = validate
        self.fidelity_mode = fidelity
        self.allow_signature_invalidation = allow_signature_invalidation
        self.max_input_bytes = max_input_bytes
        self.fast = PikePDFBackend()
        self.full = GhostscriptBackend(ghostscript_executable, timeout=timeout)
        self.validator = VeraPDFValidator(verapdf_executable, timeout=timeout)
        self.fidelity_checker = VisualFidelityChecker(
            ghostscript_executable,
            timeout=timeout,
            dpi=fidelity_dpi,
            pixel_tolerance=fidelity_pixel_tolerance,
            max_mean_error=fidelity_max_mean_error,
            max_changed_pixel_ratio=fidelity_max_changed_pixel_ratio,
        )

    def _refuse_ignored_font(self, backend: object, font_path: str | Path | None) -> None:
        # The Ghostscript backend does its own font resolution and drops
        # font_path; running it would silently ignore the user's font.
        if font_path is not None and backend is self.full:
            raise ConversionError(
                f"font_path {font_path} cannot be honoured: the conversion needs the "
                "Ghostscript full rewrite, which does not use a user font"
            )

    def _check_fidelity(self, source: Path, candidate: Path) -> FidelityReport | None:
        if self.fidelity_mode == "off":
            return None
        checker = self.fidelity_checker
        try:
            report = checker.compare(source, candidate)
        except FidelityUnavailableError as exc:
            if self.fidelity_mode == "strict":
                raise ConversionError(str(exc)) from exc
            return FidelityReport.unavailable(
                str(exc),
                dpi=checker.dpi,
                pixel_tolerance=checker.pixel_tolerance,
                max_mean_error=checker.max_mean_error,
                max_changed_pixel_ratio=checker.max_changed_pixel_ratio,
            )
        except FidelityError as exc:
            if self.fidelity_mode == "strict":
                raise ConversionError(f"Visual fidelity check failed: {exc}") from exc
            return FidelityReport.unavailable(
                str(exc),
                dpi=checker.dpi,
                pixel_tolerance=checker.pixel_tolerance,
                max_mean_error=checker.max_mean_error,
                max_changed_pixel_ratio=checker.max_changed_pixel_ratio,
            )

        if self.fidelity_mode == "strict" and not report.passed:
            raise ConversionError(
                "Visual fidelity check failed: "
                f"{report.reason or 'rendered output changed beyond tolerance'}"
            )
        return report

    def convert(
        self,
        input_path: str | Path,
        output_path: str | Path,
        *,
        level: str = "1b",
        icc_profile: str | Path | None = None,
        font_path: str | Path | None = None,
        password: str | bytes | None = None,
    ) -> ConversionResult:
        policy = get_policy(level)
        input_path = validate_input_file(input_path, max_bytes=self.max_input_bytes)
        output_path = Path(output_path).expanduser().resolve()
        if output_path.exists() and output_path.samefile(input_path):
            raise ConversionError(
                f"Output path is the same file as the input ({input_path}); "
                "refusing to overwrite the original"
            )
        if font_path is not None and not Path(font_path).is_file():
            raise ConversionError(f"Font file does not exist: {font_path}")
        if self.validate_output and not self.validator.available():
            raise ValidatorUnavailableError(
                "veraPDF is required for validate=True but was not found: "
                f"{self.validator.executable}"
            )
        # None (the default): validate whenever veraPDF is available.
        validate = (
            self.validator.available() if self.validate_output is None else self.validate_output
        )
        output_path.parent.mkdir(parents=True, exist_ok=True)
        icc_profile = icc_profile or DEFAULT_ICC_PROFILE
        output_intent_family = _ICC_DEVICE_FAMILY.get(
            read_output_intent_profile(str(icc_profile)).color_space
        )

        report = analyze_pdf(
            input_path,
            policy.level,
            password=password,
            max_input_bytes=self.max_input_bytes,
        )
        encrypted = bool(report.features.get("encrypted"))
        if report.features.get("signed") and not self.allow_signature_invalidation:
            raise SignatureInvalidationError(
                "Input contains a digital signature. Conversion would invalidate it; "
                "set allow_signature_invalidation=True only if that is intentional."
            )

        if validate and not encrypted and _claim_matches(report, policy.level):
            existing = self.validator.validate(input_path, policy.level)
            if existing.compliant:
                with tempfile.TemporaryDirectory(
                    prefix="pdf2pdfa-", dir=output_path.parent
                ) as tempdir:
                    candidate = Path(tempdir) / "candidate.pdf"
                    shutil.copy2(input_path, candidate)
                    os.replace(candidate, output_path)
                return ConversionResult(
                    output_path=output_path,
                    level=policy.level,
                    backend="passthrough",
                    preflight=report,
                    validation=existing,
                    fidelity=None,
                    source_was_already_compliant=True,
                    source_was_encrypted=False,
                )

        if any(issue.code == "embedded_files" for issue in report.issues):
            # A portfolio or an attachment annotation: removing it changes the view.
            raise ConversionError(
                f"Input has embedded files, which PDF/A-{policy.level} does not permit; "
                "remove them first or convert to 3b"
            )
        for issue in report.issues:
            if issue.code == "embedded_files_removed":
                logger.warning(issue.message)
        refused = [issue.message for issue in report.issues if issue.code in _UNREPAIRABLE]
        if refused:
            raise ConversionError(
                f"Input cannot be made PDF/A-{policy.level} compliant: {' '.join(refused)}"
            )

        rewrite_required = _requires_full_rewrite(
            report, output_intent_family=output_intent_family
        )
        if self.backend == "pikepdf" and rewrite_required:
            raise ConversionError(
                "Preflight found features that cannot be repaired safely by the pikepdf fast path"
            )

        if self.backend == "ghostscript":
            selected = self.full
        elif self.backend == "pikepdf":
            selected = self.fast
        else:
            selected = self.full if rewrite_required else self.fast

        if not selected.available():
            reason = " (preflight requires a full rewrite)" if rewrite_required else ""
            raise BackendUnavailableError(
                f"Selected backend '{selected.name}' is unavailable{reason}"
            )

        fallback_used = False
        fidelity_report: FidelityReport | None = None
        with tempfile.TemporaryDirectory(
            prefix="pdf2pdfa-", dir=output_path.parent
        ) as tempdir_name:
            tempdir = Path(tempdir_name)
            backend_input = input_path
            if encrypted:
                backend_input = decrypt_to_file(
                    input_path,
                    tempdir / "decrypted-input.pdf",
                    password=password,
                )

            candidate = tempdir / "candidate.pdf"
            self._refuse_ignored_font(selected, font_path)
            try:
                selected.convert(
                    backend_input,
                    candidate,
                    level=policy.level,
                    icc_profile=icc_profile,
                    font_path=font_path,
                )
            except (ConversionBackendError, BackendUnavailableError):
                if self.backend != "auto" or selected is self.full or not self.full.available():
                    raise
                selected = self.full
                fallback_used = True
                self._refuse_ignored_font(selected, font_path)
                selected.convert(
                    backend_input,
                    candidate,
                    level=policy.level,
                    icc_profile=icc_profile,
                    font_path=font_path,
                )

            validation = self.validator.validate(candidate, policy.level) if validate else None
            if validation is not None and not validation.compliant:
                if self.backend == "auto" and selected is self.fast and self.full.available():
                    selected = self.full
                    fallback_used = True
                    self._refuse_ignored_font(selected, font_path)
                    candidate.unlink(missing_ok=True)
                    selected.convert(
                        backend_input,
                        candidate,
                        level=policy.level,
                        icc_profile=icc_profile,
                        font_path=font_path,
                    )
                    validation = self.validator.validate(candidate, policy.level)
                if validation is not None and not validation.compliant:
                    raise ConversionError(
                        f"Candidate is not compliant with PDF/A-{policy.level}: "
                        f"{validation.failed_checks} veraPDF check(s) failed "
                        f"({', '.join(validation.failed_rules)})"
                    )

            if not candidate.is_file() or candidate.stat().st_size == 0:
                raise ConversionError("Conversion backend did not produce a PDF candidate")

            fidelity_report = self._check_fidelity(backend_input, candidate)
            os.replace(candidate, output_path)

        return ConversionResult(
            output_path=output_path,
            level=policy.level,
            backend=selected.name,
            preflight=report,
            validation=validation,
            fidelity=fidelity_report,
            fallback_used=fallback_used,
            source_was_encrypted=encrypted,
        )
