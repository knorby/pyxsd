# MCP integration

```{eval-rst}
.. meta::
   :description: Run pyxsd as a local MCP server to inspect XSD or RELAX NG schemas, validate XML with XSD, RELAX NG, or Schematron, preview schema-aware XSLT, and retain bounded output artifacts.
```

pyxsd can run as a local [Model Context Protocol](https://modelcontextprotocol.io/)
server. MCP clients can load schema and XML inputs for a session, explore compiled
XSD or RELAX NG schemas, validate XML with XSD, RELAX NG, or Schematron, and
follow diagnostics to exact source occurrences. Clients can also run bounded
XPath queries, preview schema-aware XSLT, run trusted Python transforms,
convert document data, compare schemas, export records, and read retained
outputs.

Use `pyxsd_pipeline_compile` for catalog profiles that reference a
`language = "dtd"` schema. DTD validation of XML nodes is candidate-scoped.
For the original declaration set or a document's own `DOCTYPE`, use the
Python {doc}`dtd` API. Existing MCP input guards still apply.

MCP also exposes coordinated processing through dedicated pipeline tools:
inspect a workspace document, list catalog records and provider probes,
enumerate typed routes, compile a plan, and run one selected route or an
exact ordered transform chain. Those tools rebuild the plan inside a clean
worker from canonical workspace inputs and verify the route ID there; they
are distinct from the legacy transform-preview recipes below, which keep
their own specs and trust requirements. Use the
{doc}`pyxsd.pipeline Python API <pipelines>` for every other coordinated
plan shape.

The server is **stdio-only** and runs beside the MCP client. The trusted-local
execution backend is disabled by default; XSLT previews and built-in-only
pipeline runs execute in a clean worker without it, while Python and
legacy pipeline previews — and pipeline routes that need an external
provider — require explicit opt-in. No preview path is a security sandbox,
and workers run with the launching user's privileges. See
{doc}`mcp-deployment` for the worker boundary.

## Install and launch

The MCP Registry launcher uses `pyxsd mcp`, an alias for `pyxsd-mcp`.
It installs the version-matched `pyxsd[mcp]` extra; the base package alone
does not provide the server's dependencies. Existing configurations below
continue to work unchanged.

The primary launch method is [`uvx`](https://docs.astral.sh/uv/), which creates an
isolated environment with the optional MCP dependencies (Python 3.11 or newer):

```bash
uvx --from 'pyxsd[mcp]' pyxsd-mcp
```

Alternatively, install the optional dependencies and launch the entry point:

```bash
pip install 'pyxsd[mcp]'
pyxsd-mcp
```

`pyxsd[mcp]` is the minimal server install. For Pydantic models, Arrow records,
and the optional JSON Schema integration, install the complete set instead:

```bash
pip install 'pyxsd[mcp-all]'
pyxsd-mcp
```

The equivalent isolated launch is `uvx --from 'pyxsd[mcp-all]' pyxsd-mcp`.
Arrow preview and export still run in clean workers; installing `mcp-all`
does not enable trusted-local transforms.

Native XML and JSON processing needs no integration extra. The Python
{doc}`schemaless-data` API documents schema-free loading and JSON projection;
it is not a separate set of native JSON MCP tools.

`python -m pyxsd.mcp` is equivalent after installation. The default store is
`<project-root>/.pyxsd/mcp`, created only when an artifact is retained. The project
root is the launch working directory; clients that launch elsewhere should pass
`--project-root /absolute/project`. A generic stdio client configuration looks like this:

```json
{
  "mcpServers": {
    "pyxsd": {
      "command": "uvx",
      "args": ["--from", "pyxsd[mcp]", "pyxsd-mcp"]
    }
  }
}
```

Select another persistent store with `--state-dir /absolute/private/path`. Use
`--no-persist` for a temporary store that is removed on orderly shutdown; it
cannot be combined with `--state-dir`.

Execution is configured at launch. An explicit `--execution-backend
disabled|trusted-local` wins over `PYXSD_MCP_EXECUTION_BACKEND`, which wins
over the default `disabled`. An invalid environment value aborts startup.
This setting controls Python and pipeline recipes in `pyxsd_preview_transform`;
clean XSLT previews remain available with the backend disabled:

```bash
PYXSD_MCP_EXECUTION_BACKEND=disabled pyxsd-mcp
```

Use that explicit `disabled` form when a wrapper or shell profile has already
exported `trusted-local` but a particular server must not run supplied Python.
See {doc}`mcp-deployment` for the trust boundary.

Trusted installed providers receive no process environment by default beyond
the curated `PATH`. Grant selected variables at launch with the repeatable
`--provider-env PROVIDER_ID=NAME` option: `PROVIDER_ID` is a canonical
provider record installed through a trusted catalog entry point, and `NAME` is
a variable in the server's launch environment. Repeat the option for the same
provider to grant it several variables; each variable may be granted only once
per provider. The inherited value is bound to
that installed provider record and delivered only as that provider's slice to
trusted pipeline execution; other providers, clean workers, and legacy
transform spawns receive none of it. Workspace catalog records cannot create or
rebind a grant, and tool requests have no environment field. A variable absent
from the server environment is not forwarded. See {doc}`providers` for provider
configuration semantics.

Published operation discovery and calls have a separate policy and grant
surface. Launch flags `--operations`, `--extension-validation`, `--collection`,
`--include-operation`, `--include-rule`, and `--exclude-rule` set the host
extension policy floor. Tool request fields `operations`,
`extension_validation`, `collections`, `operation_ids`, `rule_ids`, and
`exclude` may narrow that floor but never widen it or relax a required rule.
The repeatable `--trust-extension COLLECTION=MODULE:FACTORY` flag approves one
exact collection key and its installed `pyxsd.bindings` entry point at launch;
tool requests never accept grants or supplier import paths. Static
`pyxsd_describe_operations` runs with execution disabled and imports no
supplier. Calls and document-occurrence binding require `--execution-backend
trusted-local` and a matching launch grant; clean workers report extension
behavior in route metadata and remediation without executing it.

The same launch policy floor and grants govern additive validation through
`pyxsd_validate_document` and `pyxsd_validate_documents`. Their request fields
`operations`, `extension_validation`, `collections`, `operation_ids`,
`rule_ids`, and `exclude` narrow the host floor and never widen it or relax a
required rule or enforcement. Passing `target` (a catalog schema or native
format/JSON Schema record ID) or any narrowing field selects an extended run;
`catalog_manifests` names captured workspace manifest files. `target` and
`schema_ref` are mutually exclusive. An extended run with
`extension_validation: "off"` runs no rules and does not import a supplier.
Active rule checks (`report` or `enforce`) require `--execution-backend
trusted-local` and a matching `--trust-extension` grant; clean workers never
import suppliers or execute rules.

Resource limits are separate from execution and are **disabled by default**:
file sizes, XML depth and element counts, corpus sizes, IPC/result sizes,
paging, cache, worker count/queue, and operation deadlines are unlimited unless
enabled. Enable the current numeric defaults or tune individual values at launch:

```bash
pyxsd-mcp --resource-limits enabled
pyxsd-mcp --resource-limits enabled --limit xml_file_bytes=134217728 \
  --limit corpus_files=500
PYXSD_MCP_RESOURCE_LIMITS=enabled PYXSD_MCP_CORPUS_FILES=500 pyxsd-mcp
```

`--resource-limits` wins over `PYXSD_MCP_RESOURCE_LIMITS`; otherwise the default
is `disabled`. Per-field `--limit FIELD=VALUE` wins over
`PYXSD_MCP_<UPPERCASE_FIELD>`, which wins over the current default. Values are
positive decimal integers. Unknown or malformed values, and any override while
limits resolve disabled, abort startup. `workers` and `worker_queue` are
ordinary tunable fields under the same toggle. Disabled limits remove guardrails:
a local server may consume memory, spawn many workers, accept huge IPC frames,
or spend unbounded time on a pathological input. See {doc}`mcp-deployment`.

See {doc}`mcp-deployment` for source roots, persistent-store layout, shared
processes, cleanup, and operator limits. Normal session uploads need no source root.

## Validate XML from a Python client

Install `pyxsd[mcp]` in the environment that runs this script; the `uvx`
server environment alone does not install client imports into your project.
Save the following as `validate_client.py`, then run
`python validate_client.py`. It starts and closes its own stdio server, uploads
both inputs, and prints `valid: True`.

The server uses `--no-persist`: uploads end with this session, and any retained
outputs are removed on orderly shutdown. Transformation execution stays
disabled. For persistent or sensitive document data, choose storage using
{doc}`mcp-deployment` before changing these launch options.

```python
import sys

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main():
    parameters = StdioServerParameters(
        command=sys.executable, args=["-m", "pyxsd.mcp", "--no-persist"]
    )
    async with (
        stdio_client(parameters) as (read, write),
        ClientSession(read, write) as client,
    ):
        with anyio.fail_after(30):
            await client.initialize()
            created = await client.call_tool("pyxsd_manage_workspace", {"action": "create"})
            workspace = created.structured_content["data"]["id"]
            await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {
                            "path": "order.xsd",
                            "text": (
                                '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
                                '<xs:element name="order" type="xs:int"/></xs:schema>'
                            ),
                        },
                        {"path": "order.xml", "text": "<order>42</order>"},
                    ],
                },
            )
            result = await client.call_tool(
                "pyxsd_validate_document",
                {
                    "workspace_id": workspace,
                    "document": {"path": "order.xml"},
                    "schema_ref": {"source": {"path": "order.xsd"}},
                },
            )
            print("valid:", result.structured_content["data"]["valid"])


if __name__ == "__main__":
    anyio.run(main)
```

## Persistent store and session inputs

Uploads, workspaces, compiled schemas, cursors, and execution context last only
for the server session. Retained output artifacts survive restart unless the
server uses `--no-persist` or they are explicitly deleted. Releasing a workspace
removes its inputs, not its outputs. Treat retained files as document data and
choose their storage location accordingly; see {doc}`mcp-deployment`.

## Basic workflow

Call `pyxsd_manage_workspace` with `action: "create"`, upload files with
`pyxsd_put_files`, and refer to them by workspace-relative paths. Each upload
atomically adds or replaces the supplied paths; omitted files remain in the
session input set. An invalid batch leaves the previous set intact.
An empty upload is a no-op and returns the unchanged generation and manifest.
Uploads encode `text` as UTF-8 without rewriting declarations. UTF-8 declarations
and ASCII/US-ASCII declarations with ASCII-only bytes are accepted unchanged.
Conflicting declarations are rejected; use `--source-root` for original bytes in
other encodings. The text upload API has no arbitrary-byte upload field.
`action: "release"` removes only session input scratch. It never removes output
artifacts.

```json
{
  "document": {"path": "order.xml"},
  "schema_ref": {
    "source": {"path": "order.xsd"},
    "options": {
      "binding": "lax",
      "namespaces": "strict",
      "xsd_version": "1.1",
      "namespace_schemas": {}
    }
  }
}
```

`CompileOptions` defaults to lax value retention with strict namespace handling;
strict namespaces match the Python and CLI default. To match historical local
names, set `"namespaces": "legacy"` on that schema reference explicitly.

References contain only a path. There are no input revisions, leases, owners, or
revision pins. Each operation copies the current uploaded set into a private
temporary capture, verifies its manifest, and deletes it when the operation ends.
Page cursors are bound to the request result identity and to the input generation
and file digests; changing the inputs invalidates old pages.
The provenance field `schema_fingerprint` is a conservative fingerprint of the
complete captured input manifest plus the schema reference/options, not a
standalone hash of the schema closure. It can change when an instance or unrelated
uploaded file changes. Use the per-source digest for document identity; do not
infer a schema revision from a changed capture fingerprint alone.

## RELAX NG schemas

Set `SchemaRef.format` to `"relax-ng"`; filenames never select a language.
RELAX NG has no instance schema-location hint, so every operation that needs a
schema requires an explicit `schema_ref`. `pyxsd_capabilities` reports the
implemented RELAX NG contracts under `schema_languages["relax-ng"]`.

Validation, batch validation, schema inspection, component search, diagnostics,
stubs, data export and import, JSON Schema generation, comparison, projected
models, records, datasets, and ordinary transform previews accept RELAX NG.
Conversion covers all five formats and both fidelities. Ambiguous scalars use
the RELAX NG tagged-value contract; generated JSON Schema is structural, not
full grammar validation.

MCP validation parses lexical RELAX NG trees only. The capability path
`schema_languages["relax-ng"]["mcp"]["validation"]` reports `typed: false` and
`capture: false`, so annotation tables and typed scalar wrappers are not exposed
through direct validation results. Conversion uses the public typed export path
internally. The capability metadata
`schema_languages["relax-ng"]["mcp"]["diagnostics"]["completeness"]` is
`"boolean"`; validation report objects carry the matching
`diagnostics_complete` and `suppressed_count` fields. A truncated report stays
invalid.

Structural comparison requires two schemas in the same language. A mixed pair
reports **not comparable** for structure but still validates the corpus against
both schemas. MCP supports the built-in and XSD datatype libraries; custom
factories are available only through Python. MCP rejects XSD-only compile options
before reading the input. See {doc}`relax-ng` for details.

## XInclude composition

Use `pyxsd_xinclude_inspect` with a `document` reference and `version` to
report authored include sites. `pyxsd_xinclude_compose` uses the same
arguments, admits secondary resources from the captured workspace, and
returns the composed XML as an artifact. Upload the include closure with
the primary document; `--source-root` capture does not discover XInclude
targets. Supply `schema_ref` to validate with XSD or RELAX NG. Each captured
file in a finding’s origin carries its digest. Findings are paged separately
from the complete validation report artifact.
Both tools use the clean worker and are available with execution disabled.
See {ref}`xinclude` for the supported editions and fragment syntax.

(mcp-schematron)=
## Schematron schemas

`pyxsd_schematron_validate` validates one captured document;
`pyxsd_schematron_validate_documents` validates independent documents against a
shared schema reference. Both run in clean workers with
`execution_backend=disabled`. `schema` is a file reference, and `resources`
declares workspace-relative dependencies such as includes or subordinate
documents. Reads outside that captured set, including network reads, are
denied. `phase` accepts authored names and selectors such as `#ANY`.
`parameters` supplies JSON values for declared schema parameters. The native
JSON projection (`projection: "native-json"`, the default) supplies JSON
report data inline when it fits and may retain it separately under the response
budget. The `"svrl"` projection skips native JSON. Each completed validation
retains exact SVRL.

Upload the {ref}`Schematron workflow files <schematron-workflow-files>` to a
workspace. Insert its ID and call `pyxsd_schematron_validate`. This request
sets `minimum` to the JSON number `3`; `ready.xml` has two items, so the call
succeeds with `outcome.valid=false` and a `ready` finding.

[example: sch-mcp-single]: #
```json
{
  "workspace_id": "<workspace ID>",
  "schema": {"path": "rules.sch"},
  "document": {"path": "ready.xml"},
  "resources": [{"path": "readiness.sch"}],
  "phase": "checked",
  "parameters": {"mode": "checked", "minimum": 3},
  "projection": "native-json"
}
```

Call `pyxsd_schematron_validate_documents` with the same workspace. The batch
returns a valid verdict, a `not_found` fault, and an invalid verdict, in that
order. The missing item has neither `outcome` nor `report`.

[example: sch-mcp-batch]: #
```json
{
  "workspace_id": "<workspace ID>",
  "schema": {"path": "rules.sch"},
  "documents": [{"path": "ready.xml"}, {"path": "missing.xml"}, {"path": "empty.xml"}],
  "resources": [{"path": "readiness.sch"}],
  "phase": "#ANY",
  "parameters": {"mode": "checked", "minimum": 2},
  "projection": "svrl"
}
```

Read retained reports with `pyxsd_read_artifact`. Compile, evaluation, policy,
and resource-limit failures are operational faults; a shared-schema or policy
fault can affect every item. Store faults such as `state_io` fail the whole
request and roll back the batch's new artifacts. Very large batches can also
fail with `response_limit` after rollback. The validator compiles the schema
once per item, rather than sharing a compiled schema across the batch.

The worker checks report bytes after native serialization: it serializes and
checks SVRL first and skips native JSON if SVRL exceeds the budget. When
configured, the validation deadline covers worker execution including both
projections, and all items in a batch share that deadline. MCP does not
configure native step, frame, or document budgets. Exact report artifacts are
intentionally unredacted; inline diagnostics and provenance are redacted.

`pyxsd_capabilities` advertises Schematron under `schema_languages` when the
dedicated tools are registered. `SchemaRef.format` remains `xsd` or `relax-ng`;
`pyxsd_validate_document` does not dispatch to Schematron. See
{doc}`schematron` for the processor contract.

## Tool catalog

| Tool | What it does |
| --- | --- |
| `pyxsd_capabilities` | Reports version, enabled groups, execution policy, limits, source root, and adapter status. |
| `pyxsd_manage_workspace` | Creates, lists, or releases a session-only input set. |
| `pyxsd_put_files` | Atomically adds or replaces supplied paths in the session input set, retaining omitted files, and returns its generation and file manifest. |
| `pyxsd_inspect_schema` | Returns an overview, compact/full stubs, constraint-rich descriptions, or a diagnostics report with measured namespace evidence. |
| `pyxsd_find_schema_components` | Searches literal text, kind, name and namespace filters, or traverses `uses` / `used_by` relationships. |
| `pyxsd_validate_document` | Clean XML grammar validation by default (`report: null` and no artifact on valid XML); with catalog `target` or policy narrowing returns separate base, rule and effective verdicts, paged rule findings, and a retained full findings report on nonempty findings, including native JSON/YAML/TOML catalog targets. |
| `pyxsd_validate_documents` | Batch validation in one capture; clean default or extended per-item `target`/batch policy narrowing with per-member verdicts, rule counts/statuses and `detail_ref` to a retained full findings report. |
| `pyxsd_xinclude_inspect` | Lists authored inclusion sites without reading their targets. |
| `pyxsd_xinclude_compose` | Composes captured XML and text, retains the XML, and optionally validates it with source origins. |
| `pyxsd_schematron_validate` | Validates one document against a standalone ISO Schematron schema and retains SVRL plus an optional native JSON report. |
| `pyxsd_schematron_validate_documents` | Validates independent documents against one Schematron schema with per-item outcomes and faults. |
| `pyxsd_query_document` | Runs XPath over the bound projection or resolves one exact retained `location` (path/attribute/source) to its node summary, attribute value, or exact source subtree. |
| `pyxsd_describe_operations` | Describes catalog-claimed or selected-occurrence operations, rules, claims, policy, and remediation without calling methods. |
| `pyxsd_call_operation` | Calls one published operation ID with structured arguments and explicit cardinality over selected XML paths or native pointers in trusted-local execution. |
| `pyxsd_export_data` | Exports a validated document under `pyxsd`, `pyxsd-json`, Parker, BadgerFish, or JsonML with explicit fidelity. |
| `pyxsd_import_data` | Imports JSON-compatible data under one of the five formats, validates it, and returns the document report. |
| `pyxsd_document_json_schema` | Generates the Draft 2020-12 structural contract for a selected data format and root. |
| `pyxsd_explain_issue` | Gives curated issue-code guidance and reads exact retained issues, including extension rule findings with guidance, spec link, primary and related locations after workspace release without reloading suppliers. |
| `pyxsd_inspect_model` | Projects JSON Schema for a selected declaration (optional Pydantic integration). |
| `pyxsd_validate_data` | Checks JSON data against a projected contract (optional Pydantic integration). |
| `pyxsd_preview_records` | Projects document rows through Arrow with a 20-row preview cap and optional contextual columns. |
| `pyxsd_export_records` | Writes Parquet or a manifested dataset as retained, digest-verified outputs. |
| `pyxsd_compare_schemas` | Diffs two schemas and validates an explicit corpus or a bounded `corpus_glob` selection under both. |
| `pyxsd_preview_transform` | Runs a clean XSLT preview or a trusted-local Python/pipeline transform, independently validates the candidate, and retains candidate/report/diff outputs. |
| `pyxsd_catalog_records` | Lists or shows catalog records from installed and workspace catalogs, filtered by kind, with canonical record projections. |
| `pyxsd_catalog_fetch` | Explicitly fetches named catalog resources into the verified cache; an open-world operation. |
| `pyxsd_catalog_verify` | Verifies named catalog resources offline against their pins. |
| `pyxsd_catalog_lock` | Creates, verifies, or updates a catalog lock as a retained workspace artifact. |
| `pyxsd_providers` | Lists provider records with lazy probes, or shows one provider probe and its remediation. |
| `pyxsd_pipeline_inspect` | Inspects a workspace document's format candidates and associations without executing it. |
| `pyxsd_pipeline_routes` | Enumerates ranked available and blocked typed routes to an explicit target format. |
| `pyxsd_pipeline_compile` | Compiles a catalog profile or association program from workspace inputs into a described plan. |
| `pyxsd_pipeline_run` | Runs one selected route or one exact ordered transform chain and retains each output as an artifact. |
| `pyxsd_list_artifacts` | Lists retained outputs in stable creation order with an opaque cursor. |
| `pyxsd_read_artifact` | Returns bytes from an offset as base64 with digest, media type, and local path; omitted `length` uses the configured read default when limits are enabled and reads through EOF otherwise. |
| `pyxsd_delete_artifact` | Explicitly deletes one retained output; repeating the call is harmless. |

## Catalog, provider, and pipeline tools

The D6 tools read documents from the session workspace and catalog records
from installed catalog entry points merged with optional catalog manifests
captured in the workspace, and refer to records by canonical catalog ID.
Both the coordinator and the pipeline worker discover `pyxsd.catalog` entry
points and apply the same merge behavior, so an installed catalog distribution
is available without uploading manifests. Record refs are validated against
that combined catalog, never against the server's working directory.
Uploaded manifests supplement the installed records. A duplicate canonical ID
is a conflict unless `catalog_overrides` selects exactly one workspace
definition. Installed sources cannot declare overrides. Installed package resources
stay package-backed. Attached workspace manifests must use relative resource
paths; absolute record paths in a workspace manifest are rejected. A
source format must be selected explicitly (`--format`-equivalent refs are
catalog IDs or explicit format values in the request), and a run selects
exactly one of `route_id` or the ordered `transform_ids` list — the same
explicit choices as the CLI in {doc}`pipelines`. Set `formula` to list
every discovered route for one catalog goal, including direct and indirect
candidates with their discovered transform IDs and per-step transports; there
is no implementation selector.

To list records from both sources, upload `catalog.toml` to the workspace and
call `pyxsd_catalog_records` with:

```json
{
  "workspace_id": "WORKSPACE_ID",
  "catalog_manifests": [{"path": "catalog.toml"}]
}
```

If that manifest defines `catalog:demo/format/invoice@1` and an installed
catalog also defines it, select the workspace definition with:

```json
{
  "workspace_id": "WORKSPACE_ID",
  "catalog_manifests": [{"path": "catalog.toml"}],
  "catalog_overrides": ["catalog:demo/format/invoice@1"],
  "action": "show",
  "ref": "catalog:demo/format/invoice@1"
}
```

The catalog, provider, and pipeline tools accept up to 32 distinct, full,
versioned IDs in `catalog_overrides`. Choices apply per call. Supply the same
workspace manifests and overrides when creating, verifying, or updating a lock.

Make the catalog and any required adapters available to the server. For an
isolated `uvx` launch, add the catalog distribution with `--with`, including
the extras required by the chosen mode; the base distribution provides its
records through the `pyxsd.catalog` entry point, and trusted execution loads
adapter entry points from the same launch environment. A blocked route reports
missing setup in the execution environment.

Inspection, record listing, provider probes, route enumeration, compile,
and verification are read-only. `pyxsd_catalog_fetch` is the explicit
open-world operation that may write the verified cache, and
`pyxsd_catalog_lock` writes only a retained lock artifact.
`pyxsd_pipeline_run` is the output-producing tool: each named output is
captured in scoped worker space, digest-checked, and retained as an output
artifact in the store, readable back byte-for-byte with
`pyxsd_read_artifact` and removable with `pyxsd_delete_artifact`. No tool
accepts an arbitrary host path, a command line, or Python source for a
pipeline run.

Built-in routes (the XSLT provider) run in the clean worker at any
execution backend. A route that needs an external provider is listed and
inspectable, but with the backend disabled it returns `route-blocked` with
remediation and retains no artifact; with `--execution-backend
trusted-local` the same route ID runs in the trusted subprocess and its
output is captured with the same digest and confinement checks. Launch
trusted-local only for providers you trust (see {doc}`providers`). Grant
selected server environment variables to specific installed providers with the
repeatable `--provider-env PROVIDER_ID=NAME` launch option; the trusted
pipeline frame carries only those per-provider slices, not the global process
environment. Workspace manifests cannot add or change a grant, and clean
workers never receive provider slices. Set executable or runner paths in the
server's launch environment as directed by the provider's setup instructions.

## Artifacts

Outputs are never removed automatically by time, workspace release, or preview
completion. They remain until `pyxsd_delete_artifact` is called. Validation reports,
response spillover bodies, record exports, and preview outputs are all indexed the
same way. Listing and reading return the local absolute path, size, SHA-256 digest,
media type, creation time, and kind.

`pyxsd_read_artifact` reads from an offset and either a requested `length` or,
when `length` is omitted, the configured `artifact_read_bytes` default. With
resource limits disabled, an omitted length reads through end of file:

```json
{"artifact_id": "<32-hex ID>", "offset": 0, "length": 8192}
```

The MCP envelope carries base64 expansion. With resource limits enabled, request
bounded ranges. The coordinator verifies the full file against its indexed digest
before returning the range. The response's `length` is the actual returned byte count, which can be
smaller than requested at end of file; `size` remains the complete artifact size.
A missing or modified file is a typed error, never substituted content.
If resource limits are enabled and the base64 reply cannot fit the response
budget, `response_limit` asks for a smaller range. Artifact reads never spill
recursively into another artifact.
Datasets and previews are a set of independent artifacts; deleting one does not
cascade to another.

When resource limits are enabled, structured results that exceed the response
budget are written once as a `result` artifact. The tool returns a summary and
artifact reference instead of truncated JSON. Read the complete body by range
and concatenate it. With limits disabled, results return inline.
The summary preserves pagination, warnings, provenance, and existing artifact
references. Its `bytes` field measures the serialized envelope, not a source file.
`pyxsd_list_artifacts` puts `returned`, `next_cursor`, and `truncated` in the
envelope's `page`, so a spilled listing remains pageable without first reading
its full-result artifact.
Listing entries are in `data.artifacts`; the envelope's top-level `artifacts`
references outputs produced by that call (including a spilled listing). These
fields have different roles and need not contain the same references.

Resources include `pyxsd://issue-codes`, `pyxsd://capabilities`, and
`pyxsd://artifacts/{artifact_id}`. The three prompts are `pyxsd_diagnose_xml`,
`pyxsd_author_pipeline`, and `pyxsd_evaluate_migration`. They provide optional
workflow guidance; no prompt or skill is required for tool correctness.

## Schema exploration and diagnostics

Exploration and query operations run in clean workers against a verified temporary
capture. Related operations may reuse a compiled schema when the complete schema
manifest and options match; cached schemas are rebound to the current capture, so
replacing session inputs cannot reuse deleted paths.

`ValidationIssue.location` is a structured path with expanded names and one-based
same-name sibling indexes. It identifies the exact occurrence, not merely the
first element with a matching local name. Query with `result: "subtree"` to
retrieve that occurrence's source bytes and location together.

A subtree result is an exact slice of the captured source, not regenerated XML:

| Key | Value |
| --- | --- |
| `name`, `location` | The bound node's name and its exact structured occurrence address. |
| `encoding` | `"base64"` (also present when the source is unavailable). |
| `data` | Base64 of the original bytes, or `null`. |
| `byte_length` | `end - start`, or `null`. |
| `span` | `{"start": int, "end": int}` in original-encoding bytes, or `null`. |
| `source_faithful` | `true` for a slice, `false` when unavailable. |
| `fault` | `null`, or `{"code": "source_unavailable", "message": ...}`. |

`span` is a half-open range in the original document's encoding; `data` is those
bytes base64-encoded, and `byte_length` equals `end - start`. The slice starts at
the element's opening `<` and ends just past its closing tag or `/>`, so it
carries the element's original prefixes, attribute order and quoting, comments,
CDATA, and character data. It excludes the element's trailing tail text and any
XML declaration, and it is **not** a standalone document in general: namespace
prefixes may be declared on an ancestor and therefore be absent from the slice.
Restore the in-scope declarations before parsing a slice on its own.

The bytes stay in their original encoding. A UTF-16 document returns UTF-16
bytes (with offsets counted in those bytes, not characters); pyxsd does not
re-encode a slice to UTF-8. A `source_unavailable` fault is per result: `data`,
`byte_length`, and `span` are null and `source_faithful` is false, with no
fallback to a serialized or regenerated subtree. The source index is built only
when a page actually selects nodes, under the same strict parser policy and XML
byte/depth/element budgets as the semantic parse. Summary results are unchanged
and do not carry the source keys.

Missing-child diagnostics identify a container rather than a nonexistent child;
check `location_precision` before treating an issue as an exact occurrence.

Reports distinguish aggregate counts from collection suppression and detail
pagination. For a plain clean request (no `target` or narrowing field),
`pyxsd_validate_document` returns `report: null` and writes no report artifact
or issue page for a valid document. For an invalid document each page retains
that page's issues with aggregate counts, so `pyxsd_explain_issue` can inspect
an issue after session inputs are released. For a legacy clean report artifact,
pass that page's report artifact and a page-local issue index; a same-code
issue on a different page cannot be distinguished by the code check alone. The
full findings report stored by an extended run keeps every retained rule issue,
so its `issue_index` is the global index across pages (`extension.offset` plus
the item's position in `extension.issues`).
Invalid XML is a successful validation with `data.valid=false`;
malformed XML is an `invalid_xml` fault.

Missing inputs fault with `not_found`; unresolved schema dependencies fault with
`schema_incomplete`, and schema report errors fault with `invalid_schema`.
Missing uploaded input faults identify `role`, `path`, and `missing`. Malformed
XML faults retain the parser's diagnosis and line/column when available.
Validation, queries, projection, comparison, and transform validation require
complete schemas; schema inspection remains available to diagnose missing pieces.
`pyxsd_explain_issue` rejects a supplied code that disagrees with a report's issue.
Curated guidance covers both `occurrence-min` and `occurrence-max`.
`compose-cycle` guidance concerns the schema dependency chain, not instance
repair. Unrecognized issue codes return `known: false` and no curated actions.

### Extension-aware validation and retained rule findings

An extended run is selected when `pyxsd_validate_document` (or a batch item)
passes a catalog `target` or any policy-narrowing field (`extension_validation`,
`collections`, `rule_ids`, etc.), or `catalog_manifests`. `pyxsd_capabilities`
reports this surface under `data.extensions.validation`, including the
outcome vocabulary, `narrowing_fields`, whether trusted-local execution is
`available`, and `schematron_inside: false`. These tools never run ISO
Schematron: standalone Schematron uses `pyxsd_schematron_validate` and
`pyxsd_schematron_validate_documents` (see {doc}`schematron`).

Catalog targets select the grammar or native format through the installed or
captured-manifest catalog:

- XML schema targets (`xsd`, `rng`/`rnc` records) validate captured XML. When a
  workspace `schema_ref` is given, or the catalog grammar bytes are captured in
  the workspace, base validation still runs in the existing clean worker and
  rules run in a separate trusted-local worker on the same capture. The server
  combines them only after checking workspace ID, generation, captured document
  path/digest/size, grammar SHA-256, schema fingerprint, and base verdict; any
  mismatch faults with `stale_evidence` and writes no combined result. When an
  XML catalog `target` grammar is not in the workspace, the verified trusted
  parse supplies both its base report and rule report. Native JSON/YAML/TOML
  targets (a `json-schema` schema record or native `format` record) validate in
  trusted-local execution because clean workers only parse XML.
- Narrowing fields without `target` match `schema_ref` to exactly one catalog
  schema by verified captured digest (or explicit `target` alone). Zero or
  multiple matches fault with `invalid_argument`.
- Policy narrowing is constrained with the same `_constrain` rules as Python and
  CLI: a request cannot enable checks when the host floor has
  `extension_validation="off"`, relax host `enforce` to `report`, or select
  collections outside a restricted host floor. Violations of that floor fault
  with `invalid_argument` (or `extension_blocked` when a selected collection is
  blocked).

Base grammar validity and additive rules remain separate in `data`:

- `data.valid` and `data.base_valid` are the grammar verdict (`base_valid` is
  `null` for a native format target with no base schema). `valid` is never a
  semantic verdict from rules alone. `data.rules_valid` is `true`, `false` (an
  error-severity rule violation), or `null` (disabled, incomplete without a
  proven violation, or stale). `data.effective_valid` combines them under the
  effective policy.
- `data.report` is the base grammar report, or `null` whenever `base_valid` is
  true. On an extended run with `base_valid: false`, `data.report` and its stored
  base `kind: "report"` artifact contain the complete unsliced base report (all
  retained base issues with matching `counts`), never a slice at the rule page
  cursor, so `pyxsd_explain_issue` resolves every retained base `issue_index`.
  Plain clean successes keep `report: null`, no artifact, and `page: null`.
  Even on `base_valid: true` and `effective_valid: true`, nonempty rule findings
  are exposed under `data.extension` and retained in a `kind: "report"` JSON
  artifact referenced by `data.extension.report` (also listed in
  `envelope.artifacts`). Base-invalid extended runs retain the base report
  artifact in `envelope.artifacts` in addition to any rule findings artifact.

`data.extension` fields:

| Field | Meaning |
| --- | --- |
| `status`, `complete` | Rule-stage completion: `disabled`, `complete`, `incomplete`, or `stale`. |
| `outcome` | Coarse classification: `disabled`, `unavailable` (required check unavailable / no proven occurrence), `incomplete` (blocked or errored check), `no-matches` (zero matched occurrences), `no-violations` (all matched checks passed), `warnings` (findings without error violations), or `violations`. |
| `base_valid`, `rules_valid`, `effective_valid` | Separate grammar, rule and combined verdicts. |
| `required_incomplete`, `operational_gate_failure` | Mandatory rule evaluation failed or is unavailable; gate failure is also true for `stale`. `effective_valid` is `null` on `required_incomplete` in either mode. |
| `violation_count`, `matched_count`, `evaluated_count` | Error-level rule violations, matched rule/occurrence pairs, and completed rule evaluations. |
| `finding_count`, `counts`, `suppressed_count`, `truncated`, `diagnostics_complete` | Retained issue count, error/warning counts (including suppressed counts), suppressed count, truncation indicator (`suppressed_count > 0` or `diagnostics_complete: false`), and native completeness flag. |
| `policy` | Effective extension policy (host floor plus narrowing). |
| `reason`, `remediation` | Plain-language explanation of the outcome and the next action. |
| `offset`, `issues` | Offset of this page in the retained findings list and this page's full native issue dicts (`details`, `location`, `location_precision`, `related_locations`, `constraint`, `severity`). |
| `report`, `discovery` | Retained full rule-report `ArtifactRef` (or `null` when findings are empty or no output store is attached) and tool links for describe/call/explain/batch. |

`data.claims` carries per-collection claim status, `reason` and `remediation`
from the shared catalog projection. Retained findings reports contain all
retained rule issues (bounded natively by the rule report's retention budget;
suppression is reported in `suppressed_count`/`truncated`), not just one page's
slice, so `pyxsd_explain_issue` works for any retained global `issue_index` after
workspace release.

#### Outcomes distinguished by `extension`

| Situation | `status` | `outcome` | `rules_valid` | `effective_valid` (report / enforce) |
| --- | --- | --- | --- | --- |
| `extension_validation: "off"` | `disabled` | `disabled` | `null` | `base_valid` / `base_valid` |
| Required rule unavailable or unproven (`rule_ids`) | `incomplete` | `unavailable` | `null` | `null` / `null` |
| Optional rule error/blocked or required rule error (not unavailable) | `incomplete` | `incomplete` | `null` (or `false` if a separate violation also occurred) | base verdict in report unless `required_incomplete` or base failed; `null` when mandatory incomplete |
| Selected rules matched zero occurrences and completed | `complete` | `no-matches` | `true` | `base_valid` (report) or `true` if base true (enforce) |
| Rules matched and passed with zero findings | `complete` | `no-violations` | `true` | base verdict / `base_valid` |
| Warning-only rule findings on valid base | `complete` | `warnings` | `true` | `true` / `true` |
| Error-level rule violations on valid base | `complete` | `violations` | `false` | `base_valid` (`true`) in report / `false` in enforce |

Rule-stage truncation (`extension.truncated: true`, `suppressed_count > 0`) is
orthogonal to the outcome: retained findings keep their full `details`
(including `guidance` and `link` when supplied by the rule), locations, and
`related_locations`. When the outer envelope exceeds the MCP response budget,
`render_result` spills it into a `kind: "result"` artifact and keeps
`envelope.artifacts`, so the rule report reference in `extension.report` /
`artifacts` remains directly explainable.

#### Explaining a retained rule finding and querying its occurrence

`pyxsd_explain_issue(code, report=extension.report, issue_index=N)` reads the
digest-verified retained report from the output store — never a worker and never
the supplier — and checks `code` against the stored issue (`invalid_argument`
with `details.supplied`/`details.actual` on mismatch; `not_found` for missing
artifact or out-of-range index). For an issue with `phase: "extension"` it adds
to the usual `code`/`summary`/`actions`/`uncertainty` envelope:

- `issue`: the complete retained issue (`details` with `rule`, `collection`,
  `revision`, `policy`, `status` and any rule-supplied `guidance`, `link`,
  `expected`, `observed`, or custom evidence, plus `location_precision`,
  `constraint`, `location`, and `related_locations`);
- `guidance`, `link`, `remediation`: extracted rule remediation text, spec URL,
  and explicit remediation field (or `null` when the rule supplied none);
- `locations` and `related_locations`: primary location followed by all related
  locations, and the related list alone — both precise cycle-edge locations are
  recoverable directly;
- `rule`: `local_id`, `collection`, `revision`, `policy`, and stage `status`;
- `query`: `{ "tool": "pyxsd_query_document", "location": ... }` for XML path
  findings, or `{ "pointer": ... }` for native `DataLocation` pointers, plus
  `issue_index` and `explanation_source: "retained-rule"` and `known: true`.

To find the original XML occurrence, call `pyxsd_query_document` with exactly
one of `xpath` or `location`. Pass `location` from `issue.location` (its extra
`span` keys are ignored; `path` steps carry Clark `name` and one-based `index`,
plus optional `attribute` and `source`). `location` lookup resolves the
parse-revision address without XPath string escaping problems (Clark names
containing `/` stay exact). A matching element returns one node summary and
`location_status` `bound` (or `unbound` for an unbound lexical node); an
`attribute` address returns `location_status` `attribute` and a result with
`attribute: { "name", "value" }` (the lexical attribute value) and `location`.
A missing path, attribute, or non-matching `source` returns `results: []`,
`page.total: 0`, and `location_status: "missing"`. `result: "subtree"` on an
element location returns exact original source bytes as usual; `location`
requires a complete schema and a bound document root (`unbindable` otherwise).
`pyxsd_query_document` does not take CSS selectors; CSS selector selection and
`pyxsd.css` inspection are available in Python ({ref}`css`) and inside trusted
published XML operations called with `pyxsd_call_operation` (see
{doc}`extensions`).
For native pointers use native selection through `pyxsd_describe_operations`
or `pyxsd_call_operation` rather than XML XPath.

#### Pipeline results with additive findings

`pyxsd_pipeline_run` results already keep `details` and `location_precision`
in projected rule issues (not only `native_present`): rule diagnostics appear
in `result.report.issues` and `actions[].report.issues` with `severity`,
`related_locations`, `constraint`, and `details`, even when a report-policy
finding does not block the pipeline (`validity` stays `"valid"`). Each action
entry in `actions[]` also carries `validations`: one slot per fan-out outcome
from `ActionResult.validations` (`null` where no stage exists, otherwise an
object with `status`, `complete`, `base_valid`, `rules_valid`, `effective_valid`,
`required_incomplete`, `policy_mode`, `violation_count`, `matched_count`,
`evaluated_count`, `error_count`, `warning_count`, `suppressed_count`, and
`diagnostics_complete`). Python callers get the native `ExtensionValidation`
objects on `PipelineResult.validations` / `ActionResult.validations` and the
same projected diagnostics via `present_result` and
`pyxsd.pipeline.adapters.project_rule_diagnostics`.

#### Worked sequence: discovery → call → validation → explanation

Substitute the concrete target, collection and operation IDs reported by your
installed catalog for the illustrative IDs below.

1. **Capabilities and static description (no supplier import):** call
   `pyxsd_capabilities` and inspect `data.extensions.policy`,
   `data.extensions.validation`, and `data.extensions.calls_available`. Call
   `pyxsd_describe_operations` with `target` (or `schema_ref`) and the same policy
   narrowing you intend to use. It returns advertised `operations` (with
   `operation_id`, signature and documentation), `rules` (`qualified_id` and
   selectors), `claims` and `remediation` without loading supplier code or
   acquiring resources.
2. **Call an operation on a document:** create a workspace with
   `pyxsd_manage_workspace` (`action: "create"`), upload the document with
   `pyxsd_put_files`, and call `pyxsd_call_operation`:

   ```json
   {
     "workspace_id": "<workspace>",
     "document": {"path": "drawing.svg"},
     "target": "catalog:example/schema/drawing@1",
     "select": "{http://www.w3.org/2000/svg}rect[1]",
     "operation_id": "<operation_id from pyxsd_describe_operations>",
     "arguments": {"x": 35, "y": 80}
   }
   ```

   Calls require `trusted-local` and a host `--trust-extension` grant. Use
   `many: true` for zero-or-more matches and `pointers` (native RFC 6901
   pointers) instead of `select` for native targets. Cursor pages bind the
   capture generation, policy, target, selection, and arguments.
3. **Validate with additive checks in report mode:** call
   `pyxsd_validate_document` with `target` (for XML `schema_ref` also works) and
   `"extension_validation": "report"` plus `"page": {"limit": 10}`. A grammar-valid
   document with rule violations returns `base_valid: true`, `rules_valid: false`,
   `effective_valid: true`, `report: null`, and paged `extension.issues` with a
   retained `extension.report`. Follow `page.next_cursor` for later pages; cursors
   are rejected (`invalid_cursor`) if `target`, policy fields, or input generation
   change. Follow-up pages re-evaluate the bounded checks in trusted execution on
   the same verified capture.
4. **Release inputs and explain:** call `pyxsd_manage_workspace` with
   `action: "release"`, then call `pyxsd_explain_issue` using `extension.report`,
   `code`, and `issue_index` (`extension.offset + local_position` for an item from
   `extension.issues`). Recover `guidance`, `link`, and both `locations` without
   re-running rules or reloading the supplier.
5. **Locate or gate:** on a fresh workspace containing the same captured document
   and grammar, pass `query.location` as `location` to `pyxsd_query_document` to
   inspect the exact element or attribute and original subtree. To make rule
   violations block a semantic gate instead of merely reporting them, validate
   with `extension_validation: "enforce"` (within the host floor): enforced
   violations set `effective_valid: false` while `base_valid` still reports the
   grammar result.

#### Standards-only counterpart

Without a catalog target or narrowing fields, `pyxsd_validate_document` with
`schema_ref` (or schema-location hints) is pure standards-only XSD or RELAX NG
validation in a clean worker: suppliers are never imported even when an
extension catalog is installed and granted. `pyxsd_explain_issue` explains
curated grammar codes and reads page-local issues from invalid-document report
artifacts; `pyxsd_query_document` with `xpath` follows them. Standalone ISO
Schematron remains on `pyxsd_schematron_validate` and
`pyxsd_schematron_validate_documents` (or `pyxsd schematron` / `pyxsd.schematron`
outside MCP). The Python equivalent keeps the same separation:
`Schema.compile(source, extensions=builder, extension_policy=policy).parse(xml)`
exposes grammar findings in `doc.report` and the independent additive stage in
`doc.validation` (`pyxsd.ExtensionValidation`); see {doc}`extensions` and
{doc}`validation`.


### Schema diagnostics and namespace evidence

`pyxsd_inspect_schema` also accepts `view: "diagnostics"`:

```json
{
  "workspace_id": "<workspace ID>",
  "schema_ref": {"source": {"path": "schema.xsd"}, "options": {"namespaces": "legacy"}},
  "view": "diagnostics"
}
```

The result contains the complete schema report, a `recommendations` list, and
`namespace_probe`. The probe measures a legacy reference against the default
strict behavior, so it runs only when the request sets `"namespaces": "legacy"`
explicitly and the report contains a prefixed `unknown-substitution-head`. The
server compiles the same captured schema once with strict namespaces solely to
measure the alternative. It does not change the requested reference or reuse
the strict schema for the current operation. A default strict reference emits
no probe because there is no alternative to measure.

A successful probe reports current and alternative error/warning counts and
issue-code counts, plus codes introduced and resolved by strict mode. A
recommendation appears only when strict mode resolves at least one unknown
substitution head, lowers the total error count, and introduces no new issue
code; it then contains a complete replacement `schema_ref` to review and use
explicitly. If the alternate compile fails, `namespace_probe.status` is
`"error"` with a bounded fault while the original report and an empty
recommendation list remain available.

Use `pyxsd_explain_issue` for curated `unknown-substitution-head` checks
(prefix bindings and declaration identity) before opting into legacy namespace
handling. Strict namespaces are not a remedy for `xsd:element ref` navigation or
complex child access; those remain separate declaration-path concerns.

### Batch validation

For a corpus, prefer `pyxsd_validate_documents` to repeated singular calls:

```json
{
  "workspace_id": "<workspace ID>",
  "documents": [
    {"document": {"path": "one.xml"}, "schema_ref": {"source": {"path": "one.xsd"}}},
    {"document": {"path": "two.xml"}, "schema_ref": {"source": {"path": "two.xsd"}}}
  ]
}
```

One capture and worker call serve the batch; each unique schema is leased once.
Results preserve request order, including duplicates, and include verdict/counts
or a typed item fault. Malformed documents and schema-group failures do not abort
other groups. Missing uploaded references return item faults whose details name
the `path`, all `missing` paths, and whether the first missing `role` is the
`document` or `schema`. Source-tree capture or worker/protocol failures can reject
the whole call. Omitted `schema_ref` uses document schema-location hints.
The existing `corpus_max_files` and `batch_seconds` limits apply when resource
limits are enabled; with limits disabled, no corpus split is required. Valid
documents create no report artifact; invalid documents retain all collected
issues. Use the singular tool for paged, detailed diagnosis.

For extended batch validation, pass `target` at the top level to apply one
catalog schema or native format target to every item (items then omit
`schema_ref`), `target` on individual `BatchValidationItem` entries (an item
`target` overrides batch `target`), or shared policy-narrowing fields (items then
use `item.target` or a catalog-matching `item.schema_ref`). Mixed XML and native
items are allowed: clean XML items still run clean `BatchParseOperation` where a
workspace grammar is available, and extended items share one trusted validation
frame on the same capture. Results keep request order and legacy keys
(`document`, `valid`, `counts`, `report`, `fault`, `provenance`), where `report`
is the base report artifact for `base_valid: false` and `null` otherwise, and add:

- `base_valid`, `rules_valid`, `effective_valid`;
- `extension`: the same summary fields as single validation with a bounded
  `issues` preview (`page_items`, default 20 when limits are disabled) and the
  full member rule report in `extension.report`;
- `detail_ref`: top-level alias of `extension.report` — the member's retained
  full findings report `ArtifactRef` (`null` when there are no rule findings),
  directly usable as `report` in `pyxsd_explain_issue` (with global `issue_index`)
  or `pyxsd_read_artifact` after workspace release.

Per-item target-resolution, file, XML/native parse, or blocked-collection faults
set `fault` and `valid: null` (and `extension: null`, `detail_ref: null`) without
affecting other members. Provenance mismatches or malformed trusted replies
reject the batch (`stale_evidence` or `ipc_protocol`) rather than reporting mixed
evidence. In an extended batch `summary` has the usual four keys with `valid`
counting `valid: true` (`base_valid: true`), `invalid` counting `base_valid:
false`, and `failed` counting members with a non-null `fault`. Batch runs with
`extension_validation: "off"` and a workspace grammar never call trusted
execution or import suppliers for those members; clean-faulted items in such a
batch return their typed clean item `fault` directly and never enter local
`disabled` or trusted item handling.

### Component and model selection

Overview `roots` lists all visible global element component IDs; `entry_roots`
contains only declarations authored in the entry file. `depth` affects compact/full
views, not overview. Searches reject unknown kinds; bare names match local names
across namespaces, while Clark names (`{namespace}name`) match exactly.

`pyxsd_inspect_model` and `pyxsd_validate_data` accept Clark element names,
`element:{namespace}name` IDs, or unambiguous bare local names. Ambiguity returns
`invalid_argument` with candidates. Nested `path` steps use the declaration
spelling selected by namespace mode: legacy/unqualified steps are bare local
names, while strict/qualified steps are Clark names. Mixed content and repeated
composite groups remain core projection limitations.

When the selected declaration cannot be projected, `unsupported_projection`
fault details carry `projection_candidates` found by a bounded descendant
search. Each candidate contains `element`, a mode-compatible `path`, and
`repeated`; every listed route was accepted by the same projection backend.
`searched_declarations` counts the bounded walk, and `search_truncated: true`
means a depth, search, or result cap stopped it — an empty candidate list then
describes only the searched subset. Pass a returned path back to the same tool
rather than editing its spelling by hand.

## Projected records (optional Arrow)

With the optional `pyarrow` dependency installed — individually through
`pyxsd[arrow]`, or as part of `pyxsd[mcp-all]` for the server —
`pyxsd_preview_records` projects bound document rows in a clean worker and
returns at most 20 rows plus a total row count. Counts are exact by default;
`exact_count: false` may report `count_complete: false` when rows exceed the
preview cap. Selection uses either the declaration path (`element` plus `path`)
or an ElementTree occurrence `selector`, and contextual columns map record,
ancestor and root `FieldSource` values.

`pyxsd_export_records` writes a single-document Parquet file or a multi-document
manifested dataset inside disposable worker output space. It is available
whenever Arrow is healthy; it does not require the trusted-local execution
backend because it runs no supplied Python transform. The coordinator, never
the worker, captures bounded regular files, hashes them, and retains them in the
output store; source inputs are never written. Export rejects invalid documents,
and when resource limits are enabled enforces the document-count corpus limit
and output byte budget; it always rejects non-regular or linked output. Datasets
never append to existing output.

## Schema comparison and migration evidence

`pyxsd_compare_schemas` compares an old and a new schema in clean workers and
returns the result directly. Structural comparison is same-language; a
cross-language pair reports a **not comparable** structural section rather than
an empty diff. The corpus section still validates every supplied document under
both schemas regardless of language. The structural diff reports added, removed and changed
components using comparison-specific declaration identities, plus changed-field
details, a namespace-change flag, and exact totals. A target
namespace change re-identifies every component. The summary is deterministic for
unchanged inputs.
Identical schemas moved to another directory produce an empty diff. Named local
declarations are identified by their owner and name; anonymous declarations use
structural roles with collision discriminators. Navigation component IDs remain
unchanged. `changed_details` entries have `id` and `changes`, each containing
`field`, `old`, and `new` JSON values, excluding location noise. Referring elements
can also change when they embed a changed type's constraints.

An optional corpus validates every supplied document under **both** schemas. Each
file lands in exactly one category: `valid`, `regressed`, `resolved`, `invalid`,
`malformed`, `unbindable`, or `skipped`, with per-file old/new verdicts and totals.
Corpus size is capped when limits are enabled (default 100, operator maximum
1,000), and a per-corpus time budget marks remaining files `skipped`. Potential impact is reported separately
from observed corpus regressions; no universal compatibility conclusion follows
from a corpus sample.
Regressed files include bounded new-schema issue `evidence` (code, message,
location); resolved files include old-schema evidence.

Instead of listing every file, pass `corpus_glob` and omit `corpus`; supplying
both is rejected. The glob is workspace/source-root relative POSIX syntax:
`*`, `?`, and character classes match within one segment, while `**` crosses
directories, so `corpus/**/*.xml` selects XML files at and below `corpus/`.
Selection uses the active input set, is lexically deterministic, and follows
the same precedence as every capture: uploaded files win, and an empty
workspace with `--source-root` selects from that read-only tree. The reply adds
`corpus_selection: {"glob": ..., "matched": ...}`; explicit corpus requests
carry `null`. An empty match is a valid zero-file corpus, while a selection or
capture above `corpus_files` fails with `quota_exceeded` rather than silently
truncating. Selected files then pass through the same verified temporary
capture: if source bytes change, one capture retry obtains a consistent
manifest, and persistent changes fault rather than compare mixed revisions.

A schema or profile migration against an existing fixture tree needs no
uploads:

```bash
pyxsd-mcp --source-root /absolute/project
```

```json
{
  "workspace_id": "<empty workspace ID>",
  "old_schema": {"source": {"path": "schemas/2.3/schema.xsd"}},
  "new_schema": {"source": {"path": "schemas/2.4/schema.xsd"}},
  "corpus_glob": "fixtures/**/*.xml"
}
```

The healthcare example and the
[catalog applications](https://github.com/knorby/pyxsd-catalog/blob/main/docs/examples.md)
document their pinned schema and document locations. Read the relevant
README before setting `--source-root`.
The comparison remains offline and reads only the operator-selected root.

A migration review typically:

1. Compares old and new schemas with the intended corpus.
2. Previews a transform for each file that needs one, optionally with a target
   schema.
3. Inspects the retained candidate, report, byte diff and structural diff.
4. Saves the candidate with the client's own file tools if it should persist in a
   project.
5. Revalidates the saved files against the target schema.

## Packaged skill discovery

The server implements the [Final skills extension](https://modelcontextprotocol.io/extensions/skills/overview)
under `io.modelcontextprotocol/skills` through the SDK extension interface.
`skills/list` returns one complete page of atomic skill manifests. Each includes
the `SKILL.md` URI, complete frontmatter, and every supporting resource's `uri`,
UTF-8 byte `size`, and `sha256:<hex>` digest. `skills/get` accepts that skill URI
and returns the identical manifest. Unknown skill URIs and cursors are
invalid-parameter errors. Complete responses have public cache scope and a 60,000
ms TTL; clients retrieve file contents using `resources/read`.

Clients without extension support can list and read the same files as ordinary
`pyxsd://skills/<name>/<path>` resources. Content is byte-identical to
`python -m pyxsd.skills export NAME DEST`. Reading content does not activate a
skill; the client decides whether to apply it.

## Transformation previews

`pyxsd_preview_transform` has two execution paths with different trust
requirements:

- **XSLT** runs in a clean worker. It does not require the trusted-local
  backend, and it is registered while the execution backend is `disabled`.
- **Python and pipeline recipes** run only in the trusted-local backend. Without
  opt-in they return `execution_unavailable` and never fall back to another
  execution path.

Enable the trusted-local backend only for code you trust:

```bash
pyxsd-mcp --execution-backend trusted-local
```

For scripted launches, `PYXSD_MCP_EXECUTION_BACKEND=trusted-local` selects the
same backend when no CLI value is supplied. An explicit `disabled` CLI option
or environment value overrides it; record preview and export are unaffected
either way. The server is stdio-only. Remote execution and untrusted-code
execution are not supported.

### XSLT previews

An XSLT request uses `XsltTransformSpec`. For a source-less preview, upload
`report.xsl` and `shared/common.xsl` from the
{ref}`XSLT workflow files <xslt-workflow-files>`. Set the workspace ID and call
`pyxsd_preview_transform`. The candidate is the text `ready`; neither diff has
a source to compare.

[example: xslt-mcp-source-less]: #
```json
{
  "workspace_id": "<workspace ID>",
  "transform": {
    "kind": "xslt",
    "stylesheet": {"path": "report.xsl"},
    "resources": [{"path": "shared/common.xsl"}],
    "initial_template": "ready",
    "method": "text"
  }
}
```

For XSLT only, `document` and `source_schema` are optional. Omit both to run an
initial-template stylesheet. Python and pipeline recipes require both. There is
no XSLT target=source fallback: an omitted `target_schema` means no target
validation. Python and pipeline previews default an omitted target to the source
schema; XSLT does not.

`source_schema` validates the captured source before the stylesheet runs. An
invalid source is an `invalid_source` fault and the transform does not run. An
invalid target is a successful request with `valid=false`; the candidate and
target report remain available for inspection. A target-schema request requires
a document element. A bare atomic value produces a text-only document, so
target binding returns `xslt_validation_error` with code `result_shape`.
Arrays, maps, and function items also fail the shape check. An atomic value
inside a document element validates normally. A non-XML serialization method
reports `well_formed=null`. If an input exists, the structural diff artifact
reports `available: false`; without an input, `structural_diff` is null.
Only a malformed XML candidate reports `well_formed=false`.

The reply retains exact artifacts:

- `candidate` is an `ArtifactRef` for the principal result bytes.
- `report` holds the source and target validation reports as JSON.
- `diff` is a byte diff when a document was supplied.
- `structural_diff` is an element-level comparison when both sides are XML.
- `xslt.secondary` lists each secondary URI with its own artifact and
  serialization, sorted by URI.
- `xslt.serialization` holds the principal serialization.
- `xslt.principal_uri`, `initial_template`, `initial_mode`, and `messages`
  describe the invocation. Transformation warnings are not exposed by the XSLT
  preview reply.

`XsltTransformSpec.resources` is the declared closure for includes, imports,
package modules, and runtime document reads. The worker resolves only declared
capture entries and denies every other read, including remote resources. There
is no host or network fallback. Declaring an include is part of preparing the
request.

The worker validates the captured source and target, then returns native
serialized results with bounded reports and sidecars. The output budget applies
to encoded principal and secondary bytes. Validation report issue lists can be
shortened to fit the reply; `suppressed_count` and `diagnostics_complete` mark
that truncation, while structural changes can be marked `truncated`. A reply
that cannot fit its sidecar budget faults with `ipc_limit` rather than being
silently dropped. Messages are redacted and bounded before they cross the worker
boundary.

If artifact packaging fails after a successful worker reply, the coordinator
performs a rollback: it deletes the candidate, report, diff, structural diff,
and secondary artifacts it created for that request. It retains artifacts
without revalidating the result. The rollback does not delete artifacts from
earlier requests or any source input. Retained artifacts from a successful call
remain until `pyxsd_delete_artifact` removes them.

The audit event records `cache=bypass` and an audit-facing `cache_key` derived
from the request, limits, and workspace. **No result cache is implemented**:
the key identifies the operation for audit and invalidation analysis, not a
reusable transformation result. Repeating a request runs the worker again.

`pyxsd_capabilities` lists the `xslt-1.0`, `xslt-2.0`, and `xslt-3.0` profiles
with `execution_role: "clean"` and `python_extensions: false`.

The worker is a clean subprocess boundary, not a security sandbox. XSLT is
executable code, and the process runs with the launching user's privileges.
Use resource limits, declared inputs, and the process boundary according to the
trust you place in the stylesheet and its data.

### Python and pipeline previews

Python transforms use this form:

```json
{
  "kind": "python",
  "source": "def transform(document, context):\n    return document\n"
}
```

The function receives a `Document` and context and may return a `Document`, a
bound root, or `None` for in-place changes. Pipeline recipes use explicit
registered or supplied definitions, never implicit imports from the current
directory. Source is capped at 64 KiB and recipes at 32 steps when resource
limits are enabled, or lower operator limits.

The call returns a preview record immediately. It contains the workspace and
generation, input/schema/code digests, candidate/report/diff/structural-diff
output references, checkpoint references, validity flags, and warnings. The
candidate, report, byte diff and structural diff are retained artifacts; inspect
the exact candidate bytes with `pyxsd_read_artifact`.

Execution terminates before candidate capture. Separate clean workers validate
the retained bytes and checkpoints; executed code's validity claims do not
determine the verdict. Invalid and malformed candidates remain inspectable.
Serialization may change prefixes, layout, mixed-content presentation and
comments; review the byte diff, not only structural changes. Original input
bytes are kept solely in private temporary capture space through validation and
structural comparison, and are discarded afterward.

There is no commit or publication tool. If a candidate should become part of a
project, read its bytes and write the file with the client's file tools. The
server never writes into the source project. Do not use the local execution
backend for untrusted code.

## Worker and resource model

The coordinator verifies inputs before a clean worker parses or evaluates XML.
Related operations run serially on one cached `Schema`; separate workers provide
isolation and parallelism. IPC uses bounded, role-validated JSON—never pickle or
live `Document` objects. When resource limits are enabled, workers also have
absolute deadlines, queue bounds, operation recycling, death recovery and
coordinated shutdown.

Resource enforcement is disabled by default. When enabled
(`--resource-limits enabled`), the following numeric defaults apply; every field
is tunable with `--limit` or `PYXSD_MCP_<UPPERCASE_FIELD>`. With limits disabled,
every field is `null` and no byte, count, time, depth, page, preview, issue,
message, cache, recycle, worker or queue ceiling applies. Explicit caller-supplied
page/issue/list bounds still apply; omitted ones are unlimited.

| Limit | Default |
| --- | --- |
| XML / individual XSD file | 64 MiB / 16 MiB |
| Schema closure files / bytes | 128 / 64 MiB |
| XML depth / element count | 256 / 1,000,000 |
| Inline upload / MCP request | 1 MiB / 2 MiB |
| Session input bytes / workspaces | 512 MiB / 32 |
| Input entries | 4,096 |
| Path bytes / segments / segment bytes | 4,096 / 128 / 255 |
| Projection search depth / visited / candidates | 8 / 100 / 10 |
| I/O chunk bytes | 65,536 |
| Result payload / page items | 24 KiB / 50 |
| Read artifact range | 8 KiB |
| Batch validation issues | 10 |
| Preview rows | 20 |
| Collected issues / message | 10,000 / 4 KiB |
| Output artifact | 128 MiB |
| Clean cache entries / workers | 8 / 4 |
| Worker operations before recycling | 100 |
| Worker queue slots | 16 |
| Compile or query deadline | 30 seconds |
| Transform / batch deadline | 60 / 300 seconds |
| Transform source / pipeline steps | 64 KiB / 32 |
| Corpus files / file validation budget | 100 / 10 seconds |

Compilation and binding choices are explicit per schema reference: XSD 1.0 or
1.1, strict or lax value retention, and strict (default) or legacy namespace
handling. Serialized XML is UTF-8, and preview byte diffs report
serialization-only changes rather than hiding them.

The local subprocess runtime is not a sandbox for untrusted Python. Remote or
untrusted-code execution is not included. See {doc}`mcp-deployment` for the
execution boundary.

## Audit records and restart behavior

Exploration operations emit one structured audit event with the operation, status,
duration, workspace/generation, cache outcome, and input digests where applicable.
Audit payloads never include XML bodies, transform source, file contents, host
paths, tokens, or user identities. An embedding may provide a metrics callback,
which receives the same already-redacted event mapping.

Retained artifacts survive restart. Session workspaces, uploaded inputs, page
cursors, compiled schemas, and preview execution context do not. Active operations
have deadlines and process-group cancellation cleanup; interrupted work is not
retried automatically and produces no partial artifact.

- **Missing optional dependency:** reinstall with `pip install 'pyxsd[mcp]'` or
  `pyxsd[mcp-all]` when Arrow tools are needed, or launch through the matching
  `uvx --from` form; the CLI reports this without a traceback.
- **`state_busy`:** a SQLite transaction exceeded the bounded contention wait;
  retry the operation. `state_io` and `state_corrupt` are separate storage failures.
- **`invalid_cursor`:** the cursor is malformed, belongs to a different result, or
  refers to inputs that have changed.
- **Invalid versus malformed XML:** inspect the report for validation findings;
  malformed input is an operational `invalid_xml` fault.
- **Worker timeout or queue overflow:** with resource limits enabled, retry only
  after reviewing document size, complexity and operator budgets. Neither
  produces a partial validation verdict.
- **Execution:** disabled by default; trusted-local stdio previews require explicit
  opt-in. Remote user-code execution is not included.
- **Network transports:** none. The server speaks stdio only; there is no HTTP,
  OAuth/JWKS, multi-tenant, or remote execution mode. Network *access* is also
  disabled for workspace and clean-worker reads, `schemaLocation`/include/import
  resolution, inspection, schema verification, and route execution. The one
  explicit exception is `pyxsd_catalog_fetch` with `allow_network=true`, which
  selects `RemoteResourcePolicy` with `FetchMode.ON_DEMAND` and an
  `HttpClientTransport` to fetch the named catalog resources into the verified
  session cache; without it a cache miss fails with fetch remediation, and
  later work reuses the cache offline.
