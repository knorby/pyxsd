(associations)=

# Document associations: discovery, policy-gated resolution, and immutable programs

```{eval-rst}
.. meta::
   :description: Discover xml-model, XSD instance-hint, stylesheet, and OASIS catalog associations without resolving them, then compile an immutable, policy-gated program under an explicit hint mode.
```

## What association discovery enables

Documents often name their own schemas, stylesheets, and catalogs in the
prolog. {py:func}`~pyxsd.associations.discover` reads those declarations
without resolving, fetching, compiling, or executing anything, and reports
every accepted association and every malformed, unsupported, or ignored
finding in examination order. {py:class}`~pyxsd.associations.AssociationCompiler`
then turns the report into an immutable
{py:class}`~pyxsd.associations.AssociationProgram` under an explicit
{py:class}`~pyxsd.associations.HintMode`: the default mode only inspects,
and only the resolving modes read resources — through the caller's
resource policy when one is supplied, and local files only (remote
references denied) otherwise. The supported import root is
`pyxsd.associations`; internal resolver and prolog helpers are not
public API.

## Inspect a document, then compile its associations

This example is dependency-free and offline. Discovery reports the
`xml-model` instruction, the `xml-stylesheet` instruction, and the XSD
instance hint; compiling with default settings inspects them without
fetching:

```python
# guide-example: associations-inspect
from io import BytesIO

from pyxsd.associations import AssociationCompiler, discover
from pyxsd.pipeline import DocumentProvenance, FormatRef, PipelineDocument, SourceRef
from pyxsd.xdm.nodes import XdmDocument

document = PipelineDocument(
    (
        XdmDocument.parse(
            BytesIO(
                b'<?xml-model href="invoice.xsd" '
                b'schematypens="http://www.w3.org/2001/XMLSchema"?>'
                b'<?xml-stylesheet href="invoice.xsl" type="text/xsl"?>'
                b'<invoice xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
                b'xsi:schemaLocation="urn:example invoice.xsd"/>'
            )
        ),
    ),
    FormatRef("text/xml"),
    provenance=DocumentProvenance(SourceRef("invoice.xml")),
)

report = discover(document)
program = AssociationCompiler().compile(document)

assert [type(a).__name__ for a in report.associations] == [
    "XmlModelAssociation",
    "StylesheetAssociation",
    "XsdAssociation",
]
assert program.validations == ()
assert program.stylesheets[0].enabled is False
assert program.profile is None
```

Read `report.associations` for accepted declarations in report order —
prolog associations in prolog order, then XSD attribute associations in
attribute-pair order — `report.issues` for malformed or ignored findings,
and `report.decisions` for the per-association `xml-model` group decisions.
The typed views `report.catalogs`, `report.xml_models`,
`report.stylesheets`, and `report.xsd_associations` return each kind in
order.

## Hint modes

{py:class}`~pyxsd.associations.AssociationSettings` carries the mode;
its defaults are `hints=HintMode.INSPECT`, `group=None`, and
`allow_document_catalogs=False` with default
{py:class}`~pyxsd.associations.AssociationLimits`.

| Mode | Validations in the program | Stylesheet candidates | Document catalogs | Reads |
| --- | --- | --- | --- | --- |
| `OFF` | none | none | never loaded | none |
| `INSPECT` | none (reported only) | disabled, lexically resolved | never loaded | none |
| `ADDITIVE` | selected associations resolved and appended | fetched and confirmed when supported | loaded only with the separate opt-in | through policy |
| `DOCUMENT` | exactly like `ADDITIVE` with a profile; document-only without one | same as `ADDITIVE` | same as `ADDITIVE` | through policy |

`OFF` discards every program addition and returns the caller's profile
unchanged. `INSPECT` reports schema associations in the report while
keeping validations empty and stylesheet candidates disabled, with zero
catalog, resolver, policy, transport, or content reads. `ADDITIVE` and
`DOCUMENT` resolve selected associations through policy. `DOCUMENT` with a
supplied profile behaves exactly like `ADDITIVE` and never replaces that
profile.

## `xml-model` associations

A prolog `xml-model` instruction with a nonempty `href` becomes an
{py:class}`~pyxsd.associations.XmlModelAssociation`. The decoded `href` is
retained exactly as authored; `type` defaults to exactly
`application/xml` when the pseudo-attribute is missing, and missing
`schematypens`, `charset`, `title`, `group`, and `phase` are `None` while
present values — including an empty `group` — are retained exactly. Other
pseudo-attributes permitted by the W3C grammar are retained in the
read-only `extensions` mapping.

