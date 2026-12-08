"""Backend contracts and shared result types."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


class BackendUnavailableError(RuntimeError):
    pass


class ConversionBackendError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class BackendResult:
    backend: str
    output_path: Path
    stdout: str = ""
    stderr: str = ""
    # Unembedded source /BaseFont (PDF name token) -> font file embedded for it.
    substituted_fonts: dict[str, str] = field(default_factory=dict)
