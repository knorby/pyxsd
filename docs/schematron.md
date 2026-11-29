# Native Schematron support

```{eval-rst}
.. meta::
   :description: Compile and validate standalone ISO Schematron schemas with pyxsd, inspect native outcomes, serialize SVRL or JSON, and apply explicit resource, phase, limit, and concurrency rules.
```

`pyxsd.schematron` is a native processor for standalone ISO Schematron
schemas. It compiles a schema once, validates documents against the compiled
schema, and returns a native report with typed outcomes, messages, diagnostics,
properties, and document provenance. The same report serializes to ISO SVRL,
deterministic JSON, or the shared {class}`~pyxsd.validation.ValidationReport`
used by the XSD and RELAX NG processors.

```{note}
Schematron is a separate schema language with its own compiler and report
type. The XSD entry points remain `pyxsd.compile` / `pyxsd.Schema`; use
`pyxsd.schematron.compile` / `schematron.SchematronSchema` for Schematron.
```

(schematron-quick-start)=

## Quick start

A schema source is a local path, bytes-like value, or readable text/binary
stream. An instance may be any of those raw forms, an XDM document or subtree,
or a captured common `Document`. A `str` is a path, never inline XML, so pass
`b"<order/>"` or a stream for an in-memory document.

```python
from pyxsd.schematron import compile as compile_schematron

SCHEMA = b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron">
  <pattern id="order">
    <rule context="/order">
      <assert id="positive-total" test="total > 0">Total must be positive.</assert>
      <report id="large" test="total > 100">Large order: <value-of select="total"/>.</report>
    </rule>
  </pattern>
</schema>"""

INSTANCE = b'<order total="0"/>'

schema = compile_schematron(SCHEMA)
report = schema.validate(INSTANCE)

assert report.is_valid is False
assert [outcome.check_id for outcome in report.outcomes] == ["positive-total"]
assert report.to_validation_report().issues[0].code == "schematron-failed-assert"
assert "svrl:failed-assert" in report.to_svrl()
assert '"kind": "failed_assert"' in report.to_json()
```

The compiled `SchematronSchema` is immutable and stores no per-instance
state. `report` exposes what the schema did: `active_patterns`, `fired_rules`,
and `outcomes` in production order, plus `failed_assertions`,
`successful_reports`, and `is_valid`. Each outcome keeps its check and rule
identifiers, the matched context node, `subjects`, structured message parts,
diagnostics, properties, flags, language, role, link metadata, and the owning
document URI.

## Native outcomes and generic issues

The native `SchematronReport` distinguishes the two outcome kinds:

- `failed_assert` means an `sch:assert` test evaluated to false.
- `successful_report` means an `sch:report` test evaluated to true.

`is_valid` is true exactly when no assertion failed. Successful reports never
invalidate an instance, and a schema whose fired rules contain only reports
leaves its documents valid. Flag tokens are retained in order, while `role`,
`see`, `fpi`, and `icon` strings are retained verbatim. No severity is inferred
from a flag or from a 2025 `severity` value.

{py:meth}`~pyxsd.schematron.SchematronReport.to_validation_report` projects the
same outcomes to generic issues:

- a failed assertion becomes an error with code `schematron-failed-assert`;
- a successful report becomes a warning with code
  `schematron-successful-report`.

The issue location points at the outcome's primary subject, while all subject
nodes and the native identifiers, flags, messages, diagnostics, and properties
remain in `details`.

Compilation, evaluation, and limit failures are not assertion failures and
return no verdict: `SchematronCompileError` for an unusable schema,
`SchematronEvaluationError` for a failed expression or subordinate document
operation, and `SchematronLimitError` for an exhausted budget. Direct resource
admission and XML parser-policy failures use the shared resource contract
instead: a raw-instance policy or parser-limit failure, and a compile-time
policy denial for the schema or a dependency, raise `ResourcePolicyError`, a
separate `PyXSDError` branch rather than a `SchematronError` subclass. Only a
subordinate `document()`, `doc()`, or `pattern/@documents` failure is wrapped
as `SchematronEvaluationError`. That wrapping follows the read wherever it
happens: a variable, a rule context, a check, a subject, the documents query,
or a message, each with the responsible schema occurrence, and no partial
report is returned. A policy's refusal of an XSLT module that top-level
`xsl:include` or `xsl:import` declarations name is a compile-time denial and
also raises `ResourcePolicyError`; every other static failure of those
declarations raises `SchematronCompileError`. A malformed instance is a fatal
parse error, not a successful validation report.

## Accepted inputs

`SchematronSchema.compile` accepts a path, bytes-like value, or readable
stream. A remote schema or reference needs an authorizing `resource_policy`;
without one it is a policy denial rather than a local filesystem path. An
already-built XML `Element` is not accepted because it carries no parser
evidence. Without a resource policy, `xml_policy` and `xml_limits` govern the
root and every include and external extends alike, so a dependency cannot
exceed a depth, element, or byte bound the root satisfies or carry a
declaration the parser policy forbids.

`SchematronSchema.validate` accepts:

- a raw local path, bytes-like value, or readable stream;
- an `XdmDocument` or any `XdmNode` subtree;
- a captured common `Document` of any schema family.

