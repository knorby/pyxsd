(processing-pipelines)=

# Coordinated processing pipelines

```{eval-rst}
.. meta::
   :description: Coordinate document validation, discover typed routes, and run selected transforms from Python, the CLI, or MCP.
```

Validate a document with several schema languages and keep each validator's
native report and independent view. Give transforms named bindings and use
validation results to decide when they can run. A sink writes the result to
a destination you choose.

For catalog-backed conversions, inspect the source format and list ranked
routes to your target, including blocked candidates and their prerequisites.
Run the route or ordered chain you select from Python, the `pyxsd pipeline`
CLI, or the MCP pipeline tools.

Two plans with the same structure, adapter kinds, and configuration digests
have the same {py:attr}`~pyxsd.pipeline.ProcessingPlan.identity`.

## Check an invoice and write an approval

This plan uses three local schemas and checks the JSON in each `<payload>`.
Run the block with the `jsonschema` extra installed.

```python
# guide-example: pipeline
from io import BytesIO
from pathlib import Path

import pyxsd.pipeline as pl
from pyxsd import Schema
from pyxsd.relaxng import RelaxNGSchema
from pyxsd.schematron import SchematronSchema
from pyxsd.xdm.nodes import XdmDocument

XSD = b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"><xs:element name="invoice"><xs:complexType><xs:sequence><xs:element name="payload" type="xs:string" maxOccurs="unbounded"/></xs:sequence><xs:attribute name="version" type="xs:integer" use="required"/></xs:complexType></xs:element></xs:schema>'
RNG = b'<element xmlns="http://relaxng.org/ns/structure/1.0" datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes" name="invoice"><attribute name="version"><data type="integer"/></attribute><oneOrMore><element name="payload"><text/></element></oneOrMore></element>'
RULES = b'<schema xmlns="http://purl.oclc.org/dsdl/schematron"><pattern><rule context="invoice"><assert test="@version > 0">Positive version.</assert></rule></pattern></schema>'
xsd = Schema.compile(BytesIO(XSD))
rng = RelaxNGSchema.compile(BytesIO(RNG))
rules = SchematronSchema.compile(RULES)
payload_schema = {"properties": {"quantity": {"type": "integer"}}, "required": ["quantity"]}
document = pl.PipelineDocument(
    (XdmDocument.parse(b'<invoice version="1"><payload>{"quantity": 2}</payload></invoice>'),),
    pl.FormatRef("application/xml"),
    provenance=pl.DocumentProvenance(pl.SourceRef("invoice.xml")),
)
source_xdm = document.xdm


def approve(step):
    parent, version = step.document.provenance, step.bindings["invoice-binding"].value.version
    tree = XdmDocument.parse(f'<approved version="{version}"/>'.encode("utf-8"))
    return pl.PipelineDocument(
        (tree,),
        step.document.format,
        provenance=pl.DocumentProvenance(
            source=parent.source, parents=(parent,), action_id="render"
        ),
    )


plan = (
    pl.PlanBuilder()
    .validate("xsd", using=pl.XsdValidator(xsd), source="input")
    .validate("rng", using=pl.RelaxNgValidator(rng), source="input")
    .validate("rules", using=pl.SchematronValidator(rules), source="input")
    .bind("invoice-binding", using=pl.XsdBinding(), source="xsd")
    .select("payload", source="input", selector=pl.XPathSelector.compile("//payload/text()"))
    .import_occurrences("payload-json", source="payload", using=pl.JsonTextImporter())
    .validate("payload-schema", using=pl.JsonSchemaValidator(payload_schema), source="payload-json")
    .transform(
        "render", using=pl.CallableTransform(approve), source="input", bindings=["invoice-binding"]
    )
    .gate("payload-ok", action="payload-schema", transform="render")
    .sink("xml-out", source="render", using=pl.XmlFileSink(), destination="rendered.xml")
    .build("xml-out")
)
outdir = Path("out")
outdir.mkdir(exist_ok=True)
output = outdir / "invoice.xml"
result = pl.Pipeline().run(
    plan, document, destinations={"rendered.xml": pl.FileDestination(output)}
)
assert document.xdm is source_xdm and result.validity is pl.Validity.VALID
assert result.outputs["xml-out"].receipt.path == str(output)
assert output.read_bytes() == b'<?xml version="1.0" encoding="UTF-8"?><approved version="1"/>'
```

