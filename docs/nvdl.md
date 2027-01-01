(strict-nvdl)=

# Strict NVDL validation for compound documents

```{eval-rst}
.. meta::
   :description: Compile strict ISO/IEC 19757-4 NVDL scripts once, dispatch each document into section candidates, and validate candidates with XSD, DTD, RELAX NG, Schematron, predefined, or nested NVDL schemas while keeping the original document authoritative.
```

## What coordinated NVDL validation enables

An NVDL script routes parts of one compound document to the schema language
each part was authored for. Elements and attributes are sectioned, modes
choose actions per section, and each `validate` action becomes a temporary
candidate that one adapter checks. All required duties run: several actions
on one section are all validated, never alternatives. The original
`PipelineDocument` stays authoritative — candidates are temporary documents
derived from it, and a finished run returns the original document unchanged
as `original_document` (strict NVDL adds no transform and keeps `final_document`
identical; opt-in post-actions publish candidate-local named results without
replacing either document).

Compile a script once with {func}`pyxsd.nvdl.compile`, inspect a
document-specific dispatch with `NvdlProgram.dispatch()`, then either run
`program.compile_plan(document)` or go through
{py:meth}`~pyxsd.pipeline.Pipeline.compile` as
`Pipeline.compile(program, document=document)`, which delegates to
`compile_plan()`. The only supported import root is `pyxsd.nvdl`; private
implementation modules are not public API.

## Check a document with an inline XSD schema

```python
# guide-example: nvdl-xsd
import io

import pyxsd.nvdl as nvdl
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    Pipeline,
    PipelineDocument,
    SourceRef,
    Validity,
)
from pyxsd.xdm.nodes import XdmDocument

NVDL = """
<rules xmlns="http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0" startMode="main">
  <mode name="main">
    <anyNamespace match="elements">
      <validate>
        <schema>
          <xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
            <xs:element name="root" type="xs:string"/>
          </xs:schema>
        </schema>
      </validate>
    </anyNamespace>
    <anyNamespace match="attributes"><attach/></anyNamespace>
  </mode>
</rules>
"""


def pipeline_document(xml: str) -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(io.BytesIO(xml.encode("utf-8"))),),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


program = nvdl.compile(io.BytesIO(NVDL.encode("utf-8")))
document = pipeline_document("<root>hello</root>")
dispatch = program.dispatch(document)
result = Pipeline().run(Pipeline().compile(program, document=document), document)
assert [c.action_id for c in dispatch.candidates] == ["main/rule1/validate-1"]
assert result.validity is Validity.VALID
assert result.original_document is result.final_document is document
```

The source action ID `main/rule1/validate-1` names the authored `validate`
action in the simplified script. The plan node for its candidate is derived
separately as `node_id = f"nvdl/{dispatch.candidates[0].candidate_id}"`, and
`result.native_reports[node_id][0]` is the native
{class}`~pyxsd.validation.ValidationReport` from the XSD engine. Running the
same program on `<root><child/></root>` returns an ordinary
`Validity.INVALID` result — candidate invalidity is data, not an operational
exception. Recompiling the same script and schemas gives the same
`program.identity`, `dispatch.identity`, and plan identity; changed schema
bytes change a newly compiled program's identity through its closure digest.
`program.diagnostics` holds compile-time findings (for example ignored
optional options), and `program.schema_closure` lists direct validate
schemas plus recursive nested-NVDL closures in deterministic completion
order.

## Check a document with an inline RELAX NG schema

```python
# guide-example: nvdl-rng
import io

import pyxsd.nvdl as nvdl
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    Pipeline,
    PipelineDocument,
    SourceRef,
    Validity,
)
from pyxsd.xdm.nodes import XdmDocument

NVDL = """
<rules xmlns="http://purl.oclc.org/dsdl/nvdl/ns/structure/1.0" startMode="main">
  <mode name="main">
    <anyNamespace match="elements">
      <validate>
        <schema>
          <element xmlns="http://relaxng.org/ns/structure/1.0" name="root">
            <text/>
          </element>
        </schema>
      </validate>
    </anyNamespace>
    <anyNamespace match="attributes"><attach/></anyNamespace>
  </mode>
</rules>
"""


def pipeline_document(xml: str) -> PipelineDocument:
    return PipelineDocument(
        (XdmDocument.parse(io.BytesIO(xml.encode("utf-8"))),),
        FormatRef("application/xml"),
        provenance=DocumentProvenance(SourceRef("memory")),
    )


program = nvdl.compile(io.BytesIO(NVDL.encode("utf-8")))
document = pipeline_document("<root>hello</root>")
dispatch = program.dispatch(document)
result = Pipeline().run(Pipeline().compile(program, document=document), document)
assert [c.action_id for c in dispatch.candidates] == ["main/rule1/validate-1"]
assert result.validity is Validity.VALID
assert result.original_document is result.final_document is document
```

