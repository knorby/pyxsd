# Changelog

All notable changes to pyxsd are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

For a narrative explanation of what changed between 0.1 and 1.0 — including a
complete breaking-changes table and step-by-step upgrade instructions — see the
[migration guide](https://pyxsd.knorby.com/migration-1.0.html).

## [Unreleased]

### Added

- [Simple XLink inspection and local references](https://pyxsd.knorby.com/api.html#xlink):
  `pyxsd.xlink` reads lexical link attributes, resolves unique same-document
  targets, and reports exact locations for selected subtree-expansion cycles
  in XSD, RELAX NG, and schemaless XML documents.
- [Cross-binding extensions and explainable validation](https://pyxsd.knorby.com/extensions.html):
  compose immutable `Extensions` selections across XSD, RELAX NG, schemaless
  XML, JSON, YAML, and TOML bindings with `ExtensionPolicy` floors and
  independent `operations` and `extension_validation` modes. Publish checked
  operation contracts and additive validation rules once, and discover and
  call them through `pyxsd.operation_service` (`describe_operations` and
  `call_operation`) or catalog `pyxsd.bindings` collections with explicit host
  grants. `doc.validation` (`ExtensionValidation`) separates `base_valid`,
  `rules_valid`, and `effective_valid` from grammar reports. The CLI adds
  `pyxsd operations describe`, `pyxsd operations call`, and catalog-aware
  `pyxsd validate --target`; MCP adds `pyxsd_describe_operations` and
  `pyxsd_call_operation` plus catalog `target` and policy narrowing on
  `pyxsd_validate_document` and `pyxsd_validate_documents`, including native
  JSON/YAML/TOML targets. Nonempty rule findings — including warnings-only
  findings on grammar-valid documents — stay paged and retained in full
  findings reports explainable by `pyxsd_explain_issue` after workspace release
  without reloading suppliers, and queryable by exact `location` through
  `pyxsd_query_document`. Pipeline results preserve `details` and
  `location_precision` and expose rule stage summaries. Plain clean validation
  keeps `report: null` and no report artifact; standalone Schematron remains in
  its dedicated API, CLI, and MCP tools.
- [Typed processing routes and providers](https://pyxsd.knorby.com/pipelines.html):
  inspect a source without executing it, select its format explicitly,
  enumerate ranked available and blocked routes to a typed target, and run
  one selected route or an exact ordered transform chain — through Python,
  the `pyxsd pipeline` CLI, or the MCP pipeline tools, with the same route
  identities and remediation. Select a catalog formula to plan under its
  ports, profile, bindings, resources, guarantees, and requirements; the
  planner then runs the same bounded graph search as ordinary discovery and
  returns every direct and indirect candidate, each with discovered transform
  IDs and per-step transports, and ranking never removes one. No format is a
  privileged hub and no implementation selector exists. A trailing gate in an
  input profile declares the checks required before the first transform that
  consumes the profile's document. The CLI accepts explicit
  `--max-source-bytes` and `--max-member-bytes` overrides
  for verified resource budgets, plus explicit `--max-response-bytes`
  budgets and repeatable `--allow-origin` origins for remote retrieval. MCP
  runs built-in XSLT in clean workers and external providers under
  trusted-local execution.
- [Coordinated processing pipelines](https://pyxsd.knorby.com/pipelines.html):
  run XSD, RELAX NG, Schematron, and JSON Schema checks in one Python plan.
  Keep native reports and named bindings, gate transforms on validity, and
  deliver results to caller-chosen destinations.
- [Strict NVDL validation](https://pyxsd.knorby.com/nvdl.html): compile
  ISO/IEC 19757-4 scripts once, dispatch sections of a compound document to
  XSD, RELAX NG, Schematron, predefined, or nested NVDL adapters, and keep
  native reports mapped to the original document. Strict mode remains the
  default; opt-in `NvdlExtensions.BIND_TRANSFORM` accepts the narrow
  `urn:pyxsd:nvdl:extensions:1` grammar for candidate-local bindings and
  catalog-transform post-actions gated on candidate validity, publishing named
  results and provenance diagnostics without replacing either document or
  adding sinks, downloads, or automatic installs.
- [Catalog records and verified resources](https://pyxsd.knorby.com/catalog.html):
  declare schemas, formats, profiles, atomic transform edges, goal formulas,
  requirements, and providers in TOML. Transforms own their modes,
  requirements, named resources, and guarantees; formulas declare route-wide
  constraints and never author a chain. Portable `lock_version = 1` locks pin
  the selected formula and its ordered discovered transforms, record
  selections and verified resources, and bundles let you move that content
  offline. `resolve_cache_root` resolves the verified cache location from
  catalog settings and an explicit override with one shared fallback. Complete
  OASIS XML Catalogs 1.1 URI, system, and public resolution supports rewrite,
  suffix, delegate, `prefer`, `xml:base`, groups, and `nextCatalog` entries
  with `ResolutionStep` evidence, canonical cycle diagnostics, and no DTD
  validation. The separate [pyxsd-catalog](https://github.com/knorby/pyxsd-catalog)
  distribution ships family-owned manifests, package-embedded assets, and
  family-local provider adapters, including verified MusicXML, BPMN, CityGML,
  OpenDRIVE, and XRechnung resources consumed by their example families.
- [Version-1 manifests, recursive package sources, and external modules](https://pyxsd.knorby.com/catalog.html):
  `catalog_version = 1` with a required clean logical `manifest_id` is the
  only manifest grammar and `lock_version = 1` the only lock grammar; earlier
  development grammars, implementation records and selectors, and flat
  manifest aliases are rejected rather than read. `PackageCatalogSource`
  gains an explicit `recursive=True` mode that enumerates only
  `manifests/**/*.toml` in POSIX codepoint order through `Traversable`
  (including zip importers) with bounded depth and count, and installed
  provenance records
  `installed:{distribution}:{entry_point}:{manifest_id}`. A separately
  distributed catalog module registers in the `pyxsd.catalog` entry-point
  group and composes with installed records by canonical ID; duplicate IDs
  fail closed, and an explicit local `FileCatalogSource(overrides=(...))`
  replacement is confined to one `Catalog`, is rechecked against dependent
  contracts, and never inherits the replaced record's supplier grant. Explicit
  local sources and exact-ID overrides are accepted by Python, the `pyxsd
  catalog`/`pipeline` CLI (`--catalog`, `--catalog-override`), and MCP
  (`catalog_manifests`, `catalog_overrides`) without persistent preferences,
  so a private manifest composes with installed records by canonical ID.
- [Declarative schema sources](https://pyxsd.knorby.com/catalog.html):
  `[schemas.*]` records declare `closure`, `binding`, `acquisition`,
  `resolver`, and `extensions` directly. `Catalog.schema_source(...)` returns
  an immutable `SchemaSource` for inspection without I/O, explicit `fetch()`
  of the declared closure, and offline `compile()` for XSD, RELAX NG, and
  compact RELAX NG that is grammar-only by default, opts into the declared
  selection with `extensions="declared"` under a host grant, and forces
  grammar-only compilation with `extension_policy="off"`. Compilation never
  downloads implicitly, and successful compilations are cached per process
  under an identity that includes the resolver and extension selection. The
  same source drives the catalog `validate` and `operations` CLI commands and
  the MCP validation and operation tools.
- [XML identity helpers](https://pyxsd.knorby.com/api.html):
  `pyxsd.nodes.expanded_name` returns an element's Clark-notation name across
  namespaced and legacy binding modes, and `pyxsd.nodes.index_by_id` indexes a
  subtree by an ID attribute in document order while preserving duplicates.
  They do not implement XML ID typing, XLink, or XInclude.
- [Provider capability probes](https://pyxsd.knorby.com/providers.html): discover
  installed provider entry points lazily, inspect declared and observed
  capabilities, and read remediation for absent or broken adapters without
  installing anything or executing a document.
- [Policy-gated document associations](https://pyxsd.knorby.com/associations.html):
  discover `xml-model`, XSD instance-hint, stylesheet, and OASIS catalog
  associations without resolving them, then compile an immutable program
  under an explicit hint mode. The default inspect mode fetches nothing;
  resolving modes reauthorize every read through the caller's resource
  policy, load document catalogs only on opt-in, deduplicate exact resolved
  identities, and append validations without replacing an authoritative
  profile. No stylesheet is executed and no route is selected.
- [Native TOML documents](https://pyxsd.knorby.com/schemaless-data.html):
  parse TOML with `tomllib`, retain native scalar kinds, address values with
  RFC 6901 pointers, inspect XDM and profiles, emit deterministic semantic
  TOML, project explicitly into XML or JSON, and validate the projected JSON
  against Draft 2020-12.
- [Native YAML documents](https://pyxsd.knorby.com/schemaless-data.html):
  optional lazy `pyxsd[yaml]` (`PyYAML>=6`) adds safe YAML 1.1 documents and
  streams through a local SafeLoader subclass, RFC 6901 reads, owned
  alias-preserving copies, XDM conversion, explicit `YamlJsonProjection` JSON
  projection with located `yaml-json-projection` diagnostics, and
  `YamlImportAdapter` (`application/yaml`, `xdm-sequence`). YAML has no
  schema validation, rejects complex keys, sets, merge keys, unsafe tags, and
  recursive aliases, and missing PyYAML raises `CapabilityUnavailable` with
  remediation naming the extra.
- [Packaged document formats](https://pyxsd.knorby.com/formats.html): a
  bounded read-only `PackageContents` reader (`PackageLimits` budgets)
  backs `DocxImportAdapter`, `EpubImportAdapter`, and `MxlImportAdapter` for
  DOCX, EPUB, and compressed MusicXML. Imports keep primary XDM and every
  original part as immutable resources, report metadata and mimetype evidence,
  use `package-member` central-directory evidence for explicit format
  detection, and never extract archives, fetch resources, execute scripts, or
  process DTDs.
- [Catalog HTML and Pandoc adapters](https://pyxsd.knorby.com/formats.html):
  the optional `pyxsd-catalog[html5lib]` extra adds `HtmlImportAdapter` and
  `Html5libProvider` (`parse.html5.xdm`, `format/html@1`) for recovered XHTML
  XDM with parser version, encoding, and located issue evidence; missing
  html5lib carries remediation naming the extra. `PandocProvider`,
  `PandocImportAdapter`, `PandocExportAdapter`, `PandocJsonToXmlAdapter`,
  `PandocXmlToJsonAdapter`, and `PandocLimits` expose
  `transform.pandoc` over only the explicit `cli` transport and the
  allowlisted `--sandbox` CLI. Atomic reader and writer edges compose around
  the JSON AST (`application/vnd.pandoc.ast+json`, `xdm-map`) and the
  schema-validated XML AST (`application/vnd.pandoc.ast+xml`, `xdm-document`)
  with bounded time and byte streams and without PDF or `chunkedhtml`
  output, network, or automatic installation; PDF-engine setup is
  display-only guidance.
- [General XHTML publication](https://pyxsd.knorby.com/formats.html):
  `pyxsd.formats.xhtml` composes and inspects XHTML resource packages with
  caller-selected member names, logical base URIs, stylesheets, and nested
  assets, while `pyxsd.xslt.serialize_xdm` and `encode_xdm` expose supported
  arbitrary-XDM serialization. The pyxsd-catalog distribution declares the
  `format/xhtml-package@1` node with atomic `transform/xhtml-resources@1`
  composition and `transform/xhtml-pdf@1` rendering edges, and its
  in-process, confined CLI, prepared-runner, and MCP paths consume the same
  inspected package bytes and resource policy.

### Changed

- Refreshed runtime, optional-integration, documentation, and CI tooling
  dependencies to current allowed resolutions, including PyArrow 26, Pydantic
  2.14, MCP 2.3, mypy 2.5.0, Ruff 0.17.7, pytest 9.2.0, and Sphinx 9.x. The
  catalog's `reportlab` extra now requires ReportLab 5 and its `weasyprint`
  extra requires WeasyPrint 70, closing the reported WeasyPrint advisories;
  its only other extra is `html5lib`, and format- or vocabulary-named extras
  are gone. The root `uv.lock` is tracked, the obsolete in-tree catalog
  snapshot and its path dependency are removed so core development is
  independent of the separate `pyxsd-catalog` repository, CI runs locked
  installs, and external GitHub Actions are pinned to immutable commit SHAs.
- The MusicXML, BPMN, CityGML, and OpenDRIVE example families now select
  pinned `pyxsd-catalog` resources through `sources.toml` and thin verified
  source adapters rather than family-local downloaders or cache layouts.
  `download_sources.py` performs explicit catalog fetch/verification only;
  OASIS mappings and verified archive members preserve compiled schema and
  sample bytes. XRechnung also uses the same catalog-backed source path.

### Fixed

- Selected formula locks, bundles, preflight, and runtime now share the
  selected route's resource closure, including stylesheet and CSS resources
  that only transform settings name while excluding resources reached only
  through alternative routes or transforms. The closure carries every declared
  closure member of the validating schemas rather than only their entry
  resources, so route planning, `catalog check`, lock verification, bundle
  building and import, and the runtime recheck all block on a missing or
  corrupt include while unrelated routes stay available, and offline
  compilation fails closed without touching the network. A lock whose
  recorded resources
  or transforms no longer match fails verification closed and is not rewritten
  silently; refresh it explicitly with `CatalogLock.update(...,
  resources=views)`.
- A resource declared by a package-backed (installed) manifest must use a
  package-relative `path`: an absolute path in any platform's spelling,
  including Windows drive, UNC, drive-relative, and rooted forms, is rejected
  when the manifest is read, before any host file can be opened, so an
  installed manifest never resolves a file outside its package. Package
  resource reads, schema-source fetches and compiles, catalog fetches,
  bundles, and release indices resolve each member and reject any symbolic
  link on the final member or an intermediate directory that leaves the
  resolved package root before opening a host file; virtual traversables such
  as zip-imported packages reject a detectable symbolic link. Local file
  manifests and records built in code keep their absolute host paths.
- Executing a selected route never fetches a resource, even under an
  `ON_DEMAND` policy: missing verified bytes block the candidate with the
  explicit fetch remediation, and a caller provisions the selected closure
  deliberately with `Catalog.fetch`, `SchemaSource.fetch`, or an offline
  bundle import before running offline.
- Offline catalog resource resolution now reads a declared resource after
  resolving a relative reference against a remote base, and reads a location
  resolver candidate that names a catalog resource or declared URL through the
  same policy, including OASIS catalog mappings. Relative candidates resolve
  against the current location without re-entering the resolver, while origin
  and verification denials, archive-member binding, and undeclared offline
  failures keep their existing behavior.
- The XSLT conformance assertion harness now reports an adapter gap for
  zero-argument context-dependent functions such as `data()` and
  `generate-id()` when a result-variable assertion has no context item,
  while explicit-argument calls such as `data($result)` continue to evaluate.
- A conformance case-budget alarm raised while evaluating a result assertion
  now remains a harness timeout instead of being reported as an assertion
  failure.
- `fn:element-with-id()` no longer returns a document element whose own
  typed value is an ID: element-borne IDs select only their parent element,
  while `fn:id()`, ID-valued attributes, and parent elements of ID-bearing
  children keep their results.
- `resolve-uri()` resolves root-relative and network-path references such as
  `/g` and `//g` against the active static base URI instead of returning them
  unresolved, while keeping explicit bases, empty sequences, and URI error
  codes unchanged.
- Cross-tree ordering for document- and element-rooted trees now uses one
  invocation-local tree identity, so tied trees cannot reorder with operand
  order and concurrent transformations do not share ordering state.
- A detached deep copy resolves an element's relative `xml:base` against the
  copy construction site, while copied elements without `xml:base` keep their
  source base URI.
- XSLT keys now apply backwards-compatible string comparison key-wide when any
  non-composite declaration has XSLT 1.0 behavior, compare `xs:untypedAtomic`
  key operands as strings, and resolve datatype-less built-in atomics
  consistently.
- Execution-time `xsl:import-schema` root and dependency reads, including
  local files and a resource policy's returned payloads, now charge each actual
  read once to the active `max_resource_bytes` budget. Top-level compilation,
  inline schema content, and compiled-artifact cache hits stay uncharged.
- XSLT source parsing now applies the processor's `xml_policy` and `xml_limits`
  snapshot to initial inputs and runtime `document()`/`xsl:source-document`
  resources, including typed and cached paths. Parser policy and structural
  rejections stay `ResourcePolicyError`, malformed XML keeps its existing
  mapping, validation codes are unchanged, and each source still charges
  `max_resource_bytes` once.
- Direct XPath calls to stylesheet functions now resume with their original XDM
  sequence when the call is in tail position, so map, array, node, atomic, and
  function-item results keep their values, order, and identity instead of
  failing as outside the scheduler bridge. Declared result coercion and
  non-tail operand conversion keep their existing behavior.

## [1.5.0] - 2026-12-04

### Added

- [Schema-driven JSON conversion](https://pyxsd.knorby.com/data-conversion.html):
  bidirectional `to_data()` / `to_json()` and `from_data()` / `from_json()`
  codecs for five formats, fidelity controls, Draft 2020-12 JSON Schema, and
  CLI `ToData` export.
- [Native RELAX NG 1.0](https://pyxsd.knorby.com/relax-ng.html): compile XML
  or compact-syntax grammars, validate and bind typed projections, inspect
  alternatives, and reuse queries, conversion, models, records, CLI, and MCP.
- [Schemaless XML and native JSON](https://pyxsd.knorby.com/schemaless-data.html):
  editable lexical XML trees, arbitrary-precision JSON numbers, XDM views,
  inference and type pins, and JSON-to-XML projection through explicit or
  JSON Schema/OpenAPI-guided mappings.
- [Python-native XSLT 1.0/2.0/3.0](https://pyxsd.knorby.com/xslt.html), including
  schema-aware XSLT 2.0/3.0 with XSD types and `xsl:import-schema`, source/target
  validation, packages, secondary results, and native JSON functions.
  Result APIs return bound XML, schemaless XML, or native JSON documents.
  Immutable compiled sheets support independent runs with resource and
  execution controls; CLI and clean-worker MCP previews share the processor.
  A generated capability matrix and per-profile conformance baselines record
  measured behavior.
- [ISO/IEC 19757-3:2025 Schematron](https://pyxsd.knorby.com/schematron.html):
  compile standalone schemas for XSLT query bindings, validate with phases and
  parameters, and inspect native reports, SVRL, or JSON through Python, CLI,
  and clean-worker MCP tools.
- Generated public API reference pages and a bundled `pyxsd-xslt` agent skill.

### Fixed

- Temporal XDM map keys distinguish timezone presence consistently for map
  construction, dynamic lookup, `map:put`, and `map:remove`, including values
  supplied by elementpath with a UTC timezone.
- Repeated XPath parsing, regex translation and matching, integer arithmetic,
  XDM adaptation, and `xsl:number` sibling counting avoid redundant work while
  keeping dynamic callback and closure state evaluation-local.
- A `key()` name resolves against the namespaces in scope at the expression
  rather than the package-wide ones, so a prefix that an inner element
  redeclares selects the key that scope names.
- CLI `ToData` exports schema-directed RELAX NG formats with the current
  document's codec, preserving typed values and fidelity checks.

## [1.4.0] - 2026-11-08

### Added

- `ParseModes.LAX_NAMESPACED` combines lax value retention with namespace-aware
  matching. `ParseModes.STRICT` and `ParseModes.LAX` remain available as the
  explicit legacy local-name presets.
- A bundled `pyxsd-cli` agent skill covers validation, exit statuses, stream
  and output control, trusted transforms, and schema-only stub emission without
  the MCP extra. Export it with
  `python -m pyxsd.skills export pyxsd-cli DEST`.
- An xsdata comparison page distinguishes pyxsd's runtime schema binding from
  generated dataclass workflows, with provenance for the reported W3C results.

### Changed

- **Behavior change:** namespace-aware binding is now the default.
  `BindingPolicy()`, `Schema.compile()`, module-level `pyxsd.parse()`, CLI
  `--namespaces`, and hinted MCP validation use strict namespace handling.
  The API signatures are unchanged, but documents that only matched by local
  name now fail namespace-aware validation unless the caller opts into legacy
  behavior. Use `mode=ParseModes.STRICT`, `mode=ParseModes.LAX`,
  `BindingPolicy(namespaces="legacy")`, CLI `--namespaces legacy`, or MCP
  compile options with `namespaces="legacy"` for the previous behavior.

## [1.3.1] - 2026-11-07

### Added

- MCP resource limits are disabled by default: file sizes, XML depth/elements,
  corpora, IPC/result sizes, paging, cache, worker count/queue, and operation
  deadlines no longer cap local work unless enabled. `--resource-limits
  enabled` (or `PYXSD_MCP_RESOURCE_LIMITS=enabled`) restores the numeric
  defaults, and repeatable `--limit FIELD=VALUE` or
  `PYXSD_MCP_<UPPERCASE_FIELD>` tunes individual limits. Overrides while
  limits are disabled are startup errors. Former hardcoded caps for projection
  search, path lengths, transform source, and I/O buffers are now governed by
  the same toggle.
- The `pyxsd[mcp-all]` extra installs the complete MCP integration set — server
  dependencies plus Pydantic and PyArrow — while `pyxsd[mcp]` remains the
  minimal server install and the Registry launcher default.
- `PYXSD_MCP_EXECUTION_BACKEND` configures the MCP transform backend for
  scripted launches. An explicit `--execution-backend` value wins, then the
  environment variable, then the unchanged `disabled` default; invalid values
  abort startup.
- `pyxsd_inspect_schema` supports `view="diagnostics"`, returning the schema
  report plus a measured strict-namespace probe for prefixed unresolved
  substitution heads. A recommendation is emitted only when strict namespaces
  remove such a head, reduce total errors, and introduce no new issue code.
- `unsupported_projection` faults from model and Arrow tools can include
  bounded `projection_candidates` verified by the same backend, with
  `searched_declarations` and `search_truncated` describing the search.
- `pyxsd_compare_schemas` accepts `corpus_glob` as an alternative to an explicit
  corpus. Selection is deterministic, uses the active input set (uploads first,
  then `--source-root`), excludes state, never follows links, and reports
  `corpus_selection` metadata.

### Changed

- MCP Arrow record export requires a healthy PyArrow installation but no longer
  requires the trusted-local execution group: export runs no supplied Python
  transform. `pyxsd_preview_transform` remains disabled unless execution is
  explicitly enabled.

## [1.3.0] - 2026-11-05

### Added

- Opt-in XML parser profiles: `XmlParserPolicy.protected()` forbids entity
  declarations and external references, `.strict()` also forbids DTDs, and
  `XmlLimits` adds byte, depth, and element budgets. Stdlib parsing remains the
  default for speed and compatibility, and no built-in profile fetches an
  external DTD or entity.
- Opt-in HTTPS schema loading with `RemoteResourcePolicy` and finite
  `RemoteLimits`: explicit root/origin rules, separately gated remote instance
  hints, strict parsing of downloaded resources, redirect and address
  revalidation, per-compilation budgets, and no persistent remote cache.
  Local/offline loading remains the default.
- Source-faithful MCP subtrees: `pyxsd_query_document` with
  `result="subtree"` returns exact base64 original bytes with `span`,
  `byte_length`, `source_faithful`, and per-result `source_unavailable` faults
  instead of regenerated XML.
- Structured, bounded validation reports with JSON-safe issue details, source
  occurrence locations, and `Document.locate()` lookups.
- Resource-policy hooks for schema and instance reads, including virtual
  source layouts and policy-enforced parser admission.
- Native schema introspection with dependency queries and filtered stub
  rendering.
- Optional `pyxsd[mcp]` integration with a local stdio MCP server: session-only
  input sets, schema exploration, XML diagnostics, bounded XPath queries, exact
  issue explanations, validation reports, schema comparison, trusted-local
  transform previews, Arrow record export, resources and prompts. Inputs are
  verified in private temporary captures; outputs live in one small local
  artifact store that survives restart and is deleted only on request. Includes
  clean worker processes, bounded JSON IPC, content-keyed schema caches, bounded
  cursors and bounded worker protocols. The server has no HTTP/OAuth transport,
  durable input revisions, quota ledger or publication/commit workflow.
  Execution remains disabled by default; trusted-local previews require
  explicit stdio opt-in.
- MCP Registry release metadata and OIDC publication, with a version-pinned
  uvx launcher through the new `pyxsd mcp` alias.
- `Extensions.for_namespace("")` and `Extensions.for_namespace(None)` select
  declarations that have no namespace, so a mixin can attach to a no-namespace
  schema's types.
- Bundled agent skills for development, MCP workflows, and XML diagnostics,
  exportable with `python -m pyxsd.skills export NAME DEST`.
- Real-data healthcare examples for CDA datatype inspection, CDA-to-FHIR
  conversion, and occurrence-specific diagnostic repair.
- Rendering examples for BPMN, CityGML, MusicXML, OpenDRIVE, and XRechnung,
  with family-owned pinned sources, local servers, and SVG, HTML, PDF, plot,
  and audio outputs. See the example family READMEs for requirements.
- Reproducible XSTS conformance reports with pinned corpus provenance,
  failure dispositions, and generated documentation.

### Changed

- The new resource-policy interface distinguishes instance-selected schemas
  with `purpose="schema-hint"`, allowing policies to deny hints independently
  of application-selected schemas. A compiled schema retains its policy;
  `RemoteResourcePolicy` applies strict parsing and `limits.response_bytes`
  to later instance reads, including local instances.
- MCP subtree results carry base64 original bytes rather than regenerated XML.
  Clients of unreleased development versions must decode `data` instead of
  reading the former `subtree` field. Neither MCP nor resource policies were
  available in 1.2.1.
- `defusedxml` joins `elementpath` as a base dependency (both pure Python).
  `defusedxml` is loaded only when an opt-in parser profile selects it, and it
  is no longer a separate `pyxsd[mcp]` requirement.
- Document serialization is deterministic for the same tree: repeated writes
  produce identical bytes, and the generated header no longer varies between
  runs.
- Content-model matching avoids unnecessary general matching for supported
  repeated-particle shapes; attribute-group targets are cached per reference
  site during compilation.
- Guides now lead with runnable workflows, explain schema resolution and
  parser security boundaries, and identify the documentation as following
  `develop` rather than a stable release channel.

### Fixed

- `XmlTreeWriter.writeHeaderInfo()` no longer emits a generated timestamp; the
  default is a no-op subclass hook for callers that want their own header
  (issue #48).
- Schema binding indexes are released after each parse, preventing per-parse
  state from accumulating.
- Mixin validation hooks that return `0`, `False`, or any other non-iterable
  now report one `extension-error` naming the unsupported type instead of
  being silently ignored; `None` and empty iterables still add no finding.
- Six namespace-aware QName corrections: attribute reference and attribute
  type selection, the `anyType` restriction base, NOTATION enumeration
  values, `final` derivation bases (including no-namespace references), and
  identity-constraint references now select or compare declarations by
  expanded name. Some previously accepted invalid schemas are now rejected,
  and some previously rejected valid schemas are now accepted.
- Legacy composition resolves Clark component references by recorded authored
  namespace, preventing valid chameleon group references from failing with
  `unknown-group`.
- Attribute declaration type checks resolve by URI, so rebound `xs`/`xsd`
  prefixes cannot incorrectly select built-ins; legacy runtime value typing is
  unchanged.
- Legacy substitution-group heads resolve using authored namespace identity,
  including imported and chameleon declarations.
- ENTITY/ENTITIES validation checks internal DTD declaration evidence when
  available and preserves that evidence during document revalidation. External
  DTDs are not fetched; caller-supplied trees and trusted policy parses without
  evidence remain lexical-only.
- Pattern validation follows the selected XSD version's regex grammar and
  corrects XML/XSD character-class behavior.
- Schema references require the directly imported namespace rather than
  accidentally accepting declarations visible only through transitive imports.
- MusicXML benchmarks use the pinned family cache and current download command.
- Source distributions include benchmark scripts and fixtures needed by their
  tests, and exclude the checkout-only XSTS corpus regardless of submodule state.

## [1.2.1] - 2026-10-20

### Added

- Python 3.15 support: 3.15 joins the tested range (3.11–3.15). Text-mode
  file I/O (CLI stub/transform output, transform-file loading, document and
  display writers) is now explicitly UTF-8 on every Python version, matching
  3.15's PEP 686 default — on Windows this changes decode behavior for
  transform files previously read in the locale encoding.
- Mapping results from transforms (including the 3.15 builtin `frozendict`)
  are written as JSON by the CLI and traversed by `pyxsd.tree.iter_tree`;
  previously only exact `dict` instances were recognized.

### Fixed

- Generated classes for declarations without a usable name no longer put a
  `None` key in the class namespace; Python 3.15 warns about non-string keys
  in a class `__dict__`. Such declarations bind under synthetic
  `_unnamed_element` / `_unnamed_attribute` keys (numbered on collision),
  marked as intentional so they log at debug rather than warning.

## [1.2.0] - 2026-10-18

### Added

- Mixin extensions attach your own classes to the classes a schema
  generates. An `Extensions` registry
  (`Schema.compile(..., extensions=ext)`) selects mixins by type name (a
  plain local name or a Clark name), namespace, kind (optionally
  `derived_from` an XSD base), instance path, or an arbitrary predicate,
  each usable as a decorator or a direct call; a later registration
  outranks an earlier one and a mixin matched by several selectors folds
  in once. Path selectors reach anonymous inline types and resolve per
  compile against the composed declaration tree. Mixins sit between the
  generated class and the XSD derivation bases in the MRO, so their
  methods override inherited members while the generated descriptors keep
  working. A mixin may define `__pyxsd_validate__(self)`, whose findings
  join the instance report: a plain string becomes an
  `extension-validation` error, a `ValidationIssue` keeps its own
  severity and code, and a raising hook is isolated to one
  `extension-error`. Registries are standalone — read at compile time
  with no global state and no runtime class patching. See
  `docs/extensions.md`.
- `Schema.stub()` emits a truthful type-stub surface for the classes a
  compiled schema creates at runtime: the full `.pyi` document with the
  consumption preamble, class blocks that mirror the XSD derivation, and
  root-element aliases, or the agent-oriented compact description
  (`Schema.stub(compact=True)`) with short alias spellings and a legend.
  Annotations model valid parsed documents, and a construct a stub
  cannot type truthfully (a union-typed member, a recursive back edge, an
  unresolvable declaration) degrades to `Any` with a comment. Rendering
  reads the live class table, so regenerating after an overlay is loaded
  shows its members, and it never requires a valid report. Also available
  as `pyxsd.stubs.emit_stub(schema, *, compact=False)`.
- CLI `--emit-stubs [PATH]` compiles the schema alone (no XML input is
  read) and writes its type stub to `PATH`, or to stdout when `PATH` is
  omitted; `--stubs-compact` selects the compact form. Both compose with
  `--mode`, `--namespaces`, `--xsd-version`, and
  `-c/--overlayClassesFile`.
- Temporal conversion methods on the XSD date/time types:
  `Date.to_date()`, `DateTime.to_datetime()`, and `Time.to_time()`. An
  explicit timezone offset yields an aware value and an absent one a
  naive value, fractional seconds keep microsecond precision, XSD's
  end-of-day `24:00:00` rolls `DateTime` to the next midnight while
  `Time` raises `ValueError`, and years outside 1..9999 raise
  `ValueError`.
- A `strict` mode and native value conversions for the remaining value
  types, with an elementpath complement per family. `strict=True` makes
  the lossy conversions raise instead: `Date.to_date()` raises instead
  of dropping the timezone offset, `to_datetime()` / `to_time()` /
  `to_timedelta()` raise instead of truncating a non-zero
  sub-microsecond fraction, and `QName.to_expanded_name()` raises
  instead of returning the lexical form of an unresolved value or the
  bare local name of a prefixed value whose prefix the context did not
  bind;
  unrepresentable values (years outside 1..9999, `Time("24:00:00")`,
  duration year/month fragments) raise `ValueError` with or without
  `strict`. `to_gregorian()` converts every temporal and `g*` calendar
  type to its `elementpath.datatypes` counterpart, offset-preserving,
  covering years outside 1..9999 (XSD 1.1 lexical
  year `0000` maps to elementpath's `-1`, which numbers years with no
  year zero) and the recurring `g*` periods, which have no stdlib
  representation; the temporal ones truncate a sub-microsecond fraction
  by default and raise under `strict`. The elementpath types are not
  `datetime` subclasses
  and never a fallback inside the stdlib methods. Durations convert
  through `to_timedelta()` (year/month fragments always raise —
  calendar durations are never approximated as 30-day months; a value
  outside `datetime.timedelta`'s range raises `ValueError`), the
  exact signed `YearMonthDuration.to_months()`, and `to_xsd_value()`
  (elementpath holds both the months and the seconds properties) for
  the durations `to_timedelta()` refuses, rounding a sub-microsecond
  fraction by default and raising under `strict`;
  `HexBinary` / `Base64Binary.to_bytes()` decode exactly, and
  `AnyURI.to_parsed_uri()` best-effort parses the literal text, since
  XSD's lexical space admits characters meant to be URI-escaped.
  Facet introspection: `XsdDataType.patterns()` returns the effective
  `xs:pattern` facets as compiled `re.Pattern` objects — one AND-of-OR
  tuple per restriction step, the same objects validation applies,
  translated from the XSD 1.1 pattern dialect by elementpath —
  `XsdDataType.enumerations()` returns the effective enumeration values
  after intersection across restriction steps as instances of the
  restriction's base datatype, and `pyxsd.facets.compile_pattern()`
  translates and compiles one standalone XSD pattern (raising
  `ValueError` on an illegal one). See `docs/data-model.md` for the
  conversion reference.
- The package ships the PEP 561 `py.typed` marker, so a generated full
  stub's imports of pyxsd classes (`SchemaBase`, the
  `pyxsd.xsd_data_types` classes) are statically analyzable by mypy and
  IDEs.

### Changed

- Compile and bind performance on large real-world schemas: repeated
  substitution-group head/member lookups are memoized per compile (FHIR's
  `fhir-single.xsd` compiles in about half the time), `attributeGroup`
  references resolve through a per-compile index, two per-class bind-time
  scans (`_inheritable_attribute_names` and `_getElements`) are cached,
  and a repeated single-node particle's end set is computed
  arithmetically instead of by an O(n²) frontier walk. Each change is
  behavior-preserving: no validation outcome, report, or pinned count
  moves.
- The test suite gained a real-world conformance corpus and a W3C XML
  Schema Test Suite gate on every pull request. `tests/conformance/`
  compiles five published schemas (FHIR R5, HL7 CDA R2, ECMA-376
  WordprocessingML and SpreadsheetML, MusicXML 4.0), fetched on demand
  and cached, pins each one's class and report-error counts per error
  code, and runs a 30 s compile tripwire with a benchmark artifact; the
  XSTS suite now runs on every PR against its checked-in baseline with a
  configurable per-case timeout (`PYXSD_XSTS_TIMEOUT`). See
  `tests/conformance/` and `tests/xsts/README.md`.
- CI reports test coverage to Codecov from the unit-test matrix, the
  xmlschema oracle, and the optional-integration adapters, and the README
  carries a Codecov coverage badge.

### Fixed

- Real-world schema compilation no longer reports spurious errors. On the
  five published schemas now exercised by the conformance corpus, pyxsd
  reported 748 findings where the `xmlschema` oracle reports none; every
  one was a pyxsd gap. Closed: a circular `xs:include` is no longer
  skipped wholesale; the `xml:` namespace (for `xml:lang`, `xml:space`,
  and `xml:base`) is known without a `schemaLocation`; cross-namespace
  `element`, `attribute`, and `group` references resolve through imports;
  a local name shared across namespaces no longer conflates types; and
  case-distinct type names are kept apart. Value-constraint checks keep
  built-in types authoritative while validating `ref`-form attribute-use
  defaults by the writing document. Identity comparisons for
  content-model particles, wildcard admission, open-content wildcards,
  `xs:all` extension overlap, default attribute-group uses, and
  attribute-use expanded names now use authored namespaces. Namespace
  adoption threads through nested `xs:redefine`/`xs:override` bases and
  chameleon includes, colon-containing (Clark) reference locals rebind
  correctly, and legacy mode binds prefixed references and namespaced
  instance attributes by their denoted namespace. With the fixes, all
  five corpus schemas compile with zero findings.

## [1.1.1] - 2026-10-14

### Added

- Bound child nodes now carry an optional, parse-produced `_tail_` attribute:
  the character data that followed the child in the source, recorded for
  every bound child whose source had following text; the writer and dict
  export use it only under a parent whose content admits character data. It
  is not part of the `pyxsd.XMLNode` protocol, and transform-made or
  hand-built trees need no changes — a missing `_tail_` simply means no
  recorded following text.

### Fixed

- Mixed-content character data is preserved instead of lost. For mixed
  (`mixed="true"`), `xs:anyType`, and wildcard pass-through content, an
  element's leading text binds verbatim in `_value_` (no stripping or
  splitting) and the text following each child is recorded as that child's
  `_tail_`; previously the leading text was stripped/split and inter-element
  text was dropped entirely. A mixed element now serializes inline without
  writer-injected whitespace, so ordered text and significant whitespace
  survive parse/serialize/parse. Element-only and simple-content output is
  byte-for-byte unchanged.
- `Document.xpath()`, `find()`, and `findall()` project `_value_`/`_tail_`
  onto `text`/`tail`, so mixed character data is queryable in document
  order. Element-only content's recorded layout whitespace now appears in
  text-valued queries too, so the projection is document-faithful rather
  than source-XPath-exact.
- `Document.to_dict()`/`to_json()` export all recorded character data of a
  character-data-admitting element under `$`, in document order (the leading
  text followed by every child's `_tail_`). The dict shape cannot represent
  text/element interleaving, so `to_string()` and `xpath()` are the faithful
  mixed-content views.

## [1.1.0] - 2026-10-11

### Added

- `RecordProjection.write_dataset` exports sequential local XML inputs to a new
  manifested Parquet dataset with fixed schemas, source/row provenance, and
  raise/report policies. Failed sources contribute no rows, including late
  projection failures. Includes manifest-directed reading and consumer examples.
- Sequential `Schema.iter_parse` with explicit local `DocumentSource` inputs,
  independent `ParseOutcome` records, and raise/report error policies.
  Includes a dependency-free validation example and lifecycle tests.
- Independent `pyxsd[pydantic]` and `pyxsd[arrow]` extras, retaining Python
  3.11+ support and the existing base dependency set.
- Dynamic standalone Pydantic models, schema-shaped document/node snapshots,
  and JSON Schema for the supported projected-data contract.
- Explicit Arrow record schemas, nested tables, typed empty selections, and
  row-batched Parquet output with atomic local-path replacement.
- Named Arrow scalar columns using `FieldSource` to read a selected record,
  its ancestors or the document root, with schema-derived types and exact
  occurrence associations. Includes an Arrow-only purchase-order-line example.
- Runnable data-workflow examples: DuckDB and Polars analytics over Arrow
  projections (`examples/analytics/`), and a Pydantic purchase-order
  assessment with exact Decimal arithmetic (`examples/pydantic/assess_orders.py`),
  documented in `docs/data-workflows.md` with executable command coverage.

### Fixed

- Contextual Arrow columns reuse active ancestor guards instead of rescanning
  shared root/order child collections for every row and column. Guard state
  remains extraction-local; documents must stay unchanged during iteration.
- Primitive XML output uses XSD lexical forms for list values, tiny decimals,
  and nonfinite floats instead of invalid Python spellings: list values
  serialize space-joined rather than as Python list reprs, and tiny decimals
  use plain notation (for example `0.00000000001`, not `1E-11`).
- `RecordProjection.write_parquet` preserves nested Arrow list field names,
  matching dataset part and `_schema.parquet` output for the same projection.

## [1.0.0] - 2026-09-22

pyxsd 1.0.0 is a ground-up modernization of the 2006 0.1 release. The library
was ported from Python 2.3 to Python 3.11+, reorganized into a `src/` layout,
rewritten with modern Python idioms, extended to cover substantially more of
XSD 1.0, and placed under a comprehensive test and conformance suite. It also
carries a full validation-correctness pass, opt-in XML Namespaces support with
binding/parse modes, and three real-world examples validated against their
official schemas.

### Added

- The public object model: a compiled schema is a `pyxsd.Schema`
  (`Schema.compile(xsd, mode=..., namespace_schemas=..., overlay=...)`),
  and each `schema.parse(xml)` binds one instance document into a
  `pyxsd.Document` carrying the merged `ValidationReport`
  (`document.report`), `is_valid`, `require_valid()`, `transform(fn)`,
  `revalidate()`, `walk()`, `write(dest)`, and `to_string()`. One
  compiled schema can serve any number of documents. The one-call
  shortcuts `pyxsd.parse(xml, xsd=...)` and `pyxsd.compile(xsd)` resolve
  schema hints from the instance exactly like the CLI. The schema's own
  findings are available at `schema.report` before any instance is
  parsed.
- `pyxsd.ValidationError` (a `PyXSDError` subclass) raised by
  `Schema.require_valid()` and `Document.require_valid()`; its `report`
  attribute holds every issue that failed the check.
- Transforms are callables in the library: `document.transform(fn)`
  applies any callable taking the tree root; one returning a tree root
  comes back as a new `Document` against the same schema; any other return
  value, including `None`, is returned unchanged. A returned document shares
  the pre-transform report;
  `document.revalidate()` re-parses the serialized tree for a report
  that reflects its current shape. `document.walk()` yields every node
  pre-order. On the command line the `-t 'Name(args)'` /
  `-T file` call-string syntax is unchanged.
- Full XSD 1.0 built-in type lattice: all 45 built-in datatypes (derivation
  families, temporal types, binary types, list types) with lexical validation.
- Facet enforcement for user-defined simpleTypes: `enumeration`, `pattern`,
  `length`, `minLength`, `maxLength`, `minInclusive`, `minExclusive`,
  `maxInclusive`, `maxExclusive`, `totalDigits`, `fractionDigits`, and
  `whiteSpace`. Restriction chains follow the XSD merge rules (patterns
  conjunct, enumerations intersect, bounds tighten); list types count items
  for the length family; enumeration and bounds compare XSD values rather
  than spellings; `whiteSpace` is applied before other facets. Facet
  applicability, facet-value validity, and pattern syntax are reported as
  schema-compilation errors. `pattern` uses the XSD 1.1 dialect through the
  new `elementpath` dependency (minimal, pure-Python, no compiled
  extensions), and expands the XML 1.1 `\i`/`\c` name-character classes
  including astral characters.
- `BindingPolicy.facets` (`"strict"` by default, `"off"` restores
  parsing-only behavior for data-mapping users).
- Facet enforcement reaches values bound through `simpleContent` complex
  types (inline and direct restrictions, and extensions), applies element
  `default`/`fixed` there, and fixes the crash when a `simpleContent`
  extension's base is a primitive such as `xs:int`.
- Value-space comparison for temporal datatypes preserves fractional
  seconds, distinguishes zoned from unzoned spellings while treating
  different offsets of the same instant as equal, normalizes `24:00:00`,
  and accepts year `0000` (XSD 1.1). Enumeration, bounds, and fixed-value
  checks use the corrected values.
- `+INF` is accepted as a lexical form of `xs:float` and `xs:double`
  (XSD 1.1).
- Structural schema elements: `xs:all`, `xs:union` (including inline member
  types), `xs:group` with references (with cycle detection), attribute group
  references, and permissive `xs:any` / `xs:anyAttribute` pass-through.
- Instance semantics: `minOccurs`/`maxOccurs` enforcement, nillable elements
  with `xsi:nil`, `default`/`fixed` for elements and attributes (with forced
  values), prohibited attributes, `xsi:type` dispatch on elements and roots,
  `abstract` elements and types, `block` on substitution heads, and substitution
  groups.
- Schema composition: `xs:include` (including chameleon schemas), `xs:import`,
  and `xs:redefine` with cycle and namespace checks.
- Identity constraints: `xs:key`, `xs:unique`, and `xs:keyref` with an XPath
  subset (`child`, `@attr`, `./step`, `.//descendant` steps), applied as a
  post-parse validation pass.
- `ValidationReport` — errors and warnings collected as structured
  `ValidationIssue` records with stable issue codes instead of printed
  messages. Each document reports at `document.report` (the schema's
  own findings at `schema.report`); CLI users get the rendered report
  on stderr and `--strict`.
- `XMLNode` runtime-checkable Protocol describing the instance-tree shape
  (`_name_`, `_attribs_`, `_children_`, `_value_`).
- Element and attribute descriptors support `__set_name__`, class-level
  access, and working programmatic assignment.
- Over 1,000 tests, including a 93-case independently authored, suite-inspired
  conformance corpus with a standalone pass-rate reporter
  (`tests/report_conformance.py`), plus a cross-check against the
  independent `xmlschema` library.
- Full type annotations; mypy runs in CI.
- Sphinx documentation site (MyST + furo) with quickstart, CLI reference,
  architecture notes, transform authoring guide, binding/parse modes,
  migration guide, and API reference; published at
  <https://pyxsd.knorby.com/>.
- Runnable end-to-end demo in `examples/demo/` (CLI and library styles) and
  a working custom-transform example.
- Real-world examples (`examples/musicxml/`, `examples/gpx/`,
  `examples/docx/`) that validate genuine documents against their official
  published schemas, fetched on demand by a local `download_schemas.py` (not
  committed; the tests skip when absent). `musicxml` validates a public-domain
  Bach chorale against the MusicXML 4.0 schema (which imports the XML and XLink
  namespaces); `gpx` validates a real ride against the official GPX 1.1 schema,
  including Garmin extension data admitted by `xs:any processContents="lax"`;
  `docx` validates a realistic `word/document.xml` against the full ECMA-376
  `wml.xsd` and renders style-aware Markdown covering multilevel lists, tables,
  hyperlinks, breaks/tabs, run properties, and `xml:space="preserve"`. All
  three run in `ParseModes.NAMESPACED`; the earlier no-namespace `ParseModes.LAX`
  docx demo is kept under `examples/docx/lax/`.
- PyPI publishing via a tag-driven release workflow with OIDC trusted
  publishing.
- `pyxsd.derivation`: XSD type-derivation compatibility used by `xsi:type`
  dispatch, honoring element/type `block` (`#all`, `extension`, `restriction`).
- `unexpected-element` and `circular-attributeGroup` validation codes.
- `ValidationIssue.phase` (`"schema"` or `"instance"`) and
  `ValidationReport.for_phase()`, so schema-compilation diagnostics can no
  longer be confused with instance diagnostics.
- Manifest `expected_values` assertions in the conformance corpus (defaults
  and folds are checked by value, not just by a clean report).
- `tests/test_oracle.py` cross-check against the independent `xmlschema`
  library (dev dependency; a required CI job, env-gated locally by
  `PYXSD_RUN_ORACLE=1`).
- `ParseModes` presets (`STRICT`, `LAX`, `NAMESPACED`) and the
  `BindingPolicy` dataclass, plus `Schema.compile(..., mode=...)` and CLI
  `--mode strict|lax` / `--namespaces strict|legacy`. Modes change only what
  is bound into the tree; the validation report stays strict. See
  `docs/binding.md`.
- Opt-in XML Namespaces support (`BindingPolicy.namespaces`, default
  `legacy`): namespace capture during parsing, expanded-name component
  identity,   `elementFormDefault` / `attributeFormDefault`-aware instance
  matching, prefixed `type`/`ref`/`xsi:type` resolution, cross-namespace
  `xs:import` (including `Schema.compile(namespace_schemas=...)`),
  wildcard
  namespace lists and `processContents`, QName value-space identity, and
  namespace-aware output writers.
- Validation codes `unknown-namespace-prefix`, `wildcard-no-declaration`,
  and `import-unresolved` (namespaced mode).
- A `namespaces/` category in the conformance corpus (form defaults,
  cross-namespace type/ref, `xsi:type`, wildcards, QName identity), run in
  namespaced mode through both the gating suite and the `xmlschema` oracle.
- `Schema.compile` accepts `xsd_version` (`"1.0"` or `"1.1"`, default
  `"1.1"`), exposed as `Schema.xsd_version`; the CLI gains
  `--xsd-version {1.0,1.1}`. This is the declared version `vc:*`
  conditional-inclusion selectors test against, so a schema compiled as
  1.0 drops a declaration carrying `vc:minVersion="1.1"` (XSD 1.1 §4.2.2).
- XSD 1.0 mode reports XSD 1.1-only vocabulary with `xsd11-construct`
  issues: the `assert`/`assertion`/`alternative`/`openContent`/`override`
  elements, the 1.1-only attributes (`notNamespace`, `notQName`,
  `defaultAttributes`, `defaultAttributesApply`, `inheritable`,
  `xpathDefaultNamespace`), and references to 1.1 built-in types
  (`dateTimeStamp`, `dayTimeDuration`, `yearMonthDuration`,
  `anyAtomicType`, `precisionDecimal`).
- XSD 1.0 mode enforces three 1.0/1.1 semantic differences: the 1.0
  `xs:all` 0..1 child-occurrence cap (`all-rule`), the 1.0 requirement
  that a union declare at least one member type (`declaration-child`), and
  the 1.1-only prohibition on `use="prohibited"` with `fixed`.
- `Document.to_dict()` / `Document.to_json()` export the bound tree as
  plain Python data (attributes under `@`, text under `$`, repeated
  children as lists), with a lexical-text mode and an `always_list`
  option. The shipped `ToDict` transform exposes the codec to
  `Document.transform` and to the CLI, which renders a dict result as
  JSON.
- `Document.xpath()` evaluates an XPath expression over the bound tree
  and returns the original bound nodes (scalars pass through);
  `Document.find()`/`findall()` accept ElementTree's path subset. Both
  support caller-supplied namespace prefixes and resolve to the same
  bound objects the object model uses.

### Changed

- Requires Python 3.11+ (was Python 2.3).
- Project metadata lives in `pyproject.toml` (hatchling build, src layout);
  `setup.py` removed.
- Package code moved to `src/pyxsd/` with snake_case module names throughout
  (`pyXSD.py` → `pyxsd/schema.py` + `pyxsd/document.py`,
  `xsdDataTypes.py` → `xsd_data_types.py`,
  etc.).
- Classes are generated with `types.new_class()`, class wiring runs through
  `SchemaBase.__init_subclass__()`, and descriptors bind via `__set_name__`.
- CLI is flag-based (`pyxsd -i instance.xml -s schema.xsd`); transform calls
  require parentheses (`-t 'PrintData()'`) and are parsed with `ast` instead
  of `eval`; stdin is read directly (no temp file); output files are properly
  flushed and closed; `--strict` exits 1 when validation errors are present.
- The pipeline no longer writes files the caller did not ask for; `_No_Output_`
  semantics are consistent, and `stdout` output works.
- The built-in type classes report their names in true XSD spelling
  (`base64Binary`, not `Base64Binary`) and register in a lookup table generated
  from the classes themselves.
- Instances honor XSD value semantics more faithfully: empty simple content
  reads as an empty string (not the literal string `'True'`), text is
  whitespace-collapsed per token-derived datatypes, and the document order of
  children is preserved.
- Compose include/redefine cycles are deduplicated and reported as a
  `compose-cycle` warning rather than a fatal error.
- The conformance runner validates the schema and instance phases
  independently, so an instance error can no longer mask a schema error.
- The `xsi_type` fixture and `xsi:type` corpus cases now use a genuinely
  derived type (the previous schemas were not valid XSD).
- The conformance corpus is described as independently authored, suite-inspired
  regression cases rather than copied W3C/NIST cases.
- The corpus now carries an optional `mode` field, and the `xmlschema`
  oracle runs every case under its declared binding policy so namespace,
  wildcard, and QName behavior is cross-checked rather than skipped.
- The crystallography transforms from 0.1 moved from `examples/transforms/`
  to `examples/legacy/` (their schemas and data are no longer distributed).
- GitHub Actions are pinned to the latest majors and the Pages deploy steps
  run only on the default branch, so pull requests build docs without
  requiring Pages.
- Element assignment now coerces a plain Python value through the declared
  datatype (as attribute assignment already did) and reports a bad lexical
  value instead of raising `TypeError`; a datatype instance of the wrong
  type or an arbitrary object still raises. This unifies the mutation
  policy across elements and attributes.
- The W3C XML Schema Test Suite harness gained `--enforce` (exit `2` on a
  baseline regression or a newly observed failure) and a dispatch-only
  GitHub Actions workflow that caches the corpus and gates both the XSD 1.1
  and XSD 1.0 profiles against their checked-in baselines.

### Removed

- The monolithic `PyXSD` pipeline class (and the `pyxsd.parser` module
  behind it), which parsed, validated, wrote, and transformed inside one
  constructor. Its roles are split across `Schema.compile`,
  `Schema.parse`, and the returned `Document`; see the migration guide
  for the call-by-call mapping. Breaking change.
- The `SendTreeToPyXSD` transform, which wrote the tree to a temporary
  file and re-fed it through the pipeline;
  `Document.revalidate()` does the same job in one call with no
  temporary files. Breaking change.
- The eight crystallography transforms (atom, vector, bravais lattice, cell
  sizer, coordinate viewer, format for visit, sphere cutter) moved out of the
  package to `examples/legacy/`; they are no longer installed with the
  library. Breaking change — see the migration guide.
- epydoc-based `doc/` tree and dead pyxsd.org links replaced by the Sphinx
  documentation site.

### Fixed

- Schema parsing could not even import on Python 3 (2015 formatting-tool
  syntax error in `schemaBase.py`).
- Generated classes double-registered inline complexType children, producing
  spurious "Order Error" reports.
- Element/attribute descriptor assignment silently discarded the assigned
  value; it now stores and returns it correctly.
- Transform instances were appended via `collection.append[instance]`
  (subscript instead of call) and transform output was written to the *input*
  file name (data loss).
- `xmlFileOutput=True` crashed; boolean output now uses the default file name.
- Transform calls with `**kwargs` expansion produced garbage arguments and now
  are rejected with a clear syntax error.
- Schema hints (`xsi:noNamespaceSchemaLocation`) resolved relative to the
  current directory instead of the data file's directory.
- Written documents with `xsi:` attributes lost the `xmlns:xsi` declaration;
  the writer now injects it so output reparses.
- Primitive-typed root elements crashed; they now parse, validate, and honor
  `xsi:nil`.
- Built-in datatypes: XSD whitespace handling (replace/collapse, XML
  whitespace only), IEEE binary32 semantics for `xs:float`, bounded timezones,
  `24:00:00`, year `0000`/leading zeros, ASCII-only digits, base64 pad-bit
  validation, list types requiring at least one item, explicit XML
  NameStartChar/NameChar ranges, `anyURI` permitting spaces, and value-space
  equality for `fixed` (hex case, list whitespace, equivalent timezones).
- Content models: a compiled particle tree now matches sequences, choices,
  `all`, nested compositors, repeated groups, and substitutions with complete
  consumption; unmatched and trailing children are reported instead of silently
  dropped, and complex-content restrictions no longer retain removed particles.
- Elements whose declared type is a derived simple type are constructed as
  values instead of crashing; primitive-typed roots share the child path's
  empty/default/fixed/value validation and `xsi:nil` rules.
- Identity constraints: tables are scoped to each element occurrence, fields
  compare XSD typed values (not lexical strings), multi-node fields and nilled
  fields are handled, and constraints on primitive declarations are walked.
- Composition: each parser owns its component table (no cross-parser leakage;
  an element and a type may share a name); element `ref`s inside groups resolve;
  nested `attributeGroup` references merge; group/attributeGroup single-level
  `redefine` rebinds inner references; namespace-only `xs:import` is allowed;
  legal include cycles are deduplicated.
- `xsi:type` overrides must be validly derived from the declared type and are
  rejected when blocked; substitution-group members use their own declaration's
  `nillable`/`default`/`fixed`/identity constraints rather than the head's.
- `final` is treated as a whitespace-separated token list.
- `xs:attribute ref="..."` resolves across namespaces, including global
  attributes declared in imported schemas; an unresolved reference reports
  `unknown-attributeRef` and an unresolved type base reports `unknown-type`
  instead of crashing during class construction.
- Unprefixed QName *values* (`type`, `base`, `ref`, `substitutionGroup`) use
  the in-scope default namespace, as XSD requires (previously real OOXML
  types such as `base="CT_Markup"` failed to resolve).
- `xml:space="preserve"` text keeps its significant leading/trailing and
  repeated whitespace; string/simple-content values are no longer stripped.
- Content-model matching is memoized, so large real-world schemas such as
  WordprocessingML no longer backtrack exponentially.
- Class generation iterates the parser-owned component table, so types that
  share a local name across imported namespaces (for example `CT_Color`) no
  longer shadow each other; type lookup resolves the QName before falling
  back to the local name.
- A `ref` site resolves through its target declaration for instance matching,
  so replacement attributes such as `r:id` and `xml:space` bind in the
  referring element's namespace.
- Numerous other latent bugs found by the test suite and conformance corpus
  (see the migration guide for the complete narrative).
- Assignment to an element or attribute descriptor now writes the value's
  lexical form through to the serialized tree, so `doc.root.attr = value`
  survives `to_string()`/`write()`/`revalidate()` (previously it was
  validated but silently dropped from the output).

## [0.1] - 2006-09-11

Initial release: Python 2.3 prototype developed at Oak Ridge National
Laboratory for crystallography XML tooling. See `docs/history/` for origins.
