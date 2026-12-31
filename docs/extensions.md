# Mixin extensions

**Mixin extensions** attach your own Python classes to pyxsd bindings:
to XSD classes built from type declarations, to stable RELAX NG projection
routes, to lexical schemaless XML nodes, or to explicit read-only occurrence
views (`XmlView` for XML, `NativeView` for JSON, TOML and YAML occurrences).
Direct methods become ordinary Python methods on the bound object; view
methods are reached through `doc.view_at(...)`, and `doc.methods_at(...)`
describes both surfaces without invoking them. Decorators publish selected
methods as operations and declare independent additive validation rules.

On XSD the classes pyxsd generates live in `schema.classes`, built at
compile time from type declarations. A legacy `__pyxsd_validate__` convention
method can also add findings to the XSD report without changing base XSD
validation.

The motivating case is a method the schema cannot express. A generated
`Patient` class knows how to bind `name` and `diagnosis`; a mixin
teaches it to label itself:

```python
from io import StringIO

from pyxsd import Extensions, Schema

ext = Extensions()


@ext.for_type("Patient")
class PatientMixin:
    def label(self):
        return f"{self.name} — {self.diagnosis}"


schema = Schema.compile(StringIO(XSD), extensions=ext)
document = schema.parse(StringIO(XML))
document.root.label()  # a plain method, callable on the bound instance
```

## Passing a registry to compile

An {class}`~pyxsd.extensions.Extensions` instance is a standalone,
per-compile registry — there is no global registry state. Register
mixins on it, then pass it to `Schema.compile`:

```python
ext = Extensions()
ext.for_type("Code", mixin=CodeMixin)
schema = Schema.compile("schema.xsd", extensions=ext)
```

Registration is **compile-time only**: the registry is read while the
classes are built. Mutating the registry after a compile leaves that
compile's classes untouched, and pyxsd never patches classes at runtime.
Recompiling with the same registry rebuilds the classes with the mixins
folded in (every compile produces fresh classes anyway). That includes
path selectors: their resolution cache is per compile — keyed by the
compile's schema, weakly, so a reused registry re-resolves each path
against the new declaration tree instead of answering with a stale
predicate from the previous one.

## Registering a mixin

Every registration method has two equivalent forms. Without a `mixin`
argument it returns a decorator that registers the decorated class:

```python
@ext.for_type("Patient")
class PatientMixin: ...
```

With `mixin=` it registers directly and returns nothing, which suits
mixins that live elsewhere:

```python
ext.for_type("Patient", mixin=PatientMixin)
```

## Selectors and bindings

