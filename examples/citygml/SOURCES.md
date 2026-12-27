# CityGML example sources

The CityGML examples use the installed `pyxsd-catalog` distribution's verified resources.
[`sources.toml`](sources.toml) selects the schema closure and OGC sample
records; the catalog manifest
(`src/pyxsd_catalog/citygml/manifests/schema.toml` in the `pyxsd-catalog` repository) supplies the origin URLs,
revisions, SHA-256 digests, archive members, license, OASIS URL mappings, and
roles. `download_sources.py` fetches the pinned resources into the catalog
cache, which defaults to the same location as the `pyxsd` CLI cache and can
be selected through catalog settings or the family `CACHE_ROOT` override.
Subsequent example runs reuse verified content offline.

## Attribution and redistribution stance

| Section | Origin | License | Redistributed by this repo? |
| --- | --- | --- | --- |
| `citygml-schema` | [OGC CityGML 2.0 schema archive](https://schemas.opengis.net/citygml/citygml-2_0_0.zip) archive members plus the [schemas.opengis.net](https://schemas.opengis.net/) GML 3.1.1 closure, w3.org `xml.xsd`/`xlink.xsd`, and [OASIS xAL](https://docs.oasis-open.org/election/external/xAL.xsd) | OGC copyright notice (below); W3C and OASIS notices in each file | No — download-only |
| `citygml-samples` | OGC CityGML 2.0 archive examples under `citygml/examples/2.0/building/` | OGC copyright notice (below) | No — download-only |
| `citygml-schema` OASIS mapping | `components/citygml/catalog.xml` in the `pyxsd-catalog` repository | Apache-2.0 (catalog-owned) | No — publication-gated component |

The CityGML archive is pinned by SHA-256
`bc716b2578c16fde3de96587c8b0ff9302bb10ca244b384535a4bec4af587e62`; its
XSD modules and example models are selected as individual archive members
with their pristine member SHA-256 digests. The legacy GML/W3C/OASIS HTTP
upstream URLs and their SHA-256 digests remain recorded on each catalog
resource; retrieval uses separately verified HTTPS locators with the same
pinned SHA-256, and the fetch policy explicitly authorizes each origin before
bytes enter the verified cache. The verified OASIS catalog maps absolute
schema references to the pinned resources, and schema compilation localizes
those references only inside a temporary materialized tree; cached bytes and
the archive hierarchy stay unchanged.

## Pre-publication component gate

The catalog-owned OASIS mapping `citygml-oasis-catalog@1` pins a
`raw.githubusercontent.com/knorby/pyxsd-catalog/<commit>/components/citygml/catalog.xml`
URL for the component publication commit, which is not published yet. Until
publication, fetch the pinned archives normally and seed the mapping's
verified bytes from a local `pyxsd-catalog` checkout by setting
`PYXSD_CATALOG_COMPONENT_ROOT=/path/to/pyxsd-catalog` (or passing
`--component-root PATH`) to `download_sources.py`; `store.put` verifies the
pinned SHA-256 before admitting the bytes. Without the hook the mapping is
reported as a publication-gated missing resource (and real-schema tests skip
with that reason) instead of suggesting the unpublished URL is live.

## Verbatim license evidence

### OGC (CityGML schemas, GML 3.1.1 closure)

From `https://schemas.opengis.net/citygml/2.0/ReadMe.txt`:

> The CityGML 2.0.0 standard is defined in the OGC document 12-019.
> Policies, Procedures, Terms, and Conditions of OGC(r) are available
> http://www.opengeospatial.org/ogc/legal/ .
> Copyright (c) 2012 Open Geospatial Consortium.

The archive also carries `citygml/xAL/OASIS_COPYRIGHT_NOTICE.pdf` and the
xAL schema notice. OGC publishes no SPDX identifier for the schema files.
Long-standing practice (citygml4j, 3D City Database, val3dity, and others)
treats the files as redistributable verbatim with the notice kept; this
project takes the more conservative route of fetching at run time and never
redistributing. Do not label these files CC0 or public domain.

## Data hygiene

- Instance documents are real upstream content: the OGC LOD1/LOD2
  buildings are example datasets, not personal data.
- The catalog verifies downloaded and cached bytes against the same pins.
  A digest mismatch stops the operation.
