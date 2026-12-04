"""Inputs that used to come out stamped PDF/A but failing veraPDF (default settings).

Each class is either repaired (veraPDF must pass) or refused before any output
is written. Needs veraPDF on PATH; the Ghostscript route also needs Ghostscript.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pikepdf import Array, Dictionary, Name, Pdf, String

from pdf2pdfa import Converter
from pdf2pdfa.backends import GhostscriptBackend
from pdf2pdfa.orchestrator import ConversionError
from pdf2pdfa.validator import VeraPDFValidator

pytestmark = pytest.mark.skipif(
    not VeraPDFValidator().available(), reason="needs veraPDF on PATH"
)
needs_gs = pytest.mark.skipif(
    GhostscriptBackend._discover() is None, reason="needs Ghostscript on PATH"
)
ROUTES = ["auto", pytest.param("ghostscript", marks=needs_gs)]


def _source(path: Path, build) -> Path:
    pdf = Pdf.new()
    pdf.add_blank_page()
    pdf.pages[0].obj["/Contents"] = pdf.make_stream(b"0.5 g 100 100 200 200 re f")
    pdf.pages[0].obj["/Resources"] = Dictionary()
    build(pdf)
    pdf.save(path)
    return path


def _appearance(pdf: Pdf) -> Dictionary:
    form = pdf.make_stream(b"0 0 1 rg 0 0 20 20 re f")
    form["/Type"] = Name.XObject
    form["/Subtype"] = Name.Form
    form["/BBox"] = Array([0, 0, 20, 20])
    return Dictionary(N=form)


def _annots(pdf: Pdf, *annots: Dictionary) -> None:
    pdf.pages[0].obj["/Annots"] = Array(
        [pdf.make_indirect(Dictionary(Type=Name.Annot, Rect=Array([100, 100, 120, 120]), **a)) for a in annots]
    )


def _convert(tmp_path: Path, source: Path, level: str, backend: str) -> Path:
    output = tmp_path / f"out-{level}-{backend}.pdf"
    Converter(level=level, backend=backend).convert(source, output)
    result = VeraPDFValidator().validate(output, level)
    assert result.compliant, result.failed_rules
    return output


def _refused(tmp_path: Path, source: Path, level: str, match: str) -> None:
    output = tmp_path / "out.pdf"
    with pytest.raises(ConversionError, match=match):
        Converter(level=level).convert(source, output)
    assert not output.exists()


def _embedded(pdf: Pdf, name: str, *, uf: bool) -> Dictionary:
    data = pdf.make_stream(b"a,b\n1,2\n")
    data["/Type"] = Name.EmbeddedFile  # no MIME /Subtype
    spec = Dictionary(Type=Name.Filespec, EF=Dictionary(F=data))
    if name:
        spec["/F"] = String(name)
        if uf:
            spec["/UF"] = String(name)
    return spec  # direct: /AF must still reference the very same object


# --- 1. PDF/A-3 clause 6.8 -------------------------------------------------------


@pytest.mark.parametrize("backend", ROUTES)
def test_embedded_file_specification_is_completed_for_3b(tmp_path, backend):
    def build(pdf):
        named = _embedded(pdf, "table.csv", uf=False)  # no /UF, not in /AF
        pdf.Root["/Names"] = Dictionary(EmbeddedFiles=Dictionary(Names=Array([String("t"), named])))
        _annots(pdf, dict(Subtype=Name.FileAttachment, F=4, FS=_embedded(pdf, "blob.zzz", uf=True), AP=_appearance(pdf)))

    output = _convert(tmp_path, _source(tmp_path / "in.pdf", build), "3b", backend)
    with Pdf.open(output) as pdf:
        specs = {str(spec.UF): spec for spec in pdf.Root.AF}
        assert set(specs) == {"table.csv", "blob.zzz"}
        assert str(specs["table.csv"].F) == "table.csv"
        assert specs["table.csv"].EF.F.Subtype == Name("/text/csv")
        assert specs["blob.zzz"].EF.F.Subtype == Name("/application/octet-stream")
        assert all(spec.AFRelationship == Name.Unspecified for spec in specs.values())
        assert specs["table.csv"].EF.F.read_bytes() == b"a,b\n1,2\n"


def test_embedded_file_without_a_name_is_refused_for_3b(tmp_path):
    def build(pdf):
        pdf.Root["/Names"] = Dictionary(
            EmbeddedFiles=Dictionary(Names=Array([String("t"), _embedded(pdf, "", uf=False)]))
        )

    _refused(tmp_path, _source(tmp_path / "in.pdf", build), "3b", "no file name")


def test_file_attachment_annotation_is_refused_below_3b(tmp_path):
    def build(pdf):
        _annots(pdf, dict(Subtype=Name.FileAttachment, F=4, FS=_embedded(pdf, "a.txt", uf=True), AP=_appearance(pdf)))

    _refused(tmp_path, _source(tmp_path / "in.pdf", build), "2b", "embedded files")


# --- 2. PDF/A-2/3 clause 6.9 -------------------------------------------------------


@pytest.mark.parametrize("backend", ROUTES)
@pytest.mark.parametrize("level", ["2b", "3b"])
def test_optional_content_configurations_are_repaired(tmp_path, level, backend):
    def build(pdf):
        a = pdf.make_indirect(Dictionary(Type=Name.OCG, Name=String("A")))
        b = pdf.make_indirect(Dictionary(Type=Name.OCG, Name=String("B")))
        auto_state = Array([Dictionary(Event=Name.View, Category=Array([Name.View]), OCGs=Array([a]))])
        pdf.Root["/OCProperties"] = Dictionary(
            OCGs=Array([a, b]),
            D=Dictionary(Order=Array([a]), OFF=Array([b]), AS=auto_state),  # no /Name, b not in /Order
            Configs=Array([Dictionary(Order=Array([a, b])), Dictionary(Name=String("Default"), Order=Array([a, b]))]),
        )

    output = _convert(tmp_path, _source(tmp_path / "in.pdf", build), level, backend)
    with Pdf.open(output) as pdf:
        properties = pdf.Root.OCProperties
        configs = [properties.D, *properties.Configs]
        names = [str(config.Name) for config in configs]
        assert len(set(names)) == 3 and "Default" in names
        assert all("/AS" not in config for config in configs)
        assert [str(ocg.Name) for ocg in properties.D.OFF] == ["B"]  # default view kept


# --- 3. PDF/A-2/3 clause 6.3.3 -----------------------------------------------------


@pytest.mark.parametrize("level", ["2b", "3b"])
def test_annotation_without_appearance_is_refused(tmp_path, level):
    def build(pdf):
        _annots(
            pdf,
            dict(Subtype=Name.Text, F=4, Contents=String("note")),
            dict(Subtype=Name.Link, F=4),  # exempt, like Popup and zero-size
            dict(Subtype=Name.Popup, F=4),
        )

    source = _source(tmp_path / "in.pdf", build)
    _refused(tmp_path, source, level, r"^Input cannot be made .*: 1 annotation\(s\) have no appearance")


# --- 4. annotation flags (19005-1 6.5.3, 19005-2 6.3.2) --------------------------------


@pytest.mark.parametrize("backend", ROUTES)
@pytest.mark.parametrize("level", ["1b", "2b"])
def test_annotation_flags_are_repaired_and_annotations_kept(tmp_path, level, backend):
    def build(pdf):
        _annots(
            pdf,
            dict(Subtype=Name.Square, AP=_appearance(pdf)),  # no /F
            dict(Subtype=Name.Square, F=1, AP=_appearance(pdf)),  # Invisible, no Print
            dict(Subtype=Name.Square, F=4 | 256, AP=_appearance(pdf)),  # ToggleNoView
        )

    output = _convert(tmp_path, _source(tmp_path / "in.pdf", build), level, backend)
    with Pdf.open(output) as pdf:
        flags = [int(annot.F) for annot in pdf.pages[0].Annots]
    # Ghostscript dropped annotations without the Print flag before the repair.
    assert flags == ([4, 4, 4 | 256] if level == "1b" else [4, 4, 4])


@pytest.mark.parametrize("flag", [2, 32], ids=["Hidden", "NoView"])
@pytest.mark.parametrize("level", ["1b", "2b"])
def test_hidden_annotation_is_refused(tmp_path, level, flag):
    def build(pdf):
        _annots(pdf, dict(Subtype=Name.Square, F=4 | flag, AP=_appearance(pdf)))

    _refused(tmp_path, _source(tmp_path / "in.pdf", build), level, "Hidden or NoView")


# --- 5. document XMP (19005-1 6.7.9, 19005-2 6.6.2.3.1) ----------------------------------

# doc27's offending properties: not predefined (pdf:Trapped, xmpMM:OriginalDocumentID,
# a foreign schema) or predefined with a structure type (xmpMM:DerivedFrom, xmpMM:History).
_XMP = b"""<x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:xmp="http://ns.adobe.com/xap/1.0/"
 xmlns:pdf="http://ns.adobe.com/pdf/1.3/" xmlns:xmpMM="http://ns.adobe.com/xap/1.0/mm/"
 xmlns:stRef="http://ns.adobe.com/xap/1.0/sType/ResourceRef#" xmlns:stEvt="http://ns.adobe.com/xap/1.0/sType/ResourceEvent#"
 xmlns:fs="http://www.extensis.com/meta/FontSense/" pdf:Trapped="False" fs:slug="x">
 <dc:title><rdf:Alt><rdf:li xml:lang="x-default">Kept title</rdf:li></rdf:Alt></dc:title>
 <dc:creator><rdf:Seq><rdf:li>Ann Author</rdf:li></rdf:Seq></dc:creator>
 <xmp:CreateDate>2020-05-06T07:08:09+02:00</xmp:CreateDate>
 <xmpMM:DocumentID>uuid:doc</xmpMM:DocumentID>
 <xmpMM:OriginalDocumentID>uuid:original</xmpMM:OriginalDocumentID>
 <xmpMM:DerivedFrom rdf:parseType="Resource"><stRef:instanceID>uuid:from</stRef:instanceID></xmpMM:DerivedFrom>
 <xmpMM:History><rdf:Seq><rdf:li rdf:parseType="Resource"><stEvt:action>saved</stEvt:action></rdf:li></rdf:Seq></xmpMM:History>
</rdf:Description></rdf:RDF></x:xmpmeta>"""


@pytest.mark.parametrize("level", ["1b", "2b"])
def test_xmp_properties_not_predefined_with_their_type_are_dropped(tmp_path, level):
    def build(pdf):
        pdf.Root["/Metadata"] = pdf.make_stream(_XMP, Type=Name.Metadata, Subtype=Name.XML)

    output = tmp_path / "out.pdf"
    result = Converter(level=level, validate=False).convert(_source(tmp_path / "in.pdf", build), output)
    assert result.backend == "pikepdf"
    verdict = VeraPDFValidator().validate(output, level)
    assert verdict.compliant, verdict.failed_rules
    with Pdf.open(output) as pdf:
        md = pdf.open_metadata()
        assert (md["dc:title"], md["dc:creator"]) == ("Kept title", ["Ann Author"])
        assert (md["xmp:CreateDate"], md["xmpMM:DocumentID"]) == ("2020-05-06T07:08:09+02:00", "uuid:doc")
        for dropped in ("pdf:Trapped", "xmpMM:OriginalDocumentID", "xmpMM:DerivedFrom", "xmpMM:History"):
            assert dropped not in md
