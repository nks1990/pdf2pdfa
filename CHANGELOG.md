# Changelog

All notable changes are documented here. The project follows semantic versioning for public Python/CLI behavior.

## Unreleased

- **Fixed: preflight raised `struct.error` on a CIDFontType2 program with a truncated table.** fontTools raises it for a 'post' table of format 2.0 that is only its 32-byte header, as in pdf.js issue7074_reduced. `cid_widths` now reports it as an unreadable program, like its other parse errors, so the font is a defect for the fast path.
- **Changed: at 1b a subset CIDFontType2 with `/CIDToGIDMap /Identity` keeps the fast path, which writes its `/CIDSet`.** With the identity map CID n is glyph n, so the set is CIDs 0 to the program's glyph count minus 1. Before, every 1b subset went to Ghostscript. On pdf.js issue9940 Ghostscript's 1b output failed the strict visual check (13.0); the fast path output is veraPDF 1.26.5 compliant and passes it. 24 distinct local files change from Ghostscript to the fast path at 1b; all 24 were compliant and passed the strict check before, except issue9940, and all 24 are compliant and pass it now.
- **Changed: a visibly used, unembedded CIDFont of the Adobe-Identity collection is refused.** Its CIDs index the glyphs of a font program the file does not carry. Ghostscript 10.08 substitutes DroidSansFallback, draws the glyph of the same index and writes that font's widths: across 26 such fonts in 22 converted outputs at 2b, 310 of 354 CIDs got a different width. 24 of the 1205 local files have such a font in text that is not render mode 3. Before, at both 1b and 2b: 23 were converted compliant by Ghostscript, 8 of them failing the strict visual check (pdf.js issue5244 108.3, issue11915 130.8, issue12418_reduced 126.3, issue20065 56.8, issue2840 103.8, issue5801 114.2, issue6127 17.0; issue5244 is in two sets), 15 passing it; issue13916 was refused by Ghostscript. Now all 24 are refused before conversion. pdf.js issue5747, whose Identity font draws only invisible text, converts as before.
- **Fixed: an /OpenAction that is a destination array was reported as a forbidden action "None" and sent the file to Ghostscript.** The array's page dictionary has no /S and was read as an action of that type. A dictionary without /S is no longer treated as an action, in preflight and in the Ghostscript input clean-up (which also deleted the destination). 46 of the 1205 local files have such an /OpenAction. pdf.js quadpoints.pdf at 2b now goes through the fast path: compliant with veraPDF 1.26.5 and passing the strict check. Before, Ghostscript's output failed the strict check on page 1 (mean error 33.4).
- **Fixed: a TrueType program whose 'head', 'hhea' or 'maxp' table is declared longer than its format lost its embedding in Ghostscript's output.** pdf.js issue10402 declares each one byte long (55, 37 and 33 bytes for formats of 54, 36 and 32). fontTools rejected the tables, so preflight sent the file to Ghostscript at every level, and veraPDF 1.26.5 reported Ghostscript's font as not embedded (1b 6.3.4-1 and 6.3.5-3, 2b 6.2.11.4.1-1). The extra byte belongs to no field. Ghostscript's input now gets the exact lengths, and preflight reads the program with them. The fast path keeps the bytes as they are; veraPDF accepted them there. After, issue10402 is compliant at 1b (Ghostscript) and 2b (fast path), and both pass the strict check.
- **Fixed: a Type0 font whose embedded CMap maps codes outside its codespace ranges was stamped PDF/A.** PDF 32000 9.7.6.2 reads a code only through the codespace ranges, so which glyph such a code shows is up to the reader. pdf.js issue11768_reduced maps the 1-byte code `<e0>` while its only `<e0>`-prefixed range is 3 bytes (`<e08080> <efbfbf>`). Ghostscript's output shows .notdef with a width `/W` does not give: before, 1b failed 19005-1 6.3.5-3 and 6.3.6-1 and 2b failed 19005-2 6.2.11.5-1 and 6.2.11.8-1. The fast path, forced, also fails 2b 6.2.11.8-1 (.notdef). Preflight now reports such a font as `broken_font_program` and the conversion is refused at every level. A scan of the embedded CMaps of 1175 local test PDFs (30 more did not open) found this defect in issue11768_reduced only. After, it is refused at 1b and 2b.
- **Fixed: Info strings that are a bare UTF-16 byte-order mark were stamped PDF/A-1b by Ghostscript.** `<FEFF>` is an empty text string. Ghostscript 10.08 copies it to Info and writes an empty XMP property; veraPDF 1.26.5 reads the Info value as "þÿ" and fails 19005-1 6.7.3. `repair_pdfa_objects` now deletes such Info entries, so both backends get the fix. Before, pdf.js vertical.pdf (6.7.3-2/3/4/5) and issue21890 (6.7.3-3) were stamped non-compliant at 1b; after, both are compliant and pass the strict check.
- **Fixed: unembedded WinAnsi fonts that show codes below 32 were stamped PDF/A.** WinAnsiEncoding defines no glyph for codes 0 to 31. pdf.js issue18059 shows 2-byte strings in an unembedded Helvetica, so every other code is 0. With the embedded font, those codes draw .notdef with width 750 where `/Widths` gives 0. Before, issue18059 was stamped non-compliant on the fast path at 1b (19005-1 6.3.6-1) and 2b (19005-2 6.2.11.5-1, 6.2.11.8-1). Ghostscript gave no alternative: forced on that file, its 1b output fails 6.3.5-2 and its 2b text differs from the input's. Preflight now reports `undefined_codes` for an unembedded Type1 or TrueType font with `/WinAnsiEncoding` that shows such a code. The conversion is refused. After, issue18059 is refused at 1b and 2b.
- **Fixed: DeviceN spot colorants missing from `/Colorants` were stamped PDF/A-2b and later.** 19005-2 6.2.4.4 requires a `/Colorants` entry for each spot colorant of a DeviceN space; veraPDF 1.26 exempts Cyan, Magenta, Yellow, Black and None. Neither backend adds the entry: on pdf.js issue9940 the fast path and Ghostscript both wrote 2b outputs that fail 6.2.4.4-1. An entry cannot be derived from the tint transform without guessing: issue9940's `[/IBM /None /None /None]` transform discards IBM. Preflight now reports `missing_colorants` for such spaces in resources, shadings, shading patterns and images, nested in Indexed spaces too, and the conversion is refused at part 2 and 3. Part 1 has no such requirement and is unchanged. Before, issue9940 at 2b was stamped non-compliant (6.2.4.4-1). After, it is refused, naming the colorant IBM; at 1b it still converts on Ghostscript.
- **Fixed: form XObjects kept `/PS`, `/Subtype2 /PS` and `/OPI`, which PDF/A forbids.** 19005-1 6.2.5 and 19005-2 6.2.9 forbid these keys (veraPDF 6.2.9-1). They carry PostScript and OPI data used only in PostScript output; the form's content stream, which is what is drawn, is unchanged. `repair_pdfa_objects` now deletes them, so both backends get the fix. On pdf.js issue9940 at 2b (fast path), veraPDF reported 6.2.9-1 on 10 forms before and none after; the output still fails 6.2.4.4-1, which the next entry handles.
- **Fixed: a CIDFontType0 with a Type 1 `/FontFile` program was stamped PDF/A without its font.** PDF 32000 Table 126 gives a CIDFontType0 a CFF program (`/FontFile3`). Given a Type 1 `/FontFile`, Ghostscript 10.08 writes a 243-byte substitute font in place of the 35 KB program. On pdf.js issue11740_reduced, before: 1b stamped non-compliant (19005-1 6.3.5-2), 2b compliant, and `pdftotext` gives 8 characters for the input and none for either output. Preflight now reports such a font as `broken_font_program` when the program bytes are Type 1 (`%!` or PFB), and the conversion is refused at every level. A bare CFF program stored under `/FontFile` is not refused: on pdf.js issue5751, Ghostscript reads it and both levels stay compliant, with a rendering identical to the input (mean error 0.0) and the same text. After: both levels of issue11740_reduced are refused with that message.
- **Fixed: a CIDFont without `/Type /Font` lost its text in Ghostscript, and the output could be stamped non-compliant.** PDF 32000 9.7.4 requires `/Type /Font` on a CIDFont. Without it Ghostscript 10.08 does not load the CIDFont: on a synthetic Arial Type0 file the 1b output failed 19005-1 6.3.5-2 and the 2b output was compliant with no text. `repair_pdfa_objects` now adds the missing `/Type /Font` to each descendant font, before either backend writes. On that file, after the change, both levels are compliant and keep the embedded program and the text. On pdf.js issue7544, before: 1b stamped non-compliant (6.3.5-2), 2b compliant but `pdftotext` gives no text, where the input gives a page of text. After: both levels are refused with Ghostscript's message "A CIDFont uses CID 0, which is not legal for PDF/A".
- **Fixed: Ghostscript wrote embedded CMaps whose `/CIDSystemInfo` disagrees with their CIDFont, and the output was stamped non-compliant.** Ghostscript 10.08 writes an embedded CMap's `/CIDSystemInfo` with an empty Registry and Ordering when the input CMap program defines it as a dictionary literal or an indirect reference. It also relabels a name-keyed CFF CIDFont Adobe-Identity while its CMap keeps the original collection. veraPDF 1.26 fails both as 19005-1 6.3.3.1-1 and 19005-2 6.2.11.3.1-1. The Ghostscript backend now copies the CIDFont's `/CIDSystemInfo` into the CMap stream dictionary of its output wherever the two disagree. The entry labels the character collection; no glyph or code mapping changes. Measured on pdf.js issue3323, issue9915_reduced and perf_text_cmap_mixed at 1b and 2b: before, all six outputs were stamped non-compliant; after, all six are compliant on Ghostscript, pass strict fidelity, and give the same `pdftotext` text as before. issue3323 and issue9915_reduced give the same text as their inputs; perf_text_cmap_mixed differs from its input, before and after.