Raw input is read once. The admitted bytes feed the source index and the XDM
builder separately, and a supplied resource policy also parses the same bytes,
so every view describes one source revision. An XDM document or subtree passes
through unchanged and keeps its node identity. A common `Document` contributes
exactly its coherent `to_xdm()` tree and is never reparsed; a document without
a capture, with a replaced root, or with an edited bound tree raises
`XdmInputError` before validation. `xml_policy` and `xml_limits` configure raw
instance parsing only; passing them with already-parsed input is rejected.

```python
from io import StringIO

from pyxsd import Schema
from pyxsd.schematron import compile as compile_schematron

XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="order">
    <xs:complexType>
      <xs:attribute name="total" type="xs:integer" use="required"/>
    </xs:complexType>
  </xs:element>
</xs:schema>"""

SCHEMA = b"""<schema xmlns="http://purl.oclc.org/dsdl/schematron">
  <pattern id="order">
    <rule context="/order">
      <assert id="positive-total" test="total > 0">Total must be positive.</assert>
    </rule>
  </pattern>
</schema>"""

document = Schema.compile(StringIO(XSD)).parse(
    StringIO('<order total="0"/>'),
    capture_xdm=True,
)

report = compile_schematron(SCHEMA).validate(document)
assert report.instance is document.to_xdm()
assert report.is_valid is False
```

Captured documents are the bridge from a schema-aware XSD or RELAX NG document
to Schematron validation without re-reading its source. Use
`capture_xdm=True` on the producing parser; otherwise validation raises.

## Phases

`validate(..., phase=...)` selects the active patterns:

- `None` and `#DEFAULT` use the schema's `defaultPhase` when declared and
  otherwise activate every pattern.
- `#ALL` activates every pattern.
- Any other value names a declared phase.
- An unknown name raises `SchematronEvaluationError` with `stage="phase"`.

The report records the caller's selector in `report.phase`, while
`active_patterns` records what actually ran. An identifier-less pattern can
only be active when no phase restricts the pattern set.

## Resources

Resource access is explicit and separate at each stage:

- `compile(..., resource_policy=...)` authorizes reading and parsing the schema,
  every `sch:include`, every external `sch:extends`, and imported XSLT
  declarations.
- `validate(..., resource_policy=...)` authorizes a raw instance and every
  subordinate `document()`, `doc()`, or `pattern/@documents` read.

A compile policy is never reused as validation authority. Validation without a
policy is local-only, even when the schema was compiled with a remote-capable
policy. `pyxsd.RemoteResourcePolicy` is the built-in opt-in for remote reads;
see {doc}`xml-security` for its authorization and budget rules. The whole
schema closure compiles inside the policy's per-compilation scope, and every
dependency read names its containing document as the base, so a policy that
distinguishes a root from a dependency never treats an include as a fresh
root and accounts the entire closure against one budget. Each admitted
document is retained once by its resolved identity, and a cycle in the source
closure is a compile error.

## Limits and concurrency

Compilation and validation have separate immutable budget types:

```text
SchematronCompileLimits(
    max_resources=None,
    max_expanded_elements=None,
    max_expressions=None,
)

SchematronValidationLimits(
    max_outcomes=None,
    execution=ExecutionLimits(...),
)
```

`max_resources` counts admitted schema resources, including the root.
`max_expanded_elements` counts elements produced by includes, external
extends, and abstract expansion together under one compile-stage budget: a
value that each stage fits on its own can still be exhausted by their sum.
`max_expressions` counts compiled queries.
`max_outcomes` bounds retained outcomes, while `execution` applies the shared
XSLT execution budgets (`max_steps`, `max_documents`, and the other
`ExecutionLimits` fields) to one validation.

Every budget is an inclusive bound: observing exactly the configured work
succeeds, and the next unit raises `SchematronLimitError` with `stage`,
`budget`, `configured`, and `observed`. A limit failure never returns a partial
report. `None` leaves that budget unlimited.

One immutable `SchematronSchema` may be shared. Every validation opens its own
expression session, variable scope, key indexes, document registry, and budget,
so concurrent validations of distinct documents are supported. A fresh session
per call also means a schema can be reused after a failed validation.

## Query bindings and language profile

The effective binding is the authored `queryBinding`, unless
`compile(..., query_binding=...)` overrides it. Binding names are matched
case-insensitively. There is no fallback from one language to another.

| Binding | Selected profile |
| --- | --- |
| `xslt` (default) | XSLT 1.0 and XPath 1.0 |
| `xslt2` | XSLT 2.0 and XPath 2.0 |
| `xslt3` | XSLT 3.0 and XPath 3.1 |

The bindings `xpath`, `xpath2`, `xpath3`, `xquery`, `xquery3`, `xquery30`,
`xquery31`, `stx`, and `exslt` are recognized and rejected with
`SchematronCompileError`. Unknown names are rejected as unknown. XQuery is not
implemented, and no XPath-only or schema-aware XPath binding is accepted.
Top-level `xsl:*` declarations are compiled into the native host, where
supported XSLT keys, functions, global variables, and decimal formats behave
as they do in a stylesheet; unsupported declarations fail with their schema
occurrence.