Supported schema languages are XSD, RELAX NG (including compact syntax),
DTD, Schematron, and NVDL. A known `schematypens` namespace declares the
language directly. Bare generic XML (`application/xml` or `text/xml`, after
media-type normalization) with no `schematypens` is supported in the narrow
discovery sense: its language is undetermined pending content evidence, not
ruled out. Unknown media types and unknown `schematypens`
namespaces are visible with `supported` false.

Use `<?xml-model href="note.dtd" type="application/xml-dtd"?>` to select
a DTD explicitly. There is no DTD schema namespace or filename inference.
An authorized pipeline can run a candidate-scoped check on the XDM input.
Use {doc}`dtd` to follow an authored `DOCTYPE` instead.

Group selection is exact: a requested group of `None` (or an empty string)
selects only missing or empty-group associations, while a nonempty group
selects only exact matches and never implicitly includes ungrouped
associations. Each accepted association records its outcome in `selected`
and a matching {py:class}`~pyxsd.associations.GroupDecision` in the report.
`phase` is retained for every language and forwarded only to Schematron by
later compilation stages.

Malformed pseudo-attributes and missing or empty `href` become
`AssociationIssue` findings instead of associations; budget exhaustion
still raises (see Limits).

## XSD instance hints

After the prolog associations, hints are read from the original root
element's `xsi:schemaLocation` pairs and `xsi:noNamespaceSchemaLocation`
attribute and appended as {py:class}`~pyxsd.associations.XsdAssociation`
values in attribute-pair order. For a `schemaLocation` pair the namespace
token is retained; the no-namespace hint carries `None`. The root element's
`xml:base` in effect for the hint is retained and preferred over the
document base during resolution. Hints are read without editing the XDM
tree, and discovery neither resolves nor compiles them. Malformed hints
become issues.

## Stylesheet associations

A prolog `xml-stylesheet` instruction becomes a
{py:class}`~pyxsd.associations.StylesheetAssociation`. The decoded `href`
is retained exactly, including fragment-only values. `type`, `title`,
`media`, and `charset` are `None` when absent and retained exactly when
present. `alternate` is true only for `alternate="yes"`, which discovery
accepts only with a nonempty `title`; unknown pseudo-attributes and invalid
`alternate`/`title` combinations become issues.

Discovery never selects a primary stylesheet from `alternate`, `title`,
`media`, or prolog position, and compilation never executes a stylesheet —
it never executes one automatically, and it produces only route
candidates. Advisory evidence follows the same table at every stage:
`text/xsl` and `application/xslt+xml` declare XSLT; a missing type and the
generic XML types are undetermined pending root evidence; every other media
type (including the empty string) stays visible with `supported` false and
is never treated as XSLT. A fetched candidate is enabled only when its
actual root evidence confirms XSLT; unsupported, fragment-only, and
unresolved candidates stay visible but disabled with a reason.

## OASIS catalog associations and ordering

An `oasis-xml-catalog` instruction must carry a nonempty `catalog`
pseudo-attribute and becomes a
{py:class}`~pyxsd.associations.CatalogAssociation` whose `catalog` value
discovery never catalog-resolves. Ordering follows the XML Catalogs
specification: the instruction must appear after the XML declaration,
before the document type declaration (the DOCTYPE boundary), and before any
URI-bearing association processing instruction. A late catalog instruction
is omitted from the report's catalogs with an `association-catalog-order`
ignored issue. Documents without lexical source cannot prove DOCTYPE
placement, so their catalogs stay visible with `ordering_valid=False` and
an `association-provenance-required` issue, and must not be loaded.

Loading document catalogs is a separate opt-in:
`allow_document_catalogs=True` is honored only in `ADDITIVE` and
`DOCUMENT` modes; `OFF` and `INSPECT` never load them. When enabled, only
ordering-proven document catalogs load, in processing-instruction order,
and they affect only association resolution — never authoritative profile
resources.

## Resolution: policy, reauthorization, and caller-first ordering

Enabled resolution runs inside a non-root compilation scope so a
document-authored hint can never become an application-selected root, and
every read uses `purpose="schema-hint"` through the caller's resource
policy when one is supplied (with no policy supplied, reads are local
files only and remote references are denied). Every occurrence of a
resource is re-read through the effective policy within one call, so
each read — including cached verified bytes — is reauthorized; a policy
revoked mid-call re-denies later occurrences instead of serving stale
approvals.

