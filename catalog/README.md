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
or `chunkedhtml` outputs are rejected before a process starts. This manifest
ships no formula or transform of its own, and the catalog never installs
tools or Python extras. The schema-backed Pandoc XML AST formula
`catalog:pyxsd.official/formula/xhtml-docx@1` and its transforms are declared
in `pandoc-xml.toml`; the private project below nests that implementation.

```sh
pyxsd catalog show catalog:pyxsd.official/provider/pandoc@adapter-1 \
  --catalog catalog/src/pyxsd_catalog/manifests
pyxsd catalog show catalog:pyxsd.official/requirement/pandoc@1 \
  --catalog catalog/src/pyxsd_catalog/manifests
```

## Extend the catalog with a private project

An application author keeps the installed official catalog, adds one local
manifest and its stylesheets, and reuses the official XHTML-to-DOCX
implementation. No provider code, fork, or release is needed. The synthetic
project in
[`tests/fixtures/private-ingredient`](tests/fixtures/private-ingredient/catalog.toml)
is the worked example. It declares a private format, two XSLT transforms to
the official `catalog:pyxsd.official/format/xhtml@1`, one formula, and two
implementations. Its standard implementation nests the installed Pandoc
implementation by its full catalog ID:

```toml
catalog_version = 2
namespace = "example.ingredients"
manifest_revision = "1"

[transforms.ingredient-xhtml]
revision = "1"
input = "format/ingredient@1"
output = "catalog:pyxsd.official/format/xhtml@1"
provider = "catalog:pyxsd.official/provider/xslt@builtin-1"
capability = "transform.xslt"
settings = { stylesheet = "resource/ingredient-xhtml-xsl@1" }

[formulas.ingredient-docx]
revision = "1"
input = "format/ingredient@1"
output = "catalog:pyxsd.official/format/docx@1"

[implementations.ingredient-docx-standard]
revision = "1"
formula = "formula/ingredient-docx@1"
steps = ["transform/ingredient-xhtml@1", "catalog:pyxsd.official/implementation/xhtml-docx-pandoc@1"]
modes = [{ transport = "in-process" }]
```

The manifest copies no Pandoc record. The nested
`catalog:pyxsd.official/implementation/xhtml-docx-pandoc@1` brings its two
transforms, the Pandoc XML AST intermediate, its `cli` transport, and
`catalog:pyxsd.official/requirement/pandoc-xml@1`. That intermediate is
`catalog:pyxsd.official/format/pandoc-ast@2`, an XDM document with media type
`application/vnd.pandoc.ast+xml` that each transform validates against the
pinned `.rnc` grammar
`catalog:pyxsd.official/resource/pandoc-xml-validation-rnc@1`. The parent
declares a transport only for its own XSLT step and may not restate a
transport or requirement of what it nests. The second implementation,
`ingredient-docx-editorial@1`, differs only in its stylesheet. Both satisfy
the same formula contract, so each is an explicit choice: an available
implementation is never selected for a caller that did not name it.

### Local records plus installed records

A local source supplies the private records. Installed distributions supply
the official ones only when discovery is requested. Each choice applies to
that one call and is stored nowhere.

```python
from pyxsd.catalog import Catalog, FileCatalogSource, resolve_formula

project = FileCatalogSource("catalog/tests/fixtures/private-ingredient")
catalog = Catalog.discover(sources=[project], installed=True)
resolved = resolve_formula(catalog, "catalog:example.ingredients/formula/ingredient-docx@1")
assert [str(item.id) for item in resolved.implementations] == [
    "catalog:example.ingredients/implementation/ingredient-docx-editorial@1",
    "catalog:example.ingredients/implementation/ingredient-docx-standard@1",
]
```

Pass `formula` and `implementation` to `Pipeline.routes` to plan one chain
and run the route it returns. The built-in XSLT provider ships inside pyxsd
rather than as an entry point, so it is bound explicitly:

