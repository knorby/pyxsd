# Schemaless XML, native JSON, native TOML, and native YAML

```{eval-rst}
.. meta::
   :description: Load XML without a grammar, keep native JSON, TOML, or YAML values, type and profile any input, expose native XDM to XSLT 3.0, project JSON or TOML into XML explicitly, and project TOML or YAML with an explicit policy; JSON Schema/OpenAPI guidance evaluates a JSON document.
```

`pyxsd.schemaless` is the schema-optional document family. "Schemaless" means
that XSD or RELAX NG is not required to ingest the document; it does not mean
that constraints are impossible. Four document types keep the input models
apart:

- `SchemalessDocument` owns an editable lexical XML tree;
- `JsonDocument` owns native JSON data and addresses it with RFC 6901 JSON
  Pointers;
- `TomlDocument` owns a native TOML root table and addresses it with the same
  RFC 6901 pointer syntax;
- `YamlDocument` owns one safe native YAML 1.1 value and addresses its
  mappings and sequences with RFC 6901 pointer syntax; `YamlStream` holds the
  documents and source slices of one multi-document stream.

None of the types converts another's values unless an explicit mapping or
projection policy asks for it. XPath and XML occurrence paths address the XML
tree; pointers address the JSON, TOML, or YAML value. See {doc}`data-model`
for the shared storage rules and {doc}`validation` for reports and locations.

## Install and choose a representation

The base installation includes schemaless XML, native JSON, native TOML, and
explicit XML and JSON projection. Native YAML is the optional `pyxsd[yaml]`
extra; JSON Schema and OpenAPI guidance are optional and evaluate a JSON
document; native TOML reaches schema evaluation only after its explicit JSON
projection. A schema-guided XML mapping also takes a JSON document.

```bash
pip install pyxsd                    # schemaless XML/JSON/TOML and explicit projection
pip install 'pyxsd[yaml]'            # adds native YAML documents and streams
pip install 'pyxsd[jsonschema]'      # adds JSON Schema and OpenAPI guidance
pip install 'pyxsd[mcp-all]'         # adds the optional JSON Schema capability to the MCP set
```

Native XML, native JSON, and native TOML work without `jsonschema`; the import
stays lazy until an operation asks for schema guidance. The optional extra is
`jsonschema>=4.25,<5`. Native YAML uses PyYAML through the separate optional
`pyxsd[yaml]` extra (`PyYAML>=6`): PyYAML is imported lazily only when a YAML
operation runs, and importing `pyxsd.schemaless` never imports `yaml`.
Missing PyYAML raises `CapabilityUnavailable` with code `yaml-unavailable`,
the message naming the `pyxsd[yaml]` extra, and remediation to install it.

| Input | Document | Authoritative storage | Primary transform route |
| --- | --- | --- | --- |
| XML without a grammar | `SchemalessDocument` | Expanded names, attributes, ordered children, text and tails | Untyped nodes from `to_xdm()`; `xpath()`; XSLT |
| JSON text or Python data | `JsonDocument` | Native mappings, lists, `int`/`Decimal`, booleans, strings, and null | Maps, arrays, and atomics from `to_xdm()`; XSLT 3.0 |
| TOML text or Python data | `TomlDocument` | Native tables, arrays, strings, booleans, signed 64-bit integers, binary64 floats, and local or offset temporals | Maps, arrays, and atomics from `to_xdm()`; XSLT 3.0 |
| YAML text, bytes, or stream | `YamlDocument` / `YamlStream` | YAML 1.1 safe native scalars, sequences, and scalar-key mappings | Maps, arrays, atomics, and empty sequences from `to_xdm()`; explicit JSON projection; `YamlImportAdapter` |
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

### Extension selectors and occurrence views on data formats

All seven data entry points (`parse_xml`, `from_json`, `from_data`, `from_toml`,
`from_toml_data`, `from_yaml`, `from_yaml_stream`) accept `extensions=` (a
`pyxsd.Extensions` builder) and `extension_policy=` (an `ExtensionPolicy` or
`"off"`). `parse_xml` combines a `node_mapping=` snapshot first, then lexical
registrations from `for_node(path=...)`/`for_node(predicate=...)` and
`for_element(...)`; `NodeMapping` descriptor pins and legacy conflict checks
still apply. Views never attach to data copied by `to_data()`/projection or a
transform result.