The core implements the 2016-compatible standalone vocabulary, including
`sch:include`, internal and external `sch:extends`, abstract patterns with
`sch:param` values, abstract rules, phases, schema/pattern/rule variables,
diagnostics, properties, `pattern/@documents`, and messages with `value-of`,
`name`, `emph`, `span`, `dir`, and literal foreign markup. Comments and
processing instructions in compiled message content cannot be represented in
the native message model, so they are rejected with a compile error at their
containing message element rather than silently dropped.

## 2025 typed values, parameters, and templates

`sch:let/@as` declares a typed variable under the `xslt2` and `xslt3`
bindings. The host compiles the sequence type once and every validation
coerces the evaluated value with it, including cardinality and item type; a
failure is an operational error carrying the declaration and instance. A
typed element-content variable binds the sequence constructor's own result,
without the implicit document wrapper an untyped content variable has.
Typed variables are rejected under `xslt` because XSLT 1.0 defines no
sequence types.

A top-level `sch:param` declares a schema parameter. Its `@name` is an
unqualified NCName, unique across the resolved schema and library closure, and
its required `@value` is a query fragment evaluated at the primary instance
root. Defaults evaluate in lexical declaration order, so a later default may
reference an earlier parameter, and every root, phase, pattern, rule, check,
subject, `documents`, and message expression sees the declared names. The
pinned final grammar defines no schema-parameter `@as`, so one is a compile
error.

`SchematronSchema.validate(..., parameters=...)` is pyxsd's
implementation-defined way to supply the standard's optional user value. An
override replaces its declaration's default before any root or later variable
runs, and is session-local: concurrent validations with different overrides
never share values. A key must name a declared parameter. A value is a
primitive, XDM item, or sequence passed through the host's XDM conversion and
the active profile's item-kind check; a `dict`, set, `None`, or other
unsupported Python value raises `SchematronEvaluationError` with
`stage="parameters"` instead of an ad-hoc string conversion.

Check `@flag`, `@role`, and `@severity` are literal when they contain no braces
and are not exactly `$name`. An exact `$name` reference evaluates at the rule
context, and any other value is an XSLT attribute value template, with
escaped braces. Resolved flags split into ordered whitespace tokens. The
reserved `fatal`, `error`, `warning`, and `info` severities never change
validity, the failed/report outcome kind, or generic issue severity.

Under `xslt3`, message text supports text value templates with escaped braces,
multiple expressions, variables, and `current()` at the rule focus. This
implementation-defined option applies to check, diagnostic, and property
messages, including text inside `emph`, `span`, `dir`, and foreign markup.
Under `xslt` and `xslt2` braces remain literal and are never parsed as
expressions. A dynamic message failure is an operational error with the
message part's provenance.

## SVRL and JSON

`report.to_svrl()` serializes ISO SVRL from the native report; no instance text
is reparsed and no XSLT is run. `report.to_json()` emits deterministic,
object-explicit JSON, and `to_validation_report()` emits generic issues. The
JSON and generic payloads both preserve every subject's path and available byte
span, and record the caller's `phase` selector unchanged.

Each active pattern is paired with its own fired rules and outcomes through
the pattern's position in the compiled schema, carried as `pattern_ordinal`,
never through its optional `id`: identifier-less patterns on one document stay
distinct and no identifier is invented for them. JSON and generic output, like
SVRL, preserve the outcome kind, identifiers, flags, message parts,
diagnostics, properties, document identity, and that ordinal. SVRL and JSON
output contain no generator marker or library marker. Standard SVRL has a
narrower standard representation: it emits only the `primary_subject` as
`@location` and carries no source spans. It also omits `#ALL` and `#DEFAULT`
selector tokens rather than preserving the caller's selector. A diagnostic
`role` stays in the native model and JSON but is omitted from
`svrl:diagnostic-reference`, while diagnostic language moves to the nested
`svrl:text`.

Serialization rejects a malformed native report or rich text that cannot be
represented losslessly with `SchematronSerializationError`.

## Scope boundaries

This page documents the standalone core checkpoint. Embedded Schematron in
XSD `appinfo` or RELAX NG annotations, CLI commands, and MCP tools are not
claimed here. Full ISO/IEC 19757-3:2025 completion is a follow-on phase; this
core accepts `schematronEdition="2025"` as an edition value. Typed
`sch:let/@as` variables, schema-level `sch:param` parameters with
`validate(..., parameters=...)` overrides, dynamic `flag`/`role`/`severity`
metadata, and `xslt3` message text value templates are implemented. The core
still rejects the 2025 constructs it does not implement:

- `sch:group` and `sch:rules` containers;
- dynamic `sch:phase/@when` and partial `sch:phase/@from`;
- `sch:rule/@visit-each`;
- the 2025 `sch:library` root as a standalone validation schema (a library
  remains admissible as a definition source for includes and external
  extends).

Those constructs raise `SchematronCompileError` with their source occurrence.
The later 2025 phase will extend this page rather than treating the core as
complete. See {doc}`supported` for the feature matrix and {doc}`validation`
for the shared generic issue model.
