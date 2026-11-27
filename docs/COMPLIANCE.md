# PDF/A compliance model

`pdf2pdfa` distinguishes **conversion**, **standards conformance verification**, and **visual fidelity verification**.

A file is not considered verified merely because it contains `pdfaid:part` and `pdfaid:conformance` metadata. When validation is enabled, an external veraPDF result for the requested flavour is the conformance gate. Visual fidelity is a separate optional gate and cannot substitute for standards validation.

## Supported targets

| Target | Transparency | Embedded arbitrary files | JavaScript | Encryption |
|---|---:|---:|---:|---:|
| PDF/A-1b | no | no | no | no |
| PDF/A-2b | yes | no | no | no |
| PDF/A-3b | yes | yes | no | no |

The table describes the policy enforced by the current converter. A feature being permitted by a profile does not by itself prove that every representation of that feature is conformant; veraPDF remains the standards oracle when validation is requested.

## Verified versus unverified output

### Verified

Created with the default `validate=None` while veraPDF is available, or with `validate=True` / CLI `--validate`, and accepted by veraPDF for the exact requested flavour.

Properties:

- the candidate was validated before publication;
- validation failure leaves an existing destination untouched;
- an already-valid source can be copied unchanged instead of rewritten;
- automatic mode may retry with the full-rewrite backend if the fast-path candidate fails validation.

### Unverified

Created without veraPDF validation: with the default `validate=None` when veraPDF is not found, or with `validate=False` / CLI `--no-validate`. `result.validation` is None. This mode exists for environments where veraPDF is unavailable or where callers deliberately separate conversion and validation.

An unverified output is a **PDF/A candidate**, not a library guarantee of standards compliance. The CLI labels it `UNVERIFIED` for this reason.

## Fidelity modes

Visual fidelity answers a different question from PDF/A validation: whether the rendered result materially changed relative to the source.

- `fidelity="off"` — no raster comparison;
- `fidelity="warn"` — compare pages and return the report, but do not block publication;
- `fidelity="strict"` — page-count, page-size or rendered-difference failures block atomic publication.

The checker renders source and candidate through the same Ghostscript raster pipeline and compares the resulting images using bounded pixel tolerances. This detects many visible regressions, but it does not prove semantic equivalence of text, links, annotations or embedded files.

## Font policy

The object-level backend embeds missing fonts only when the original mapping can be preserved conservatively.

It refuses to rewrite the following as generic WinAnsi TrueType fonts:

- Type0/CID fonts;
- custom encodings;
- Symbol and ZapfDingbats substitutions;
- unsupported font subtypes;
- arbitrary unknown font families unless the caller explicitly provides a simple-font override.

These cases are routed to a full rewrite in automatic mode or fail when the pikepdf backend is forced.

## Color policy

OutputIntent and resource color profiles have separate roles.

- custom OutputIntent ICC profiles are validated structurally;
- RGB replacement profiles must declare three components;
- CMYK replacement profiles must declare four components;
- the library does not describe a custom CMYK profile as sRGB;
- resource normalization is intentionally conservative and does not pretend to be a full color-management engine.

Difficult color transformations belong to the full-rewrite backend and still require validation.

## PDF/A-1

PDF/A-1 has the strictest feature constraints among the supported targets. Automatic mode routes transparency and similar features to the full rewrite path rather than attempting to relabel a PDF 1.5+ object graph as PDF/A-1.

The pikepdf fast path saves PDF/A-1 candidates at PDF 1.4 compatibility and disables object streams (`tests/test_pdfa_levels.py::test_pikepdf_1b_saves_pdf14_without_object_streams`, from an input that has object streams).

## PDF/A-2

PDF/A-2 permits features such as transparency that PDF/A-1 does not. Embedded arbitrary files are still treated as a profile blocker.

## PDF/A-3

PDF/A-3 permits embedded files. The converter therefore does not automatically classify their mere presence as an error for a `3b` target.

Both routes complete every embedded file specification as clause 6.8 requires: a missing `/F` or `/UF` is copied from the other, a missing `/AFRelationship` becomes `/Unspecified` (the input states no relationship), a missing or malformed MIME `/Subtype` is taken from the file name with Python's built-in `mimetypes` table, or `application/octet-stream` when the name gives none (the value 19005-3 prescribes for an unknown type), and a specification that no `/AF` array lists is added to the catalog `/AF`. A specification with neither `/F` nor `/UF` is refused. Files attached through FileAttachment annotations count as embedded files at every level, so they are refused for `1b` and `2b` like the EmbeddedFiles name tree.

