# MusicXML example sources

The MusicXML examples use the installed `pyxsd-catalog` distribution's verified resources.
[`sources.toml`](sources.toml) selects the schema record; the catalog
manifest (`src/pyxsd_catalog/musicxml/manifests/schema.toml` in the `pyxsd-catalog` repository) supplies the
origin URL, revisions, SHA-256 digests, license, OASIS URL mappings, and
roles. `download_sources.py` fetches the pinned archive into the catalog
cache, which defaults to the same location as the `pyxsd` CLI cache and can
be selected through catalog settings or the family `CACHE_ROOT` override.
Subsequent example runs reuse verified content offline.

## Attribution and redistribution stance

| Section | Origin | License | Redistributed by this repo? |
| --- | --- | --- | --- |
| `musicxml-schema` | [W3C MusicXML 4.0](https://github.com/w3c-cg/musicxml) release zip | W3C Community Final Specification Agreement | No — download-only |
| `musicxml-schema` OASIS mapping | `components/musicxml/catalog.xml` in the `pyxsd-catalog` repository | Apache-2.0 (catalog-owned) | No — publication-gated component |

This family additionally reads the committed public-domain Bach chorale
(`instance.xml`) that already ships with the long-standing MusicXML
example.

## Verbatim license evidence

### W3C Music Notation Community Group (MusicXML 4.0)

From `schema/musicxml.xsd` in the release zip:

> Copyright © 2004-2021 the Contributors to the MusicXML Specification,
> published by the W3C Music Notation Community Group under the W3C
> Community Final Specification Agreement (FSA)

The zip carries no separate `LICENSE` file; the XSD header is the license
evidence. The schema's absolute `xml.xsd`/`xlink.xsd` imports are localized
in the temporary materialization used for compilation through the catalog's
OASIS mapping to the pinned archive member resources. The verified archive
bytes remain unchanged, and the temporary tree expires when compilation's
scope ends.

## Pre-publication component gate

The catalog-owned OASIS mapping `musicxml-oasis-catalog@1` pins a
`raw.githubusercontent.com/knorby/pyxsd-catalog/<commit>/components/musicxml/catalog.xml`
URL for the component publication commit, which is not published yet. Until
publication, fetch the W3C archive normally and seed the mapping's verified
bytes from a local `pyxsd-catalog` checkout by setting
`PYXSD_CATALOG_COMPONENT_ROOT=/path/to/pyxsd-catalog` (or passing
`--component-root PATH`) to `download_sources.py`; `store.put` verifies the
pinned SHA-256 before admitting the bytes. Without the hook the mapping is
reported as a publication-gated missing resource (and real-schema tests skip
with that reason) instead of suggesting the unpublished URL is live.

## Data hygiene

- Instance documents are real upstream content: the committed chorale
  is a public-domain score, not personal data.
- The catalog verifies downloaded and cached bytes against the same pins.
  A digest mismatch stops the operation.
