---
name: pyxsd-mcp
description: Drive pyxsd through the local stdio Model Context Protocol — session inputs, XSD or RELAX NG validation with exact occurrences, data conversion, comparisons, transform previews, model and record exports, and retained local outputs.
---

# pyxsd MCP workflow

Use this skill when an MCP client must use the pyxsd server. The primary launch
method is `uvx --from 'pyxsd[mcp]' pyxsd-mcp`. Alternatively, install with
`pip install 'pyxsd[mcp]'` and launch `pyxsd-mcp` directly. Install
`pyxsd[mcp-all]` when Pydantic and Arrow tools should be available together;
that install does not enable trusted-local execution. The server is local
stdio only; there is no HTTP or remote mode. Everything below also has a
Python/CLI fallback when the server is absent.

Launch from the project directory or pass `--project-root /absolute/project`.
Retained outputs default to `.pyxsd/mcp`, created only on first artifact; normal
discovery/uploads/valid no-output calls leave the project untouched. Projects
normally gitignore `.pyxsd/`. `--state-dir` explicitly shares another store;
`--no-persist` uses temporary outputs. Servers may share artifacts, not inputs or
scratch. Retry `state_busy`; do not infer other failures are contention. Persistent
state cannot be used as source-root input. Stop every server using a store before
resetting its dedicated MCP directory; startup never cleans crash orphans.

## Discovery

Call `pyxsd_capabilities` first. It reports the version, enabled tool groups,
execution backend, project root, resolved state directory, persistence policy,
source root, limits, and adapter availability. Resource limits are disabled by
default; use `--resource-limits enabled` or
`PYXSD_MCP_RESOURCE_LIMITS=enabled` to restore the numeric defaults, and
`--limit FIELD=VALUE` / `PYXSD_MCP_<UPPERCASE_FIELD>` to tune them. Do not assume
execution or Arrow features — check `adapters.arrow.available` and
`execution_backend`.

## Schema language

`SchemaRef.format` is `"xsd"` by default or `"relax-ng"`; filenames never
select the language. RELAX NG has no instance schema-location hint, so every
operation that needs a schema must receive an explicit reference:

```json
{"source": {"path": "schema.rng"}, "format": "relax-ng"}
```

`pyxsd_capabilities` reports both languages under `schema_languages`. For
RELAX NG, the capability path
`schema_languages["relax-ng"]["mcp"]["validation"]` reports `typed: false` and
`capture: false`, so direct results do not expose typed scalar wrappers or
annotation tables. Conversion, models, records, datasets, and transform
previews use the public typed adapters internally. The capability metadata
reports `schema_languages["relax-ng"]["mcp"]["diagnostics"]["completeness"]`
as `"boolean"`; validation report objects carry the matching
`diagnostics_complete` and `suppressed_count` fields. A truncated report stays
invalid.