The three validators on `input` become automatic gates because `render`
uses the default `require_valid=True`. The authored `payload-ok` gate
requires the JSON Schema check on the imported occurrences. The transform
reads `invoice-binding` by name and returns a new document whose provenance
names `render` and links to its input.

Start with `result.validity`, then read `result.actions[action_id]` for each
step's status, verdict, and diagnostics. `result.native_reports` holds the
original engine reports. `result.views["xsd"]` and `result.views["rng"]` hold
separate XDM views; `result.bindings["invoice-binding"]` is a `BindingView`
with a bound root and its validity. `result.outputs["xml-out"]` contains the sink receipt,
and `result.provenance` identifies the plan and records the run's adapter IDs
and resource hashes.

The destination key `rendered.xml` belongs to the plan; `out/invoice.xml` is
the path supplied by the caller. A successful run writes:

```xml
<?xml version="1.0" encoding="UTF-8"?><approved version="1"/>
```

## Coordinated validity: `all`, `any`, `first_valid`

Use `any` when either grammar can qualify a document for the next step.
Here XSD requires an integer and RELAX NG admits text; the transform's gate
names the group `schema-valid`.

```python
# guide-example: combinators
from io import BytesIO

from pyxsd import Schema
from pyxsd.pipeline import (
    ActionStatus,
    CallableTransform,
    DocumentProvenance,
    FormatRef,
    Pipeline,
    PipelineDocument,
    PlanBuilder,
    RelaxNgValidator,
    SourceRef,
    Validity,
    XsdValidator,
)
from pyxsd.relaxng import RelaxNGSchema
from pyxsd.xdm.nodes import XdmDocument

xsd = Schema.compile(
    BytesIO(b"""<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="reference" type="xs:integer"/>
</xs:schema>""")
)
rng = RelaxNGSchema.compile(
    BytesIO(b"""<element
  xmlns="http://relaxng.org/ns/structure/1.0" name="reference"><text/></element>""")
)
document = PipelineDocument(
    (XdmDocument.parse(b"<reference>A1</reference>"),),
    FormatRef("application/xml"),
    provenance=DocumentProvenance(SourceRef("reference.xml")),
)


def render(step):
    return step.document.replace_xdm(step.document.xdm, action_id="render")


plan = (
    PlanBuilder()
    .validate("number", using=XsdValidator(xsd), source="input")
    .validate("text", using=RelaxNgValidator(rng), source="input")
    .any("schema-valid", children=["number", "text"])
    .transform(
        "render", source="input", using=CallableTransform(render), require_valid="schema-valid"
    )
    .build("render")
)
result = Pipeline().run(plan, document)
assert result.actions["number"].validity is Validity.INVALID
assert result.actions["text"].validity is Validity.VALID
assert result.validity is Validity.VALID
assert result.actions["render"].status is ActionStatus.EXECUTED
assert result.final_document is not document and not result.outputs
assert result.actions["render"].reason is None
```

`any` evaluates both validations and requires at least one valid verdict.
`all` evaluates every child and requires all valid verdicts.
`first_valid` tries children in order and marks later children `SKIPPED`
after the first valid verdict. An operational failure stops any of these
groups. Use {py:meth}`~pyxsd.pipeline.PlanBuilder.capability_fallback` to try
another adapter when a declared capability is unavailable.

A group owns its children, so another step can depend on the group's verdict,
but cannot use an individual child as its input.

## Occurrences, import, and JSON Pointer locations

