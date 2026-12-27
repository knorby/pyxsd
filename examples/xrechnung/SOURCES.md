# XRechnung example sources

The XRechnung examples use the installed `pyxsd-catalog` distribution's verified resources.
[`sources.toml`](sources.toml) selects the schema and sample records; the
catalog manifests supply the origin URLs, revisions, digests, and licenses.
`download_sources.py` fetches the pinned archives into the catalog cache,
which defaults to the same location as the `pyxsd` CLI cache and can be
selected through catalog settings or the family `CACHE_ROOT` override.
Subsequent example runs reuse verified content offline.

## Attribution and redistribution stance

| Section | Origin | License | Redistributed by this repo? |
| --- | --- | --- | --- |
| `ubl-schema` | [OASIS UBL 2.3 OS](https://docs.oasis-open.org/ubl/os-UBL-2.3/) XSD closure | OASIS copyright notice (below) | No — download-only |
| `ubl-data` | [KoSIT XRechnung test suite](https://github.com/itplr-kosit/xrechnung-testsuite) tag `v2026-08-31` | Apache-2.0 | No — download-only |

## Verbatim license evidence

### OASIS (UBL 2.3)

From `UBL-Invoice-2.3.xsd`:

> Copyright (c) OASIS Open 2021. All Rights Reserved.

The trailing grant in the same file permits copying and furnishing to
others "without restriction of any kind" as long as the copyright notice
and that paragraph travel with the copies, while the document itself may
not be modified. The catalog materializes the original schema bytes.

### KoSIT (XRechnung test suite)

Repository license: Apache-2.0 (`LICENSE` in `itplr-kosit/xrechnung-testsuite`).

## Data hygiene

- Instance documents are real upstream content. The XRechnung invoices
  are test fixtures authored for conformance testing, not personal data.
- The catalog verifies downloaded and cached bytes against the same pins.
  A digest mismatch stops the operation.
