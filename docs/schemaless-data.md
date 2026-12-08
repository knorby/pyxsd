# Schemaless XML, native JSON, and native TOML

```{eval-rst}
.. meta::
   :description: Load XML without a grammar, keep native JSON or TOML values, type and profile any input, expose native XDM to XSLT 3.0, project JSON or TOML into XML explicitly, and project TOML into JSON with an explicit policy; JSON Schema/OpenAPI guidance evaluates a JSON document.
```

`pyxsd.schemaless` is the schema-optional document family. "Schemaless" means
that XSD or RELAX NG is not required to ingest the document; it does not mean
that constraints are impossible. Three document types keep the input models
apart:

- `SchemalessDocument` owns an editable lexical XML tree;
- `JsonDocument` owns native JSON data and addresses it with RFC 6901 JSON
  Pointers;
- `TomlDocument` owns a native TOML root table and addresses it with the same
  RFC 6901 pointer syntax.

None of the types converts another's values unless an explicit mapping or
projection policy asks for it. XPath and XML occurrence paths address the XML
tree; pointers address the JSON or TOML value. See {doc}`data-model` for the
shared storage rules and {doc}`validation` for reports and locations.

## Install and choose a representation

The base installation includes schemaless XML, native JSON, native TOML, and
explicit XML and JSON projection. JSON Schema and OpenAPI guidance are
optional and evaluate a JSON document; native TOML reaches schema evaluation
only after its explicit JSON projection. A schema-guided XML mapping also
takes a JSON document.

```bash
pip install pyxsd                    # schemaless XML/JSON/TOML and explicit projection
pip install 'pyxsd[jsonschema]'      # adds JSON Schema and OpenAPI guidance
pip install 'pyxsd[mcp-all]'         # adds the optional JSON Schema capability to the MCP set
```

Native XML, native JSON, and native TOML work without `jsonschema`; the import
stays lazy until an operation asks for schema guidance. The optional extra is
`jsonschema>=4.25,<5`.

| Input | Document | Authoritative storage | Primary transform route |
| --- | --- | --- | --- |
| XML without a grammar | `SchemalessDocument` | Expanded names, attributes, ordered children, text and tails | Untyped nodes from `to_xdm()`; `xpath()`; XSLT |
| JSON text or Python data | `JsonDocument` | Native mappings, lists, `int`/`Decimal`, booleans, strings, and null | Maps, arrays, and atomics from `to_xdm()`; XSLT 3.0 |
| TOML text or Python data | `TomlDocument` | Native tables, arrays, strings, booleans, signed 64-bit integers, binary64 floats, and local or offset temporals | Maps, arrays, and atomics from `to_xdm()`; XSLT 3.0 |
| Native JSON or TOML that must be XML | `SchemalessDocument` from `to_xml()` | Projected lexical XML | Node-oriented XSLT, including XSLT 2.0 |

## Schemaless XML

`parse_xml()` accepts a path, bytes, text or binary streams, or a caller-built
ElementTree element. It applies the opt-in parser policy and limits described
in {doc}`xml-security`. The lexical stores remain authoritative: parsing does
not interpret leading zeros and applies no XSD whitespace normalization to
element or attribute content. XML's own attribute-value normalization still
applies, so a literal newline or tab inside an attribute value is stored as a
space.

```python
import io

from pyxsd.schemaless import parse_xml

source = b'<orders><order id="02138"><total>10.50</total></order></orders>'
orders = parse_xml(io.BytesIO(source))
order = orders.root.children[0]

assert orders.xpath("/orders/order/@id") == ["02138"]
assert order.attribute_lexical("id") == "02138"
assert order.children[0].text_value() == "10.50"
assert orders.to_string() == '<orders><order id="02138"><total>10.50</total></order></orders>'
```

`orders.schema` is `None`; the parse report establishes well-formedness, not
XSD or RELAX NG validity. Traversal, XPath, `to_string()`, `write()`, and the
native `to_dict()`/`to_data(format="pyxsd")` exports work as they do for
schema-bound documents. Schema-directed export formats raise an explicit
capability error because no schema selects their layout. Edits such as
`set_text()` and `set_attribute()` dirty the lexical revision; see
{doc}`data-model` for the full node protocol.

## Schemaless XML typing, profiles, and mixins

The default scalar policy is `TypePolicy.lexical()`: every XML scalar reads as
a string. `TypePolicy.infer()` is opt-in conservative inference, and
`pin_type()` installs an explicit occurrence pin. None of them rewrites the
lexical tree or adds XSD type annotations to XDM nodes.

```python
import io

from pyxsd.schemaless import ScalarTypeError, TypePolicy, parse_xml

inferred = parse_xml(
    io.StringIO("<r><id>02138</id><active>true</active><note>12</note></r>"),
    types=TypePolicy.infer(),
)
assert inferred.root.children[0].scalar_value() == "02138"  # leading zero stays lexical
assert inferred.root.children[1].scalar_value() is True
assert inferred.root.children[2].scalar_value() == 12

report = inferred.pin_type("/r/active", "xs:integer")
assert report.has_errors
pin_failure = None
try:
    inferred.root.children[1].scalar_value()
except ScalarTypeError as error:
    pin_failure = error
assert pin_failure is not None
```