Here `<other>hello</other>` is the invalid fixture: an ordinary `INVALID`
result whose native report is again a
{class}`~pyxsd.validation.ValidationReport` under the derived
`nvdl/<candidate_id>` node ID. Inline foreign-element schemas are detected
from the root namespace, so neither example needs a `schemaType`.

## Dispatch inspection and provenance

`NvdlProgram.dispatch(document)` performs sectioning, interpretation, and
candidate reconstruction only — no validation and no writes. The immutable
{class}`~pyxsd.nvdl.NvdlDispatch` exposes `document` (the exact original
object), `sections`, `interpretations`, `candidates`, `program_identity`,
`input_digest`, `diagnostics`, and its own stable `identity`. Each
{class}`~pyxsd.nvdl.NvdlCandidate` exposes its `candidate_id`, `kind`
(`element` or `attribute`), `section_id`, `action_id`, temporary `document`
and `root`, `source_map` and `origin_map` back to original nodes,
`structural_paths`, `descendant_element_count`, `structural_digest`,
`schema_reference_identity`, and authored `messages`.

A dispatch is bound to the exact document object it was built from:
compiling a plan for another object is rejected, dispatch reuse requires the
same program identity and the identical document, and executing a compiled
plan against a different object — even an equal re-parse — is an operational
failure (`PipelineExecutionError` with an adapter cause), never a verdict
labelled with stale candidate evidence. Candidate documents derive from the
original with `replace_xdm()`, so format and resources carry through while
the original tree is never annotated. `PipelineResult.report` aggregates
candidate issues in execution order without duplicating program or dispatch
diagnostics; `result.native_reports` and `result.views` are keyed by the
derived `nvdl/<candidate_id>` node IDs. XSD and RELAX NG element candidates
return captured views whose sections map back to original nodes; strict
scripts expose independent native bindings only at the adapter boundary
rather than as group-level `PipelineResult.bindings`. Opt-in `pyx:bind`
declarations publish candidate-local named bindings explicitly (see
[Strict mode and extensions](#strict-mode-and-extensions)).

## Actions

All seven full-syntax actions are supported. `cancelNestedActions` acts at
simplification time only: it cancels nested actions while flattening
included modes, and is not a runtime hint.

| Action | Effect |
| --- | --- |
| `validate` | Validate the section or recombined candidate with a schema (inline or referenced). |
| `allow` | Accept the section; simplified to the predefined allow schema. |
| `reject` | Reject the section with the authored `message` values; simplified to the predefined reject schema. |
| `attach` | Attach the child section into the enclosing candidate. |
| `unwrap` | Contribute the bubbles of the child sections; the unwrapped section's own elements and text do not contribute. |
| `attachPlaceholder` | Contribute an empty `{http://purl.oclc.org/dsdl/nvdl/ns/instance/1.0}placeholder` carrying the detached root's namespace URI and local name as unqualified `ns` and `localName` attributes. |
| `cancelNestedActions` | Simplification-time only: drop nested actions of included modes before splicing them (clause 6.4.10). |

Attribute sections validated as candidates become an empty
`{http://purl.oclc.org/dsdl/nvdl/ns/instance/1.0}virtualElement` carrying the
section's attributes and the owner's in-scope namespaces. Placeholder and
virtual-element nodes have no direct source nodes; their originating
section/action provenance is retained.

## Adapter families

Six adapter families are built in. Trusted Python integrations can register
additional adapters with a `CandidateAdapterRegistry`; NVDL scripts and
catalog manifests cannot name Python classes.

| Family | Element candidates | Attribute candidates |
| --- | --- | --- |
| Predefined (`allow`/`reject` lowered) | Always valid, or invalid with the authored messages | Same; no rewrite |
| XSD | Native XSD validation and captured view | No authored-schema rewrite. An explicitly declared `virtualElement` root uses ordinary element semantics; otherwise each attribute is resolved against global attribute declarations (unknown names, lexical failures, and `fixed` mismatches are ordinary invalidity, and `default` never fabricates an absent attribute). This fallback makes no occurrence-annotation promise. |
| RELAX NG (XML and compact) | Native RELAX NG validation and captured view | The start pattern is wrapped natively after includes resolve, so the same attribute patterns check the `virtualElement`; authored bytes are never textually rewritten. |
| Schematron | Candidate XDM validated directly; native Schematron report retained | No rewrite; rules may explicitly target `virtualElement`. |
| DTD | Lexical names, logical defaults and candidate-scoped IDs; the original XDM stays unchanged | Unsupported; an attribute section has no declared owner element. |
| Nested NVDL | Recursive dispatch and validation with a child program; child results are retained as native evidence, never merged into a parent view | A wrapper permits the virtual owner, applies the child start mode to its attributes, and rejects otherwise-unmatched attributes; an explicit authored `attach` still attaches. |

Unknown schema languages and unsupported required options raise
{class}`~pyxsd.nvdl.CapabilityUnavailable` as operational failures with
remediation; they are never candidate invalidity.

## Schema sources, media types, and options

- Inline foreign-element schemas are detected by root namespace: XSD,
  RELAX NG XML, Schematron, NVDL structure, and the predefined schemas.
- Inline text schemas require a `schemaType` media type.
- Use `schemaType="application/xml-dtd"` for an inline text or referenced
  DTD. Parameter entities follow the schema resource policy. The adapter
  checks the element candidate only. For a document's own `DOCTYPE`, use
  {doc}`dtd`.
- Referenced XML schemas use `application/xml` or `text/xml` (with or
  without an explicit `schemaType`) and are detected by root namespace.
  Referenced non-XML schemas require a `schemaType`.
- RELAX NG compact syntax accepts `application/relax-ng-compact-syntax`;
  the legacy `application/x-rnc` spelling is accepted with a warning.
- `catalog:` references resolve a catalog schema record (through its
  resource) or a resource record directly; when the action omits
  `schemaType`, the resource record's media type drives detection (this is
  how compact RELAX NG arrives from a catalog).
- Fragment identifiers on schema references are rejected; no fragment
  semantics are invented for ordinary schemas.

Every schema read goes through the effective resource policy. Inline schema
content keeps its authored namespace bindings and base URI, so QName-valued
content and relative includes resolve as authored, and a catalog-backed
relative resource resolves through the verified canonical source rather
than the authored alias. See {doc}`catalog`, {doc}`schema-resolution`, and
{doc}`xml-security` for records, verified offline reuse, and parser
postures; this page does not restate them.

`option` names are absolute URIs offered to the selected adapter, which
returns the values it actually applies. An unknown or rejected option with
`mustSupport="true"` fails compilation operationally; an optional unknown
option is recorded as a warning diagnostic on the program and otherwise has
no effect. The built-in adapters require no PyXSD-specific options.

## Resource policy, catalog, and cache

`pyxsd.nvdl.compile(source, *, resource_policy=None, catalog=None,
resource_store=None, uri_resolver=None, adapters=None, limits=None,
extensions=None, actions=None)` reads
the root script and every transitive schema through one effective policy.
Without a caller policy, only local references are read and parsing uses the
strict parser profile with explicit XML limits; caller-policy parsing is
never combined with strict parser overrides. Supplying a catalog or
resource store without an explicit `resource_policy` is a definition error
before any read. Offline misses and policy refusals never trigger network
access.

Compiled schemas are cached per program compilation by resolved location,
content digest, language, attribute-rewriting mode, normalized requested
options, and (for inline text) the inherited namespace-binding snapshot —
equal inline bytes under different bindings never share an entry, and a
newly resolved alias is distinct even with identical bytes. Adapter-effective
option values are retained on the compiled entry; the cache lookup key uses
the normalized requested option set. Exactly repeated referenced
schemas within one compilation read their resources once; a later
compilation observes changed bytes. Cache identity never depends on
addresses, hash randomization, locale, or filesystem encoding. Nested NVDL
schemas share the loader, policy, closure, and budgets; active-stack cycles
and excessive nesting depth fail operationally.

## Limits

`NvdlLimits` defaults are inclusive positive budgets. Exceeding one raises
{class}`~pyxsd.nvdl.NvdlLimitError` naming the stage and configured limit.

| Field | Default |
| --- | --- |
| `max_script_elements` | 10_000 |
| `max_modes` | 1_000 |
| `max_sections` | 100_000 |
| `max_interpretations` | 10_000 |
| `max_candidates` | 10_000 |
| `max_candidate_elements` | 1_000_000 |
| `max_schema_resources` | 1_000 |
| `max_schema_depth` | 16 |

`max_script_elements` counts every element in the script document, including
inline-schema and foreign-annotation descendants. `max_candidate_elements`
is the cumulative synthesized element total for one dispatch, charged before
clause 8.6 filtering. `max_interpretations` is charged while interpretations
are constructed, at the first crossing.

## Concurrency

Dispatch planning is independent and concurrent-safe: it performs no
validation and no schema parsing, and concurrent dispatches of one program
produce equal identities. Candidate execution is guarded per program at the
candidate/native-call boundary: a program owns a non-reentrant guard that
each candidate validation acquires for that one call and releases afterwards,
so an overlapping candidate or native call on the same program is rejected
with {class}`~pyxsd.nvdl.NvdlConcurrencyError` (surfaced by the executor as
`PipelineExecutionError.cause` with partial evidence preserved). This is
per-program rejection of overlapping calls, not whole-run mutual exclusion:
the guard is released between candidates, so inter-candidate interleaving of
separate runs may occur. Sequential candidates never contend, a nested child
program holds its own guard while its parent candidate's guard is held, and
separate programs are independent. Direct reentrant use of a native schema
API remains forbidden by that API's own contract.

## Strict mode and extensions

Strict mode is the default and the only mode without an explicit compile-time
opt-in. Foreign annotations the grammar permits follow the standard's
simplification rules (removed, with schema content and message language
preserved). Both the legacy reserved namespace
`https://pyxsd.invalid/nvdl/extension/1.0` and the opt-in namespace below are
rejected in NVDL annotation and structural positions with code
`nvdl-extension-disabled` unless `extensions=NvdlExtensions.BIND_TRANSFORM` is
passed to `pyxsd.nvdl.compile()`. They are never interpreted or silently
dropped in strict mode. The same URI inside an inline foreign schema is schema
payload, not an NVDL extension.

### Opt-in binding and transform declarations

`NvdlExtensions.BIND_TRANSFORM` admits only direct child declarations in
`urn:pyxsd:nvdl:extensions:1` inside an NVDL action's extension area:

```xml
<pyx:bind name="invoice" adapter="auto"/>
<pyx:transform name="html"
               ref="catalog:pyxsd-catalog/transform/ubl-invoice-xhtml@1"
               require-valid="true"/>
```

The grammar is intentionally narrow:

- `pyx:bind` requires a unique action-local NCName `name` and
  `adapter="auto"`; `auto` is the only accepted adapter and selects the
  internal binding path. No Python path, import, custom adapter ID, or inline
  content is accepted.
- `pyx:transform` requires a unique action-local NCName `name` and a canonical
  `catalog:` transform reference `ref` (resolved through the compiler's catalog
  policy and aliases), plus optional `require-valid` with `true`, `false`, `1`,
  or `0` (default `true`). URLs, filesystem paths, commands, output filenames,
  extra attributes, inline content, and nested foreign content are located
  `NvdlScriptError` failures with `nvdl-extension-*` codes.
- Declarations are accepted only as direct children of an action. Declarations
  on result or cancel actions are parsed and resolved like other declarations
  but inert: only validate/allow/reject actions produce candidates and
  candidate-local post-action nodes; `cancelNestedActions` drops its
  declarations during simplification.
- No extension element, attribute, or reference is read or fetched during
  parsing.

Candidate-local execution keeps the ordinary validation verdict and report
authoritative. `pyx:bind` publishes a named `BindingView` in
`PipelineResult.bindings` under the derived node ID
`nvdl/<candidate_id>/post/<name>`; its declared `name` is the binding name and
its `source_action` is the candidate validation node. For schema-backed element
views the internal binding path uses the ordinary native XSD or RELAX NG
binding adapter; other candidates publish their candidate root XDM. Bindings
are gated on the candidate validation by default. `pyx:transform` resolves the
catalog transform record, provider record, and trusted factory through the
explicit `ActionAdapterRegistry` supplied as `actions=`; resolution occurs at
compile time without materializing the factory or reading transform
resources. The factory is called only when an unblocked transform executes.
The transform receives the candidate's XDM (not the original compound
document), with binding node IDs mapped back to their declared names. Its
output is re-derived from the authoritative original document with the
post-action's action ID, so the candidate result is available as
`result.actions["nvdl/<candidate_id>/post/<name>"].document` and never
replaces `original_document` or `final_document`.

