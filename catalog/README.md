# pyxsd-catalog

`pyxsd-catalog` ships the official [TOML manifests](src/pyxsd_catalog/manifests/),
content resources, and provider adapters for [pyxsd](https://github.com/knorby/pyxsd).
The collection includes UBL schemas, an XRechnung validation profile, and
PDF conversion formulas for XHTML and XRechnung invoices. The base
distribution has no dependencies of its own.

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