```python
from base64 import b64decode
from hashlib import sha256
from pathlib import Path

from pyxsd.catalog import CatalogResourcePolicy, FetchMode, ResourceCache, VerifiedResourceStore
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    Pipeline,
    PipelineDocument,
    SourceRef,
    XsltProvider,
)
from pyxsd.providers import ProviderRegistry
from pyxsd.remote import RemoteResourcePolicy
from pyxsd.xdm import XdmDocument

providers = ProviderRegistry(catalog=catalog)
providers.register(catalog.get("catalog:pyxsd.official/provider/xslt@builtin-1"), XsltProvider)
store = VerifiedResourceStore(ResourceCache(".cache"))
pipeline = Pipeline(
    catalog=catalog,
    providers=providers,
    resource_policy=CatalogResourcePolicy(
        catalog, RemoteResourcePolicy(), store=store, fetch_mode=FetchMode.OFFLINE
    ),
)
data = Path("catalog/tests/fixtures/private-ingredient/ingredient.xml").read_bytes()
source = FormatRef(
    "application/xml",
    catalog_id="catalog:example.ingredients/format/ingredient@1",
    representation="xdm-document",
)
target = FormatRef(
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    catalog_id="catalog:pyxsd.official/format/docx@1",
    representation="binary",
)
document = PipelineDocument(
    (XdmDocument.parse(data),),
    source,
    provenance=DocumentProvenance(SourceRef("ingredient.xml", sha256=sha256(data).hexdigest())),
)
(candidate,) = pipeline.routes(
    document,
    target,
    source=source,
    formula="catalog:example.ingredients/formula/ingredient-docx@1",
    implementation="catalog:example.ingredients/implementation/ingredient-docx-standard@1",
).available
result = pipeline.run_route(candidate, document)
Path("ingredient.docx").write_bytes(b64decode(result.final_document.xdm[0].lexical))
```

The CLI lists the same chain under the same two IDs:

```sh
pyxsd pipeline routes catalog/tests/fixtures/private-ingredient/ingredient.xml \
  --to catalog:pyxsd.official/format/docx@1 \
  --format catalog:example.ingredients/format/ingredient@1 \
  --formula catalog:example.ingredients/formula/ingredient-docx@1 \
  --implementation catalog:example.ingredients/implementation/ingredient-docx-standard@1 \
  --catalog catalog/tests/fixtures/private-ingredient --installed-catalogs
```

Pass one returned ID to `pyxsd pipeline run` with the same options and
`--output ingredient=ingredient.docx`. Without `--installed-catalogs` the
official records stay out of the catalog and the private formula does not
resolve. Without Pandoc 3.8 or later the route is listed as blocked with the
setup declared by `requirement/pandoc-xml@1`, `pyxsd catalog check` shows
which modes are ready, and nothing is installed or substituted.

MCP takes the same `formula` and `implementation` IDs on
`pyxsd_pipeline_routes` and `pyxsd_pipeline_run`, with the manifest and its
stylesheets uploaded as workspace files in `catalog_manifests`. Workspace
manifests supply the private records and installed discovery supplies the
official ones. A clean worker lists the route as blocked with the declared
setup and loads no provider; only the enabled `trusted-local` backend runs
the nested Pandoc steps.

### Verify with Pandoc and candidate wheels

The [real Pandoc proof](tests/test_pandoc_integration.py) runs both private
implementations, validates the XML intermediate against the pinned RELAX NG
validation grammar, then checks the DOCX text. It records the Pandoc release,
AST API version, and schema ID and digest. The test checks that Pandoc uses
the XML reader and writer and that no installer runs.

The [wheel proof](tests/test_core_wheel_private_extension.py) installs the
core and catalog candidates into a fresh environment outside the checkout.
It runs the Python example, the CLI, and trusted-local MCP against the same
records, verifies their DOCX output, and checks that a second project without
the local source cannot resolve the private formula.

From the repository root, with Pandoc 3.8 or later on `PATH`:

```sh
uv sync --locked --extra mcp --group dev
PYXSD_REQUIRE_PANDOC=1 uv run --locked --extra mcp pytest catalog/tests/test_pandoc_integration.py -q

wheels=$(mktemp -d)
uv build --wheel --out-dir "$wheels/core"
uv build catalog --wheel --out-dir "$wheels/catalog"
PYXSD_WHEEL="$(find "$wheels/core" -name '*.whl')" \
  PYXSD_CATALOG_WHEEL="$(find "$wheels/catalog" -name '*.whl')" \
  uv run --locked --extra mcp pytest catalog/tests/test_core_wheel_private_extension.py -q
```