The candidate validity gate is the default for both declarations. On an
invalid candidate the post-action is recorded as `BLOCKED` with a reason naming
the invalid gate or a blocked upstream binding, and its adapter/factory is not
called; every ordinary validator report remains present and the overall
`Validity.INVALID` verdict is unchanged. An explicit
`require-valid="false"` lets that transform run on an invalid candidate; a
transform that also requires a named binding still cannot consume a blocked
binding from an invalid candidate. Extensions never alter another candidate,
another section, `any`/`all` semantics, or standard validation, and they add
no sink node, no destination preflight, no implicit file, network, download,
or installation action. All runs use the ordinary catalog/provider registry,
resource policy, transport, and remediation rules; missing providers, missing
factories, or policy/capability refusals are operational errors (with
remediation preserved for `CapabilityUnavailable`).

Plan identity includes extension declarations and resolved catalog/provider
configuration digests. `RunProvenance` keeps the existing result model: named
bindings appear in `result.bindings`, named transform outputs appear on the
post-action's `ActionResult.document`, and `result.provenance.diagnostics`
records the extension namespace, kind, derived action ID, authored validation
action ID, resolved catalog records, and final status for each extension node.
Executed extension adapters add `pyxsd.nvdl.bind` and
`pyxsd.nvdl.transform` to `result.provenance.adapter_ids`. There is no new
result type or extension sink.