- **Changed: embedded Type0 fonts no longer force the Ghostscript rewrite on their own.** The fast path now keeps an embedded Identity-H Type0 font when the preflight finds none of the defects veraPDF 1.26 checks (19005-2 6.2.11, 19005-1 6.3). The checks: `/Type /Font`, a `/CIDToGIDMap` for CIDFontType2, a program it can read, a glyph other than .notdef for every CID shown, and program widths within 1 unit of `/W` and `/DW`. At 1b it also refuses a subset font (its `/CIDSet` is not computed) and a `/W` array over 8191 elements. Any defect still sends the file to Ghostscript. At 2b and 3b the fast path drops `/CIDSet`, which those levels make optional. Measured with validation off and veraPDF on every output. On the 25 ordinary documents at 2b, five moved to pikepdf: doc09, doc10, doc11, doc13 and doc17. All five are compliant, pass strict fidelity, and give the same `pdftotext` text as the input (doc09: 109013 words). doc09 failed strict fidelity on page 1 through Ghostscript before (mean error 13.0). 1 of the 30 test PDFs moved at 2b. In a 38-file pdf.js sample, 20 moved at 2b and 4 at 1b. All 30 moved conversions are compliant, pass strict fidelity and give identical `pdftotext` text. Compliant, refused and stamped non-compliant counts match the old code on all three sets at both levels.

