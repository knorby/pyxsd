# pyxsd-catalog

`pyxsd-catalog` ships the official [TOML manifests](src/pyxsd_catalog/manifests/),
content resources, and provider adapters for [pyxsd](https://github.com/knorby/pyxsd).
The collection includes UBL schemas, an XRechnung validation profile, PDF
conversion formulas for XHTML and XRechnung invoices, verified MusicXML 4.0,
BPMN 2.0, CityGML 2.0/GML 3.1.1, and OpenDRIVE 1.4/1.5/1.7 resources with
OASIS mappings, and optional HTML recovery and Pandoc provider records. The
MusicXML, BPMN, CityGML, OpenDRIVE, and XRechnung example families select
pinned records through their `sources.toml` files. The base distribution has
no dependencies of its own; optional tools belong to extras or external
executables and are never installed automatically.

## Inspect the collection

From the pyxsd repository root, list the official formulas:

```sh
pyxsd catalog list --catalog catalog/src/pyxsd_catalog/manifests --kind formula
```

Pass a listed formula ID to `pyxsd catalog info` with the same `--catalog`
option to read its declared setup. Use `pyxsd catalog check` to see which
modes are ready where the formula will run. The check reports missing
prerequisites and setup instructions for the operator.

Both XRechnung invoice-to-PDF implementations use the profile's
`invoice-valid` gate before their first transform. It requires the UBL XSD,
EN 16931, and XRechnung checks to pass. If the invoice fails a required
check, rendering is blocked and the native validation reports remain
available.

## Publish an XHTML article

Compose a package from strict XHTML and a stylesheet, then use the installed
catalog's `xhtml-pdf@2` transform with the `weasyprint` extra. Member paths
belong to the package; the logical URL resolves relative references without
reading a checkout or fetching anything from `pyxsd.invalid`.

```python
from base64 import b64decode
from pathlib import Path

from pyxsd.catalog import Catalog
from pyxsd.formats.xhtml import compose_xhtml, inspect_xhtml_package
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    Pipeline,
    PipelineDocument,
    PipelineResource,
    SourceRef,
)

ns = "catalog:pyxsd.official"
source = SourceRef("clouds")
xhtml = PipelineResource.from_bytes(
    "article.xhtml",
    b'<html xmlns="http://www.w3.org/1999/xhtml">'
    b"<head><title>Clouds</title></head>"
    b"<body><h1>A field guide to clouds</h1></body></html>",
    media_type="application/xhtml+xml",
    origin=source,
)
stylesheet = PipelineResource.from_bytes(
    "styles/site.css",
    b"@page { size: 8cm 8cm; margin: 1cm; } h1 { color: #004488; }",
    media_type="text/css",
    origin=source,
)
document = PipelineDocument(
    (xhtml.to_xdm(),),
    FormatRef("application/xhtml+xml", representation="xdm-document"),
    provenance=DocumentProvenance(source),
)
package_format = FormatRef(
    "application/vnd.pyxsd.xhtml-package",
    catalog_id=f"{ns}/format/xhtml-package@2",
    representation="resource-package",
)
package = compose_xhtml(
    document,
    document_uri="articles/clouds/index.xhtml",
    stylesheet=stylesheet,
    output_format=package_format,
)
inspection = inspect_xhtml_package(package)
assert inspection.base_uri == "https://pyxsd.invalid/articles/clouds/index.xhtml"
assert inspection.primary_bytes == inspection.resources.get(inspection.member_path).read_bytes()

pipeline = Pipeline(catalog=Catalog.discover())
result = pipeline.run_transforms(package, [f"{ns}/transform/xhtml-pdf@2"], source=package.format)
Path("article.pdf").write_bytes(b64decode(result.final_document.xdm[0].lexical))
```

To verify the article and both XHTML invoice revisions against candidate
wheels, run this from the pyxsd repository root. The check installs both
wheels with the `xrechnung` extra in a fresh environment, runs the example,
and fetches the pinned invoice fixtures before running the invoice routes
offline. WeasyPrint's native libraries must be available.

```sh
wheel_dir="$(mktemp -d)"
uv build --wheel --out-dir "$wheel_dir/core"
uv build --wheel catalog --out-dir "$wheel_dir/catalog"
PYXSD_WHEEL="$(find "$wheel_dir/core" -maxdepth 1 -name '*.whl')" \
PYXSD_CATALOG_WHEEL="$(find "$wheel_dir/catalog" -maxdepth 1 -name '*.whl')" \
  uv run pytest catalog/tests/test_core_wheel_xhtml.py -q
```

## Run the XRechnung invoice formula

With the `xrechnung` extra installed and the pinned validation archives in a
local cache, list and run either PDF implementation with the installed CLI.
The pinned UBL 2.3 archive is 69,739,001 bytes, larger than both the default
source-byte budget and the default 16 MiB response budget;
`--max-source-bytes 70000000` and `--max-response-bytes 70000000` raise those
budgets for the verified content. GitHub-hosted downloads redirect to another
origin that must be authorized with `--allow-origin`:

```sh
pyxsd catalog fetch \
  catalog:pyxsd.official/resource/ubl-invoice-2.3-xsd@2021-06-15 \
  catalog:pyxsd.official/resource/en16931-ubl-validation@validation-1.3.16 \
  catalog:pyxsd.official/resource/xrechnung-ubl-validation@2.6.0 \
  --cache-root .cache --allow-network --max-source-bytes 70000000 \
  --max-response-bytes 70000000 \
  --allow-origin https://release-assets.githubusercontent.com
```

```sh
pyxsd pipeline routes invoice.xml \
  --to catalog:pyxsd.official/format/pdf@1 \
  --format catalog:pyxsd.official/format/ubl-invoice@1 \
  --profile catalog:pyxsd.official/profile/xrechnung-invoice@1 \
  --formula catalog:pyxsd.official/formula/xrechnung-invoice-pdf@1 \
  --implementation catalog:pyxsd.official/implementation/xrechnung-reportlab@1 \
  --cache-root .cache --offline --max-source-bytes 70000000 \
  --allow-origin https://release-assets.githubusercontent.com

pyxsd pipeline run invoice.xml \
  --to catalog:pyxsd.official/format/pdf@1 \
  --format catalog:pyxsd.official/format/ubl-invoice@1 \
  --profile catalog:pyxsd.official/profile/xrechnung-invoice@1 \
  --formula catalog:pyxsd.official/formula/xrechnung-invoice-pdf@1 \
  --implementation catalog:pyxsd.official/implementation/xrechnung-reportlab@1 \
  --route ROUTE_ID \
  --cache-root .cache --offline --max-source-bytes 70000000 \
  --allow-origin https://release-assets.githubusercontent.com \
  --output invoice=invoice.pdf
```

Use the route ID returned by `pipeline routes`. For the chained
implementation, pass the three transforms from its route listing with
repeated `--transform`; the same `--max-source-bytes` and `--allow-origin`
apply. Offline commands keep the source budget and origin authorization
because cached views reauthorize their recorded origins.

## HTML recovery

`html5lib.toml` declares format
`catalog:pyxsd.official/format/html@1` (`xdm-document`, media type
`text/html`, extensions `html` and `htm`), provider
`catalog:pyxsd.official/provider/html5lib@adapter-1` (distribution
`pyxsd-catalog`, entry point `html5lib`, capability `parse.html5.xdm`), and
requirement `catalog:pyxsd.official/requirement/html5lib-python@1` (Python
extra `html5lib` on `pyxsd-catalog`, setup remediation naming
`pyxsd-catalog[html5lib]`). Its provider entry point is
`pyxsd_catalog.adapters.html5lib:provider` and its public adapter classes are
`HtmlImportAdapter` and `Html5libProvider`; `HtmlImportAdapter` imports HTML
text into XHTML-namespaced XDM with parser-version, encoding, and located
recovery evidence. The optional extra installs `html5lib>=1.1`; importing the
catalog package, the adapter module, or either class never imports html5lib
or renderers. Missing or broken html5lib yields an unavailable probe with
remediation naming `pyxsd-catalog[html5lib]` and a `CapabilityUnavailable`
error on import. Recovery never executes scripts, fetches subresources, or
validates DTDs.

```sh
pyxsd catalog show catalog:pyxsd.official/provider/html5lib@adapter-1 \
  --catalog catalog/src/pyxsd_catalog/manifests
pyxsd catalog show catalog:pyxsd.official/requirement/html5lib-python@1 \
  --catalog catalog/src/pyxsd_catalog/manifests
```

## Sandboxed Pandoc conversions

`pandoc.toml` declares format
`catalog:pyxsd.official/format/pandoc-ast@1` (representation `xdm-map`,
media type `application/vnd.pandoc.ast+json`), provider
`catalog:pyxsd.official/provider/pandoc@adapter-1` (distribution
`pyxsd-catalog`, entry point `pandoc`, capability `transform.pandoc`), and
requirement `catalog:pyxsd.official/requirement/pandoc@1` (non-Python
executable `pandoc`, version `>=3`). The provider entry point is
`pyxsd_catalog.adapters.pandoc:provider`; `PandocProvider`, `PandocLimits`,
`PandocImportAdapter`, and `PandocExportAdapter` implement the capability.
The provider probes explicit absolute `paths["pandoc"]` or `pandoc` on `PATH`
with bounded `--version`, `--list-input-formats`, and `--list-output-formats`
commands, requires Pandoc 3 or later, and supports only explicit `cli`
transport. Import produces a strict JSON Pandoc AST map; export requires a
validated AST and an explicit text, XHTML, or binary target. Conversions use
only `--sandbox`, `--from=...`, `--to=...`, `-o -`, and optional
`--standalone`, with allowlisted `from`, `to`, `standalone`, `extensions`, and
`limits` settings and bounded `PandocLimits` bytes and time. Filters, Lua,
templates, defaults, includes, resource paths, URLs, extra arguments, and PDF
or `chunkedhtml` outputs are rejected before a process starts. No default
formula, transform, or provider pin is shipped, and the catalog never
installs tools or Python extras.

```sh
pyxsd catalog show catalog:pyxsd.official/provider/pandoc@adapter-1 \
  --catalog catalog/src/pyxsd_catalog/manifests
pyxsd catalog show catalog:pyxsd.official/requirement/pandoc@1 \
  --catalog catalog/src/pyxsd_catalog/manifests
```

## Entry points

pyxsd discovers the installed manifests through this entry point:

- group: `pyxsd.catalog`
- name: `official`
- value: `pyxsd_catalog.manifests`

The value names the package that holds the manifests; every immediate `*.toml`
resource in that package is one manifest.

The `pyxsd.providers` group registers adapter factories separately. pyxsd
loads the relevant factory when it probes that provider. See the
[package metadata](pyproject.toml) for available extras and the formula's
setup report for the requirements of the selected implementation.

## Configure provider launch environment

MCP forwards provider settings only when the operator grants each environment
variable to a canonical installed provider record with the repeatable
`--provider-env PROVIDER_ID=NAME` server option. `NAME` is read from the
server's launch environment and delivered only to that provider in trusted
pipeline execution; clean workers and other providers do not receive it. Repeat
the option for the same `PROVIDER_ID` to grant that provider several variables;
each variable may be granted only once per provider.

The catalog providers use these settings:

- `catalog:pyxsd.official/provider/weasyprint@adapter-1`:
  `PYXSD_RUNNER_PYTHON` for a prepared Python runner, or
  `PYXSD_WEASYPRINT_CLI` for a confinement-ready CLI wrapper, optionally with
  `PYXSD_WEASYPRINT_SANDBOX_PROFILE`.
- `catalog:pyxsd.official/provider/xrechnung-reportlab@adapter-1`:
  `PYXSD_RUNNER_PYTHON` for a prepared Python runner.

For example, to use one prepared Python environment for both providers:

```bash
PYXSD_RUNNER_PYTHON=/path/to/prepared/python \
pyxsd-mcp --execution-backend trusted-local \
  --provider-env catalog:pyxsd.official/provider/weasyprint@adapter-1=PYXSD_RUNNER_PYTHON \
  --provider-env catalog:pyxsd.official/provider/xrechnung-reportlab@adapter-1=PYXSD_RUNNER_PYTHON
```

The WeasyPrint CLI transport can receive several settings at once:

```bash
PYXSD_WEASYPRINT_CLI=/path/to/weasyprint-wrapper \
PYXSD_WEASYPRINT_SANDBOX_PROFILE=/path/to/profile.sb \
pyxsd-mcp --execution-backend trusted-local \
  --provider-env catalog:pyxsd.official/provider/weasyprint@adapter-1=PYXSD_WEASYPRINT_CLI \
  --provider-env catalog:pyxsd.official/provider/weasyprint@adapter-1=PYXSD_WEASYPRINT_SANDBOX_PROFILE
```

In-process rendering uses the extras installed in the MCP launch environment,
for example `uvx --from 'pyxsd[mcp]' --with 'pyxsd-catalog[weasyprint,reportlab]' pyxsd-mcp`,
and needs no provider environment grant. The WeasyPrint CLI transport also
requires the configured executable to be available through `PYXSD_WEASYPRINT_CLI`
or the executor `PATH`; grant `PYXSD_WEASYPRINT_CLI` or `PATH` to that provider.

## Compatibility contract

`catalog_version`, `namespace`, and `manifest_revision` in each manifest are
the compatibility contract. References can pin individual record revisions
using `catalog:<namespace>/<kind>/<name>@<revision>`. The distribution
version is informational provenance.

See the [catalog reference](https://pyxsd.knorby.com/catalog.html) for the
catalog model, source loading, verified resources, locks, and bundles.