### Replace one record for one project

An exact override replaces the whole definition of one full versioned ID for
one explicit source. The caller authorizes that ID for that call, the source
must define it, and an installed source can never override.

```python
from pyxsd.catalog import Catalog, FileCatalogSource

transform = "catalog:example.ingredients/transform/ingredient-xhtml@1"
baseline = FileCatalogSource("catalog/tests/fixtures/private-ingredient")
project = FileCatalogSource(
    "catalog/tests/fixtures/private-ingredient-override", overrides=(transform,)
)
catalog = Catalog.discover(sources=[baseline, project], installed=True)
assert catalog.get(transform).provenance.source_id == (
    "catalog/tests/fixtures/private-ingredient-override/catalog.toml"
)
```

`catalog.overrides` names the winning manifest of each overridden ID. The
replacement keeps the ports, provider, and capability of the step, so every
implementation that nests it resolves again against the project's stylesheet.
A different meaning needs a new formula: the chain check rejects a step that
no longer connects.

On the CLI and in MCP the explicit manifests form one source, so the baseline
there has to come from an installed distribution, such as an internal
`ingredient-catalog` release. A second definition of one ID in another
explicit manifest is a conflict, not an override. With that baseline
installed, one invocation opts in, and the next invocation without the option
sees the baseline again:

```sh
pyxsd catalog show catalog:example.ingredients/transform/ingredient-xhtml@1 \
  --catalog catalog/tests/fixtures/private-ingredient-override/catalog.toml \
  --installed-catalogs \
  --catalog-override catalog:example.ingredients/transform/ingredient-xhtml@1
```

MCP takes the same ID in `catalog_overrides` beside `catalog_manifests`.
Without the option or the field, the two definitions are reported as
competing. Another project that uses the same installed distributions is
untouched, and an override of one revision never extends to the next.

### Locks follow the selection

A lock records the formula, an optional implementation, and the selection's
records, steps, formula-declared resources, and contributing manifests.
It never records a provider release, an executable, or an environment.
Pass the same catalog options to every lock command:

```sh
pyxsd catalog lock create ingredient.lock.json \
  catalog:example.ingredients/formula/ingredient-docx@1 \
  --implementation catalog:example.ingredients/implementation/ingredient-docx-standard@1 \
  --catalog catalog/tests/fixtures/private-ingredient --installed-catalogs

pyxsd catalog lock verify ingredient.lock.json \
  --catalog catalog/tests/fixtures/private-ingredient --installed-catalogs
```

Python uses `CatalogLock.create(catalog, formula, implementation=...)`,
`lock.verify(catalog)`, and `lock.update(catalog, resources=views)` with the
current resource views from `Catalog.fetch`. MCP uses `pyxsd_catalog_lock`
with action `create`, `verify`, or `update`, passing `formula`,
`implementation`, `lock_json`, and the resource `refs` an update needs. All
three record the same lock for the same selection and manifest identities.
Lock verification checks the resource records in that selection. A stylesheet
named only in transform settings is outside the lock's resource list; its
bytes are checked against the resource pin when the transform runs.

Verification never rewrites the lock:

- A new distribution version of a contributing manifest is informational.
  `verify` reports the `distribution_version` change and `update` records it.
- Changed bytes or `manifest_revision` of a contributing manifest, a changed
  record (including a formula-declared resource record), reordered steps, a
  removed override, or a removed implementation makes the lock stale
  (`lock-stale`; exit 3 on the CLI). Review the change, then run
  `pyxsd catalog lock update LOCK REF...` or the matching Python and MCP
  calls. An update keeps the locked formula and
  implementation: it never selects another implementation, and a lock whose
  implementation is gone cannot be updated.
- A manifest that contributes nothing to the selection is not recorded and
  changes nothing.

Lock the selected implementation to stay independent of later alternatives. A
lock without an implementation spans every implementation, so adding one is a
reported change. Adding an alternative in a new manifest leaves a locked
implementation untouched; editing a manifest the lock recorded changes that
manifest's recorded digest, as any edit does.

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
