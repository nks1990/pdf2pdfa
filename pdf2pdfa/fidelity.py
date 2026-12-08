"""Optional visual fidelity verification for converted PDFs.

The checker renders source and candidate through the same Ghostscript raster
pipeline, then compares the resulting page images. It is deliberately
orthogonal to PDF/A validation: veraPDF answers "is it conforming?", while
this module answers "did the rendered appearance materially change?".
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Literal

from pikepdf import Name, Pdf

from ._process import run_bounded
from .backends.ghostscript import GhostscriptBackend
from .fonts import _reachable_fonts


FidelityMode = Literal["off", "warn", "strict"]


class FidelityError(RuntimeError):
    """Base class for visual-fidelity failures."""


class FidelityUnavailableError(FidelityError):
    """Raised when the optional visual-fidelity stack is unavailable."""


TILE_SIZE = 16  # px; 16 px at the default 120 dpi is about 3.4 mm, a few glyphs
SUPERSAMPLE = 2  # render at dpi * SUPERSAMPLE, then box-average down to dpi


@dataclass(frozen=True, slots=True)
class PageFidelity:
    """Per-pixel error is how far a pixel lies outside the range of the other
    render's 3x3 neighbourhood, taken both ways, max over R, G, B. A glyph or
    hairline that the rasteriser put 1 px off costs nothing; ink that appears,
    disappears or changes colour costs its full difference.

    mean_error: worst TILE_SIZE x TILE_SIZE tile's mean per-pixel error.
    changed_pixel_ratio: worst tile's share of pixels whose error exceeds
        pixel_tolerance (edge tiles use the pixels they contain).
    max_error: largest per-pixel error on the page.
    """

    page: int
    width: int
    height: int
    mean_error: float
    changed_pixel_ratio: float
    max_error: int
    passed: bool


@dataclass(frozen=True, slots=True)
class FidelityReport:
    passed: bool
    available: bool
    source_pages: int
    candidate_pages: int
    pages_compared: int
    dpi: int
    pixel_tolerance: int
    max_mean_error: float
    max_changed_pixel_ratio: float
    pages: tuple[PageFidelity, ...] = ()
    reason: str | None = None

    @classmethod
    def unavailable(
        cls,
        reason: str,
        *,
        dpi: int,
        pixel_tolerance: int,
        max_mean_error: float,
        max_changed_pixel_ratio: float,
    ) -> "FidelityReport":
        return cls(
            passed=False,
            available=False,
            source_pages=0,
            candidate_pages=0,
            pages_compared=0,
            dpi=dpi,
            pixel_tolerance=pixel_tolerance,
            max_mean_error=max_mean_error,
            max_changed_pixel_ratio=max_changed_pixel_ratio,
            pages=(),
            reason=reason,
        )


def _ps_string(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _rename_substituted_fonts(
    source: Path, fonts: dict[str, str], output_dir: Path
) -> tuple[Path, dict[str, str]]:
    """Copy *source* with each substituted font under a name of its own.

    Ghostscript keeps duplicate font-map keys and finds either one, so a
    standard name mapped next to Fontmap.GS may still get Ghostscript's own
    substitute; a name no other map holds has exactly one entry.
    """
    keys = {name: f"/PDF2PDFA-Substitute-{index}" for index, name in enumerate(fonts)}
    copy = output_dir / "source-fonts.pdf"
    with Pdf.open(source) as pdf:
        for font in _reachable_fonts(pdf):
            base_font = font.get("/BaseFont")
            if isinstance(base_font, Name) and base_font.unparse().decode("ascii") in keys:
                font["/BaseFont"] = Name(keys[base_font.unparse().decode("ascii")])
        pdf.save(copy)
        if pdf.get_warnings():
            # qpdf had to repair the source: its copy is its own reading, not an
            # independent reference, so the original is rendered as before.
            return source, {}
    return copy, {keys[name]: path for name, path in fonts.items()}


def _open_page(Image, path: Path, page: int):
    try:
        return Image.open(path)
    except Image.DecompressionBombError as exc:
        raise FidelityError(
            f"Rendered page {page} is too large to compare: {exc}"
        ) from exc


class VisualFidelityChecker:
    """Compare source/candidate page renders with bounded raster tolerances.

    A page passes when no tile has a mean per-pixel error above max_mean_error
    and no tile has more than max_changed_pixel_ratio of its pixels with an
    error above pixel_tolerance (see PageFidelity). Small tiles make a
    localized change (a dropped word or logo) fail even when it is small
    page-wide. Pages render as a viewer shows them (-dPrinted=false), so
    annotation appearances that differ only in print mode are not compared.
    """

    def __init__(
        self,
        executable: str | None = None,
        *,
        timeout: int = 300,
        dpi: int = 120,
        pixel_tolerance: int = 96,
        max_mean_error: float = 10.0,
        max_changed_pixel_ratio: float = 0.05,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        if dpi <= 0:
            raise ValueError("dpi must be positive")
        if not 0 <= pixel_tolerance <= 255:
            raise ValueError("pixel_tolerance must be between 0 and 255")
        if max_mean_error < 0:
            raise ValueError("max_mean_error must be non-negative")
        if not 0 <= max_changed_pixel_ratio <= 1:
            raise ValueError("max_changed_pixel_ratio must be between 0 and 1")
        self.executable = executable or GhostscriptBackend._discover()
        self.timeout = timeout
        self.dpi = dpi
        self.pixel_tolerance = pixel_tolerance
        self.max_mean_error = max_mean_error
        self.max_changed_pixel_ratio = max_changed_pixel_ratio

    def available(self) -> bool:
        if not self.executable:
            return False
        return bool(shutil.which(self.executable) or Path(self.executable).is_file())

    @staticmethod
    def _pillow():
        try:
            from PIL import Image, ImageChops, ImageFilter
        except ImportError as exc:
            raise FidelityUnavailableError(
                "Visual fidelity checking requires Pillow; install pdf2pdfa[fidelity]"
            ) from exc
        return Image, ImageChops, ImageFilter

    def _render(
        self, pdf_path: Path, output_dir: Path, stem: str, fonts: dict[str, str]
    ) -> list[Path]:
        if not self.available():
            raise FidelityUnavailableError(
                "Visual fidelity checking requires Ghostscript (gs/gswin*c)"
            )

        font_args = []
        if fonts:
            # Draw each unembedded font with the program the converter embedded
            # for it; a font map only reaches fonts Ghostscript must look up.
            files = {name: Path(path).resolve() for name, path in fonts.items()}
            fontmap = output_dir / f"{stem}.Fontmap"
            fontmap.write_text(
                "".join(
                    f"{name} ({_ps_string(path.as_posix())}) ;\n" for name, path in files.items()
                ),
                encoding="utf-8",
            )
            # -sFONTMAP replaces the default map; list it too so other names resolve as before.
            font_args = [f"-sFONTMAP={fontmap}{os.pathsep}Fontmap.GS"] + [
                f"--permit-file-read={path}" for path in dict.fromkeys(files.values())
            ]

        pattern = output_dir / f"{stem}-%04d.png"
        cmd = [
            str(self.executable),
            "-dSAFER",
            *font_args,
            "-dBATCH",
            "-dNOPAUSE",
            "-dQUIET",
            "-sDEVICE=png16m",
            f"-r{self.dpi * SUPERSAMPLE}",
            "-dTextAlphaBits=4",
            "-dGraphicsAlphaBits=4",
            # Viewer appearance: PDF/A forces the Print flag on annotations, so in
            # print mode link borders the source showed only on screen would appear.
            "-dPrinted=false",
            f"-sOutputFile={pattern}",
            str(pdf_path),
        ]
        try:
            completed = run_bounded(cmd, self.timeout)
        except subprocess.TimeoutExpired as exc:
            raise FidelityError(
                f"Ghostscript fidelity render timed out after {self.timeout}s"
            ) from exc
        except OSError as exc:
            raise FidelityUnavailableError(
                f"Could not execute Ghostscript for fidelity checking: {exc}"
            ) from exc

        pages = sorted(output_dir.glob(f"{stem}-*.png"))
        if completed.returncode != 0 or not pages:
            diagnostic = completed.stderr.strip() or completed.stdout.strip()
            raise FidelityError(
                f"Ghostscript fidelity render failed (exit {completed.returncode}): "
                f"{diagnostic[-4000:]}"
            )
        # Box-averaging a 2x render makes glyph and hairline coverage depend
        # less on where the dpi pixel grid happens to fall.
        Image = self._pillow()[0]
        for index, path in enumerate(pages, start=1):
            with _open_page(Image, path, index) as image:
                reduced = image.convert("RGB").reduce(SUPERSAMPLE)
            reduced.save(path)
        return pages

    def compare(
        self,
        source_path: str | Path,
        candidate_path: str | Path,
        source_fonts: dict[str, str] | None = None,
    ) -> FidelityReport:
        """Render and compare *source_path* and *candidate_path* page-by-page.

        *source_fonts* maps each font the source leaves unembedded (/BaseFont as
        a PDF name token) to the font file the converter embedded for it, so the
        reference render uses the same substitute as the candidate.
        """

        Image, ImageChops, ImageFilter = self._pillow()
        source_path = Path(source_path).resolve()
        candidate_path = Path(candidate_path).resolve()

        with tempfile.TemporaryDirectory(prefix="pdf2pdfa-fidelity-") as tempdir_name:
            tempdir = Path(tempdir_name)
            reference, fonts = source_path, {}
            if source_fonts:
                reference, fonts = _rename_substituted_fonts(source_path, source_fonts, tempdir)
            source_pages = self._render(reference, tempdir, "source", fonts)
            candidate_pages = self._render(candidate_path, tempdir, "candidate", {})

            if len(source_pages) != len(candidate_pages):
                return FidelityReport(
                    passed=False,
                    available=True,
                    source_pages=len(source_pages),
                    candidate_pages=len(candidate_pages),
                    pages_compared=0,
                    dpi=self.dpi,
                    pixel_tolerance=self.pixel_tolerance,
                    max_mean_error=self.max_mean_error,
                    max_changed_pixel_ratio=self.max_changed_pixel_ratio,
                    reason="Page count changed during conversion",
                )

            page_reports: list[PageFidelity] = []
            for index, (src_path, dst_path) in enumerate(
                zip(source_pages, candidate_pages), start=1
            ):
                with _open_page(Image, src_path, index) as src_img, _open_page(
                    Image, dst_path, index
                ) as dst_img:
                    src = src_img.convert("RGB")
                    dst = dst_img.convert("RGB")
                    if src.size != dst.size:
                        page_reports.append(
                            PageFidelity(
                                page=index,
                                width=dst.width,
                                height=dst.height,
                                mean_error=255.0,
                                changed_pixel_ratio=1.0,
                                max_error=255,
                                passed=False,
                            )
                        )
                        continue

                    # Distance of each pixel from the other render's 3x3
                    # min/max range, both directions.
                    below = ImageChops.subtract
                    lo, hi = ImageFilter.MinFilter(3), ImageFilter.MaxFilter(3)
                    outside = ImageChops.lighter(
                        ImageChops.lighter(below(dst.filter(lo), src), below(src, dst.filter(hi))),
                        ImageChops.lighter(below(src.filter(lo), dst), below(dst, src.filter(hi))),
                    )
                    red, green, blue = outside.split()
                    # Max over channels, not luma: a colour shift that keeps the
                    # luma (white -> pale yellow) is still a change.
                    error = ImageChops.lighter(ImageChops.lighter(red, green), blue)
                    mean_error = error.convert("F").reduce(TILE_SIZE).getextrema()[1]
                    max_error = error.getextrema()[1]
                    tolerance = self.pixel_tolerance
                    changed = error.point(lambda v: 255 if v > tolerance else 0)
                    tile_ratios = changed.convert("F").reduce(TILE_SIZE)
                    changed_ratio = tile_ratios.getextrema()[1] / 255
                    passed = (
                        mean_error <= self.max_mean_error
                        and changed_ratio <= self.max_changed_pixel_ratio
                    )
                    page_reports.append(
                        PageFidelity(
                            page=index,
                            width=src.width,
                            height=src.height,
                            mean_error=mean_error,
                            changed_pixel_ratio=changed_ratio,
                            max_error=max_error,
                            passed=passed,
                        )
                    )

            all_passed = all(page.passed for page in page_reports)
            return FidelityReport(
                passed=all_passed,
                available=True,
                source_pages=len(source_pages),
                candidate_pages=len(candidate_pages),
                pages_compared=len(page_reports),
                dpi=self.dpi,
                pixel_tolerance=self.pixel_tolerance,
                max_mean_error=self.max_mean_error,
                max_changed_pixel_ratio=self.max_changed_pixel_ratio,
                pages=tuple(page_reports),
                reason=None if all_passed else "Rendered appearance changed beyond tolerance",
            )