- **Fixed: an embedded TrueType font whose `cmap` PDF/A rejects reached the fast path.** The preflight now reads the cmap subtables of each embedded simple TrueType program. It sends the file to Ghostscript wherever veraPDF 1.26 rejects the cmap. A non-symbolic font needs a subtable other than (3,0) at 2b (19005-2 6.2.11.6-1). A symbolic font needs exactly one subtable, or at 2b a (3,0) subtable (19005-1 6.3.7-3, 19005-2 6.2.11.6-4). Checked with veraPDF on six cmap variants of arial.ttf with text drawn: every preflight verdict matches veraPDF at 1b and 2b. pdf.js issue14297 (6.2.11.6-1) and issue15910 (6.2.11.6-4) failed veraPDF on the fast path once their Type0 fonts no longer forced Ghostscript (entry below). Ghostscript converts both compliant at 2b. A program that is not an sfnt is still left to the validator.

- **Fixed: names that PDF/A forbids reached the fast path, which copies every name unchanged.** These names now send the file to the Ghostscript rewrite (`invalid_names`): names longer than 127 bytes (19005-1 6.1.12, 19005-2 6.1.13), and, from PDF/A-2, names that are not UTF-8 (19005-2 6.1.8). Measured with veraPDF on fast-path outputs: doc29's Word structure-type names (253 bytes) fail 6.1.12-4 at 1b and 6.1.13-4 at 2b; the font name of pdf.js issue5010 fails 6.1.8-1 at 2b. Ghostscript converts doc29 compliant at 2b and refuses issue5010 at 1b and 2b ("Font name not valid UTF-8"). The scan reads each object once: 3.7 s of the 29.9 s total preflight on the 25 ordinary documents (doc09: 1.4 s of 8.7 s).