`XPathSelector` records each selected item as an `Occurrence` with its
sequence ordinal and, for a located node, a node ID and structured XML path.
`JsonTextImporter` parses each text occurrence into native JSON; the
`ImportedOccurrence.native` member holds that JSON document for validation.

An imported occurrence keeps the selected node's `node_id`, `path`, and
`ordinal`, and its `origin` is the source document's provenance; its
`action_id` names the import. The import node's `source` names the select
action, whose `result.actions[select_id].occurrences` contains the original
occurrences with their select action ID.

If `quantity` is a string instead of an integer, the issue on
`result.actions["payload-schema"].report` carries the JSON Pointer
`/quantity` and, for each occurrence, the XML node ID and path. The pointer
identifies the value
inside that JSON object; the XML address tells you which `<payload>` to
inspect when the invoice has more than one.

## Resource lifetime

Build a `ResourceBag` from `PipelineResource.from_bytes()` entries, each with
a relative logical URI and a `SourceRef` origin. Attach the bag to the
`PipelineDocument`. `read_bytes()` returns the admitted content;
`to_xdm()` parses XML on first use and reuses the snapshot for equal parser
options. Pass a resource path to a file-based consumer inside
`with resource.materialize() as path:`. The temporary file and directory
are removed when that context exits.

`RunProvenance.resource_hashes` records each input resource's logical URI and
SHA-256 digest in bag order.

## Inspect a source and select its format explicitly

{py:class}`~pyxsd.pipeline.FormatRegistry` inspects an admitted snapshot
without resolving referenced resources, executing a transform, or writing
output. Inspection also carries the document's unresolved association
report (see {doc}`associations`). A declared source format produces one
explicit selection; otherwise every inferred candidate needs an explicit
choice, even when only one candidate exists. Equal top scores are
`ambiguous` and never select themselves.

```python
# inspection-example: explicit-selection
from io import BytesIO

from pyxsd.catalog import FormatRecord
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    FormatRegistry,
    PipelineDocument,
    SourceRef,
)
from pyxsd.xdm.nodes import XdmDocument

record = FormatRecord(
    namespace="example",
    name="invoice",
    revision="1",
    representation="xdm-document",
    media_type="application/xml",
    root_local_names=("invoice",),
)
document = PipelineDocument(
    (XdmDocument.parse(BytesIO(b'<invoice version="1"/>')),),
    FormatRef("application/xml"),
    provenance=DocumentProvenance(SourceRef("invoice.xml")),
)
inspection = FormatRegistry((record,)).inspect(document)
selection = inspection.select(inspection.formats.candidates[0].candidate_id)
assert selection.explicit is True
assert inspection.formats.selected is None
```

Select with `inspection.select(candidate_id)` or
`inspection.formats.select(candidate_id)`. The returned
{py:class}`~pyxsd.pipeline.FormatSelection` is the explicit source a route
call consumes. Compatibility is never established by media type alone: a
media type alone never selects a format, and matching requires the
canonical catalog ID when both sides have one, otherwise representation,
normalized media type, profile, version, and packaging together.

For binary ZIP packages, a `FormatRecord` with `package_members` receives
`package-member` evidence from the bounded ZIP central directory, with origin
`zip-central-directory`, only when every declared member is present. This
metadata check never reads member payloads; malformed or over-budget ZIPs add
no package-member evidence, and suffix or media-type evidence alone never
identifies DOCX, EPUB, or compressed MusicXML. Selection always remains
explicit. Compressed MusicXML (`application/vnd.recordare.musicxml`, binary)
and uncompressed MusicXML scores (`application/vnd.recordare.musicxml+xml`,
`xdm-document`) stay distinct formats.

## Typed routes: select one, or name the exact chain

{py:meth}`~pyxsd.pipeline.Pipeline.routes` enumerates ranked routes from an
explicit source selection to an explicit target format, optionally under a
catalog profile and an association program. Planning executes no transform
and fetches no resource. Each result is a
{py:class}`~pyxsd.pipeline.RouteCandidate` in `available` or `blocked`;
selection is always the caller's `candidate.id`. Run one with
{py:meth}`~pyxsd.pipeline.Pipeline.run_route`, which verifies the candidate
against the document, rechecks provider capability, rematerializes the plan
under the caller's policy, and preflights destinations before the first
transform.

