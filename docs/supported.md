# Supported features

pyxsd is an XSD 1.1 processor with an optional XSD 1.0 mode
(`Schema.compile(xsd, xsd_version="1.0")` / `--xsd-version 1.0`; see
{doc}`binding` and the version section below). It also includes a native
RELAX NG 1.0 processor through `pyxsd.relaxng`; {doc}`relax-ng` is its
capability reference. A standalone native ISO/IEC 19757-3:2025 Schematron processor for the XSLT
1.0/2.0/3.0 query-binding profiles is available through `pyxsd.schematron`;
{doc}`schematron` is its capability reference. An experimental, non-streaming
XSLT 1.0/2.0/3.0 processor is available through `pyxsd.xslt`; {doc}`xslt` is its
capability reference and measured matrix. This page summarizes XSD coverage,
the RELAX NG profile boundaries, the Schematron scope, and the XSLT evidence
boundary, and what is deliberately not supported.

The W3C XML Schema Test Suite (XSTS) measures agreement on catalogued schema
and instance validity verdicts, not complete feature coverage or certification.

## RELAX NG

The native RELAX NG 1.0 processor reads XML and compact syntax with one
shared compiler. It supports grammar composition, recursive references, name
classes, choice/group/interleave, occurrence particles, mixed content, lists,
and `data`/`except` with the built-in and XSD datatype libraries. It provides
typed projections and generic fallbacks, scalar alternatives, correlated list
interpretations, opt-in pattern capture, all five data formats, Draft 2020-12
JSON Schema, stubs, introspection, Pydantic models, Arrow records and datasets,
structural comparison, and the schema-neutral CLI/MCP workflows. {doc}`relax-ng`
documents those capabilities and their exact differences from XSD.

The core RELAX NG profile deliberately excludes RELAX NG DTD Compatibility and
comprehensive direct DTD coverage, NVDL compound documents, schema-aware
XSLT/XPath typing, RELAX NG-to-XSD translation, fabricated XSD global
declarations, and XSD `xsi:type`, `xsi:nil`, substitution-group,
identity-constraint, or default semantics.

## Schematron

