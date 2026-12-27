# CityGML: buildings as an SVG plan and a shaded 3D plot

Geospatial formats still need a rendering path. This workflow compiles the
official **OGC CityGML 2.0**
schema closure once, binds real `CityModel` documents into pyxsd's typed
tree, walks the GML solids, and produces two server-side artifacts with no
GIS stack and no JavaScript:

- **`plan_svg.py`** — a top-down SVG plan: every surface ring projected to
  `x`/`y`, buildings filled by normalized `bldg:measuredHeight`.
- **`plot_city3d.py`** — a Matplotlib `Poly3DCollection` PNG: wall and roof
  faces shaded by absolute elevation and building height.

The samples are the OGC's own example models, shipped inside the CityGML
schema archive: `Building_LOD2-EPSG25832.gml` (7 surfaces, solids declared
by `xlink:href` into the semantic surfaces), `Building_LOD1-EPSG25832.gml`
(smallest full model), and `Building_and_garage_LOD2-EPSG25832.gml` (a
`Building` with a nested `BuildingPart`, plus an `OrientableSurface`
wrapper).

## Setup

```sh
uv run --with pyxsd-catalog python examples/citygml/download_sources.py \
    --only citygml-schema --only citygml-samples
uv sync --group examples-matplotlib   # only needed for plot_city3d.py
```

The catalog manifest (`src/pyxsd_catalog/citygml/manifests/schema.toml` in the `pyxsd-catalog` repository)
supplies the official archive and closure URLs, revisions, SHA-256 digests,
licenses, roles, and OASIS URL mappings. [`sources.toml`](sources.toml)
selects the canonical resource IDs and OGC sample roles; `download_sources.py`
fetches them into the catalog cache, which defaults to the same location as
the `pyxsd` CLI cache and can be selected through catalog settings or the
family `CACHE_ROOT` override. Repeating the command verifies cached content
without network access. [`SOURCES.md`](SOURCES.md) records the license
evidence and attribution.

**Pre-publication component gate:** the schema closure includes the
catalog-owned OASIS mapping
`catalog:pyxsd-catalog/resource/citygml-oasis-catalog@1`, whose pinned URL
under `raw.githubusercontent.com/knorby/pyxsd-catalog` is not live until the
component publication commit is published. Until then that URL returns 404, so
a fresh cache cannot fetch the mapping over HTTPS. Seed its verified bytes
offline from a local `pyxsd-catalog` checkout instead (the pinned SHA-256 is
checked before admission):

```console
$ PYXSD_CATALOG_COMPONENT_ROOT=/path/to/pyxsd-catalog \
    uv run --with pyxsd-catalog python examples/citygml/download_sources.py \
    --only citygml-schema --only citygml-samples
```

The same checkout path can be passed as `--component-root PATH`. Real-schema
tests skip with this publication-gate reason when the verified mapping is
absent.

## Run

```sh
# default sample, default output under examples/citygml/out/
uv run --with pyxsd-catalog python examples/citygml/plan_svg.py
uv run --with pyxsd-catalog python examples/citygml/plot_city3d.py

# explicit sample and destination
uv run --with pyxsd-catalog python examples/citygml/plan_svg.py <model.gml> \
    -o examples/citygml/out/lod1-plan.svg
uv run --with pyxsd-catalog python examples/citygml/plot_city3d.py <model.gml> -o out/city3d.png
```

With no sample argument, both CLIs materialize the selected OGC LOD2 example
from the verified archive for the duration of the run.

## Serve

The family also includes a local FastAPI use for curated rendering and
submitted XML validation. It reuses this family's pinned schema closure,
OGC samples, plan renderer, and 3D plot:

```sh
uv run --with pyxsd-catalog python examples/citygml/download_sources.py \
    --only citygml-schema --only citygml-samples
uv sync --group examples-fastapi --group examples-matplotlib
uv run --with pyxsd-catalog uvicorn examples.citygml.server:app --port 8000
```

Open <http://127.0.0.1:8000/> for the sample browser. `/render/lod1` and
`/render/lod2` return SVG plans; add `?format=png` for the 3D plot.
Submit a CityGML document for diagnostics and a building count:

```sh
curl --data-binary @model.gml -H 'Content-Type: application/xml' \
    http://127.0.0.1:8000/validate
```