Schemaless XML supports direct `for_node`/`for_element` mixins on lexical
elements and `for_occurrence(path)` mixins on read-only `XmlView` receivers.
Native JSON, TOML and YAML support view-only `for_pointer(pointer)` mixins
(`""` selects the root) and, on JSON with JSON Schema guidance,
`for_schema(resource, schema_pointer)` mixins matched from proven schema
applications. `for_pointer` binds to the exact pointer: two pointers holding
equal values or two YAML aliases have separate methods and addresses.

`doc.methods_at(pointer_or_address)` returns the winning `ExtensionInventory`
for that occurrence with `member.selector.receiver` (`"view"`, or `"direct"`
for XML direct nodes); it never calls members or evaluates descriptors. Native
views obtained with `doc.view_at(pointer)` expose `.value()`, `.pointer`,
`.location.document_index` (YAML stream member index) and `.applied_schemas`
(for JSON). `from_yaml_stream` freezes one snapshot and applies it independently
to each member. These documents have no `.pyi` stubs; `methods_at` is the typing
and discovery inspection surface.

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

### Native JSON encoding and XDM projection

`pyxsd.schemaless.encode_json()` serializes native JSON values (including
`Decimal` and finite `float` values) deterministically without falling back to
`str()`. Non-finite numbers, cyclic containers, non-string object keys, and
values outside the native model raise `JsonParseError`.
`pyxsd.schemaless.xdm_to_native()` converts an XDM sequence of maps, arrays,
and supported atomics back to independent native JSON data. It raises
`ValueError` for multiple root items, non-string map keys, XML nodes, function
items, unsupported atomics, or non-finite numbers. Import both from
`pyxsd.schemaless`; the implementation modules remain internal.

```python
from decimal import Decimal

from pyxsd.schemaless import encode_json, from_json, xdm_to_native

document = from_json('{"total": 10.5, "flags": [true, null]}')
assert xdm_to_native(document.to_xdm()) == {
    "total": Decimal("10.5"),
    "flags": [True, None],
}
assert encode_json({"total": Decimal("10.50")}) == '{"total": 10.50}'
```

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

## Native YAML

Native YAML is separate from XML, JSON, and TOML. `from_yaml()` decodes
exactly one YAML document from text, bytes, `bytearray`, `memoryview`, or a
readable text or byte stream; `from_yaml_stream()` decodes zero or more
documents into an immutable `YamlStream`. Input text is YAML content, never a
path. Binary input must be strict UTF-8, and a leading byte order mark (BOM)
is removed. A stream's string `name` becomes `source`; anonymous text, bytes,
unnamed streams, and directly supplied native values use `"<memory>"`.

`YamlDocument` exposes `source`, zero-based `index` in its stream, and
`report` as a `YamlDocumentReport(index, source, line, column)`. That report
is a source report with the root node's one-based mark when known, not a
validation report; YAML has no schema validation, `is_valid`, or schema
report. `YamlStream` is a frozen sequence whose parallel `documents`,
`reports`, and `source_indexes` tuples describe the same input; each source
index records the document's exact UTF-8 source slice and SHA-256 digest, and
its `span()`/`extract()` methods return `None` because YAML has no XML element
paths. `YamlDocument.to_data()` returns an independent deep copy of native
storage, and `value_at(pointer)` applies RFC 6901 syntax to supported mappings
and sequences: `~0` and `~1` escape `~` and `/`, array members use canonical
zero-based indices, and mapping keys match by native scalar value. Only exact
string keys can be addressed by a pointer token, so non-string scalar keys are
not stringified. Pointer failures derive from both `TypeError` and `ValueError`
with `code` equal to `invalid-yaml-pointer` or `unknown-yaml-pointer`; messages
name YAML pointers. A YAML document has no XML, JSON, or TOML conversion
methods such as `to_xml()`, `to_json()`, or `to_toml()`.

### Safe YAML 1.1 values and limits

PyYAML is imported lazily only by YAML decoding. `NativeYamlValue` is the safe
native value type: nulls, booleans, integers, binary64 floats, strings,
`!!binary` bytes, dates, date-times, lists, and scalar-key mappings. The
loader is a local `yaml.SafeLoader` subclass built for the call; it registers
no Python/object constructors and never mutates the global SafeLoader classes. Scalar behavior
is YAML 1.1: `yes`/`no`/`on`/`off` and `true`/`false` spellings are booleans;
integers include binary, hexadecimal, leading-zero octal, underscores, and
sexagesimal forms; floats include finite binary64 values, `.inf`, `-.inf`, and
`.nan`; timestamps become `date` or `datetime`; `!!binary` becomes `bytes`;
and null spellings become `None`. Mapping keys may be these scalar values.