`pyxsd.schematron` is a native processor for standalone ISO/IEC
19757-3:2025 Schematron schemas using the XSLT 1.0, 2.0, and 3.0
query-binding profiles. {doc}`schematron` documents the public API, report
model, serializers, phases, resources, limits, and concurrency rules. Its
[2025 support matrix](schematron.md#2025-support-matrix) is
executed: every normal-report supported row runs a schema, document, native
report, SVRL, and JSON case, the explicit-error row exercises both
grammar-valid error forms, and every rejected row names an exact typed compile
error. The registry is `tests/schematron/dispositions-2025.toml`.

```{list-table}
:header-rows: 1

* - Capability
  - Status
  - Detail
* - Compile and validate
  - supported
  - Path, bytes, or stream schema sources; `sch:include`, internal and external `sch:extends`, `sch:library` sources, abstract patterns and groups with required/default `sch:param` values, `sch:rules` containers, phases, variables, diagnostics, properties, `pattern/@documents`, and `sch:param` schema parameters. Imported library/extends titles and prose never replace the schema's own identity; fragment includes keep their source language; a schema and its imports carry at most one diagnostics and one properties section; unused abstract definitions still receive structural validation, ID checks, and compilation of rule contexts, subjects, visit-each, let values, check tests/subjects, pattern documents, and message parts; their `sch:let/@as` sequence types, abstract `sch:param/@value` fragments, and dynamic metadata AVTs are not validated until used.
* - XSLT query profiles
  - `xslt` (default), `xslt2`, `xslt3`
  - Select XSLT/XPath 1.0, 2.0, and 3.0/3.1 profiles. `xpath`, `xpath2`, `xpath3`, `xquery`, `xquery3`, `xquery30`, `xquery31`, `stx`, and `exslt` are recognized and rejected. Unknown names, including QT4-era names, are rejected as unknown. No XQuery and no XPath-only or schema-aware XPath binding.
* - 2025 constructs
  - supported
  - Typed `sch:let/@as` (xslt2/xslt3), schema-level `sch:param` defaults with `validate(..., parameters=...)` overrides and typed conversion, separate `validate(..., stylesheet_parameters=...)` values for top-level `xsl:param` declarations, dynamic check/rule/pattern/group/diagnostic/property metadata, `xslt3` text value templates, independent `sch:group` rule sets, `sch:rule/@visit-each` with an item-count bound and bounded preview, dynamic `sch:phase/@when` with `#ANY`, partial `sch:phase/@from`, and top-level/internal library composition. A standalone `sch:library` validation root is rejected; a library as an include/extends source is supported.
* - Inputs
  - raw, XDM, captured document
  - Raw paths, bytes, and streams; XDM documents and subtrees unchanged; a common `Document` through its coherent `to_xdm()` tree only when captured with `capture_xdm=True`.
* - Reports
  - native, 2025 SVRL, JSON, generic
  - `SchematronReport` with `failed_assert` and `successful_report` outcomes; ISO 2025 SVRL and deterministic JSON contain no generator or library marker; generic issues use `schematron-failed-assert` and `schematron-successful-report`.
* - Validity
  - assertion-based
  - A successful report never invalidates an instance. Compilation, dynamic, resource, and limit failures raise typed errors and return no verdict.
* - Explicit errors
  - root-level SVRL
  - `schematron_error_to_svrl` serializes one caught native error as a grammar-valid root-level `svrl:error`; normal validation still raises and errors never become reports.
* - Resources
  - local-only by default
  - Compilation and validation accept independent `resource_policy` values. A compile policy is never reused for validation, and a remote read needs an explicit remote-capable policy such as `RemoteResourcePolicy`.
* - Limits
  - compile and validation budgets
  - `SchematronCompileLimits` bounds resources, expanded elements, and expressions; `SchematronValidationLimits` bounds retained outcomes, one sequence-valued expression (`max_sequence_items`), and shared execution work. `max_steps` cannot interrupt one XPath dispatch, so `max_sequence_items` is the sequence-size bound. Exhaustion raises and never returns a partial report.
* - Concurrency
  - distinct documents
  - One immutable compiled schema opens a fresh expression session, variables, key indexes, document registry, parameters, and budget for every validation.
* - Embedded Schematron
  - unsupported
  - XSD `appinfo` and RELAX NG annotation adapters are not part of this standalone core.
* - CLI and MCP
  - dedicated
  - The `pyxsd schematron` command emits SVRL or native JSON. `pyxsd_schematron_validate` and `pyxsd_schematron_validate_documents` run captured clean-worker validations; Schematron is not a `SchemaRef` format. See {doc}`schematron` and {doc}`mcp`.
* - Certification
  - not claimed
  - The executed matrix and the separate pinned SchXslt regression corpus establish implemented behavior, not ISO/IEC 19757-3:2025 certification.
```

```{include} generated/xsts-headline.md
:start-after: <!-- generated by: uv run python tests/report_xsts_docs.py -->
```

{doc}`xsts` identifies the pinned corpus, reviewed baselines, provenance,
non-verdict outcomes, and residual failures behind this headline. A separate
manifest-driven regression corpus backs the integration paths
(`uv run python tests/report_conformance.py` for its live report).

Parser profiles, structural limits, remote schema rules, and the untrusted-input
boundary are covered in {doc}`xml-security`. The defaults remain stdlib parsing
and local-only loading.

## XSLT

`pyxsd.xslt` runs ordinary, simplified, and package stylesheets under three
processor identities: XSLT 3.0 with XPath 3.1 (default), native XSLT 2.0 with
XPath 2.0, and native XSLT 1.0 with XPath 1.0. It is experimental and
non-streaming. Compile once, run independent transformations from the immutable
compiled sheet, validate optional XSD or RELAX NG sources and targets, and
inspect principal and secondary results without implicit I/O.

{doc}`xslt` publishes the generated matrix and its method. The measured profiles
are `xslt30`, `xslt20`, and `xslt10`. Selected-case rows are `supported`,
`partial`, or `unsupported` according to their measured evidence. Streaming and
streaming fallback are `optional-not-claimed`: neither is part of the declared
profile and neither is measured. The XSLT 1.0 row is `partial` because the
declared `xslt10` profile excludes an XSLT 2.0 instruction selected by the
catalog; that is a declared profile non-goal, not a measured XSLT 1.0 defect.
The matrix is a bounded evidence probe, not full-conformance certification, and
it does not promise identical outcomes on another interpreter or machine.

Python extensions are library-only and are not exposed through MCP. The
dedicated CLI command is `pyxsd xslt`; MCP previews use
`pyxsd_preview_transform` with `XsltTransformSpec` in a clean worker, while
Python and pipeline recipes remain trusted-local. See {doc}`cli`, {doc}`mcp`,
and {doc}`xml-security`.

## Built-in type lattice

All 45 XSD 1.0 built-in datatypes are implemented with lexical
validation in `__new__` (`pyxsd.xsd_data_types`): the full string family
(string, normalizedString, token, Name, NCName, NMTOKEN, language, ID,
IDREF, ENTITY, anyURI, QName, NOTATION), all integer variants with correct
ranges, decimal, float/double (including `INF`/`-INF`/`NaN`), the date/time family
(date, dateTime, time, duration, gYear, gYearMonth, gMonth, gMonthDay,
gDay), base64Binary, hexBinary, anySimpleType/anyType, and the list types
NMTOKENS/IDREFS/ENTITIES.

Document parsing additionally checks `ENTITY`/`ENTITIES` against unparsed
entity declarations when complete evidence is available. Direct datatype
construction alone checks lexical form; see {doc}`validation` for the
declaration-dependent checks and input limitations.

## Structural schema elements

- `xs:sequence`, `xs:choice`, `xs:all` content models with order and
  occurrence checking
- `xs:group` definitions and references (nested, with cycle detection);
  a reference's `minOccurs`/`maxOccurs` stays with that reference and
  never affects other uses of the shared group
- `xs:attributeGroup` definitions and references
- `xs:any` / `xs:anyAttribute` wildcards with namespace lists
  (`##any`, `##other`, `##local`, `##targetNamespace`, explicit URIs) and
  `processContents` (`strict` / `lax` / `skip`), enforced in namespaced
  mode; wildcard particles take part in sequence order and occurrence
  matching, and each matched child is bound through the particle that
  admitted it — position decides, not the child's name (including
  wildcards contributed by a group)