A catalog profile can end with a `gate` action whose `require` list names
validations or groups. The first transform that consumes that profile's
document applies those checks, in place of automatic input gates, in every
route path including an exact transform chain. The gate uses the action ID
for the first check and numbered suffixes for additional checks. Compiling
the profile on its own runs the profile's validations without a gated
transform.

{py:meth}`~pyxsd.pipeline.Pipeline.run_transforms` is the direct form: pass
the exact ordered catalog transform references and the planner verifies
that chain without ranking, searching for alternatives, or substituting a
provider. No generic ranking occurs, and a generic target is never executed
merely because one candidate exists — a generic target such as plain
`application/xml` with an `xdm-document` representation still needs an
explicit route choice or an explicit ordered chain. Without either choice
the CLI lists the routes and reports an ambiguous selection instead of
running one.

A direct route has one transform step. A chained route applies the discovered
atomic transforms
in order through named intermediate formats. Each candidate carries
`step_transports`, one transport per step, and the run provenance records the
optional `formula_id`, every discovered `transform_id`, every intermediate
format, and the per-step transports; routes carry no implementation ID, and a
new atomic edge extends the candidates without any authored chain. Fidelity outranks directness: routes rank first by declared
fidelity (`lossless` 4, `faithful` 3, `rendering` 2, `lossy` 1, with
accepted-loss and cost preferences applied), so a shorter lossy route does
not beat a longer faithful one merely for being direct.

### Structural eligibility, readiness, and omissions

Each `RouteCandidate` returned by `Pipeline.routes` carries an `eligibility` of
`"eligible"` or `"ineligible"` and a `structural_remediation` that names each
structural reason without running a provider probe. A route is `ineligible`
when its declared structure cannot satisfy the formula or preferences in every
environment — a missing guarantee, a transform that does not preserve a
required property, an unconnected port, an unaccepted loss, excess cost or
steps, an invalid profile. A formula's `guarantees` are existential (at least
one edge must establish each fact) and its `preserves` are universal (every
edge must declare each property); the same evaluator serves planning,
preflight, and locking, so a preserving and a non-preserving route stay
inspectable side by side. An eligible route's `status` is local readiness
alone: `available` or `blocked` because a provider, executable, environment, or
verified resource is present or absent here. Blocked candidates stay listed
with structured remediation and never change structural eligibility.

`RoutePreferences.max_routes` bounds the returned candidates; its default is
`32` for interactive discovery, and `max_routes=None` returns every candidate
the search budgets reach. Formula preflight and release selection use
`max_routes=None`. A bounded result reports `omitted_available` and
`omitted_blocked`. Presentation omission is output truncation after ranking,
distinct from search exhaustion: truncation drops results beyond the result
cap and reports the counts. The `max_steps` and `max_cost` budgets prune only a
nonterminal prefix that already exceeds them, because extending it cannot
restore eligibility; a completed candidate over `max_steps` or `max_cost`
remains visible as an ineligible route whose `structural_remediation` names the
exceeded limit. Only an exhausted expansion budget (`max_expansions`) raises
`RoutePlanningError` (`route-search-limit`) rather than returning a partial
success. Search never prunes a completed candidate by local readiness: an
ineligible or locally blocked candidate remains visible for diagnostics, and no
provider probe is needed to establish a structural deficit.

### Transform resources and generic packaging

A catalog transform declares the content resources it needs on its own record
as `resources = { stylesheet = "resource/..." }` or
`resources = { schema = "resource/..." }`, each naming a `ResourceRecord`, and
planning and execution resolve and verify those transform resources through
the caller's resource policy and pass them to the provider under the declared
name. The provider reads `input.resources["stylesheet"]` or
`input.resources["schema"]` from the verified mapping, and a missing, wrong, or
conflicting resource fails closed. Content resources are never requirements:
the selected closure — transform and formula resources, each schema's declared
`closure`, extension dependencies, and selected package members — is what
preflight, locks, and bundles use, and no `resource` or `data` requirement kind
exists.