The safe model rejects duplicate mapping keys, unknown or unsupported tags
(including Python tags, merge keys `<<`, `!!omap`, `!!pairs`, and custom
tags), sets, complex mapping keys, and recursive aliases with one-based source
marks. Acyclic aliases preserve shared native containers without expanding an
alias graph exponentially; copies preserve sharing within one result without
exposing mutable document storage. `from_yaml()` requires exactly one YAML
document, rejecting empty inputs and streams with additional documents;
`from_yaml_stream()` returns one `YamlDocument` per document, including a null
document for an empty document marker.

`YamlLimits` supplies optional inclusive budgets. Every field defaults to
`None`, which leaves that budget unset; each set value must be a positive
integer and booleans are rejected. Exceeding a budget raises
`YamlLimitError`, and malformed or unsupported YAML raises `YamlParseError`
with `source`, optional `line`/`column`, and the parser failure preserved as
its cause.

| `YamlLimits` field | Default | Counts |
| --- | --- | --- |
| `max_bytes` | `None` | Input bytes: UTF-8 text bytes, buffer length, or stream bytes read once |
| `max_documents` | `None` | Documents in a stream |
| `max_aliases` | `None` | Alias references across the input |
| `max_depth` | `None` | Nesting depth with each document root at depth one, following aliases at their occurrence |
| `max_nodes` | `None` | Distinct scalar, sequence, and mapping nodes across all documents; aliases are references, not new nodes |
| `max_mapping_entries` | `None` | Entry count of each mapping |
| `max_scalar_bytes` | `None` | Decoded scalar content bytes: UTF-8 string length, decoded `!!binary` byte length, or UTF-8 length of other scalar text |
| `max_projection_values` | `None` | Output budget used by `to_json_document()` |

`CapabilityUnavailable` from the pipeline errors family reports a missing
PyYAML with code `yaml-unavailable`; the message names the optional extra
`pyxsd[yaml]` (`PyYAML>=6`) and carries remediation to install it. Importing
`pyxsd.schemaless` or `pyxsd.pipeline` never imports `yaml`; the base import
stays free of PyYAML, and the missing-dependency error is raised lazily only
when a YAML operation runs.

```python
from pyxsd.schemaless import YamlParseError, from_yaml, from_yaml_stream

document = from_yaml(
    "enabled: yes\n"
    "count: 0777\n"
    "ratio: .inf\n"
    "day: 2001-12-14\n"
    "payload: !!binary SGVsbG8=\n"
    "items: [1, null]\n"
)
assert document.source == "<memory>"
assert document.index == 0
assert (document.report.line, document.report.column) == (1, 1)
assert document.value_at("/enabled") is True
assert document.value_at("/count") == 511
assert document.value_at("/day").isoformat() == "2001-12-14"
assert document.value_at("/payload") == b"Hello"

stream = from_yaml_stream("---\na: 1\n---\nb: 2\n")
assert len(stream) == 2
assert [item.to_data() for item in stream.documents] == [{"a": 1}, {"b": 2}]
assert [report.index for report in stream.reports] == [0, 1]
assert all(index.source == "<memory>" for index in stream.source_indexes)

rejected = []
for source in (
    "a: 1\na: 2\n",
    "a: &shared\n  b: *shared\n",
    "value: !!set {a, b}\n",
    "? [one, two]\n: value\n",
):
    try:
        from_yaml(source)
    except YamlParseError as parse_error:
        assert parse_error.source == "<memory>"
        assert parse_error.line is not None and parse_error.column is not None
        rejected.append(parse_error)
    else:
        raise AssertionError("duplicate, recursive, set, or complex YAML must be rejected")
assert len(rejected) == 4
```

### Native YAML as XDM

`YamlDocument.to_xdm()` converts the owned native value into an XDM 3.1
sequence with an iterative walk. `None` becomes the empty sequence; a scalar
becomes one atomic of its exact YAML 1.1 kind; a sequence becomes an
`XdmArray` whose members are XDM sequences, so nested arrays and null members
keep their nesting; and a scalar-key mapping becomes an `XdmMap` with atomic
keys in host iteration order. A null mapping key is rejected because XDM has
no null atomic. Shared acyclic alias containers convert once and the immutable
XDM containers are shared by every address; a cycle raises `YamlParseError`.
Directly constructed values outside the safe native model raise `TypeError`
naming the RFC 6901 pointer of the supported mapping or sequence being
visited, including sets, complex keys, and unknown scalar types.