- repeated declarations and inherited extension declarations validate
  each occurrence through the particle that consumed it, so `fixed` and
  type constraints stay with the declaration they were written on
- element and attribute declarations sharing a name: both are kept — the
  attribute keeps the natural accessor and the element is exposed under
  a collision-safe alias (`<name>_element`, with a numeric suffix when
  that is taken)
- XML Namespaces in namespaced mode: `targetNamespace`,
  `elementFormDefault` / `attributeFormDefault` (including the source
  schema's defaults for imported components and explicit `form`
  overrides), prefixed type/`ref` QNames, cross-namespace `xs:import`,
  and QName value identity
- `xs:list` with named or inline item types and per-item facet validation;
  item types may be atomic or unions without list members
- `xs:union` with declared or inline anonymous members, including nested
  unions and list members
- `xs:notation` declarations and `xs:NOTATION` restrictions with
  enumeration validation
- element references (`ref`) and substitution groups
- complex content `xs:extension` / `xs:restriction` derivation with `final`
  enforcement

## Instance semantics

- `minOccurs`/`maxOccurs` enforcement (including `unbounded`)
- `xsi:nil` on nillable elements: a nilled element must be completely
  empty (whitespace-only text and child elements are reported), may not
  carry a `fixed` value, still has its attributes validated, and is
  preserved as nil in output
- `default` and `fixed` for attributes and simple-content elements
- `xsi:type` dynamic dispatch on child elements and the document root
- `abstract` elements and types; `block`/`prohibited` restrictions
- root dispatch: both complex-typed and primitive-typed document roots
- expanded-name matching of elements and attributes against form defaults
  (namespaced mode)

