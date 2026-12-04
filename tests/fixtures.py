"""Small, generated PDF fixtures for structural regression tests.

The suite intentionally generates pathological features instead of checking in
large opaque binary documents. Each fixture isolates one PDF/A-relevant feature
so failures are easy to diagnose.
"""

from __future__ import annotations

import os
from pathlib import Path

import pikepdf
from pikepdf import Array, Dictionary, Name, String


def blank_pdf(path: Path) -> Path:
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    pdf.save(path)
    pdf.close()
    return path


def transparency_pdf(path: Path) -> Path:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    page.Resources["/ExtGState"] = Dictionary(
        {"/GS0": Dictionary({"/Type": Name("/ExtGState"), "/ca": 0.5, "/CA": 0.5})}
    )
    pdf.save(path)
    pdf.close()
    return path


def javascript_pdf(path: Path) -> Path:
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    pdf.Root["/OpenAction"] = Dictionary(
        {"/S": Name("/JavaScript"), "/JS": String("app.alert('test')")}
    )
    pdf.save(path)
    pdf.close()
    return path


def attachment_pdf(path: Path) -> Path:
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    embedded = pdf.make_stream(b"fixture attachment")
    embedded["/Type"] = Name("/EmbeddedFile")
    filespec = Dictionary(
        {
            "/Type": Name("/Filespec"),
            "/F": String("fixture.txt"),
            "/UF": String("fixture.txt"),
            "/EF": Dictionary({"/F": embedded}),
        }
    )
    pdf.Root["/Names"] = Dictionary(
        {"/EmbeddedFiles": Dictionary({"/Names": Array([String("fixture.txt"), filespec])})}
    )
    pdf.save(path)
    pdf.close()
    return path


def signature_pdf(path: Path, *, signed: bool = True) -> Path:
    pdf = pikepdf.Pdf.new()
    pdf.add_blank_page(page_size=(200, 200))
    field = Dictionary(
        {
            "/FT": Name("/Sig"),
            "/T": String("Signature1"),
        }
    )
    if signed:
        field["/V"] = Dictionary(
            {
                "/Type": Name("/Sig"),
                "/Filter": Name("/Adobe.PPKLite"),
                "/SubFilter": Name("/adbe.pkcs7.detached"),
                "/ByteRange": Array([0, 0, 0, 0]),
                "/Contents": String("placeholder"),
            }
        )
    pdf.Root["/AcroForm"] = Dictionary({"/Fields": Array([field])})
    pdf.save(path)
    pdf.close()
    return path


def type0_font_pdf(path: Path) -> Path:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    descriptor = Dictionary(
        {
            "/Type": Name("/FontDescriptor"),
            "/FontName": Name("/FixtureCID"),
            "/Flags": 4,
            "/FontBBox": Array([0, -200, 1000, 900]),
            "/ItalicAngle": 0,
            "/Ascent": 800,
            "/Descent": -200,
            "/CapHeight": 700,
            "/StemV": 80,
        }
    )
    descendant = Dictionary(
        {
            "/Type": Name("/Font"),
            "/Subtype": Name("/CIDFontType2"),
            "/BaseFont": Name("/FixtureCID"),
            "/CIDSystemInfo": Dictionary(
                {
                    "/Registry": String("Adobe"),
                    "/Ordering": String("Identity"),
                    "/Supplement": 0,
                }
            ),
            "/FontDescriptor": descriptor,
        }
    )
    type0 = Dictionary(
        {
            "/Type": Name("/Font"),
            "/Subtype": Name("/Type0"),
            "/BaseFont": Name("/FixtureCID"),
            "/Encoding": Name("/Identity-H"),
            "/DescendantFonts": Array([descendant]),
        }
    )
    page.Resources["/Font"] = Dictionary({"/F0": type0})
    pdf.save(path)
    pdf.close()
    return path


ARIAL = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "arial.ttf"


def arial_type0_pdf(
    path: Path, cids: list[int] | None = None, *, base_font: str = "/ArialMT", widths: bool = True,
    cid_to_gid: bool = True, cid_set: bytes | None = None,
) -> Path:
    """One page that shows *cids* (default "Hello CID") in arial.ttf embedded as an Identity-H CIDFontType2.

    CID == GID. *widths* writes a /W with the program widths, otherwise /DW 1000 applies.
    """
    from fontTools.ttLib import TTFont

    font_file = TTFont(str(ARIAL))
    if cids is None:
        cids = [font_file.getGlyphID(font_file.getBestCmap()[ord(c)]) for c in "Hello CID"]
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page()
    descriptor = Dictionary(
        Type=Name.FontDescriptor, FontName=Name(base_font), Flags=32, FontBBox=[-665, -325, 2000, 1040],
        ItalicAngle=0, Ascent=905, Descent=-212, CapHeight=716, StemV=80,
        FontFile2=pdf.make_stream(ARIAL.read_bytes()),
    )
    if cid_set is not None:
        descriptor.CIDSet = pdf.make_stream(cid_set)
    descendant = Dictionary(
        Type=Name.Font, Subtype=Name.CIDFontType2, BaseFont=Name(base_font),
        CIDSystemInfo=Dictionary(Registry=String("Adobe"), Ordering=String("Identity"), Supplement=0),
        FontDescriptor=pdf.make_indirect(descriptor),
    )
    if cid_to_gid:
        descendant.CIDToGIDMap = Name.Identity
    if widths:
        order, metrics = font_file.getGlyphOrder(), font_file["hmtx"].metrics
        scale = 1000 / font_file["head"].unitsPerEm
        shown = sorted(cid for cid in set(cids) if cid < len(order))
        descendant.W = Array([v for cid in shown for v in (cid, [round(metrics[order[cid]][0] * scale)])])
    font = Dictionary(
        Type=Name.Font, Subtype=Name.Type0, BaseFont=Name(base_font),
        Encoding=Name("/Identity-H"), DescendantFonts=Array([pdf.make_indirect(descendant)]),
    )
    page.obj.Resources = Dictionary(Font=Dictionary(F1=pdf.make_indirect(font)))
    text = "".join(f"{cid:04X}" for cid in cids).encode()
    page.obj.Contents = pdf.make_stream(b"BT /F1 36 Tf 72 600 Td <" + text + b"> Tj ET")
    pdf.save(path)
    pdf.close()
    return path


def device_rgb_image_pdf(path: Path) -> Path:
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(200, 200))
    image = pdf.make_stream(bytes([255, 0, 0]))
    image["/Type"] = Name("/XObject")
    image["/Subtype"] = Name("/Image")
    image["/Width"] = 1
    image["/Height"] = 1
    image["/BitsPerComponent"] = 8
    image["/ColorSpace"] = Name("/DeviceRGB")
    page.Resources["/XObject"] = Dictionary({"/Im0": image})
    pdf.save(path)
    pdf.close()
    return path