Inference is path-wide: a candidate is selected only when every occurrence at
that path accepts it. It declines leading-zero integers, `NaN`/`INF`, and
non-strict booleans such as `True`; candidates are ranked deterministically.
`test_type()` reports failures without installing a pin. A failed pin remains
in the document's policy: typed reads at the failing occurrences raise
`ScalarTypeError`. Lexical reads, writing, untyped XDM, and native exports
requested with `typed=False` remain available; the default typed `to_dict()`
and `to_data()` raise `ScalarTypeError` until a later `pin_type()` replaces the
failing pin or the document is reparsed. Built-in XSD scalar types and custom
`ScalarAdapter` objects are supported; there is no built-in UUID type.

`profile()` walks one current revision and returns a bounded, immutable
snapshot. Candidate counts are evidence only: profiling never installs a pin.

```python
import io

from pyxsd.schemaless import ProfileLimits, parse_xml

profiled = parse_xml(io.StringIO("<r><n>1</n><n>2</n><n>bad</n></r>"))
profile = profiled.profile(ProfileLimits(max_samples=2))
row = profile.at("/r/n")

assert (row.occurrences, row.min_occurs, row.max_occurs) == (3, 3, 3)
assert row.candidate("xs:integer").passed == 2
assert row.candidate("xs:integer").failed == 1
assert row.samples == ("1", "2")
assert profile.complete is False
```

`NodeMapping` is the opt-in Python projection. A registered class is a mixin
over the ordinary lexical node, not another tree. Descriptor `type=` entries
compile into occurrence pins, and descriptor writes use the same scalar
adapters as ordinary typed access.

```python
import io

from pyxsd.schemaless import NodeMapping, attribute, children, parse_xml, text


class OrderView:
    id = attribute("id", type="xs:integer")
    note = text(default="")
    lines = children("line")


node_mapping = NodeMapping()
node_mapping.register(OrderView, path="/order")
mapped = parse_xml(io.StringIO('<order id="7"><line/><line/></order>'), node_mapping=node_mapping)

assert mapped.root.id == 7
assert len(mapped.root.lines) == 2
assert mapped.root.note == ""
```

Registrations are document-local. Matching classes combine in deterministic
registration order, class identity stays stable for the document's lifetime,
and there is no process-global type registry. A singular `child()` that sees
repeated elements raises instead of choosing one unless the same class also
declares the matching `children()` view, which makes the repetition explicit.
There is no unrestricted attribute lookup that could hide method, namespace,
or mixed-content ambiguity. See {doc}`extensions` for the established mixin
precedence discipline.

## Native JSON

`from_json()` decodes strict JSON text, bytes, or a stream.
`from_data()` copies Python data into the same native model. Objects stay
mappings with string keys, arrays stay lists, and no number passes through
`float` merely to be stored.

```python
from decimal import Decimal

from pyxsd.schemaless import from_json

payload = from_json('{"id": "02138", "total": 10.50, "flags": [true, null]}')

assert payload.value_at("/id") == "02138"
assert payload.value_at("/total") == Decimal("10.50")
assert payload.value_at("/flags/1") is None
assert payload.to_json() == '{"id": "02138", "total": 10.50, "flags": [true, null]}'
```

Malformed JSON text raises `JsonParseError` with the decoder's line, column,
and offset when it reports them. Value-model failures—duplicate object keys
and non-finite constants—also raise `JsonParseError`, but they have no text
location: `line`, `column`, and `position` are `None`. Non-UTF-8 byte input may
report only a byte offset.

`value_at()` returns deep copies of containers, so a read cannot mutate
authoritative storage. `to_data()` returns native values, including `Decimal`;
`to_json()` emits their exact spelling. Input member order is retained for
deterministic projection and diagnostics, but JSON Schema gives it no
semantic meaning. `JsonLimits` supplies independent byte, depth, value, and
diagnostic budgets.

### Native JSON versus `parse-json`

These are separate entry points with deliberately different numeric contracts:

| Entry point | JSON number result |
| --- | --- |
| `from_json()` / `from_data()` | `int` for an integral token, `Decimal` for any other token; `float` only when host data supplies one |
| XPath `parse-json()` | `xs:double` for every JSON number, as the XPath 3.1 standard requires |