Use the Python composer (`PlanBuilder`, trusted adapters, arbitrary gates and
sinks, routes, and profiles) as the richer general interface. NVDL extensions
are a narrow portable declaration for candidate-local post-actions only; they
cannot express arbitrary code, adapter selection, transform settings, custom
gates, output destinations, or filesystem/network side effects.

## Failure modes

| Situation | What the caller gets |
| --- | --- |
| Malformed or competing script, or malformed extension misuse | `NvdlScriptError` with located diagnostics and stable `nvdl-extension-*` codes. |
| A budget is exhausted | `NvdlLimitError` with stage, configured limit, and observed count. |
| Unknown schema language, or a required option unsupported | Operational `CapabilityUnavailable` (at compile time, or as `PipelineExecutionError.cause` if discovered during execution). |
| Missing transform catalog/record/provider/factory or required candidate binding | Operational `PlanDefinitionError` at compile time. |
| A missing runtime provider, capability refusal, or policy refusal | `PipelineExecutionError` with its cause preserved; `CapabilityUnavailable` keeps display-only remediation. |
| A candidate fails validation | An ordinary `INVALID` `PipelineResult` with the aggregated report and per-node native reports; extension post-actions are `BLOCKED` by default or run only with explicit `require-valid="false"`. |
| A schema cannot be read or compiled, a nested cycle/depth failure, or a policy refusal | An operational error with its reference chain — never an `INVALID` verdict. |
| A plan runs against a different document object, or one program executes overlapping calls | `PipelineExecutionError` preserving the cause and the partial result. |