| YAML value | XDM item |
| --- | --- |
| Null | Empty sequence |
| Boolean | `xs:boolean` |
| Integer | `xs:integer` |
| Finite or non-finite binary64 float | `xs:double` |
| String | `xs:string` |
| `!!binary` bytes | `xs:base64Binary` |
| Date | `xs:date` |
| Timestamp | `xs:dateTime` with an offset exactly when the native value has one |

YAML timestamps accept offsets beyond the XSD `±14:00` range. This wide
offset normalization applies only to XDM conversion: native storage and the
JSON projection policy keep the original offset, while XDM converts only an
out-of-range offset to the same instant in UTC, including at the first and
last `datetime` boundaries. An in-range offset keeps its offset, and a local
timestamp never gains one.

```python
import math

from pyxsd.schemaless import from_yaml
from pyxsd.xdm import XdmArray, XdmAtomic, XdmMap

document = from_yaml(
    "enabled: yes\n"
    "count: 0777\n"
    "ratio: .inf\n"
    "day: 2001-12-14\n"
    "at: 1979-05-27T07:32:00+17:30\n"
    "payload: !!binary SGVsbG8=\n"
    "items: [1, null]\n"
    "1: one\n"
)
[root] = document.to_xdm()
assert isinstance(root, XdmMap)
assert root.get(XdmAtomic.string("enabled")) == (XdmAtomic.boolean(True),)
assert root.get(XdmAtomic.string("count")) == (XdmAtomic.integer(511),)
assert root.get(XdmAtomic.string("day"))[0].type_name == ("{http://www.w3.org/2001/XMLSchema}date")
assert root.get(XdmAtomic.string("at"))[0].lexical == "1979-05-26T14:02:00Z"
assert root.get(XdmAtomic.string("payload"))[0].value.to_bytes() == b"Hello"
items = root.get(XdmAtomic.string("items"))[0]
assert isinstance(items, XdmArray)
assert items.members == ((XdmAtomic.integer(1),), ())
assert isinstance(root.get(XdmAtomic.integer(1))[0], XdmAtomic)
assert root.get(XdmAtomic.integer(1)) == (XdmAtomic.string("one"),)
assert math.isinf(float(root.get(XdmAtomic.string("ratio"))[0].value))
```

### Explicit native YAML JSON projection

`YamlDocument.to_json_document(projection=None)` builds a new, independent
`JsonDocument` with the same `source`, retaining JSON-compatible strings,
booleans, integers, finite floats, nulls, lists, and string-keyed mappings.
`YamlJsonProjection` is an immutable policy whose four independent fields all
default to `"reject"`:

| `YamlJsonProjection` field | Opt-in | Encoding |
| --- | --- | --- |
| `binary` | `"base64"` | Standard base64 ASCII string for `!!binary` bytes, with no line breaks |
| `temporals` | `"iso8601"` | ISO 8601 string preserving the clock, fraction, and numeric offset; UTC is canonical `Z`, and local values gain no offset |
| `non_finite` | `"string"` | `"NaN"`, `"Infinity"`, or `"-Infinity"` |
| `scalar_keys` | `"string"` | Canonical text for non-string mapping keys: strings unchanged, booleans `true`/`false`, null `null`, integers base 10, finite floats Python's shortest round-trip spelling, non-finite floats `NaN`/`Infinity`/`-Infinity`, bytes standard base64, dates and date-times ISO 8601 (UTC `Z`); a collision with another key is rejected |

Enabling one opt-in leaves the other kinds rejected. By default every binary,
temporal, non-finite float, non-string mapping key, and unsupported value is
rejected with a `YamlProjectionError` whose `report` carries one
`yaml-json-projection` error at the first rejected value's exact
`DataLocation` and pointer in document order. Complex mapping keys are
reported at the mapping location without inventing a pointer. Sets, complex
keys, unknown native kinds, and cycles are always rejected. A non-policy
projection argument raises `TypeError`.

Projection and native reads preserve alias sharing within each result.
Copies remain independent of the document and of each other. The
`max_projection_values` budget configured in `YamlLimits` at parse time
counts every value as expanded, including each address of a shared container.
JSON serialization, XDM and XML conversion, and typed reads with pointer pins
use the same budget when expanding shared containers. With no explicit
budget, those operations default to 10,000 expanded values for projections
with shared containers. Exceeding either budget raises `YamlLimitError`.