Use `JsonDocument` when numeric value and precision must survive. Do not
transfer its precision claim to standardized `parse-json`, and do not expect
the schemaless parser to change `parse-json` behavior. See
[JSON in stylesheets](xslt.md#json-in-stylesheets) for a workflow using all four
XPath JSON functions.

### Native maps and arrays for XDM and XSLT

| JSON value | XDM result |
| --- | --- |
| Object | `XdmMap` with `xs:string` keys |
| Array | XDM array retaining member order |
| String | `xs:string` |
| Parsed integral number | `xs:integer` |
| Parsed non-integral number | `xs:decimal` without a float round trip |
| Finite float supplied through `from_data` | `xs:double` |
| Boolean | `xs:boolean` |
| Null | Empty sequence |

Maps and arrays are XDM **items**, not XML nodes. Use `?key` lookup, array
lookup, and XPath 3.1 expressions; XML child axes, node identity, and source
spans do not apply. Schemaless XML produces a document node whose elements
carry the `xs:untyped` annotation and whose attributes and text atomize as
`xs:untypedAtomic`. Native JSON therefore targets XSLT 3.0 and XPath 3.1.
XSLT 2.0 has no map or array items and must use the explicit XML projection
below.

A root null produces the empty sequence, so a stylesheet invocation has no
global context item unless the caller supplies another entry or selection. A
null object property leaves the key present with an empty-sequence value; a
null array member remains one member whose value is the empty sequence.

```python
import io

from pyxsd.schemaless import from_json
from pyxsd.xdm import XdmArray, XdmAtomic, XdmMap
from pyxsd.xslt.processor import XsltProcessor

sales = from_json('{"total": 3, "lines": [{"sku": "A"}, {"sku": "B"}]}')
sequence = sales.to_xdm()
root = sequence[0]
assert isinstance(root, XdmMap)
lines = root.get(XdmAtomic.string("lines"))[0]
assert isinstance(lines, XdmArray)
assert lines.size == 2

null_sequence = from_json("null").to_xdm()
assert null_sequence == ()

stylesheet = XsltProcessor().compile(
    io.StringIO(
        '<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="3.0">'
        '<xsl:output method="text"/>'
        '<xsl:template name="main"><xsl:value-of select=".?total"/></xsl:template>'
        "</xsl:stylesheet>"
    )
)
rendered = stylesheet.transform(
    global_context_item=sales.to_xdm(), initial_template="main"
).serialize()
assert rendered == "3"
```

## Native TOML

`from_toml()` parses TOML text, bytes, `bytearray`, `memoryview`, or a stream
with the standard library's `tomllib`. A TOML document is a root table, so the
root must be a table and never an arbitrary scalar or array. Tables stay
mappings with string keys, arrays stay lists, and every scalar keeps its native
TOML kind:

| TOML kind | Native value | XDM item |
| --- | --- | --- |
| string | `str` | `xs:string` |
| integer | `int` in the signed 64-bit range | `xs:integer` |
| float | binary64 `float`, including `nan` and the infinities | `xs:double` |
| boolean | `bool` | `xs:boolean` |
| offset date-time | aware `datetime.datetime` | `xs:dateTime` with the offset |
| local date-time | naive `datetime.datetime` | `xs:dateTime` without an offset |
| local date | `datetime.date` | `xs:date` |
| local time | `datetime.time` | `xs:time` |

TOML has no null. No native value produces an empty XDM sequence, and no
`None` enters native storage.

```python
from pyxsd.schemaless import from_toml

config = from_toml(
    'title = "pyxsd"\n'
    "published = 1979-05-27T07:32:00+05:30\n"
    "ratio = 1.0\n"
    'limits = {max = 9223372036854775807, tags = ["a", "b"]}\n'
)

assert config.source == "<memory>"
assert config.value_at("/title") == "pyxsd"
assert config.value_at("/published").utcoffset() is not None
assert type(config.value_at("/ratio")) is float
assert config.value_at("/limits/tags/1") == "b"
assert config.to_data()["limits"]["max"] == 9223372036854775807
```

`from_toml_data()` and `TomlDocument(...)` copy host data into the same model.
Both reject a value outside the model with `TomlParseError` at its exact
pointer: `None`, `Decimal`, bytes, sets, non-string keys, scalar subclasses,
sub-minute or out-of-range offsets, an aware time, and a container that is its
own ancestor. A stream's string `name` becomes `config.source`; anonymous text,
bytes, streams without a name, and host data use `"<memory>"`.

`TomlLimits` supplies independent byte, depth, and value budgets. `max_bytes`
counts source bytes before UTF-8 decoding and text is charged as UTF-8;
`max_depth` counts the root table as depth one; `max_values` counts every
table, array, and scalar but not key names. Exceeding a budget raises
`TomlLimitError`. Bytes must be strict UTF-8, a byte order mark is not
stripped, and malformed TOML or a duplicate key raises `TomlParseError` with
the parser error as its cause. Parser line and column attributes vary by
Python version; do not require them.

TOML pointers use the same RFC 6901 syntax as native JSON: `~0` and `~1`
escape `~` and `/`, array members use canonical zero-based indices, and the
empty pointer addresses the root. `value_at()` copies containers, so a read
cannot change authoritative storage. A pointer failure is both a `TypeError`
and a `ValueError` with `invalid-toml-pointer` or `unknown-toml-pointer` as
its code.

### Native TOML scalar policy and profiles

The default scalar policy is `TypePolicy.native()`, which keeps every native
TOML kind. `TypePolicy.infer()` refines string leaves only: a native integer,
float, boolean, or temporal value never undergoes inference, and table keys
are never interpreted. `pin_type()` installs an explicit occurrence pin.
`test_type()` reports without changing the policy, and a failed pin remains
installed, so later typed reads or XDM conversion raise `ScalarTypeError` at
that pointer.

```python
from pyxsd.schemaless import ScalarTypeError, TypePolicy, from_toml

typed = from_toml("count = '12'\nactive = true\n", types=TypePolicy.infer())
assert typed.value_at("/count", typed=True) == 12

report = typed.pin_type("/active", "xs:integer")
assert report.has_errors
pin_failure = None
try:
    typed.value_at("/active", typed=True)
except ScalarTypeError as error:
    pin_failure = error
assert pin_failure is not None
```

`profile()` walks one revision and reports exact pointers. Each address has a
`"value"` row, and an array also has an `"array-items"` aggregate. `nulls` is
always zero. Native kinds use one deterministic order: `boolean`, `integer`,
`double`, `string`, `offset-datetime`, `local-datetime`, `date`, `time`,
`array`, `table`. Samples and distinct values use the XSD-compatible lexical
text below, including the wide-offset normalization, and the existing
`ProfileLimits` truncation rules apply. A TOML profile has no revision
identifier and is never dirty.

```python
from pyxsd.schemaless import from_toml

profile = from_toml("at = 1979-05-27T07:32:00\nratio = 1.0\nflags = [true, false]\n").profile()
row = profile.at("/flags", kind="array-items")
assert profile.at("/at").native_kinds == ("local-datetime",)
assert profile.at("/ratio").native_kinds == ("double",)
assert (row.occurrences, row.native_kinds, row.nulls) == (2, ("boolean",), 0)
assert profile.at("/at").samples == ("1979-05-27T07:32:00",)
```

### Native TOML as XDM

`to_xdm()` returns one root `XdmMap` with `xs:string` keys, never an XML
document wrapper. A nested table becomes a map and an array becomes an
`XdmArray` whose members keep their nesting. A scalar becomes an atomic item
of its exact TOML kind. Temporal values use the existing built-in adapters, so
a local value has no offset and an in-range offset value keeps it.

```python
from pyxsd.schemaless import from_toml
from pyxsd.xdm import XdmArray, XdmAtomic, XdmMap

sales = from_toml('total = 3\nparts = [{sku = "A"}, {sku = "B"}]')
[root] = sales.to_xdm()
assert isinstance(root, XdmMap)
assert root.get(XdmAtomic.string("total")) == (XdmAtomic.integer(3),)
[parts] = root.get(XdmAtomic.string("parts"))
assert isinstance(parts, XdmArray) and parts.size == 2
```

TOML offsets range from -23:59 to +23:59, while `xs:dateTime` admits only
±14:00. Native storage and TOML output keep the original offset. XDM and XML
lexical views normalize **only** an offset beyond the XSD range to the same
instant in UTC; an in-range offset keeps its offset and a local value never
gains one. This rule is the same for parsed and host-supplied values.

```python
from pyxsd.schemaless import TomlJsonProjection, from_toml
from pyxsd.xdm import XdmAtomic

wide = from_toml("at = 1979-05-27T07:32:00+23:59")
assert wide.value_at("/at").utcoffset().total_seconds() == 23 * 3600 + 59 * 60
assert wide.to_toml() == "at = 1979-05-27T07:32:00+23:59\n"
[item] = wide.to_xdm()[0].get(XdmAtomic.string("at"))
assert str(item.value) == "1979-05-26T07:33:00Z"

projected = wide.to_json_document(TomlJsonProjection(offset_datetimes="rfc3339"))
assert projected.value_at("/at") == "1979-05-27T07:32:00+23:59"
```

### Deterministic TOML output

`to_toml()` implements a small semantic emitter, not a lexical round-trip
writer. Root keys sort by Unicode code point, nested tables and arrays are
inline, a bare key is used only for ASCII letters, digits, `_`, and `-`, and
every other key is a quoted basic string. A finite float keeps its binary64
value with the shortest round-trip spelling that has a decimal point or
exponent; the fixed and exponential forms compete and the fixed form wins a
tie. `1.0` stays a float and writes `1.0`, negative zero keeps its sign, and
non-finite floats write `nan`, `inf`, and `-inf`. UTC writes the canonical
`Z`. Emission applies no size or depth budget.

Native TOML does not preserve comments, whitespace, key spelling style,
table-header layout, or the original numeric spelling. It preserves semantic
values and kinds. Compare a round trip with NaN-aware equality: every NaN
counts as equal to every other NaN, because Python's `NaN != NaN`, and compare
the sign of zero explicitly.

```python
from pyxsd.schemaless import from_toml

doc = from_toml(
    'z = [1, true, { "a/b" = "x" }]\n'
    "published = 1979-05-27T07:32:00Z\n"
    "negative_zero = -0.0\n"
    "whole = 1.0\n"
)
assert doc.to_toml() == (
    "negative_zero = -0.0\n"
    "published = 1979-05-27T07:32:00Z\n"
    "whole = 1.0\n"
    'z = [1, true, {"a/b" = "x"}]\n'
)
assert from_toml(doc.to_toml()).to_data()["whole"] == 1.0
```

### Native TOML XML projection

`TomlDocument.to_xml()` is the same one-way projection as native JSON's. A
plain `XmlMapping.elements()` or `.compact()` accepts TOML, rules address TOML
values by RFC 6901 pointer, and the root is always one element. TOML has no
null, so no `xsi:nil` is written. A scalar without a rule `type` uses the XSD
lexical form: strings are character data, integers are base 10, finite floats
are shortest round-trip text, non-finite floats are `NaN`, `INF`, and `-INF`,
booleans are `true` or `false`, and temporal values are ISO 8601 with an
offset exactly when the native value has one. The wide-offset rule above
applies. Invalid XML names and characters raise `XmlMappingError`; an empty
table is a warning because XML cannot retain the container kind.

```python
from pyxsd.schemaless import MappingRule, XmlMapping, from_toml

config = from_toml("id = 7\nat = 1979-05-27T07:32:00\nlines = [1, 2]\n")
xml = config.to_xml(
    XmlMapping.compact("order", rules={"/lines": MappingRule(array="wrapped", item_name="line")})
)
assert xml.to_string() == (
    '<order at="1979-05-27T07:32:00" id="7"><lines><line>1</line><line>2</line></lines></order>'
)
```

An `XmlMapping` that carries JSON Schema or OpenAPI guidance is evaluated
against a JSON document, not TOML. Applying it to TOML raises
`XmlMappingError` with code `json-projection-required`; project explicitly
first. Native TOML has no schema validation shortcut and no `report` or
`is_valid`.

```python
from pyxsd.schemaless import TomlJsonProjection, XmlMapping, XmlMappingError, from_toml

schema = {"type": "object", "properties": {"at": {"type": "string"}}}
guided = XmlMapping.from_json_schema(schema, root_name="config")
guided_failure = None
try:
    from_toml("at = 1979-05-27T07:32:00Z").to_xml(guided)
except XmlMappingError as error:
    guided_failure = error
    assert error.report.issues[0].code == "json-projection-required"
assert guided_failure is not None

projected = from_toml("at = 1979-05-27T07:32:00Z").to_json_document(
    TomlJsonProjection(offset_datetimes="rfc3339")
)
assert projected.to_xml(guided).to_string() == ("<config><at>1979-05-27T07:32:00Z</at></config>")
```

### Explicit native TOML JSON projection

`to_json_document()` builds a new `JsonDocument` with the same source label.
Tables, arrays, strings, booleans, integers, and finite floats map directly,
and every whole-number float remains a JSON `float`. It never manufactures
`null`. By default every temporal value and every non-finite float is rejected
at its exact pointer with `TomlProjectionError` and code
`toml-json-projection`.

`TomlJsonProjection` has three independent fields, each defaulting to
`"reject"`:

| Field | Opt-in | Encoding |
| --- | --- | --- |
| `offset_datetimes` | `"rfc3339"` | RFC 3339 string with numeric offset, canonical `Z` for UTC, fractional seconds retained |
| `local_temporals` | `"iso8601"` | ISO 8601 string without an invented offset |
| `non_finite` | `"string"` | `"NaN"`, `"Infinity"`, `"-Infinity"` |

The opt-ins are independent. Enabling one leaves the other kinds rejected.

```python
from pyxsd.schemaless import TomlJsonProjection, TomlProjectionError, from_toml

config = from_toml("at = 1979-05-27T07:32:00Z\nratio = nan")
projection_failure = None
try:
    config.to_json_document()
except TomlProjectionError as error:
    projection_failure = error
    issue = error.report.issues[0]
    assert (issue.location.pointer, issue.code) == ("/at", "toml-json-projection")
assert projection_failure is not None

encoded = config.to_json_document(
    TomlJsonProjection(offset_datetimes="rfc3339", local_temporals="iso8601", non_finite="string")
)
assert encoded.to_data() == {"at": "1979-05-27T07:32:00Z", "ratio": "NaN"}
```

JSON Schema evaluates the projected `JsonDocument`, never native TOML. Pass
the projected data to `from_data(..., json_schema=...)`; schema-derived types
and reports belong to that document only. A temporal value must be encoded (or
rejected) by the projection policy before a JSON Schema format can see it.

```python
from pyxsd.schemaless import TomlJsonProjection, from_data, from_toml

schema = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": ["at"],
    "properties": {"at": {"type": "string", "format": "date-time"}},
}
projected = from_toml("at = 1979-05-27T07:32:00Z").to_json_document(
    TomlJsonProjection(offset_datetimes="rfc3339")
)
validated = from_data(projected.to_data(), json_schema=schema, format_assertion=True)
assert validated.is_valid
```

## XML projection

`JsonDocument.to_xml()` and `TomlDocument.to_xml()` are one-way projections
from unchanged native storage into a fresh `SchemalessDocument`.
`XmlMapping.elements()` is the conservative default: object properties become
elements, arrays get wrappers, and nothing becomes an attribute without a rule.
`XmlMapping.compact()` is the opt-in data-centric alternative: scalar object
properties default to attributes while objects and arrays remain elements.
Explicit `MappingRule` values override either policy. The TOML section above
shows its scalar lexical forms and its schema-guidance boundary.

```python
from pyxsd.schemaless import MappingRule, XmlMapping, from_data

record = from_data({"id": "02138", "note": "hello", "lines": ["A", "B"]})
element_first = record.to_xml(XmlMapping.elements("order"))
compact = record.to_xml(
    XmlMapping.compact("order", rules={"/lines": MappingRule(array="wrapped", item_name="line")})
)

assert element_first.to_string() == (
    "<order><id>02138</id><note>hello</note><lines><item>A</item><item>B</item></lines></order>"
)
assert compact.to_string() == (
    '<order id="02138" note="hello"><lines><line>A</line><line>B</line></lines></order>'
)
```

A rule controls the node `kind` (`element`, `attribute`, `text`, or `none`),
expanded `name` and optional serialization `prefix`, array `wrapped`/unwrapped
behavior with item and wrapper names, null handling, emission `order`, and an
optional scalar `type` used only for lexical formatting. Invalid XML names and
characters XML 1.0 cannot represent raise `XmlMappingError` with both the data
pointer and the resulting XML path; names are never silently sanitized.

The derived report identifies information the XML shape cannot retain. These
are warnings, not validation failures:

```python
from pyxsd.schemaless import XmlMapping, from_data

lossy = from_data({"id": None, "note": "hold"}).to_xml(XmlMapping.compact("order"))
assert lossy.to_string() == '<order note="hold"/>'
assert lossy.is_valid
assert lossy.report.warning_count == 1
assert lossy.report.issues[0].code == "null-attribute-omitted"
```

A null attribute or text node is omitted, which is indistinguishable from a
missing property. A `none` rule drops a scalar with a warning, an empty
container cannot be represented without a wrapper, and CDATA has text-node
semantics rather than a preserved lexical spelling. Native TOML has no null,
so its projections never warn about an omitted null. Fatal ambiguity or an
invalid name raises `XmlMappingError` instead of guessing.

### XSLT 2.0 and XML projection

XSLT 2.0 can consume either projection through ordinary axes. The nodes are
untyped, because no XSD or RELAX NG validation established their types.
The same projection is also available when an XSLT 3.0 stylesheet is naturally
node-oriented.

```python
import io

from pyxsd.schemaless import XmlMapping, from_data
from pyxsd.xslt.processor import XsltProcessor

order = from_data({"id": "02138", "total": 10.50})
document = order.to_xml(XmlMapping.compact("order"))
stylesheet = XsltProcessor(language="2.0", xpath="2.0").compile(
    io.StringIO(
        '<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="2.0">'
        '<xsl:output method="text"/>'
        '<xsl:template match="/"><xsl:value-of select="child::order/@id"/></xsl:template>'
        "</xsl:stylesheet>"
    )
)
rendered = stylesheet.transform(document).serialize()
assert rendered == "02138"
```

## JSON Schema

Native JSON evaluates a real Draft 2020-12 schema when `json_schema=` is
passed: boolean schemas, `$ref`, `$defs`, `$id`, applicators, `prefixItems`,
and object property applicators are handled by the evaluator rather than a
local keyword subset. Schema mappings, boolean schemas, and strict JSON text
are accepted. An invalid instance still supports native reads and native XDM;
`require_valid()` raises `ValidationError`.

Use {doc}`pipelines` to check JSON text selected from XML, pairing each JSON
Pointer with the location of its source occurrence.

Native TOML does not evaluate a schema itself. Project it with
`to_json_document()` as described above, then validate the projected data with
`from_data(..., json_schema=...)`. Schema-derived types and reports stay on
that JSON document.

```python
from pyxsd.schemaless import from_json

schema = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": ["id", "total"],
    "properties": {
        "id": {"type": "string"},
        "total": {"type": "number"},
        "tags": {"type": "array", "items": {"type": "string"}},
    },
}
valid = from_json('{"id": "02138", "total": 10.50, "tags": ["a"]}', json_schema=schema)
invalid = from_json('{"id": 7, "total": "10.50"}', json_schema=schema)

assert valid.is_valid
assert not invalid.is_valid
assert invalid.report.issues[0].location.pointer == "/id"
assert invalid.report.issues[0].location.schema_pointer == "/properties/id/type"
assert invalid.to_data() == {"id": 7, "total": "10.50"}
```

Schema results guide typed reads and XDM conversion only after successful
validation. A mathematically integral number constrained as `integer` can be
exposed as `xs:integer`; other numbers can stay `xs:decimal`. `format` remains
an annotation unless format assertion is enabled:

```python
from pyxsd.schemaless import from_json

format_schema = {"type": "object", "properties": {"email": {"type": "string", "format": "email"}}}
annotated = from_json('{"email": "not-an-address"}', json_schema=format_schema)
asserted = from_json(
    '{"email": "not-an-address"}', json_schema=format_schema, format_assertion=True
)

assert annotated.is_valid
assert not asserted.is_valid
```

### Format assertion and typing

With `format_assertion=True`, pyxsd uses its own deterministic RFC 3339 checks
for `date`, `date-time`, and `time`. These checks do not require
`rfc3339-validator`. pyxsd likewise owns deterministic checks for `uuid`,
`ipv4`, `ipv6`, `json-pointer`, `regex`, `int32`, `int64`, `float`, `double`,
and the legacy `byte` name; none requires `jsonpointer` or a format-validation
extra. Other, unlisted formats remain annotations whose assertion depends on
the installed `jsonschema` environment. This is not a complete
Format-Assertion vocabulary claim.

`regex` follows Python's `re` syntax rather than ECMA-262. A pattern that is
valid in Python but invalid in JavaScript passes assertion here, and
JavaScript-only syntax such as `\p{L}` fails.

```python
from pyxsd.schemaless import from_json

pointer_schema = {"type": "string", "format": "json-pointer"}
regex_schema = {"type": "string", "format": "regex"}

annotated_pointer = from_json('"not a pointer"', json_schema=pointer_schema)
asserted_pointer = from_json('"not a pointer"', json_schema=pointer_schema, format_assertion=True)
python_pattern = from_json('"(?P<name>x)"', json_schema=regex_schema, format_assertion=True)

assert annotated_pointer.is_valid
assert not asserted_pointer.is_valid
assert python_pattern.is_valid
```

`format_typing=True` is a separate opt-in. It never validates, never changes
native storage, and never changes `to_data()` or `to_json()`. On a valid
instance, a recognized format supplies a typed read only when the applied
schemas agree on one compatible format for the native JSON kind and the value
satisfies it; otherwise the existing primitive, inference, or native behavior
remains. Explicit `TypePolicy` pins and `MappingRule.type` always win, and an
invalid instance receives no schema-guided conversion.

The four combinations are distinct:

| `format_assertion` | `format_typing` | Result for an invalid annotated value |
| --- | --- | --- |
| `False` | `False` | Valid; native value |
| `False` | `True` | Valid; native fallback |
| `True` | `False` | Invalid; native value |
| `True` | `True` | Invalid; native fallback |

```python
from pyxsd.schemaless import from_json

uuid_schema = {"type": "string", "format": "uuid"}
results = [
    from_json('"not-a-uuid"', json_schema=uuid_schema),
    from_json('"not-a-uuid"', json_schema=uuid_schema, format_typing=True),
    from_json('"not-a-uuid"', json_schema=uuid_schema, format_assertion=True),
    from_json(
        '"not-a-uuid"',
        json_schema=uuid_schema,
        format_assertion=True,
        format_typing=True,
    ),
]

assert [document.is_valid for document in results] == [True, True, False, False]
assert [document.value_at("", typed=True) for document in results] == ["not-a-uuid"] * 4
```

| Format | Assertion | Typed read and XDM |
| --- | --- | --- |
| `uuid` | Canonical hyphenated RFC 4122 spelling | `uuid.UUID`; canonical `xs:string` |
| `ipv4` | Dotted decimal, no leading zeros | `ipaddress.IPv4Address`; canonical `xs:string` |
| `ipv6` | IPv6 without a scope ID | `ipaddress.IPv6Address`; canonical `xs:string` |
| `json-pointer` | RFC 6901 pointer syntax | `str`; no format-specific XSD type |
| `regex` | Python `re` syntax | `str`; no format-specific XSD type |
| `int32` | Signed 32-bit mathematical integer | `xs:int` |
| `int64` | Signed 64-bit mathematical integer or matching string | `xs:long` |
| `float` | Finite binary32 value | `xs:float` |
| `double` | Finite binary64 value | `xs:double` |
| `byte` | Strict RFC 4648 base64 | `xs:base64Binary` |

UUID and IP formats return standard-library values, but their XDM atomics stay
canonical `xs:string` values, so a stylesheet sees text rather than a new
datatype:

```python
from ipaddress import IPv4Address, IPv6Address
from uuid import UUID

from pyxsd.schemaless import from_json
from pyxsd.xdm import XdmAtomic, XdmMap

address_schema = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "format": "uuid"},
        "host": {"type": "string", "format": "ipv4"},
        "peer": {"type": "string", "format": "ipv6"},
    },
}
address_typed = from_json(
    '{"id": "123E4567-E89B-12D3-A456-426614174000",'
    ' "host": "192.0.2.1", "peer": "2001:0DB8:0:0:0:0:0:1"}',
    json_schema=address_schema,
    format_typing=True,
)

assert isinstance(address_typed.value_at("/id", typed=True), UUID)
assert address_typed.value_at("/host", typed=True) == IPv4Address("192.0.2.1")
assert address_typed.value_at("/peer", typed=True) == IPv6Address("2001:db8::1")
root = address_typed.to_xdm()[0]
assert isinstance(root, XdmMap)
for key in ("id", "host", "peer"):
    (atomic,) = root.get(XdmAtomic.string(key))
    assert atomic.type_name == "{http://www.w3.org/2001/XMLSchema}string"
assert root.get(XdmAtomic.string("peer")) == (XdmAtomic.string("2001:db8::1"),)
```

`int64` accepts a JSON number or a string that matches an optional `-` plus
ASCII digits; whitespace, `+`, decimal points, and exponents are not valid.
`byte` is the legacy OpenAPI 3.0 spelling. For new schemas, prefer
`contentEncoding: base64`, as OpenAPI 3.1 recommends. Both use strict RFC 4648
content and map to `xs:base64Binary` only when typing is enabled;
`contentEncoding` is never asserted. pyxsd never decodes base64 automatically:
native storage and `to_json()` keep the encoded string.

```python
from pyxsd.schemaless import XmlMapping, from_json

encoded_schema = {
    "type": "object",
    "xml": {"name": "package"},
    "properties": {"payload": {"type": "string", "contentEncoding": "base64"}},
}
encoded_package = from_json('{"payload": "SGVsbG8="}')
encoded_xml = encoded_package.to_xml(XmlMapping.from_openapi(encoded_schema, format_typing=True))

assert encoded_package.value_at("/payload") == "SGVsbG8="  # still base64 text
assert encoded_xml.to_string() == "<package><payload>SGVsbG8=</payload></package>"
```

RFC 3339 formats still do not cast automatically, even with
`format_typing=True`. Format assertion never casts a formatted string without
an explicit `TypePolicy`; a pin remains the way to request `xs:date`,
`xs:dateTime`, or `xs:time` values.

### Reference security

Network retrieval is never implicit. Relative references use the schema's
`base_uri`; external resources must be supplied through `reference_registry` or
authorized and read by a `resource_policy`. That is the same trusted
resource-policy model used for schema resolution and documented in
{doc}`xml-security`. Unresolved references, required unsupported vocabularies,
unsupported dialects, and unauthorized retrieval raise `JsonSchemaError`
rather than appearing as instance validation failures.

## OpenAPI

`XmlMapping.from_openapi()` accepts one **already-loaded Schema Object** from an
OpenAPI Description: a mapping (or boolean schema) plus the reference context
needed to resolve it. It does not accept a whole OpenAPI Description, path
item, operation, or YAML document, and it is not a general OpenAPI client,
server, or complete Description validator.

```python
from pyxsd.schemaless import XmlMapping, from_data

schema_object = {
    "type": "object",
    "xml": {"name": "order"},
    "properties": {
        "id": {"type": "string", "xml": {"nodeType": "attribute"}},
        "note": {"type": "string", "xml": {"nodeType": "text"}},
        "lines": {"type": "array", "items": {"type": "string", "xml": {"name": "line"}}},
    },
}
xml = from_data({"id": "02138", "note": "hold", "lines": ["A", "B"]}).to_xml(
    XmlMapping.from_openapi(schema_object)
)

assert xml.root.attribute_lexical("id") == "02138"
assert xml.root.text_value() == "hold"
assert [node._name_ for node in xml.root.children] == ["line", "line"]
```

The selected schema is the root of that one object. Its XML Objects supply
`nodeType` (element, attribute, text, cdata, or none), `name`, `namespace`,
`prefix`, and the deprecated `attribute`/`wrapped` compatibility fields.
OpenAPI array and name defaults are honored, and an explicit rule overrides an
individual metadata field. An inline schema with no inferable name requires
`root_name` or `xml.name`. `base_uri`, `reference_registry`, `resource_policy`,
and `dialect` interpret the selected object in context; nested references are
resolved by the same evaluator. The schema must validate the instance before
schema-derived mapping applies. Conflicting XML metadata across successful
applicator branches is reported as ambiguous; `allOf` metadata combines only
when the result is unambiguous.

`format_assertion` and `format_typing` apply to projection exactly as they do
to `from_json()`. With typing enabled, the five OpenAPI SimpleTypes replace
native lexical text: `int32` becomes `xs:int`, `int64` becomes `xs:long`,
`float` becomes `xs:float`, `double` becomes `xs:double`, and `byte` or
`contentEncoding: base64` becomes `xs:base64Binary`. An explicit
`MappingRule.type` still wins. A value that does not satisfy its annotated
format keeps the native spelling, and an assertion failure raises
`XmlMappingError` before projection.

```python
from pyxsd.schemaless import XmlMapping, from_json

format_schema = {
    "type": "object",
    "xml": {"name": "measurement"},
    "properties": {
        "count": {"type": "integer", "format": "int32"},
        "total": {"type": "integer", "format": "int64"},
        "ratio": {"type": "number", "format": "float"},
        "score": {"type": "number", "format": "double"},
        "payload": {"type": "string", "format": "byte"},
    },
}
format_measurement = from_json(
    '{"count": 1.0, "total": 9223372036854775807.0,'
    ' "ratio": 16777217, "score": 0.125, "payload": "YQ=="}'
)
native_format_xml = format_measurement.to_xml(XmlMapping.from_openapi(format_schema))
typed_format_xml = format_measurement.to_xml(
    XmlMapping.from_openapi(format_schema, format_typing=True)
)

assert native_format_xml.to_string() == (
    "<measurement><count>1.0</count><total>9223372036854775807.0</total>"
    "<ratio>16777217</ratio><score>0.125</score><payload>YQ==</payload></measurement>"
)
assert typed_format_xml.to_string() == (
    "<measurement><count>1</count><total>9223372036854775807</total>"
    "<ratio>16777216.0</ratio><score>0.125</score><payload>YQ==</payload></measurement>"
)
```

## XDM coherence and revalidation

An unedited document parsed from bytes supplies a source-complete, untyped XDM
view: comments, processing instructions, namespace nodes, and source spans
survive because they are captured from the same bytes. The editable lexical
tree does not store comments or processing instructions, so an edited document
cannot reuse that capture.

```python
import io

from pyxsd.schemaless import parse_xml
from pyxsd.xdm.errors import XdmInputError

doc = parse_xml(io.StringIO("<order><!--note--><line>A</line></order>"))
assert doc.to_xdm().source_index is doc.source_index
doc.root.children[0].set_text("B")

stale_error = None
try:
    doc.to_xdm()
except XdmInputError as error:
    stale_error = error
assert stale_error is not None

refreshed = doc.revalidate()
assert refreshed.to_string() == "<order><line>B</line></order>"
assert "<!--" not in refreshed.to_string()
```

`revalidate()` serializes and reparses the current lexical tree into a fresh
document with a fresh source index, node classes, and coherent XDM view. It
performs no schema validation. The new document is independent; the old
document and its cached XDM are not mutated. This is the documented fidelity
boundary: use a revalidated document for the current element/text projection,
or stay in XDM when source-complete document-centric XML must survive editing.

## Related documentation

- Node storage, editing, traversal, and export: {doc}`data-model`.
- Reports, issue codes, and locations: {doc}`validation`.
- Transform results and document transforms: {doc}`transforms/index`.
- Parser limits, remote authorization, and resource policies:
  {doc}`xml-security`.
- Existing schema-guided conversion and its five formats:
  {doc}`data-conversion`.
- Mixin selectors and precedence: {doc}`extensions`.
- Optional integration installs: {doc}`integrations`.
- Public entry points and reference classes: {doc}`api`.
