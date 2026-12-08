"""Fidelity must catch localized and colour-only changes on a full page.

Pages are synthetic A4 renders at 120 dpi (992x1403), the checker's default.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("PIL")
from PIL import Image, ImageDraw

from pdf2pdfa.fidelity import FidelityError, VisualFidelityChecker

A4_120DPI = (992, 1403)


def _text_page() -> Image.Image:
    """White page with 30 lines of glyph-like 1 px outlines (~6.4k ink px/line pair)."""
    return _text_page_where()


def _compare(monkeypatch, tmp_path: Path, source: Image.Image, candidate: Image.Image):
    def render(self, pdf_path, output_dir, stem, fonts):
        path = output_dir / f"{stem}-0001.png"
        (source if stem == "source" else candidate).save(path)
        return [path]

    monkeypatch.setattr(VisualFidelityChecker, "_render", render)
    pdfs = []
    for name in ("source.pdf", "candidate.pdf"):
        pdfs.append(tmp_path / name)
        pdfs[-1].write_bytes(b"%PDF")
    return VisualFidelityChecker(executable="unused").compare(*pdfs)


def test_removed_logo_fails(monkeypatch, tmp_path):
    source = Image.new("RGB", A4_120DPI, "white")
    ImageDraw.Draw(source).rectangle((400, 600, 499, 699), fill="black")
    candidate = Image.new("RGB", A4_120DPI, "white")

    report = _compare(monkeypatch, tmp_path, source, candidate)

    assert report.passed is False
    assert report.pages[0].changed_pixel_ratio > 0.5


def test_removed_text_lines_fail(monkeypatch, tmp_path):
    source = Image.new("RGB", A4_120DPI, "white")
    draw = ImageDraw.Draw(source)
    for top in (300, 340):
        for glyph in range(80):
            left = 60 + glyph * 11
            draw.rectangle((left, top, left + 7, top + 13), outline="black")
    candidate = Image.new("RGB", A4_120DPI, "white")

    report = _compare(monkeypatch, tmp_path, source, candidate)

    assert report.passed is False
    assert report.pages[0].changed_pixel_ratio > 0.02


def test_strip_turned_yellow_fails(monkeypatch, tmp_path):
    source = Image.new("RGB", A4_120DPI, "white")
    candidate = source.copy()
    # Only the blue channel drops by 100: luma of the diff is 11 (<= tolerance).
    ImageDraw.Draw(candidate).rectangle((0, 500, 991, 579), fill=(255, 255, 155))

    report = _compare(monkeypatch, tmp_path, source, candidate)

    assert report.passed is False
    assert report.pages[0].max_error == 100


def test_identical_text_page_passes(monkeypatch, tmp_path):
    report = _compare(monkeypatch, tmp_path, _text_page(), _text_page())

    assert report.passed is True
    assert report.pages[0].mean_error == 0
    assert report.pages[0].changed_pixel_ratio == 0


def test_light_antialiasing_noise_passes(monkeypatch, tmp_path):
    source = _text_page()
    candidate = source.copy()
    src, pixels = source.load(), candidate.load()
    width, height = candidate.size
    for y in range(height):
        for x in range(width - 1):
            if src[x, y] == (0, 0, 0):
                pixels[x, y] = (9, 9, 9)  # ink edge rendered slightly lighter
                if src[x + 1, y] == (255, 255, 255):
                    pixels[x + 1, y] = (246, 246, 246)  # halo next to it
    for index in range(0, width * height, 499):  # sparse stronger outliers
        x, y = index % width, index // width
        r, g, b = src[x, y]
        pixels[x, y] = (r, g, b - 40 if b > 128 else b + 40)

    report = _compare(monkeypatch, tmp_path, source, candidate)

    assert report.passed is True, report.pages[0]
    assert report.pages[0].max_error == 40


def _text_page_where(shift=lambda line, glyph: 0, skip=lambda line, glyph: False) -> Image.Image:
    page = Image.new("RGB", A4_120DPI, "white")
    draw = ImageDraw.Draw(page)
    for line in range(30):
        top = 100 + line * 40
        for glyph in range(80):
            if not skip(line, glyph):
                left = 60 + glyph * 11 + shift(line, glyph)
                draw.rectangle((left, top, left + 7, top + 13), outline="black")
    return page


def test_glyphs_rasterised_one_pixel_off_pass(monkeypatch, tmp_path):
    # What a re-rasterised font looks like at 120 dpi: some glyphs snap 1 px over.
    candidate = _text_page_where(shift=lambda line, glyph: (line + glyph) % 2)

    report = _compare(monkeypatch, tmp_path, _text_page(), candidate)

    assert report.passed is True, report.pages[0]


def test_removed_word_fails(monkeypatch, tmp_path):
    candidate = _text_page_where(skip=lambda line, glyph: line == 12 and 30 <= glyph < 35)

    report = _compare(monkeypatch, tmp_path, _text_page(), candidate)

    assert report.passed is False


def test_decompression_bomb_becomes_fidelity_error(monkeypatch, tmp_path):
    # A 200x200 inch page at 120 dpi is 576 Mpx, beyond Pillow's 2*89 Mpx
    # hard limit. Lower the limit instead of allocating such a page.
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    page = Image.new("RGB", (100, 100), "white")

    with pytest.raises(FidelityError, match="too large"):
        _compare(monkeypatch, tmp_path, page, page)