## Composition and identity

- `xs:include` (chameleon schemas supported), `xs:import` (cross-namespace
  components in namespaced mode, including imports without a
  `schemaLocation` when the namespace is supplied), and `xs:redefine`,
  including chained redefinitions
- direct authored-import checks for cross-namespace XSD component references
  (`import-required`): transitive imports and synthetic imports from caller
  mappings or instance hints do not satisfy the referencing document's duty
  to import. A reference that resolves to no namespace is allowed regardless
  of authored imports, matching lenient bare-name lookup, so no-namespace
  enforcement is incomplete. This audit does not replace global component
  lookup or fix the remaining duplicate-global, import-target, and
  redefine/binding gaps listed in {doc}`validation`.
- `xs:key`, `xs:unique`, `xs:keyref` with the XSD identity-constraint XPath
  subset: namespace-qualified child and attribute steps, `.//` descendants,
  wildcards, `.`, union paths, and `xpathDefaultNamespace`

## Validation reporting

Non-fatal, code-tagged issue reporting via `Schema.report` and
`Document.report` (see {doc}`validation`), plus `--strict` CI-friendly
exit codes, `require_valid()`, and the `ValidationReport` API for
library users. `Schema.compile(..., mode=...)` / `--mode`
selects how invalid or unrecognized content is **bound** (strict vs. lax)
without changing what is **reported** — see {doc}`binding`. The same policy
carries a `namespaces` field. `ParseModes.NAMESPACED` and CLI
`--namespaces strict` are the defaults; pass `ParseModes.STRICT`,
`ParseModes.LAX`, or `--namespaces legacy` for explicit legacy local-name
matching.

## Extending and typing generated classes

- **Mixin extensions** attach user classes to the schema's generated
  types at compile time (`Schema.compile(..., extensions=...)`), selected
  by type name, namespace, kind, instance path, or predicate, with an
  optional `__pyxsd_validate__` hook whose findings join the instance
  report (see {doc}`extensions`). There is no post-compile class patching
  and no builtin-type extension.
- **Type-stub emission** (`Schema.stub()` / `pyxsd --emit-stubs`) renders
  a `.pyi` typing surface, or a compact agent-oriented view, for the
  classes a compiled schema creates at runtime; a construct that cannot be
  typed precisely uses `Any` (see {doc}`stubs`).
- **Native value conversions and facet introspection** on the XSD value
  types — temporal (`to_date` / `to_datetime` / `to_time`, `to_gregorian`),
  duration, binary, QName, and URI conversions, plus
  `XsdDataType.patterns()` / `enumerations()` — see {doc}`data-model`.

## XSD versions (1.0 and 1.1)

The processor defaults to XSD 1.1 and accepts an explicit version:
`Schema.compile(xsd, xsd_version="1.0")`, or `--xsd-version 1.0` on the
CLI. Version selection applies the conditional-inclusion rules
(`vc:minVersion` / `vc:maxVersion` / `vc:typeAvailable` and friends) at
the declared version, and in 1.0 mode it reports XSD 1.1-only vocabulary
(`assert`, `assertion`, `alternative`, `openContent`, `override`,
`notNamespace`, `notQName`, `defaultAttributes`, `inheritable`,
`xpathDefaultNamespace`, `dateTimeStamp`, `dayTimeDuration`,
`yearMonthDuration`, `anyAtomicType`) as the schema error
`xsd11-construct`. Version-specific checks also cover
the 1.0 `xs:all` 0..1 child-occurrence cap (`all-rule`), the 1.0
requirement that a union declare at least one member type
(`declaration-child`), the 1.1 prohibition on `use="prohibited"`
together with `fixed`, and the pattern-facet regex grammar. Schema
compilation passes the selected processor version to regex translation;
for example, `[^a-d-b-c]` is rejected in 1.0 mode but accepted in 1.1 mode.
An illegal pattern is a schema-phase `facet` error. Direct
`pyxsd.facets.compile_pattern()` calls default to the XSD 1.1 grammar.