All five conversion formats and both fidelities are available. Ambiguous
scalars use the versioned RELAX NG tagged-value contract, and generated JSON
Schema is structural rather than full grammar validation. Built-in and XSD
datatype libraries work over the wire; application-supplied Python datatype
factories are Python-only, and the server never accepts executable factory
code. XSD-only compile options (`binding: "strict"`, `namespaces: "legacy"`,
nondefault `xsd_version`, or namespace mappings) are rejected for RELAX NG
before input is read. See the [RELAX NG guide](https://pyxsd.knorby.com/relax-ng.html).

## Basic workflow

1. `pyxsd_manage_workspace` with `action: "create"`.
2. `pyxsd_put_files` with schema and document texts. The reply carries the
   session generation and file manifest. Uploading again atomically adds or
   replaces the supplied paths and retains omitted files; there are no durable
   revisions.
   With `--source-root`, leave the workspace empty instead and pass relative
   paths into that tree. Captures use generation 0 plus file digests. Uploaded
   inputs and source-root files are never merged implicitly. Empty uploads are
   a no-op.
3. `pyxsd_validate_document` — invalid XML is a **successful call** with
   `data.valid == false`; malformed XML is an error fault (`invalid_xml`).
   Counts are aggregate; issue details page via `page.next_cursor`. Cursors are
   bound to the query result and current input generation. Valid documents return
   `report: null` and create no report artifact; invalid documents retain one.
   Extended calls pass catalog `target` (XML schema or native JSON/YAML/TOML target;
   mutually exclusive with `schema_ref`) or policy narrowing fields
   (`extension_validation`, `collections`, `rule_ids`, etc.): read `base_valid`,
   `rules_valid`, and `effective_valid` separately (`valid` stays the grammar
   verdict) and `extension` (`status`, `outcome`, `counts`, `complete`,
   `required_incomplete`, `reason`, `remediation`, `offset`, and paged `issues`).
   Nonempty rule findings — even warnings-only ones on valid XML — are retained
   in the full findings report at `extension.report` while `report` stays `null`
   on base success. Active rules require launch `trusted-local` and
   `--trust-extension` grants; `extension_validation: "off"` runs clean and
   reports `disabled`.
4. `pyxsd_query_document` follows an issue to its exact occurrence: repeated
   nodes are identified by same-name sibling indexes in `location.path`, and
   `result: "subtree"` takes an exact slice of the captured original bytes, not
   regenerated XML. Each result carries base64 `data`, `byte_length`, a
   half-open `span` in the source's original encoding, and `source_faithful`;
   prefixes, attribute layout, comments, and CDATA are preserved while the
   element's trailing tail and any XML declaration are excluded. A slice can
   rely on ancestor namespace declarations, so restore them before parsing it
   alone. UTF-16 documents return UTF-16 bytes and byte offsets, not re-encoded
   UTF-8. An unaddressable occurrence reports a per-result `source_unavailable`
   fault with null data/span rather than falling back to serialization. Summary
   results keep their old shape.
   Supply `location` instead of `xpath` (exactly one of the two) with a finding's
   `location` (or `pyxsd_explain_issue`'s `query.location`) to resolve exact `path` steps plus
   optional `attribute`/`source` without XPath escaping: `location_status`
   reports `bound`, `attribute` (with lexical `attribute.value`), or `missing`
   (`results: []`, `page.total: 0`).
5. `pyxsd_explain_issue` gives curated guidance. Pass the retained report
   artifact to inspect one exact issue; reports remain readable after session
   inputs are released.
   For retained rule findings (`phase: "extension"`), pass a global `issue_index`
   (`extension.offset` plus position on the page for full findings reports):
   `pyxsd_explain_issue` returns `issue`, `guidance`, `link` (spec URL), `locations` (primary
   plus related), `related_locations`, `rule`, and `query` without reloading
   suppliers or re-running rules. Mismatched `code` fails `invalid_argument`;
   out-of-range indexes fail `not_found`.
6. When a schema reference explicitly uses `"namespaces": "legacy"`, call
   `pyxsd_inspect_schema` with `view: "diagnostics"` and inspect
   `namespace_probe`. It compiles the default strict handling only to measure
   the alternative; use the returned replacement `schema_ref` only when a
   recommendation is present. Default strict references emit no probe. Strict
   namespaces do not fix `xsd:element ref` navigation or complex-child access.
7. `pyxsd_manage_workspace` with `action: "release"` removes only session inputs.
   It never deletes retained artifacts.

For a corpus, use `pyxsd_validate_documents` with `documents` items containing
`document: {path: ...}` and optional `schema_ref: {source: {path: ...}}`.
One capture/worker call handles the batch; results retain request order and
contain per-document verdicts/counts or faults. Reports are retained only for
invalid documents. When resource limits are enabled, split at
`limits.corpus_max_files`; with limits disabled, no corpus split is required.
Use the singular tool for paged diagnostics. Missing uploaded inputs, malformed XML, and schema-group
failures return item faults; source-tree capture failures may reject a whole batch.
Missing-input fault details include `role`, `path`, and `missing`.

Extended `pyxsd_validate_documents` runs pass item `target`, batch `target`, or shared policy
narrowing: each member adds `base_valid`, `rules_valid`, `effective_valid`,
`extension` statuses and rule `counts`, and `detail_ref` to that member's retained
full findings report (explainable with `pyxsd_explain_issue` after release). Item faults stay
per item; plain clean successes still write no report artifact.

### Trusted operations and explainable validation sequence

Discovery → call → validation → explanation:

1. `pyxsd_capabilities` (`data.extensions` policy, grants, and `validation`
   availability), then `pyxsd_describe_operations` with `target` (or `schema_ref`) to read advertised
   `operation_id`s, signatures, `rules`, `claims`, and `remediation` without
   importing a supplier.
2. `pyxsd_call_operation` with `operation_id`, structured `arguments`, and `select` (XML) or
   `pointers` (native RFC 6901), with `many: true` for zero/many matches. Requires
   `trusted-local` and a launch grant. Request narrowing fields only narrow launch
   policy; grants and supplier import paths are never tool inputs.
3. `pyxsd_validate_document` with `target` or `extension_validation` (`report` keeps rule errors
   non-blocking; `enforce` sets `effective_valid: false` on rule violations).
4. Release the workspace, then call `pyxsd_explain_issue` on `extension.report` (or batch
   `detail_ref`) and `pyxsd_query_document` with `location` on a fresh copy of the same bytes.

Standards-only counterpart: omit `target` and narrowing fields so clean XML
grammar validation runs without importing suppliers. Standalone Schematron always
uses `pyxsd_schematron_validate` or `pyxsd_schematron_validate_documents`, never
`pyxsd_validate_document`.

`not_found` means an input is missing; `schema_incomplete` means a required
include/import is missing; `invalid_schema` means schema errors. These are not
evidence that a document is invalid. Inspect incomplete schemas to diagnose them.

## Outputs

Validation reports, record exports, and transform previews are stored as local
artifacts with an ID, absolute path, size, SHA-256 digest, media type, creation
time, and kind. Oversized response bodies spill to artifacts only when resource
limits are enabled.

- `pyxsd_list_artifacts` pages in stable creation order using envelope
  `page.next_cursor`; the cursor survives response spillover.
- `pyxsd_read_artifact` returns base64 bytes from `offset` plus actual `length`,
  total `size`, digest, media type, and local path. Omit `length` to read through
  EOF (the default when resource limits are disabled); when limits are enabled,
  request bounded ranges and reduce `length` on `response_limit` (reads never
  spill recursively).
- `pyxsd_delete_artifact` explicitly deletes one output. Repeating it is
  harmless. Nothing is removed automatically by time, workspace release, or
  preview completion.

Artifacts survive a server restart. Session inputs, page cursors, and preview
execution context do not; recreate them and rerun the operation.

## Data conversion

`pyxsd_export_data` and `pyxsd_import_data` use the five shared formats:
`pyxsd`, `pyxsd-json`, `parker`, `badgerfish`, and `jsonml`. Export defaults to
`pyxsd` with best-effort fidelity; import defaults to `pyxsd-json` with strict
fidelity. `typed` and `always_list` are native-only and must keep their
defaults for other formats. `pyxsd_document_json_schema` returns the Draft
2020-12 structural contract and lists unenforced rules under
`x-pyxsd-validation.unvalidated`; it is not a full grammar or document
validator.

RELAX NG's `pyxsd-json` profile advertises `x-pyxsd-profile: "relaxng"` and
`x-pyxsd-profile-version: 1`. Ambiguous or lexical-only scalars use the
versioned `{"#value": ...}` tag; conventional formats carry lexical text at
those positions. Bare `null` is not a RELAX NG scalar, and import never adds
`xsi:nil`. `pyxsd_validate_data` checks a projected Pydantic route contract,
not whole-document XML validity.

## Comparison and migration

`pyxsd_compare_schemas` returns **structural impact** separately from **corpus
evidence** (each file classified valid/regressed/resolved/invalid/malformed/
unbindable/skipped under both schemas). Structural comparison is same-language:
an XSD-to-RELAX NG pair is explicitly **not comparable**, not an empty diff.
Corpus evidence still validates files under both schemas regardless of
language. Identical schemas moved to another path produce an empty diff. Named
local declarations stay stable across sibling edits;
`changed_details` contains actual old/new field values. Regressed/resolved corpus
items carry bounded issue evidence from the failing side. A no-regressions result
applies only to the tested files and options.

Select large fixture sets without listing every file: omit `corpus` and pass a
relative POSIX `corpus_glob` such as `fixtures/**/*.xml` (`*` and `?` stay
within one segment; `**` crosses directories). Selection is deterministic,
respects the active corpus budget, and uses the active input set: uploads win,
while an empty workspace selects from the configured `--source-root`. The reply
reports `corpus_selection.matched`; empty matches are a valid zero-file corpus,
and overflow is an error rather than silent truncation. Point `--source-root`
at the project's own schema/fixture tree; example families document their
pinned sources in their READMEs.

For a source-to-target migration: compare old/new with the corpus, preview a
transform (`pyxsd_preview_transform`), and inspect the candidate, report, byte
diff, and structural diff. There is no commit or publication tool. If the candidate should
persist in a project, read its bytes and write the file with the client's own file
tools.

## Previews and exports

For stylesheets, call `pyxsd_preview_transform` with `"kind": "xslt"` in
`transform`. It runs in a clean worker with `execution_backend=disabled`.
Use `pyxsd-xslt` for declared resources, validation, and result artifacts.

For DTD checks, use `pyxsd_pipeline_compile` with a catalog profile that
references a `language = "dtd"` schema. Treat node results as
candidate-scoped. Use `pyxsd.dtd` in Python for document-declared
validation; keep the MCP input guards in force.

For standalone Schematron, use `pyxsd_schematron_validate` or
`pyxsd_schematron_validate_documents`, separate from `SchemaRef` and
`pyxsd_validate_document`. See the [MCP guide](https://pyxsd.knorby.com/mcp.html)
for captured resources, phases, projections, and batch outcomes.

Python and pipeline recipes in `pyxsd_preview_transform` require explicit
trusted-local execution. Select it with `pyxsd-mcp --execution-backend trusted-local`;
with no CLI value,
`PYXSD_MCP_EXECUTION_BACKEND=trusted-local` does the same, and an explicit
`disabled` value overrides it. It runs code with the launching user's
privileges, not in a sandbox. Invalid and malformed candidates remain
inspectable. Original inputs are held only in temporary operation space through
independent validation, then discarded; candidate/report/diff outputs are
retained.

With Arrow available (`pyxsd[mcp-all]`, or the standalone Arrow extra),
`pyxsd_preview_records` gives bounded row previews with exact/incomplete counts,
and `pyxsd_export_records` writes Parquet or a manifested dataset as retained
digest-verified artifacts. Neither needs trusted-local execution. Download via
`pyxsd_read_artifact` and verify the digest; exports never write source inputs.

When `unsupported_projection` details include `projection_candidates`, pass one
returned `path` back to the same tool unchanged. Its spelling follows the
schema's namespace mode, and `search_truncated: true` means the bounded search
did not cover every descendant.

## Fallback

With `pyxsd[mcp]` not installed, use the pyxsd Python/CLI workflow directly (see
the pyxsd-development skill). For RELAX NG, `pyxsd --schema-language relax-ng`
covers validation, parsed output, transforms, and stubs; use
`RelaxNGDocument.to_data()` in Python for conversion. Do not claim MCP features
exist when the server is not running.