Generic composition keeps vocabulary knowledge out of the core engines. A
`resource-package` format holds archive or package members in the document's
`ResourceBag`, and `pyxsd.formats.xhtml.compose_xhtml` composes an XHTML
document into an XHTML package with a required keyword-only
`stylesheet: PipelineResource`. A first non-alternate stylesheet link in the
document that matches the supplied stylesheet is retained and its duplicates
removed; when no link matches, a relative link to the supplied stylesheet is
appended. Other linked resources and inline presentation stay in place, and
`assets=` supplies additional package members. The catalog's default package
stylesheet is an empty package-embedded asset record passed as that argument,
never an omitted argument. A page that embeds its own presentation is
therefore self-contained: a producer that emits it needs no family-specific
packaging edge, and an unrelated document never receives another producer's
styling. Any catalog family composes such pages through the same ordinary
atomic edges to a package format and then to a renderer.

## Formats and schema languages

A format is a representation plus identity, not only a media type. Catalog
`FormatRecord` values use exactly these representations:

| Representation | What it holds | Example identity |
| --- | --- | --- |
| `xdm-document` | One XDM document | `application/xml` invoice; XHTML for PDF rendering |
| `xdm-map` | One XDM map | Native JSON/TOML/YAML map values as XDM; Pandoc AST |
| `xdm-sequence` | An XDM sequence | A sequence of items, not a rooted document; YAML input |
| `resource-package` | A package whose members stay in a `ResourceBag` | Archive or package members read by name |
| `binary` | Stored bytes as one XDM `xs:base64Binary` atomic | `application/pdf` output |

Binary inputs and outputs travel as XDM binary atomics (`as_xdm(bytes)`);
import and export between binary, package, and document representations are
ordinary typed transform edges.

### Packaged, recovered, and native import adapters

Format detection identifies representations; import adapters create them.
{py:mod}`pyxsd.formats` supplies a bounded read-only package reader and
DOCX, EPUB, and compressed MusicXML adapters; the optional catalog provider
adds HTML recovery; and the pipeline and schemaless packages add YAML import.
See {doc}`formats` for limits, metadata evidence, and executable examples.

| Adapter | Output format | Dependencies |
| --- | --- | --- |
| `DocxImportAdapter` (`import.docx.xdm`) | `xdm-document` with the WordprocessingML main part | Base installation |
| `EpubImportAdapter` (`import.epub.xdm`) | `xdm-document` with the selected OPF package document | Base installation |
| `MxlImportAdapter` (`import.musicxml.mxl`) | `xdm-document` with the first MusicXML rootfile | Base installation |
| `HtmlImportAdapter` (`import.html5.xdm`) | `xdm-document` with recovered XHTML-namespaced tree | Optional `pyxsd-catalog[html5lib]` |
| `YamlImportAdapter` (`import.yaml.document`) | `application/yaml` with representation `xdm-sequence` | Optional `pyxsd[yaml]` |

DOCX, EPUB, and compressed MusicXML accept base64 binary atomics or text
nodes and retain every original package part in the imported document's
`ResourceBag`. Package metadata parsing is strict XML; no archive is
extracted and no resource, script, or DTD is fetched or executed. HTML
recovery is only through the catalog's html5lib adapter; malformed XHTML stays
on the strict XML parser path. YAML import decodes one safe YAML 1.1 document
without implicit JSON or TOML conversion, retains the `YamlDocument` as the
native outcome, and surfaces malformed YAML as an operational parse error.
Pandoc conversion is a catalog provider on the explicit `cli` transport,
producing or consuming `application/vnd.pandoc.ast+json` with representation
`xdm-map`; `PandocImportAdapter` and `PandocExportAdapter` run only the
sandboxed allowlisted CLI settings described in {doc}`formats`.

