"""Backend contracts and shared result types."""

from __future__ import annotations

from dataclasses import dataclass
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