Projection is the route from YAML to JSON Schema: pass `projected.to_data()`
to `from_data(..., json_schema=...)`. To bound that separate operation on
data that can contain aliases, also pass `limits=JsonLimits(max_values=...)`.

```python
from pyxsd.schemaless import (
    YamlJsonProjection,
    YamlProjectionError,
    from_data,
    from_yaml,
)

source = from_yaml("when: 1979-05-27T07:32:00Z\npayload: !!binary SGVsbG8=\nratio: .nan\n1: one\n")
projected = source.to_json_document(
    YamlJsonProjection(
        binary="base64",
        temporals="iso8601",
        non_finite="string",
        scalar_keys="string",
    )
)
assert projected.to_data() == {
    "when": "1979-05-27T07:32:00Z",
    "payload": "SGVsbG8=",
    "ratio": "NaN",
    "1": "one",
}
validated = from_data(
    projected.to_data(),
    json_schema={
        "type": "object",
        "required": ["when", "payload", "ratio", "1"],
        "properties": {
            "when": {"type": "string", "format": "date-time"},
            "payload": {"type": "string", "contentEncoding": "base64"},
            "ratio": {"enum": ["NaN", "Infinity", "-Infinity"]},
            "1": {"type": "string"},
        },
    },
    format_assertion=True,
)
assert validated.is_valid

rejected = None
try:
    source.to_json_document()
except YamlProjectionError as error:
    rejected = error
assert rejected is not None
issue = rejected.report.issues[0]
assert issue.code == "yaml-json-projection"
assert issue.location.pointer == "/when"
assert issue.location_precision == "exact"
assert rejected.report.diagnostics_complete is True
```

### Import YAML into a pipeline

`YamlImportAdapter` accepts a selected text node or a genuine `xs:string` or
`xs:untypedAtomic` atomic. It decodes the occurrence with `from_yaml()` and
converts the native value with `to_xdm()`, returning an `ImportOutcome` whose
document format is `application/yaml` with representation `xdm-sequence` and
whose native value is the retained `YamlDocument`. The document's provenance
records the importing action and the occurrence origin as its direct parent.
A null root produces an empty XDM sequence. Malformed YAML is an operational
`YamlParseError`, not an `INVALID` validation result, and no implicit JSON or
TOML conversion occurs. Missing PyYAML surfaces the same
`CapabilityUnavailable` remediation naming `pyxsd[yaml]`.

`YamlImportAdapter` is exported lazily from `pyxsd.pipeline`; importing
`pyxsd.pipeline` or constructing the adapter does not import
`pyxsd.schemaless` or `yaml`. The first YAML occurrence import loads the YAML
decoder. See {doc}`formats` for the adapter and occurring-format matrix.

```python
from pyxsd.pipeline import (
    AdapterContext,
    DocumentProvenance,
    FormatRef,
    Occurrence,
    SourceRef,
    YamlImportAdapter,
)
from pyxsd.xdm import XdmAtomic

origin = DocumentProvenance(SourceRef("config.yaml"))
occurrence = Occurrence(
    XdmAtomic.string("count: 2\n"),
    "select",
    origin,
    0,
    None,
    None,
)
outcome = YamlImportAdapter().import_occurrence(occurrence, AdapterContext("import-yaml"))
assert outcome.native.to_data() == {"count": 2}
assert outcome.document.format == FormatRef("application/yaml", representation="xdm-sequence")
assert outcome.document.provenance.action_id == "import-yaml"
assert outcome.document.provenance.parents == (origin,)
```

`YamlLimits` also applies to projection budgets and document streams; a
budget failure is inspectable with the configured field name:

```python
from pyxsd.schemaless import YamlLimitError, YamlLimits, from_yaml, from_yaml_stream

error = None
try:
    from_yaml("a: 1\nb: 2\n", limits=YamlLimits(max_nodes=3))
except YamlLimitError as caught:
    error = caught
assert error is not None and "max_nodes=3" in str(error)

stream = from_yaml_stream("---\na: 1\n---\nb: 2\n", limits=YamlLimits(max_documents=2))
assert len(stream.documents) == 2
```

Verify the YAML paths with:

```sh
uv run --no-sync pytest tests/schemaless/test_yaml_values.py tests/schemaless/test_yaml_document.py tests/schemaless/test_yaml_xdm.py tests/schemaless/test_yaml_projection.py tests/schemaless/test_yaml_documentation.py tests/pipeline/test_yaml_import.py -q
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