Schema languages validate natively through the same plan contract: **XSD**,
**DTD**, **RELAX NG**, **Schematron**, **NVDL** (compound-document dispatch compiled
to a plan), and **JSON Schema** for imported JSON occurrences. Catalog
profiles and association programs compose these checks without replacing
the authoritative profile; see {doc}`associations` for discovery and
{doc}`catalog` for records, verified resources, and formula locks.

`DTDValidator` accepts a single XDM string containing lexical XML for
application-selected validation. Supply `root` when the XML omits a
`DOCTYPE`. A successful namespace projection supplies a checked view.
Document and element nodes receive candidate-scoped checks with local IDs
and logical defaults; the original XDM stays authoritative.

For a catalog profile, reference a schema with `language = "dtd"` in the
validation action. Its options accept a lexical `root` and the boolean
`allow_external_subset_override` (default `false`). See {doc}`dtd` for
the identity check and {doc}`catalog` for verified offline compilation.

## Providers on a route

A catalog transform edge names a provider record and one declared
capability. Planning probes availability without running transforms, and
execution uses the matching adapter.

The built-in {py:class}`~pyxsd.pipeline.XsltProvider` supplies
`transform.xslt`. An enabled stylesheet association becomes an XSLT candidate
edge keyed by resolved URI and content digest, or maps to a matching catalog
transform that names the same resource. See {doc}`providers` for capability
probes and execution boundaries.

Pass `formula=` to `Pipeline.routes` (CLI: `--formula`) to plan under a
catalog formula. The formula resolves to its ports, profile, bindings,
resources, guarantees, and requirements and then constrains the same graph
search: every direct and indirect candidate that satisfies the goal is
returned, each with its discovered transform IDs and per-step transports, and
ranking never hides one behind another. No implementation selector exists,
because no catalog record authors a chain. The planner reports
available and blocked routes with setup details. The run rechecks the selected
route's requirements and resources in its execution environment before using
it, never fetches a missing resource, and never falls back to another provider
or route.

## CLI: inspect, route, compile, and run

The `pyxsd` command tree inspects and runs the same routes. Every command
takes explicit `--catalog` and `--cache-root` values where shown; without
`--allow-network`, remote misses do not fetch.

```sh
pyxsd pipeline inspect invoice.xml --catalog catalog.toml --cache-root .cache
pyxsd pipeline routes invoice.xml --to catalog:example/format/pdf@1 --catalog catalog.toml --cache-root .cache
pyxsd pipeline compile invoice.xml --profile catalog:example/profile/invoice@1 --catalog catalog.toml
pyxsd pipeline run invoice.xml --to catalog:example/format/xhtml@1 --route ROUTE_ID --catalog catalog.toml --output result=out/invoice.xhtml --overwrite
pyxsd pipeline run invoice.xml --to catalog:example/format/pdf@1 --transform catalog:example/transform/to-xhtml@1 --transform catalog:example/transform/to-pdf@1 --catalog catalog.toml --output result=out/invoice.pdf
pyxsd catalog list --catalog catalog.toml --kind format
pyxsd catalog show catalog:example/format/invoice@1 --catalog catalog.toml
pyxsd catalog fetch catalog:example/resource/invoice-xsd@1 --catalog catalog.toml --cache-root .cache
pyxsd catalog verify catalog:example/resource/invoice-xsd@1 --catalog catalog.toml --cache-root .cache
pyxsd catalog lock create example.lock catalog:example/profile/invoice@1 catalog:example/resource/invoice-xsd@1 --catalog catalog.toml --cache-root .cache
pyxsd catalog lock verify example.lock --catalog catalog.toml --cache-root .cache
pyxsd catalog lock update example.lock catalog:example/resource/invoice-xsd@1 --catalog catalog.toml --cache-root .cache
pyxsd providers list --catalog catalog.toml
pyxsd providers show catalog:example/provider/xslt@1 --catalog catalog.toml
pyxsd operations describe --target catalog:example/schema/invoice@1 --catalog catalog.toml
pyxsd operations call invoice.xml --target catalog:example/schema/invoice@1 --select '/invoice' --operation 'example:invoice@1#operation:direct:total' --catalog catalog.toml
pyxsd validate invoice.xml --target catalog:example/schema/invoice@1 --catalog catalog.toml
```