See {doc}`pipelines` for the shared plan/result failure contract.

## Offline verification

The vendored Jing corpus runs offline against the public API — 12 cases
covering 65 expectations (12 script outcomes and 53 instance verdicts),
including modes, attach/unwrap, attributes, nested scripts, XSD, RELAX NG
XML, and compact syntax:

```sh
UV_NO_SYNC=1 uv run pytest tests/nvdl/test_jing.py -q
```

An optional differential check against a caller-supplied Jing executable is
development-only: Java is not a runtime or test dependency, its absence
skips only that comparison, and no real-Java verification is claimed here.

## Current boundaries

- Processing is non-streaming: scripts and instance documents are
  materialized as trees. No streaming execution is promised.
- NVDL parsing does not process DTDs; the strict default parser rejects DTD
  and external-entity declarations, and a caller-supplied policy owns parsing
  when one is supplied (see {doc}`xml-security`).
- Context-path selection follows the first authored matching context
  (clause 8.2); Jing's longest-suffix preference is a known divergence.
- The XSD global-attribute fallback described above validates attributes
  without an occurrence-annotation promise.
- `Pipeline.compile()` accepts only an `NvdlProgram` with `document=...`
  (and an optional `dispatch=`); other source kinds belong to their owning
  pipeline features. Strict NVDL plans contain no transforms or sinks; opt-in
  post-action transforms are candidate-local named outputs that leave the
  original and final documents unchanged and create no sink, so later routes
  start from the original document or an explicitly named validated view.
- An unregistered schema language is available only through a trusted
  Python adapter registered by the caller.

## References

- {doc}`pipelines`: plans, results, gates, and sinks.
- {doc}`validation`, {doc}`relax-ng`, and {doc}`schematron`: the native
  reports behind each candidate adapter.
- {doc}`catalog`, {doc}`schema-resolution`, and {doc}`xml-security`:
  records, verified resources, schema references, and parser postures.
- {doc}`Python API <autoapi/pyxsd/nvdl/index>`: the supported `pyxsd.nvdl`
  exports and signatures.