The published CityGML samples carry their documented schema and instance
findings, so validation reports them while curated rendering still works.
This is a local example, not a deployment recipe for untrusted uploads.

From Python, compile once per process and reuse the schema:

```python
from pathlib import Path

from examples.citygml.plan_svg import collect_buildings, render_plan
from examples.citygml.plot_city3d import plot_city_3d
from examples.citygml.common.schemas import compile_schema
from examples.citygml.common.sources import resolve_sample

with resolve_sample(
    "citygml-samples",
    "citygml/examples/2.0/building/Building_LOD2-EPSG25832.gml",
).materialize() as sample:
    document = compile_schema().parse(sample)
buildings = collect_buildings(document)  # [{id, rings: [[(x, y), ...]], measured_height}]
svg = render_plan(document, width=900)  # deterministic bytes
png = plot_city_3d(document, Path("out/city3d.png"))
```

## What the walk understands

- `lod2Solid` first, then `lod1Solid`: `Solid → exterior → CompositeSurface`
  or `MultiSurface → surfaceMember → Polygon|Triangle → exterior →
  LinearRing → posList` (`srsDimension="3"`, space-separated ordinates).
- `surfaceMember xlink:href="#id"` references, resolved against a
  document-wide `gml:id` index (the OGC LOD2 solids are written this way).
- `OrientableSurface → baseSurface` wrappers (the garage example).
- Semantic `boundedBy` `WallSurface`/`RoofSurface`/`GroundSurface` →
  `lod2MultiSurface` when a building has no solid.
- Nested `BuildingPart`s are listed as their own footprint with their own
  `measuredHeight` instead of being merged into the parent.
- Only the outer ring of each polygon is kept; rings are closed before
  rendering. `bldg:measuredHeight` is read from the element text; its
  `uom="#m"` is a dangling local fragment reference in the official files
  and is deliberately not resolved.

The plan view is north-up (y inverted for SVG), scaled to the requested
width, and deterministic: buildings are sorted by `gml:id`, coordinates are
formatted with fixed precision, and nothing timestamped is emitted.

## Known findings on the stock schema

`compile_schema()` composes the real CityGML 2.0 closure and the
GML 3.1.1 closure it imports. This example renders despite pyxsd's schema
findings; adding `require_valid()` would stop it. Findings include:

- `particle-restriction` — pyxsd reports restriction/extension mismatches in
  GML 3.1.1, including geometry types derived by
  extension inside restrictions of `AbstractGeometryType` (and similar
  `metaDataProperty`/`description` sequence mismatches).

Instance findings, including content-order errors, are available on
`document.report`. These describe this processor and configuration, not a
verdict shared by every validator. The renderers use the bound buildings,
solids, and semantic surfaces. Inspect the report alongside the artifact;
a rendered view does not establish validity or complete geometry support.

## Limitations

- LOD1/LOD2 `gml:Solid` geometry only; LOD3/LOD4 solids, `lod2MultiSurface`
  buildings without solids beyond the `boundedBy` fallback, and ADE
  geometry are not traversed.
- Footprint outer rings only: interior rings (courtyards) are ignored.
- No reprojection. The samples are ETRS89/UTM32N (EPSG:25832) with
  absolute heights; the plan treats the ordinates as a planar metre grid.
- No appearance/textures, no `dem:ReliefFeature` terrain rendering, no
  glTF/Cesium export. The 3D view is a static PNG; a browser viewer is out
  of scope for a server-side example.
- Building parts are separate entries, so a parent's `measuredHeight` and
  its parts' heights are not combined into one number.
- CityGML 1.0 and 3.0 encodings are not supported (different namespaces
  and different geometry encodings).

## Tests

```sh
uv run pytest tests/test_citygml_examples.py tests/test_citygml_server.py -q
```

The synthetic subset tests (ring extraction, `xlink`/`OrientableSurface`
following, ring closure, height shading, deterministic SVG, PNG output)
always run. The real-model tests skip when the selected verified catalog
resources are not cached and name the fetch command in the skip reason.

## Attribution

The CityGML 2.0 schemas and example models are published by the Open
Geospatial Consortium (© 2012 OGC); licenses and verbatim notices are
recorded in [`SOURCES.md`](SOURCES.md).