- **Changed: a Type1 font program that lacks the `/space` glyph its text shows is repaired instead of refused.** pdfTeX subsets can show code 32 while their program has no `/space`; veraPDF fails this as 6.2.11.4.1-2. The object-level repair both backends run now adds an empty `/space` glyph (`0 w hsbw endchar`, `w` the font's `/Widths` entry for code 32) to the program and to the descriptor's `/CharSet` (without the `/CharSet` entry veraPDF fails 6.2.11.4.2-1). Any other missing glyph, and any program the edit cannot parse, is still refused as `broken_font_program`. Measured on doc30 (the beamer user guide) at 2b: before, refused; after, pikepdf, veraPDF compliant, strict fidelity passes, `pdftotext` 4.00 gives 12779 words for input and output, byte-identical text. The other 24 ordinary documents at 2b: same backend and strict result as before. Not measured: a repaired font going through the Ghostscript rewrite.

- **Changed: device colour outside the OutputIntent family no longer forces the Ghostscript rewrite.** CMYK painted by content operators (`k`/`K`, `cs /DeviceCMYK`, inline images) with an RGB OutputIntent, or RGB with a CMYK one, used to send the whole file to Ghostscript. The pikepdf fast path now adds an ICC `/DefaultCMYK` or `/DefaultRGB` colour space (ISO 32000-1 8.6.5.6) to every resource dictionary that content uses: pages, forms, tiling patterns, annotation appearances (every state), soft-mask groups. Content streams are not rewritten. Device bases and alternates nested in Indexed, Separation, DeviceN (including `/Colorants`) and shading colour spaces, and page and form `/Group /CS`, are retagged with the ICC profile. A form or tiling pattern without `/Resources` gets the resources it inherited. veraPDF neither accepts the inheritance at 2b (6.2.2-2) nor looks up a default colour space through it. A `/DefaultCMYK` or `/DefaultRGB` the input already characterizes with an ICC profile is kept. With a Gray OutputIntent both defaults are added, as needed. Overprint: once CMYK is ICC-characterized, PDF/A forbids `/OPM 1`, so it is set to 0. Where overprint is on, a CMYK component of 0 now knocks out instead of leaving the colour beneath it, so the overprint preview of such a file differs from the source. The Ghostscript route this replaces dropped overprint by converting to RGB. Measured without validation, every output checked with veraPDF, before -> after (compliant / refused / stamped non-compliant):
  - 25 ordinary documents, 1b: 14/11/0 -> 14/11/0.
  - 25 ordinary documents, 2b: 24/1/0 -> 24/1/0.
  - 30 test PDFs, 1b: 23/7/0 -> 24/6/0.
  - 30 test PDFs, 2b: 23/7/0 -> 24/6/0.

  Four conversions moved from Ghostscript to pikepdf: doc21 2b, doc27 2b, `function_based_shading_cmyk` 1b and 2b. `issue1985`, previously refused at both levels, now converts compliant on pikepdf. Two older fast-path bugs are fixed by this change at 2b: a form with `/Group /CS /DeviceCMYK`, and a form without `/Resources` under an RGB intent, were stamped non-compliant (6.2.4.3-3, 6.2.2-2). Strict fidelity at 2b on the 25 ordinary documents: 22 pass, 2 fail (doc09, doc27), 1 refused before; 23 pass, 1 fail (doc09), 1 refused after.

- **Fixed: the fast path kept XMP properties PDF/A does not predefine, or values of the wrong type, and stamped the output non-compliant.** The filter kept every property of a predefined namespace, but veraPDF checks each property name and its value type (19005-1 6.7.9, 19005-2 6.6.2.3.1). A property is now kept only if it is predefined for the target part with a value of its type, or its namespace is declared by an extension schema in the document; anything else is dropped with a warning. The list of properties and types is veraPDF 1.26.5's own (`XMPConstants`, as `SchemasDefinitionCreator` composes it); PDF/A-1 and PDF/A-2/3 differ (`xmp:Label` and `xmp:Rating` exist only from PDF/A-2, `photoshop:SupplementalCategories` is text at 1 and a bag at 2/3). Structure-typed properties (`xmpMM:DerivedFrom`, `xmpMM:History`, `xmp:Thumbnails` and others), GPS coordinates and closed seq choices are dropped: their value check is not implemented. Measured with veraPDF: a gray-only page carrying doc27's XMP (`pdf:Trapped`, `xmpMM:OriginalDocumentID`, `xmpMM:DerivedFrom`, `xmpMM:History`) was stamped non-compliant at 1b (6.7.9-2/-3) and 2b (6.6.2.3.1-1/-2), now compliant at both with title, creator, creation date and document ID kept. A page with 25 edge-case properties (simple values where a container is required, Seq instead of Bag, Alt without `xml:lang`, restricted values out of range, month 13, part-specific properties) converts compliant at 1b and 2b.

- **Fixed: the Ghostscript rewrite turned pages and re-encoded lossless images as JPEG.** Both outputs passed veraPDF. pdfwrite added `/Rotate 90` to pages whose text mostly runs sideways, and stored photo-like Flate images as JPEG with visible artefacts. It now keeps each page's orientation (`-dAutoRotatePages=/None`) and writes every image it re-encodes losslessly (Flate). A JPEG that needs no colour conversion is still copied unchanged.

  Measured on 25 ordinary documents at 2b with `fidelity="strict"`: 22 pass, 2 fail and 1 is refused before conversion. Of the five documents that failed before, three now pass. The two that still fail (10 to 14 levels of colour shift on 6 pages) come from Ghostscript converting CMYK spot colours to RGB, which this change does not touch.

  Cost: a JPEG that Ghostscript must convert to another colour space is now stored losslessly instead of as a second-generation JPEG. Measured on the one document with CMYK JPEGs under the sRGB OutputIntent: 3.6 MB input, 11.8 MB output (1.5 MB before).

- **Fixed: `fidelity="strict"` failed conversions that look the same, and passed one with a missing word.** At 120 dpi Ghostscript puts some glyphs and hairlines one pixel off between source and output; the old per-pixel difference counted that as change. Measured on 25 ordinary documents at 2b: strict refused 19 of the 22 that converted (the worst tile inspected was identical at 600 dpi); now it refuses 5, each for a change it shows below. At 1b: 10 refusals before, 1 now. The old check also passed a page with one word removed (worst 64 px tile: 1.3% changed, limit 2%). The checker now renders at twice the dpi and averages down, ignores differences that a 1 px move of the other render explains (3x3 neighbourhood), and judges 16 px tiles. New defaults: worst-tile mean error <= 10, worst-tile share of pixels off by more than 96 <= 5%. Measured over 22 conversions, worst-tile mean error was at most 6.5 on unchanged-looking pages; at least 14.9 for a missing run of 3 to 6 glyphs, 39 for a colour change of 39 levels, 59 on the first 25 pages of the RFCs that lost their ink. Pages are rendered as a viewer shows them (`-dPrinted=false`): PDF/A makes every annotation printable, so link borders that were screen-only appeared only in the output's print rendering.

  Strict failed these real changes made by the Ghostscript rewrite: Flate images re-encoded as JPEG (visible artefacts), pages turned (`/Rotate 90` added), and a colour shift in vector charts. The first two are fixed in the entry above. A JPEG re-encode can pass: the mildest page measured scored 10.1, just over the limit.
- **Fixed: a 1b output could hold a number beyond the PDF/A-1 limit.** Ghostscript rescales some stroked lines and writes coordinates above 32767 (measured on the USCIS I-9, veraPDF 6.1.12-2). Such a 1b conversion is now refused with the page numbers and "convert to 2b"; 2b has no such limit.
- **Fixed: RFC 9110, RFC 9000 and the USCIS I-9 form were refused at every level.** Two input defects made Ghostscript stop on page 1:
  - cairo 1.16 TrueType subsets carry zero-length `name`, `OS/2`, `cvt `, `fpgm` and `prep` tables. The empty `name` caused `/invalidfont` when an annotation was drawn on a page using the font. The empty `OS/2` made Ghostscript write the font unembedded ("licensing restrictions"). Zero-length tables are now dropped before Ghostscript runs. They hold no data, so no glyph or metric changes.
  - Widget appearance streams without `/Subtype /Form` caused `/undefined`. The missing `/Subtype` is now added; every PDF/A level requires it of a form XObject.

  Measured at 1b and 2b: page count is unchanged. Every glyph outline shown on every page is identical between input and output. Extracted text per page has the same characters, with only the extraction order differing on 4, 10 and 4 pages. Both RFCs and the I-9 at 2b pass veraPDF. A second renderer (pdfium) shows the same dark pixels per page in input and output (largest total difference 1%). The I-9 at 1b is refused for the number limit above.
- **Fixed: three more inputs came out stamped PDF/A without validation although veraPDF rejected them.**
  - An embedded Type1 font that lacks a glyph the page shows (pdfTeX subsets without `/space`; veraPDF 6.2.11.4.1-2) and a TrueType program that ends inside its `post` 2.0 table (veraPDF 6.3.4-1 / 6.2.11.4.1-1) are now refused (`broken_font_program`). Neither backend repairs them: Ghostscript 10.08 copies the `post` table, and after a missing glyph it drops the rest of the string (measured: on one 46-page paper the words fell from 13600 to 7928 while veraPDF passed the output). Type1 codes whose name comes from a WinAnsi/MacRoman base encoding are not checked yet.
  - An image `/Alternates` array (veraPDF 6.2.4-1 / 6.2.8-1) is dropped; the base image is the one displayed.
  - XMP attached to an object other than the catalog (an Illustrator image's `xmpMM:History`, veraPDF 6.6.2.3.1-1/-2) is dropped by the fast path; the document XMP is kept.

## 4.0.1

- **Fixed: pages could come out blank in a file stamped PDF/A.** When Ghostscript met an error inside a page (`/invalidfont` on a cairo TrueType font) it dropped what it could not process, exited 0, and veraPDF still passed the output. Measured on RFC 9110 and RFC 9000: every page lost over 95% of its ink when rendered. Ghostscript now stops at the first such error (`-dPDFSTOPONERROR`) and the conversion is refused. On 25 ordinary documents this refuses 3 that were converted before: the two RFCs, and one form (USCIS I-9) whose pages showed no visible change.

- **Changed: a page is never turned into an image.** PDF/A-1 forbids transparency and Ghostscript writes a page that uses it as one 720 dpi picture, so the text could no longer be selected or searched. Such a 1b conversion is now refused with the page numbers and the advice to convert to 2b, which allows transparency. On 25 ordinary documents this refuses 9 that 4.0.0 converted with image pages; all 9 convert at 2b with their text.

Measured on 30 real PDFs (pdf.js test corpus), converting without validation and checking every output with veraPDF: 7 of 30 were stamped PDF/A although non-compliant; 1 of 30 after these changes.

- Embedded Type1/TrueType fonts whose dictionary PDF/A rejects are now routed to the Ghostscript rewrite instead of being kept by the fast path: missing `/FirstChar`/`/LastChar`/`/Widths`, an empty font program, a symbolic TrueType font with `/Encoding`, a non-symbolic TrueType font without MacRoman/WinAnsi encoding or with `/Differences`, and (1b) a Type1 subset without `/CharSet`. Without Ghostscript these inputs now raise `BackendUnavailableError`.
- Ghostscript exits 0 after "reverting to normal PDF output" when it cannot keep a file PDF/A (for example a Separation ink name that is not UTF-8, or a substituted CID font). That output was published as PDF/A; it is now refused with Ghostscript's own reason.
- Still not detected without veraPDF: an embedded font program that is itself broken.
- `scripts/corpus_report.py` runs this measurement on any folder of PDFs.

Measured the same way on 25 ordinary public documents (papers, tax forms, RFCs, manuals, court opinions): compliant went from 17 to 18 at 1b and from 14 to 19 at 2b.

- A form widget for which a viewer paints nothing (an empty text field, a pushbutton without caption or border) and that has no appearance stream is no longer refused at 2b/3b: it gets an empty appearance. A field with a value, a border or a background is still refused.
- Ghostscript 10.08 damaged a bookmark whose action is an indirect object (measured with bookmarks into another file): the action is now made direct before Ghostscript runs.
- A file that defines one Separation ink name with two different colours (measured: a Pantone as Lab and as CMYK) failed PDF/A-2 6.2.4.4. The later definition now gets a numbered name; every page paints as before.
- **Changed: embedded files no longer stop a 1b/2b conversion.** PDF/A-1 and -2 forbid attachments; they are now left out of the output (the input is never modified) and named in a warning (log, and a `NOTE:` line from the CLI). Preflight reports `embedded_files_removed` instead of `embedded_files`. Still refused: a portfolio (`/Collection`) and a file attachment annotation, because removing those changes what the reader sees. Convert to 3b to keep attachments. With this the 25 documents reach 23 compliant at 1b and 24 at 2b.
- Still open, found by this measurement: at 1b Ghostscript can write coordinates above the PDF/A-1 limit of 32767 for a line stroked under a strongly stretched transform (1 document, veraPDF 6.1.12-2); a subset font that lacks a glyph the page uses is only seen by veraPDF (1 document).

## 4.0.0

### Release gate

The release workflow now runs the suite with real Ghostscript and veraPDF on Linux, Windows and macOS before building. It also runs on every push to `main`, pull request and manual run, without publishing; this reverses the earlier no-CI policy.

### Changed: default validation

- **The default changed: conversion now validates with veraPDF whenever veraPDF is available.** `validate` (library) defaults to `None` instead of `False`; the CLI `--validate` flag became a `--validate/--no-validate` pair with no flag meaning the same default. A non-compliant candidate is no longer published silently when veraPDF is installed: `auto` falls back to Ghostscript, otherwise the conversion is refused. Each conversion now costs one veraPDF run (measured about 1.1 s for a 1-page and 1.4 s for a 100-page simple file). An already-valid PDF/A input is now copied byte-for-byte by default instead of rewritten.
- To keep the old behaviour pass `validate=False` / `--no-validate`. `validate=True` / `--validate` is unchanged and still fails when veraPDF is missing.
- When veraPDF is not found the default still publishes, `result.validation` is None, and the CLI prints `UNVERIFIED` plus a one-line note on stderr.

### Compliance without validation

Nine input classes that the fast path stamped PDF/A although veraPDF rejected them are now handled by preflight and routing, so the result is the same with `validate=False`:

- Refused (new `ConversionError`): annotation subtypes not permitted by the level, annotation `/CA` below 1 (1b), `/NeedAppearances true`, non-identity transfer functions, optional content hidden by default (1b).
- Repaired on the fast path: `/AP /D` and `/R` removed; single-stream checkbox `/N` wrapped in a state dictionary; image XObject `/Interpolate` cleared; identity `/TR`/`/TR2` and (2b/3b) `/HTP` removed; fully visible `/OCProperties` removed (1b); XMP properties in undeclared namespaces dropped with a warning.
- Routed to the Ghostscript rewrite: inline images with `/I`/`/Interpolate`.

### Architecture

- Replaced the single mutation pipeline with profile-aware preflight plus adaptive backend orchestration.
- Added conservative pikepdf fast path and optional Ghostscript full-rewrite fallback.
- Added atomic publication so failed backend, validation or strict-fidelity checks preserve an existing destination.
- Added passthrough for already-valid PDFs after veraPDF confirmation.

### Compliance

- veraPDF validation now parses the requested flavour and `validationReport@isCompliant` rather than trusting process exit status or XMP claims.
- PDF/A-1b, 2b and 3b have separate profile policies.
- Added manual full-toolchain smoke testing for all supported flavours.

### Preservation fidelity

- Added optional raster fidelity reports using a controlled Ghostscript renderer and Pillow.
- Added `off`, `warn` and `strict` fidelity modes; strict mode is a publication gate.

### Fonts and color

- Unsafe Type0/CID, symbolic and custom-encoded font substitution is refused instead of guessed.
- OutputIntent and RGB/CMYK resource profiles are separated.
- ICC headers/component counts are validated before use.

### Security

- Added encrypted-PDF support with in-process temporary decryption.
- Passwords are never passed to Ghostscript command arguments.
- Added input-size limits and regular/non-empty input checks.
- Applied digital signatures are refused by default unless invalidation is explicitly allowed.

### CLI/API

- Added `preflight` command and JSON preflight output.
- Added backend selection (`auto`, `pikepdf`, `ghostscript`).
- Added fidelity controls and structured `ConversionResult` output from the Python API.
- Batch conversion now returns failure when any member fails.

### Packaging and development

- Python requirement is now 3.10+ to match the v4 type syntax actually used by the codebase.
- Removed `lxml` from runtime dependencies; it remains a test-only dependency.
- Added `fidelity` and `dev` extras and PEP 561 `py.typed` marker.
- Runtime `__version__` is derived from installed package metadata instead of being duplicated.
- Removed push/pull-request CI workflows by project policy. Manual quality gates live in `scripts/check.py` and `scripts/release_check.py`.
- PyPI release automation remains tag-only and now checks tag/version consistency, runs the test suite, builds distributions and runs `twine check` before publication. Publishing runs in a separate job that alone holds `id-token: write`; actions are pinned to commit SHAs.
- Minimum pikepdf is 10.3: 9.4.x fails at import and 9.5.0-10.2.0 fail the suite.
- The sdist now includes the test support files (`tests/conftest.py`, `tests/fixtures.py`, `tests/__init__.py`, `tests/data/sample.pdf.b64`), so its tests run from the unpacked archive.

## 3.1.0

- Added selectable PDF/A-1b, PDF/A-2b and PDF/A-3b metadata targets.

## 3.0.0

- Added per-font system resolver, resource color-space handling, batch conversion and optional veraPDF invocation.

## 2.0.0

- Improved ICC stream metadata, CMYK handling and basic font metrics; added batch/validation CLI options.