Exit codes are **exit 0** for success or help, **exit 1** for a completed
run whose validity is invalid, **exit 2** for usage errors and ambiguous
format or route selections (no transform runs), and **exit 3** for
operational, resource, provider, and I/O failures. `--json` emits the same
structured error and remediation payloads as MCP. Inspection, listing,
routes, and compile write no document output; `pipeline run` writes only
the `--output NAME=PATH` destinations you name.

Every command in this tree accepts `--max-source-bytes BYTES` and
`--max-member-bytes BYTES`. Each option overrides only the matching
`ResourceLimits` field for the verified resource store; unset fields keep the
library defaults. Values must be positive integers, and a non-positive or
non-integer value is a usage error (exit 2). When a resource is refused for
exceeding these budgets, the error remediation names the option that raises
that budget.

Remote retrieval accepts `--max-response-bytes BYTES` (default 16 MiB; it
must not exceed the remote closure budget of 134,217,728 bytes) and a
repeatable `--allow-origin ORIGIN` value, a bare `https://host[:port]` origin.
These options are the explicit way to raise the per-response byte budget and
to authorize cross-origin redirect hops and remote dependencies during
`--allow-network` retrieval. A cross-origin refusal's remediation names
`--allow-origin`.

`--hints off|inspect|additive|document` selects the association mode for
routes, run, and compile (inspect defaults to `inspect`; routes and run
default to `off`). `--allow-document-catalogs` is honored only with
`additive` or `document` hints. See {doc}`associations` for hint semantics.

`pipeline routes`, `compile`, and `run` accept the shared extension policy
flags (`--operations`, `--extension-validation`, `--collection`,
`--include-operation`, `--include-rule`, `--exclude-rule`, and host-only
`--trust-extension`). The policy contributes to route identity and checked
gates when a catalog profile is selected; `--transform` chains reject policy
options because they have no profile action to extend. Metadata commands and
native validation policy are described in {doc}`catalog` and {doc}`cli`.

## Failure matrix

| Situation | What the caller gets |
| --- | --- |
| A document fails validation | An `INVALID` validation result with its diagnostics. The executor evaluates the transform's inputs before checking gates, so named bindings remain inspectable even when a gate blocks the transform and its downstream actions. |
| A gated transform consumes an invalid binding | The binding remains inspectable and the transform is `BLOCKED`. |
| A selector allows zero occurrences | The occurrence import and validation actions are `EXECUTED` with `NOT_EVALUATED` validity. |
| An optional capability is missing | The adapter raises `CapabilityUnavailable`. A matching fallback tries the next alternative; otherwise `PipelineExecutionError` carries remediation. |
| A resource policy refuses a read, or an action sees malformed input | `PipelineExecutionError` preserves the cause and a `partial_result` with completed work. |
| A destination key is missing, unexpected, or duplicated | Missing or unexpected keys raise `DestinationError` before an adapter runs. Reusing a key across sinks raises `PlanDefinitionError` at `build()`. |
| An adapter rejects an input shape or conversion, or receives an incompatible view | An operational `PipelineExecutionError` preserves the adapter's failure and `partial_result`. |
| Format candidates tie or no source selection was made | Inspection reports `ambiguous` candidates and selects none; routes and CLI require an explicit selection (CLI exit 2) and execute nothing. |
| A route is blocked (unavailable provider, missing port, unaccepted loss) | The candidate stays listed with remediation; `run_route` raises `RoutePlanningError` (`route-blocked`) before any transform. |