URI mapping is caller-first: caller/user OASIS catalogs first, then valid
document catalogs in processing-instruction order (only when the caller
enabled them), then canonical base-URI resolution and policy authorization.
A catalog-scoped policy alone never applies the caller resolver twice.
The document base comes from the document's explicit XDM base URI when
known; the report source is only a fallback identity.

A `catalog:` href on a validation or supported stylesheet association is
not a document href and fails with
`association-href-unsupported-scheme` (an unsupported stylesheet stays a
disabled candidate, href scheme notwithstanding). A fragment-only schema
href names no fetchable resource. Language outcomes are confirmed from explicit evidence
plus actual media and root evidence: an explicit declaration contradicted
by the root element is `association-language-ambiguous`, an unsupported
declaration is `association-language-unsupported`, and undetermined content
that cannot be parsed for root evidence is
`association-root-evidence-unavailable` instead of a guess. When the
language is already explicit, a root-evidence parse failure degrades to no
root evidence and never fails the association. Operational failures raise
{py:class}`~pyxsd.associations.AssociationResolutionError` carrying the
discovery report, the partially resolved result, the failing association
and its location, and display-only remediation. Unsupported stylesheets
remain disabled candidates rather than raising.

## Exact deduplication

Enabled resolution deduplicates only exact resolved action identities:
`(language, resolved canonical resource identity, namespace, phase,
canonical options)`. Identical associations discovered through different
syntaxes — for example an `xml-model` instruction and an XSD instance hint
naming the same schema — collapse into one
{py:class}`~pyxsd.associations.AssociationValidation` retaining every
source occurrence in its provenance. Different namespaces, phases,
languages, or engine options stay distinct even when the underlying bytes
are identical. IDs are stable `association-NNNN` values assigned in
selected-association order.

## The immutable program and profile precedence

An {py:class}`~pyxsd.associations.AssociationProgram` is immutable:
the program, its report, its validations, its stylesheet candidates, and
all four association variants are frozen dataclasses, sequences are tuples,
and `options` (like `xml-model` `extensions`) is a read-only mapping whose
mutation raises `TypeError`. Compilation never mutates its inputs.

A supplied profile is authoritative and frozen by identity:
`program.profile is profile`, and its actions are unchanged in every mode.
Program validations are ordered additions on top of the profile, never a
structural overlay or replacement. An `association-NNNN` ID colliding with
any profile action ID — including IDs nested in profile groups — raises
{py:class}`~pyxsd.associations.AssociationError` instead of overwriting
anything.

## Limits and operational errors

{py:class}`~pyxsd.associations.AssociationLimits` sets inclusive budgets:
`max_candidate_pis` (1024) bounds candidate processing instructions in one
document, `max_pseudo_attributes_per_pi` (64) bounds pseudo-attributes in
one instruction, `max_pi_content_characters` (65536) bounds one
instruction's content, `max_associations` (1024) bounds accepted
associations in one report, and `max_document_catalogs` (16) bounds
document-authored catalog hints. Observing exactly a configured value
succeeds; the next unit raises
{py:class}`~pyxsd.associations.AssociationLimitError` naming the budget,
the configured bound, and the observed count. Exhaustion never truncates a
report into apparently complete metadata. `AssociationLimits` rejects
non-positive and non-integer fields with `ValueError`.

Malformed associations are reported as issues by discovery; the exceptions
above stop an operation outright. Association compilation does not compile
schemas, execute stylesheets, or write output.

## Boundaries and later route consumption

Discovery and association compilation perform no DTD validation. There is
also no route selection: compilation does not select a route, choose a
primary stylesheet, or decide processing order beyond recording candidates
in report order — that is, no route selection happens here.

Later route planning consumes these results under two contracts. First,
association processing-instruction target/content belongs to
route/plan identity: the PI target/content pair is part of what a future route or plan
identity must distinguish, so two documents differing only in association
instructions must not collapse into the same route identity. Second, a
fragment-only stylesheet association names content embedded in its own
document; route planning must resolve it as embedded XSLT or expose it as
blocked with remediation, never by fetching it as a separate resource.
Until then, fragment-only candidates remain visible and disabled. This
layer adds no route, CLI, or MCP entry points for those decisions.

## References

- {doc}`pipelines`: the association seam in coordinated processing plans
  and profile precedence.
- {doc}`catalog`: catalog records, verified resources, and OASIS catalogs.
- {doc}`validation`: XSD reports, issue codes, and source occurrences.
- {doc}`xml-security`: parser and resource policy for untrusted input.
- {doc}`associations API <autoapi/pyxsd/associations/index>`: supported
  imports, compiler, program, and errors.
