# Third-party notices

`pdf2pdfa` is MIT-licensed. The following bundled data assets have separate permissive/public-domain terms.

## Compact ICC Profiles

The bundled files `pdf2pdfa/data/sRGB.icc.b64` and `pdf2pdfa/data/CMYK.icc.b64` are Base64 encodings of:

- `sRGB-v2-micro.icc`
- `CGATS001Compat-v2-micro.icc`

from **Compact ICC Profiles** by Clinton Ingram (`saucecontrol`).

Upstream project: `saucecontrol/Compact-ICC-Profiles` on GitHub.

The upstream project releases all profiles in the collection to the public domain under **Creative Commons CC0 1.0 Universal**. These profiles are bundled to provide small, redistributable default RGB and CMYK color-space profiles without importing a restrictive profile license into the Python package.

The CMYK profile contains an `A2B0` mapping based on CGATS TR 001-1995 characterization data and is intended as a compact default source/display mapping. It is not presented as a press-specific output characterization profile. A caller that requires a specific printing condition should supply an appropriate ICC OutputIntent explicitly.

## colord SWOP TR005 profile

The bundled file `pdf2pdfa/data/SWOP_TR005.icc.b64` is a Base64 encoding of `SWOP_TR005_coated_5.icc` ("SWOP TR005 Coated", ICC v2.2 output profile, 122072 bytes, SHA-256 `83cecb046506bb3ad976cd549ecc3b90598c0f15b7d3e8d2a4c987b3c723889a`), unmodified, as shipped in the Debian package `colord-data` 1.4.8-3 (`/usr/share/color/icc/colord/`).

It is built from `data/profiles/SWOP_TR005_coated_5.iccprofile.xml` of **colord** by Richard Hughes (`hughsie/colord`). That file declares `<license>CC0</license>` and the copyright text "This profile is free of known copyright restrictions", which the profile also carries.

The characterization data are from **ANSI/CGATS/SWOP TR 005-2007**, "Color Characterization Data for SWOP proofing on Grade 5 coated paper". Copyright 2007 by NPES The Association for Suppliers of Printing, Publishing and Converting Technologies. Their terms, as quoted in the colord file: "Profiles, or other derivative work, based on these data may be distributed with no further permissions from CGATS. However, this Technical Report must be identified as the source of the characterization data."

It is used only as the blending colour space of a DeviceCMYK transparency group, which needs a PCS-to-CMYK (`B2A`) mapping that the compact CMYK profile lacks. It is not a statement about any specific press.
