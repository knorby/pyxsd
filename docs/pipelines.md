(processing-pipelines)=

# Coordinated processing pipelines

```{eval-rst}
.. meta::
   :description: Coordinate XSD, RELAX NG, Schematron, and JSON Schema checks in one Python plan, then gate transforms and write to explicit destinations.
```

## What coordinated plans enable

Validate one untouched document with several schema languages and keep each
validator's native report and independent view. A transform can read named
bindings, and explicit gates use the recorded validity to decide whether it
runs. You can check JSON embedded in selected XML nodes and trace each JSON
Pointer back to its source occurrence. A sink delivers the result to a
destination you choose.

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

The executor runs sequentially, performs no network access of its own, and
writes durable output only through explicit sinks. Plan identity records
structure, adapter kinds, and configuration digests; it does not distinguish
compiled schemas. Use the run's provenance to inspect its adapter IDs and
resource hashes.

## Document associations: the seam before a plan

A document can name its own schemas, stylesheets, and catalogs.
{py:func}`~pyxsd.associations.discover` inspects those associations without
resolving anything, and
{py:class}`~pyxsd.associations.AssociationCompiler` compiles them under an
explicit {py:class}`~pyxsd.associations.HintMode` into an immutable program
whose validations are ordered additions on top of an optional authoritative
profile. The default `INSPECT` mode performs no reads; `ADDITIVE` and
`DOCUMENT` resolve selected associations through the caller's resource
policy, with document catalogs loaded only under the separate
`allow_document_catalogs` opt-in. A supplied profile stays authoritative by
identity — `program.profile is profile` and its actions are unchanged —
while document associations never replace or overlay it. Association
compilation executes no stylesheet and writes no output; it produces the
inputs a plan or route can then consume. See {doc}`associations` for the
complete discovery, resolution, deduplication, limits, and
route-consumption matrix.

## What comes next

Catalog-driven resolution ({doc}`catalog`) and NVDL dispatch ({doc}`nvdl`)
build ordinary plans through the same run contract; transform routes and
providers are planned as additional ways to build and run processing plans.

## References

- {doc}`validation`: XSD reports, issue codes, and source occurrences.
- {doc}`relax-ng` and {doc}`schematron`: native grammar and rule reports.
- {doc}`nvdl`: strict NVDL dispatch compiled into a processing plan.
- {doc}`associations`: policy-gated document association discovery and
  immutable association programs.
- {doc}`data-model`: XDM and XPath.
- {doc}`schemaless-data` and {doc}`data-workflows`: native JSON and TOML,
  JSON Schema, and application workflows.
- {doc}`xml-security`: parser and resource policy.
- {doc}`pyxsd.pipeline API <autoapi/pyxsd/pipeline/index>`: supported imports,
  adapters, results, and errors.