## Annotations and optional content

- Annotations get the Print flag and lose Invisible (and ToggleNoView from PDF/A-2 on); a PDF/A-2/3 Popup without `/F` is left as is, as the standard allows. Annotations flagged Hidden or NoView are refused: PDF/A forbids the flags, and clearing them would display what the page hides.
- For `2b` and `3b`, an annotation without an appearance stream is refused, except Popup, Link and zero-size annotations, which PDF/A exempts. No appearance is generated: one cannot be derived faithfully in general, and Ghostscript 10.08 either copies the annotation without `/AP` (veraPDF 6.3.3-1 fails) or, for a form widget, drops it.
- For `2b` and `3b`, optional content configurations get a unique `/Name` when theirs is missing, empty or a duplicate, every OCG is listed in each `/Order`, and `/AS` is removed. The default ON/OFF state of every layer is unchanged; only the event-driven state changes that `/AS` describes are lost, which PDF/A-2 forbids.
- Annotation subtypes outside the PDF/A list are refused: for `1b` anything but Text, Link, FreeText, Line, Square, Circle, Highlight, Underline, Squiggly, StrikeOut, Stamp, Ink, Popup, Widget, PrinterMark and TrapNet; `2b`/`3b` also allow Polygon, PolyLine, Caret, FileAttachment, Watermark and Redact. Removing the annotation would lose content, and Ghostscript keeps it, so neither route is compliant.
- Down (`/D`) and rollover (`/R`) appearances are removed and the normal appearance kept: PDF/A allows only `/N`, and a static rendering never shows the other two. A checkbox or radio button whose `/N` is a single stream gets it wrapped as `/N << /state stream >>` with `/AS` set, where the state is the field's `/AS`, else its (inherited) value `/V`, else `/Off`; the field and its value are kept.
- For `1b`, an annotation with `/CA` below 1 is refused: PDF/A-1 requires 1.0 and forcing it would change the rendering. A form with `/NeedAppearances true` is refused at every level: the stored appearances may be stale, and Ghostscript drops the form.
- For `1b`, `/OCProperties` is removed when every layer is visible in the default view (nothing changes on the page). If any content is hidden by default (`/OFF`, `BaseState /OFF`, `/AS`, or an OCMD), the input is refused: removing optional content would display it.

## Images, graphics state and metadata

- Image `/Interpolate true` is set to false on image XObjects on the fast path. An inline image with `/I` or `/Interpolate` is routed to the Ghostscript rewrite, which drops the flag. This changes resampling in viewers that honoured the hint; the fidelity check (Ghostscript renderer) measures the same difference for both routes.
- ExtGState `/TR /Identity` and `/TR2 /Identity` are removed, as is `/HTP` for `2b`/`3b`: none changes the rendering. `/TR2 /Default` is permitted and kept. A real transfer function is refused: PDF/A forbids it and removing it changes the colours.
- XMP properties in a namespace that is neither predefined for the level nor declared by a PDF/A extension schema are dropped with a warning (`aux`, `crs` and `xmpDM` count as predefined only from PDF/A-2 on). Ghostscript drops them as well. The rest of the metadata is kept.

Preserving attachment semantics through a full rewrite can be backend-dependent. For workflows where attachments are business-critical, use validation and independently test that the expected attachments remain present.

## Existing PDF/A files

When validation runs (the default whenever veraPDF is available) and the source claims the requested profile, `pdf2pdfa` validates the source first. If veraPDF confirms compliance, the source is copied byte-for-byte instead of being needlessly transformed.

Without validation, an existing XMP claim is not trusted enough to trigger passthrough.

## Digital signatures

A structurally applied digital signature is treated separately from an empty signature form field.

Any conversion that rewrites bytes can invalidate a signature. Signed PDFs are rejected by default. The caller must explicitly opt into signature invalidation before conversion is attempted.

## Test strategy

Compliance-related testing is intentionally split into four layers:

1. **unit and structural tests** for policies, parsing and object-graph decisions;
2. **generated adversarial fixtures** for transparency, JavaScript, attachments, signatures, Type0/CID fonts and device color spaces;
3. **veraPDF integration validation** as the standards conformance gate;
4. **visual fidelity comparison** as an independent preservation oracle.

The repository intentionally does not run these on push or pull request. Before release, `python scripts/check.py --full` runs the complete manual gate. A passing unit test suite without veraPDF integration is not treated as proof of PDF/A compliance.