Some XSD 1.0 differences remain unswitched because they live in shared
machinery (the built-in datatype constructors) or need case-specific
identity-constraint and name-resolution work rather than a clean version
switch:

- year `0000` and the `+INF` spelling are permitted in 1.1, not 1.0,
  but the shared, version-agnostic datatype constructors still accept them
  in 1.0 mode;
- keyref cardinality under 1.0;
- several 1.0 name-resolution edge cases in cross-namespace references.

These remain raw XSD 1.0 test-suite failures, including version-specific
implementation gaps. See [Interpreting residual failures](xsts.md#interpreting-residual-failures)
for expectation relationships and reviewed dispositions, and
{doc}`xsd-validation` for the distinction between XML and XSD versions.

## Known gaps

```{list-table}
:header-rows: 1

* - Feature
  - Construct
  - Status
  - Note
* - Namespace-aware schemas
  - `targetNamespace`, `elementFormDefault=qualified`
  - partial
  - Namespaced mode is the default (`ParseModes.NAMESPACED` / `--namespaces strict`); explicit legacy modes keep local-name matching.
* - Wildcard namespace filtering
  - `processContents`, namespace lists
  - partial
  - Enforced in namespaced mode (including `wildcard-no-declaration` under `strict`); explicit legacy modes pass undeclared content through permissively.
* - General XPath in identity constraints
  - Expressions outside the XSD selector/field subset
  - unsupported
  - The XSD subset is supported. Predicates, absolute paths, additional axes, and function calls are reported and skipped.
* - Mixed content
  - `mixed="true"`
  - partial
  - Character data is preserved verbatim in the bound tree — leading text in `_value_`, text after each child in that child's `_tail_` — and mixed elements serialize inline, so ordered text and significant whitespace round-trip. Declared children and occurrence limits are still validated; mixed content is not permission for arbitrary elements. Structured exports are narrower: dict export concatenates all recorded character data under `$` because it cannot represent text/element interleaving, and the Arrow/Pydantic integration projections reject mixed content.
* - Remote schema hints
  - URL `schemaLocation`
  - partial
  - The default loader is local-only. Opt-in `RemoteResourcePolicy` permits budgeted HTTPS schema loading with explicit origin and hint authorization, but no remote instance loading or persistent cache. See {doc}`xml-security` for the authorization rules.
* - Unique particle attribution
  - UPA checking with XSD 1.1 wildcard exclusions
  - partial
  - Effective content models are checked, including inherited models and substitution groups. Wildcards carrying `notQName` or `notNamespace` exclusions are skipped.
* - DTD entities
  - `ENTITY` / `ENTITIES` values
  - partial
  - Unparsed entity names are checked when declaration evidence is complete; unavailable external declarations and some input paths limit checks to lexical form. Revalidation retains the original evidence. See [DTD-dependent values](validation.md#dtd-dependent-entity-and-entities-values) for the full rules; this is not DTD validation.
* - XML 1.1 documents
  - `<?xml version="1.1"?>`
  - unsupported
  - The stdlib expat parser behind `ElementTree` stops at XML 1.0 syntax (XML 1.1 name characters and end-of-line rules are not handled).
* - Concurrent parses per schema
  - parsing in parallel from one `Schema`
  - unsupported
  - A compiled `Schema` keeps per-parse parent/type indexes on its shared host. Parse one document at a time per schema instance; compile a separate `Schema` (or serialize calls) to parallelize.
```

A machine-readable gap inventory in `tests/conformance/unsupported.toml`
also feeds the conformance report.

```{note}
**Free-threaded builds.** pyxsd is pure Python and runs on free-threaded
Python (the `3.15t` / `3.14t` builds) without changes. The
concurrent-parses-per-schema rule above is a hard requirement there:
the GIL hid many violations on regular builds, while a free-threaded build
runs them for real. Concurrent compiles and concurrent parses on *separate*
`Schema` objects remain supported. Compiled extras (`pydantic`, `pyarrow`)
may re-enable the GIL when imported if their wheels do not yet support
free-threading; that is a performance note, not a failure.
```