The five original XSD declaration selectors compile to a predicate over the
schema's type declarations immediately, so an instance can be built before
any schema exists. An ordinary XSD selector that matches nothing is
**silent** — a schema compiles fine when `for_type("DoesNotExist", ...)` matches
nothing. Only `for_path` fails loudly on an unresolved path (see
[Path selectors](#path-selectors)).

| XSD selector | Matches |
| ------------ | ------- |
| `for_type(name)` | The type declaration named *name* — a plain local name (`"Code"`) or a Clark name (`"{uri}Code"`). |
| `for_namespace(uri)` | Every type declared in namespace *uri*. An empty or `None` URI selects declarations that have no namespace. |
| `for_kind(kind, derived_from=...)` | Types of *kind* — `simpleType` or `complexType` (case-insensitive). With *derived_from*, only types whose XSD base is the named type; the base name is matched by local spelling (a prefixed or Clark spelling contributes its local part). |
| `for_path(path)` | The type of the element at an instance *path* from the document root down (see below). |
| `where(predicate)` | Every type declaration whose element representative satisfies *predicate* — the escape hatch for anything the named selectors cannot say. |

Additional selectors target other bindings or explicit views:

| Selector | Supported bindings | Match scope and receiver |
| -------- | ------------------ | ------------------------ |
| `for_element(name, fallback=None)` | RELAX NG (`rng`), schemaless XML (`xml`) | Exact expanded element name (Clark or local). RELAX NG stable routes receive a direct method; `fallback="view"` also applies the mixin to generic `RelaxNGElement` occurrences through an `XmlView`. |
| `for_route(route_id)` | RELAX NG (`rng`) | One stable route ID from `pyxsd.relaxng.introspection` route components. Direct generated route class only; never falls back to a view. |
| `for_node(path=..., predicate=...)` | Schemaless XML (`xml`) | Lexical nodes by absolute Clark path (one-based indices) or predicate over the unmodified node. Direct lexical node, combined with `NodeMapping`. |
| `for_occurrence(path)` | XSD, RELAX NG, schemaless XML (`xsd`, `rng`, `xml`) | View-only: matching absolute element occurrences receive an `XmlView` subclass. |
| `for_pointer(pointer)` | JSON, TOML, YAML (`json`, `toml`, `yaml`) | View-only: RFC 6901 instance pointer (`""` for the root) receives a `NativeView` subclass. |
| `for_schema(resource, schema_pointer)` | JSON Schema JSON (`json`) | View-only: proven applications of schema `resource` (`None` for an anonymous root) at resource-local `schema_pointer`. Requires JSON Schema guidance; absent or unproven applications do not match. |

Pass `extensions=` (and optionally `extension_policy=`) to `Schema.compile`,
`relaxng.compile` (alias `RelaxNGSchema.compile`), `pyxsd.schemaless.parse_xml`,
`from_json`, `from_data`, `from_toml`, `from_toml_data`, `from_yaml`, or
`from_yaml_stream`. A snapshot of the builder is frozen before compilation or
input reading, so mutating the builder afterwards never changes an existing
compiled schema, document or stream. YAML stream members share one snapshot
applied independently to each member.

`selector.receiver` is `"direct"` or `"view"` and `selector.bindings` lists
the binding keys the selector supports. Passing a selector to a binding it
does not support fails at snapshot time with `PyXSDError`; `include()` groups
mixins by class identity (`only=`/`exclude=`), and a library with variants for
several bindings should select one target group before snapshotting.

### Required matches and unmatched inspection

Every registration accepts `required=True` (default `False`). For XSD
declaration selectors and RELAX NG direct `for_element`/`for_route`, a
required match must resolve at **compile** time, not occur in every document.
For `for_occurrence`, `for_pointer` and `for_schema`, a required occurrence or
application must exist when a document **loads**. Legacy XSD ordinary
selectors and `for_path` keep their legacy error behavior. Optional direct
misses on XSD and RELAX NG are visible through `schema.unmatched_extensions`
(evaluating declaration selectors, never an instance); view misses are
conditional by nature and are reported per occurrence by `methods_at`.

```python
@ext.for_namespace("http://example.com/cda")
class CdaMixin: ...


@ext.for_kind("complexType", derived_from="Patient")
class PatientLikeMixin: ...


@ext.where(lambda er: er.name in ("Patient", "Dead"))
class LongNameMixin: ...
```

## Path selectors

`for_path` names element declarations from the document root down,
every segment a local element name:

```python
ext.for_path("/ClinicalDocument/recordTarget/patient", mixin=PatientMixin)
```

The final segment's declaration contributes the selected type: its
inline anonymous type when one is declared, else the referenced global
type. Matching is by declaration identity, not by name — two same-named
local elements (`/Root/a/shared` and `/Root/b/shared`) select different
mixins even though their anonymous types collide in name.

Paths resolve at class-building time, once per compile, against the
composed declaration tree — so the registry can hold paths before the
schema is compiled, and a registry reused for another compile resolves
its paths again against that compile's tree. A path that cannot resolve
fails the **compile** with `PyXSDError`, naming the offending path:

- a segment that matches no element declaration in the traversal so
  far;
- a path continuing into a child declared on the **base** of an
  extension-typed element — traversal stays within each element's own
  content model and does not follow the base chain;
- a final segment typed by a builtin (`type="xs:string"` supplies no
  schema-declared type for a mixin to ride on), or an empty or
  ambiguous path.

## Ordering and dedup

**Registration order is precedence: a later registration outranks an
earlier one.** When several mixins match one type, they fold in with
the most recently registered first, and that order is their position in
the class's MRO — on a member both mixins define, the later-registered
one wins.

A mixin matched by several selectors appears once, at its
highest-precedence position; dedup is by identity (two same-named
distinct classes are two mixins).

```python
ext.for_type("Code", mixin=SharedMixin)
ext.for_namespace("http://example.com/a", mixin=SharedMixin)
# SharedMixin is in the generated class's MRO exactly once.
```

## Where mixins sit in the MRO

A generated class's MRO runs: the generated class first, then the
mixins (highest precedence first), then the XSD derivation bases, then
{class}`~pyxsd.schema_base.SchemaBase`. Two consequences, both
deliberate:

- **Mixin methods override inherited members.** A mixin defining
  `kind()` sits in front of the XSD base chain, and `super().kind()`
  reaches the base's implementation — mixins compose with XSD
  derivation the way any Python class does.
- **Mixins never shadow generated descriptors.** The generated class
  is first in the MRO, so its own `__dict__` — the attribute and
  element descriptors the binder routes through — always wins. A mixin
  that declares `id = "MIXIN"` on a type with an `id` attribute does
  not break binding; the mixin's member stays buried in its base and
  the descriptor keeps working.

Derived types see their bases' mixins through the MRO: a mixin
registered for `Patient` is a base of the generated `Inpatient` too.

A **union** simple type's class carries its mixins the same way: the
mixins sit between the union class and the union machinery
(`XsdDataType`), so a mixin's methods are callable on the union's
validated values and its hook runs on them, while the union's own
member-trying construction stays in charge.

## The `__pyxsd_validate__` hook

A mixin may define the convention method `__pyxsd_validate__(self)`,
returning findings that pyxsd appends to the instance report. The
contract, exactly as implemented:

- **The hook runs after base validation, on successfully constructed
  values only.** It adds findings on top of the XSD report, never
  replaces it. A value that fails its XSD type (or is dropped, or is
  bound as a raw/unvalidated fallback under a lax parse mode) runs no
  hook.
- **Call sites:** element instances (complex, simple-content, and bare
  simple-typed elements alike) and converted attribute values. A
  defaulted or fixed attribute value flows through the attribute
  descriptor too, so the hook fires for it as well.
- **Findings.** The hook may return an iterable of findings, a bare
  finding, or `None`. `None` and empty iterables produce no findings;
  a bare `str` or single `ValidationIssue` counts as that one finding,
  and any other non-iterable return — `0` and `False` included — is
  reported as one unsupported finding rather than treated as an empty
  result:

  - a plain `str` becomes an **error** with code
    `extension-validation`;
  - a {class}`~pyxsd.validation.ValidationIssue` keeps its own
    severity, code, and message — its `phase` is forced to
    `"instance"`, and `element` is filled from the declaring name
    (the element or attribute the value belongs to) when the issue
    carries none;
  - any other finding type is recorded as one `extension-error`
    naming the unsupported type, and the rest of the findings are
    still processed.
- **Exception isolation.** A hook that raises — or raises while its
  findings are being consumed — becomes exactly one `extension-error`
  issue; binding continues.
- **Where findings land:** the active parse's
  {class}`~pyxsd.validation.ValidationReport` (`Document.report`).
  Outside a parse — for instance on a post-parse attribute write —
  findings are logged, like every other assignment-time diagnostic.

The binder checks for `__pyxsd_validate__` with one `getattr` per constructed
value, whether or not the type defines a hook.

## Example: a URI type with a method and a hook

A `ServiceUri` simple type restricting `xs:anyURI` — base validation
still owns the lexical space — carrying a plain `fetch()` method and a
hook that flags relative URIs as errors and plain `http` as a warning.
The mixin is registered once and applies to the type wherever it
appears: element text and attribute values.

```python
from io import StringIO

from pyxsd import Extensions, Schema
from pyxsd.validation import IssueSeverity, ValidationIssue

SCHEMA = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
    xmlns:m="http://example.com/u" targetNamespace="http://example.com/u"
    elementFormDefault="qualified">
  <xs:simpleType name="ServiceUri">
    <xs:restriction base="xs:anyURI">
      <xs:pattern value="\\S*"/>
    </xs:restriction>
  </xs:simpleType>
  <xs:complexType name="Resource">
    <xs:simpleContent>
      <xs:extension base="m:ServiceUri">
        <xs:attribute name="ref" type="m:ServiceUri"/>
      </xs:extension>
    </xs:simpleContent>
  </xs:complexType>
  <xs:element name="resource" type="m:Resource"/>
</xs:schema>"""

ext = Extensions()


@ext.for_type("ServiceUri")
class UriMixin:
    def fetch(self):
        return f"fetched:{self}"

    def __pyxsd_validate__(self):
        parsed = self.to_parsed_uri()
        findings = []
        if not parsed.scheme and not parsed.netloc:
            findings.append(f"the service URI {str(self)!r} has no host")
        if parsed.scheme == "http":
            findings.append(
                ValidationIssue(
                    IssueSeverity.WARNING,
                    "insecure-scheme",
                    f"the service URI {str(self)!r} uses plain http",
                )
            )
        return findings


schema = Schema.compile(StringIO(SCHEMA), extensions=ext)
document = schema.parse(
    StringIO(
        '<m:resource xmlns:m="http://example.com/u" ref="relative/path">https://host/x</m:resource>'
    )
)

print(document.root.fetch())  # fetched:https://host/x
print(document.root.ref.fetch())  # fetched:relative/path
print(document.report.has_errors)  # True — the ref value has no host
```

The report carries the hook's error (`extension-validation`,
`element="ref"`, phase `instance`) while base `xs:anyURI` validation
runs untouched. The `https://host/x` text produces no finding, and a
plain-`http` value would produce a warning with code
`insecure-scheme` instead.

## Publishing operations and inspecting members

`pyxsd.operation` (`@operation`) marks a public synchronous method for
**publication** as a callable operation (or marks a standalone function for
`ext.register_operation(selector, function)`). Ordinary undecorated public
methods remain ordinary Python methods on the bound object, but are **not**
published operations. Prefixing a name with `_` keeps it private from both
`members` and `operations`.

`ext.describe()` returns a data-only, frozen `ExtensionInventory`:

- `members` lists winning public Python `method`, `property` and `attribute`
  names per identical-selector group; `declaration` is a descriptive Python
  qualified name, not an executable import path.
- `operations` lists `OperationSpec` records for `@operation` winners only,
  with checked parameter/result contracts (`OperationType`), defaults and
  examples. Unsupported wire signatures or defaults raise `TypeError` at
  `describe()` time; ordinary Python-only methods have no wire restriction.
- `selectors` holds redacted selector records (`where`/predicate functions
  appear as `"predicate"`); `registration` indexes into `selectors`.
- `rules` and `prerequisites` describe decorated validation rules.

**Precedence and publication are distinct.** Within one receiver's method
set, later matching registrations outrank earlier ones, deduplicated by class
identity, and Python's C3 MRO plus `super()` apply. Generated XSD descriptors
and RELAX NG route fields win over same-named mixin members on the direct
class. An **undecorated override** of an `@operation` method keeps the winning
ordinary Python method (visible in `members` and in stubs) but revokes
`@operation` publication (`operations` no longer contains it, so a lower-priority
decorated method cannot inherit permission). A method name hidden by a generated
descriptor is likewise absent from the winning members. Inspection never calls
a property getter or a class descriptor's `__get__`.

## Occurrence views and document inspection

`doc.view_at(address)` returns a read-only explicit view of one occurrence:
an `XmlView` for XML documents (address syntax is absolute Clark names with
one-based same-name indices, e.g. `/{ns}items/{ns}item[2]`) or a `NativeView`
for JSON, TOML and YAML documents (address syntax is an RFC 6901 pointer such as
`""` or `/items/1`). `doc.methods_at(address)` resolves the actual winning
methods, properties and attributes **separately on the direct node and the view
receiver** and returns an `ExtensionInventory`:

- `member.selector.receiver` (`"direct"` or `"view"`) is authoritative for how a
  member is reached: direct members are called on `doc.root`/`view.node`, view
  members on the object returned by `view_at`. On a generic RELAX NG
  `for_element(..., fallback="view")` occurrence, `RelaxNGDocument.methods_at`
  reports `receiver="view"` even though the frozen builder selector's receiver
  was `"direct"`.
- `operations` and `rules` in the returned inventory reflect the document's
  effective `ExtensionPolicy` (for example `operations="off"` yields no
  `operations`), while `members` still lists Python methods that exist on the
  receiver. `operations="off"` gates external invocation, never ordinary direct
  Python calls.

XML `XmlView` exposes `.document`, `.location`, `.node` (the real bound element,
with its own direct methods and setters), `.name`, `.children`, `.text` and
`.tail`. Views do not proxy direct node methods or arbitrary node attributes,
and do not accept data setters. If a sibling or root is replaced or lexical
content changes, a held `XmlView` raises `PyXSDError` on access; look it up
again to get a fresh view.

An occurrence method on an `XmlView` can also call `self.document.querySelector(...)`
or `self.document.querySelectorAll(...)` (see {ref}`css`) to find related
elements anywhere in the owning XML document with CSS selectors, or inspect
`style` attributes and stylesheets with `pyxsd.css`. Pass `self.node` when a
bound node method expects the real element rather than the view. Operation
results exposed through `call_operation`, the CLI, and MCP must be JSON-serializable
values such as counts, strings, or booleans rather than bound element objects.

Native `NativeView` exposes `.document`, `.location` (`NativeLocation`, with
`document_index` for YAML stream members), `.pointer`, `.value()` (and
`.value(typed=True)` on JSON and TOML; YAML raises `TypeError` for typed reads),
and `.applied_schemas` (distinct `AppliedSchema(resource, schema_pointer)`
records for proven JSON Schema applications) with `.schema_coverage_complete`.
`pyxsd.lexical_attribute(receiver, name)` reads a stored lexical XML attribute
by expanded name from a bound element or `XmlView` without applying schema
defaults to an absent value. Native pointer methods attach to the exact pointer,
so equal values or two YAML aliases at different pointers can have different
methods. Extensions do not flow into a transform result, a re-projection or an
unrelated parse unless supplied there explicitly.

### Native caller example (JSON pointer and schema views)

```python
from pyxsd import Extensions, operation
from pyxsd.schemaless import from_json


class ItemOps:
    __slots__ = ()

    @operation
    def doubled(self, factor: int = 2) -> int:
        """Scale the item's n value."""
        return self.value()["n"] * factor


ext = Extensions(collection="demo", revision="1")
ext.for_pointer("/item", mixin=ItemOps)

doc = from_json('{"item": {"n": 21}}', extensions=ext)
view = doc.view_at("/item")
assert view.doubled() == 42
assert view.doubled(factor=3) == 63
inventory = doc.methods_at("/item")
assert [spec.name for spec in inventory.operations] == ["doubled"]
assert inventory.operations[0].selector.receiver == "view"
assert doc.value_at("/item") == {"n": 21}
```

### XML caller example (direct and occurrence view methods)

```python
from io import StringIO
from pyxsd import Extensions, lexical_attribute, operation
from pyxsd.schemaless import parse_xml

XML_DOC = '<s:rect xmlns:s="urn:s" w="3"><s:code>R1</s:code></s:rect>'


class RectMethods:
    __slots__ = ()

    def width(self) -> int:
        return int(lexical_attribute(self, "w") or 0)


ext = Extensions()
ext.for_element("{urn:s}rect", mixin=RectMethods)


class TagView:
    __slots__ = ()

    @operation
    def describe_tag(self) -> str:
        return self.name.rsplit("}", 1)[-1]


ext.for_occurrence("/{urn:s}rect", mixin=TagView)

doc = parse_xml(StringIO(XML_DOC), extensions=ext)
view = doc.view_at("/{urn:s}rect")
assert view.node.width() == 3
assert view.describe_tag() == "rect"
assert not hasattr(view.node, "describe_tag")
receivers = {m.name: m.selector.receiver for m in doc.methods_at("/{urn:s}rect").members}
assert receivers == {"width": "direct", "describe_tag": "view"}
```

## Additive validation rules and `ExtensionPolicy`

Decorated checks are independent of operations and of legacy hooks:

- `@pyxsd.validation_rule(local_id, requires="typed")` on a mixin method targets
  its matched occurrence and receives that receiver. `requires="typed"` runs
  only on current valid typed evidence; `requires="lexical"` allows checks on
  available lexical input. Return an iterable of
  {class}`~pyxsd.validation.ValidationIssue` (`None` or an empty iterable means
  no findings; an issue without a location defaults to the matched occurrence).
- `ext.for_document(function)` registers a `@validation_rule`-decorated function
  receiving the whole document, for cross-element or cross-value checks.
  Rules are deduplicated by `(collection, revision, local_id)`; redefining a
  rule under a different function requires `ext.replace_rule` or
  `for_document(..., replace=True)` rather than silent overwrite.

`ExtensionPolicy` is an immutable selection record, and `extension_policy="off"`
is accepted as a shorthand on binding entry points (or a resolved policy on
`Extensions(extension_policy=...)` acting as a floor a caller override cannot
relax):

| Field | Choices | Effect |
| ----- | ------- | ------ |
| `operations` | `"off"`, `"auto"` (default), `"selected"` | External operation availability (`off` blocks published calls only; Python methods stay callable). `"selected"` enables only `operation_ids`. |
| `extension_validation` | `"off"`, `"report"` (default), `"enforce"` | Disable new rules, run and report separately, or also enforce them in `doc.validation.require_valid()`. |
| `collections` | `"defaults"` (default) or tuple of `collection@revision` IDs | Which collection IDs participate. |
| `operation_ids` | tuple of IDs | Included operation local names or `collection@revision#name` names. |
| `rule_ids` | tuple of IDs | Additive **mandatory** rule evaluations (a bare local ID must be unambiguous). |
| `exclude` | tuple of IDs | Excluded IDs; cannot exclude an explicitly included ID. |

An explicit Python `Extensions` registry defaults to `ExtensionPolicy()`
(`operations="auto"`, `extension_validation="report"`); passing no registry and
no policy leaves automatic catalog behavior off. `operations="off"` never
disables `@validation_rule` checks.

`doc.report`, `doc.is_valid` and `doc.require_valid()` keep their base grammar /
source meanings. The combined result is `doc.validation`
({class}`~pyxsd.extension_validation.ExtensionValidation`): `base_valid`
(`None` for schemaless inputs with no base grammar), `base_report`, `report`
(the separate rule-stage report), `rules_valid` (`True`/`False`/`None` when
disabled, incomplete or stale), `effective_valid` (`None` when not established
or inapplicable), `status` (`"disabled"`, `"complete"`, `"incomplete"` or
`"stale"`), `current` and `required_incomplete`. In `"report"` mode rule errors
are visible in `doc.validation.report` and `rules_valid=False` without failing
`effective_valid`; in `"enforce"` an error-level rule violation fails
`effective_valid`. `doc.validation.require_valid()` raises `ValidationError`
for a failed base or enforced violation, and
`pyxsd.extension_validation.ExtensionValidationIncompleteError` for stale
evidence or a failed mandatory (`rule_ids`) evaluation. Editing a bound XML
document makes its prior result `status == "stale"`; `revalidate()` computes a
fresh result on the revalidated document while legacy revalidation retains the
schema's compile-time selection. New rules never mutate `doc.report` and never
turn a grammar result into a semantic verdict.

The legacy XSD `__pyxsd_validate__` hook above is **not** a decorated rule: it
still runs its single MRO lookup on constructed XSD values (not attribute
pins or view mixins) and appends to `doc.report`, whereas `@validation_rule`
checks run once per `(collection, revision, rule ID, occurrence)` plus document
rules after base validation and attach to `doc.validation`. Do not decorate a
method with both mechanisms expecting deduplication.

For how direct and view methods appear in full and compact stubs, see
{doc}`stubs`; for `methods_at` selectors on RELAX NG routes see {doc}`relax-ng`.

## Catalog, CLI, pipeline and MCP surfaces

Python selectors and policies are shared by every other surface rather than
reimplemented there:

- **Python invocation and rules:** `pyxsd.operation_service.describe_operations`
  and `call_operation` resolve published operation IDs against the authorized
  inventory and the receiver's winning declaration, bind once per batch, and
  return ordered `OperationBatch` items with exact locations, revisions and
  attributed failures. `pyxsd.pipeline.adapters.project_rule_diagnostics`
  projects `ExtensionValidation` findings without dropping `details` or
  `location_precision`.
- **Pipelines:** selected profiles compile with frozen extension rows on
  validation/bind actions. `PipelineResult.validations` and
  `ActionResult.validations` retain native rule stages; report-mode findings
  stay visible in reports without blocking output, while enforce-mode
  violations and incomplete required checks gate before transform or sink
  output.
- **CLI:** `pyxsd catalog list` / `show` and `pyxsd operations describe` and
  `pyxsd operations call` expose discovery and checked calls, and `pyxsd validate
  INPUT --target REF` (with the policy flags in {doc}`cli`) validates and
  prints the combined `base_valid` / `rules_valid` / `effective_valid` payload.
- **MCP:** `pyxsd_describe_operations` and `pyxsd_call_operation` extend
  capability and query discovery links; `pyxsd_validate_document` and
  `pyxsd_validate_documents` add catalog `target` (including native targets)
  and policy narrowing, retain nonempty rule findings even on base success,
  and pair with `pyxsd_explain_issue` and `pyxsd_query_document` `location`
  after workspace release. See {doc}`mcp` for the full wire contract and
  {doc}`mcp-deployment` for launch grants and worker boundaries.

In every surface, static metadata and discovery never execute suppliers or
acquire resources; active rule execution and supplier-backed calls require
explicit authorization (`trusted-local` and launch grants on MCP). Schematron
is a separate processor and never runs inside generic XML validation tools.

CSS selectors and `pyxsd.css` inspection inside published operations run
under these same supplier trust and operation authorization controls. They do
not add a general CSS selector query parameter to CLI or MCP requests.

## What extensions are not

- **No post-compile extension of classes.** Registration is frozen for a
  compile; there is no runtime class patching and no way to fold new mixins
  into classes a compile already built (occurrence views attach at view lookup).
- **No overlay folding.** The overlay mechanism
  (`Schema.compile(..., overlay=...)`, see {doc}`architecture`) is
  untouched: overlays do not fold mixin members, and a mixin's members
  are not overlay code. An overlay's own class members and generated
  descriptors still win over mixin members on that class.
- **No builtin-type extension on XSD declaration selectors.** `for_type`,
  `for_namespace`, `for_kind` and `where` match schema-declared XSD types, so
  `xs:string` and its siblings cannot carry a type mixin. To run code near a
  builtin-typed element, use an element selector or a view selector such as
  `for_element` or `for_occurrence` where that binding supports it.

See {doc}`validation` for the report the hook feeds, {doc}`binding`
for the parse modes that decide what a failed value binds as, and
{doc}`api` for the `Extensions` reference.
