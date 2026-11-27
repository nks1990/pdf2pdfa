from pathlib import Path
import shutil

import pikepdf
import pytest

from pdf2pdfa.converter import Converter
from pdf2pdfa.validator import VeraPDFValidator

DATA_DIR = Path(__file__).parent / 'data'

# Resolved here (full path, incl. verapdf.bat on Windows) so the test does not
# depend on how VeraPDFValidator resolves a bare command name.
VERAPDF = shutil.which('verapdf')
needs_verapdf = pytest.mark.skipif(
    VERAPDF is None, reason="veraPDF executable 'verapdf' not found on PATH"
)


def test_convert_basic(tmp_path):
    input_pdf = DATA_DIR / 'sample.pdf'
    output_pdf = tmp_path / 'output.pdf'

    conv = Converter()
    conv.convert(str(input_pdf), str(output_pdf))

    assert output_pdf.exists()


@needs_verapdf
@pytest.mark.parametrize('level', ['1b', '2b', '3b'])
def test_converted_sample_is_verapdf_compliant(tmp_path, level):
    output_pdf = tmp_path / f'output_{level}.pdf'
    Converter(level=level).convert(str(DATA_DIR / 'sample.pdf'), str(output_pdf))

    result = VeraPDFValidator(VERAPDF).validate(output_pdf, level)

    # The report must come from the requested flavour's profile, not a default.
    assert f'PDF/A-{level.upper()}' in result.raw_xml
    assert result.compliant, f'veraPDF {level} failed rules: {result.failed_rules}'
    assert result.failed_checks == 0


@needs_verapdf
def test_unconverted_sample_is_not_verapdf_compliant(tmp_path):
    """Negative control: the same validator call must be able to fail."""
    # sample.pdf has a broken xref table that veraPDF refuses to parse at all,
    # so re-save it unchanged in structure to get a well-formed non-PDF/A file.
    plain_pdf = tmp_path / 'plain.pdf'
    with pikepdf.open(DATA_DIR / 'sample.pdf') as pdf:
        pdf.save(plain_pdf)

    result = VeraPDFValidator(VERAPDF).validate(plain_pdf, '1b')

    assert 'PDF/A-1B' in result.raw_xml
    assert not result.compliant
    assert result.failed_checks > 0