The executor runs sequentially, performs no network access of its own, and
writes durable output only through explicit sinks. Plan identity records
structure, adapter kinds, and configuration digests; it does not distinguish
compiled schemas. Use the run's provenance to inspect its adapter IDs and
resource hashes.

## Document associations on a route

{doc}`associations` is the complete guide to discovery, resolution,
deduplication, and limits; this section is only the seam where a compiled
association program meets a plan or route.

An explicit {py:class}`~pyxsd.associations.HintMode` decides what happens:
`OFF` adds nothing, `INSPECT` reports associations with zero reads, and
`ADDITIVE` or `DOCUMENT` resolve selected associations through the
caller's resource policy. {py:func}`~pyxsd.associations.discover` inspects
those associations without resolving anything, and
{py:class}`~pyxsd.associations.AssociationCompiler` compiles them into the
immutable program below. The compiled
{py:class}`~pyxsd.associations.AssociationProgram` composes with profiles
without replacing them: a supplied profile stays authoritative by identity
(`program.profile is profile`, actions unchanged), and program validations
append in stable `association-NNNN` order on top of it. The program carries
resolved URIs, digests, and record IDs, not bytes, so enabled resources are
re-read through the authorized catalog/policy path when a plan is compiled
or a route is materialized, and every byte is digest-checked against the
recorded SHA-256. Substituted bytes fail as `resource-changed` instead of
reaching a validator. Document catalogs, loaded only with the separate
`allow_document_catalogs` opt-in, affect only association resolution, never
authoritative profile resources. D5 errors keep their identity across this
seam: {py:class}`~pyxsd.associations.AssociationResolutionError` preserves
codes such as `association-resource-denied`,
`association-resource-unavailable`, `association-language-unsupported`,
`association-language-ambiguous`,
`association-root-evidence-unavailable`, and
`association-href-unsupported-scheme`, with the failing association's
location, the partial report (issues and group decisions included), and
remediation; {py:class}`~pyxsd.associations.AssociationLimitError` likewise
keeps its budget evidence. They surface as CLI exit 3 and the MCP
operational-error envelope with the D5 code intact.

Stylesheet candidates follow the same explicit path. An enabled candidate
becomes a selectable built-in XSLT route edge (or maps to a matching
catalog transform); a disabled candidate stays visible as a blocked route
with its unsupported reason and remediation and never executes or becomes a
validation. A fragment-only candidate names embedded content, so it is
never fetched as an ordinary file: it stays blocked with
`embedded-stylesheet-unsupported` remediation until embedded stylesheet
resolution is selected explicitly.

Route identity includes the association inputs that can change the result:
source identity and digest, document base URI, each association PI
target/content pair (the full association processing-instruction
target/content, even for ignored or malformed instructions), resolved
validation and stylesheet URIs, digests, and record IDs, the authoritative
profile selection, the association mode and selection, the ordered
transform IDs, the required gates, and the target format. When the document
carries a resource package, identity also includes canonical package-member
metadata: every member's logical URI, digest, and declared media type, sorted
by logical URI so admission order does not affect the ID. Inputs without a
package omit that component. Provider availability or an observed provider
version does not change the route ID; capability is rechecked at execution
instead.

## References

- {doc}`validation`: XSD reports, issue codes, and source occurrences.
- {doc}`relax-ng` and {doc}`schematron`: native grammar and rule reports.
- {doc}`nvdl`: strict NVDL dispatch compiled into a processing plan.
- {doc}`associations`: policy-gated document association discovery and
  immutable association programs.
- {doc}`data-model`: XDM and XPath.
- {doc}`formats`: packaged DOCX, EPUB, and compressed MusicXML input, HTML
  recovery, sandboxed Pandoc AST routes, and adapter boundaries.
- {doc}`schemaless-data` and {doc}`data-workflows`: native JSON, TOML, and
  YAML, JSON Schema, and application workflows.
- {doc}`xml-security`: parser and resource policy.
- {doc}`pyxsd.pipeline API <autoapi/pyxsd/pipeline/index>`: supported imports,
  adapters, results, and errors.
