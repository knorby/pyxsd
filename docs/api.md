# API reference

```{eval-rst}
.. meta::
   :description: Look up pyxsd XSD, DTD, RELAX NG, and Schematron schema APIs, document APIs, packaged format adapters, native YAML, processing pipelines, JSON data conversion and JSON Schema, XML queries, validation errors, batches, and introspection.
```

Use {doc}`quickstart` for a complete first example. This page documents public
entry points; {doc}`data-model` describes node storage and export behavior.

For generated signatures and docstrings by module, browse the
{doc}`Python API <autoapi/pyxsd/index>`.

```{contents} On this page
:local:
:depth: 1
```

## Schema and documents

`Schema.compile(source, ...)` generates binding classes once;
`schema.parse(source, ...)` returns a `Document` for each instance.
The module-level `pyxsd.parse` resolves a supplied schema or instance hints,
compiles, and binds in one call. Call `require_valid()` when error-severity
findings should stop processing; returning a schema or document does not
itself establish validity.

Parser protections are opt-in and apply per call. Compile-time `xml_policy`
and `xml_limits` apply to the schema closure, not later instance parses.
A custom `resource_policy` instead owns reading/parsing and is retained by
the schema. See {doc}`xml-security`.

Common schema entry points; full signatures and contracts below.

```{eval-rst}
.. autosummary::
   :signatures: none

   ~pyxsd.schema.Schema.compile
   ~pyxsd.schema.Schema.parse
   ~pyxsd.schema.Schema.from_data
   ~pyxsd.schema.Schema.from_json
   ~pyxsd.schema.Schema.json_schema
   ~pyxsd.schema.Schema.iter_parse
   ~pyxsd.schema.Schema.stub
   ~pyxsd.schema.Schema.require_valid

```

```{eval-rst}
.. autoclass:: pyxsd.schema.Schema
   :members:

.. autoclass:: pyxsd.document.Document
   :members:

.. autofunction:: pyxsd.schema.compile

.. autofunction:: pyxsd.schema.parse
```

## RELAX NG

RELAX NG has a separate compiler and document type; it is not an XSD mode and
does not appear in `pyxsd.compile` or `Schema`. `pyxsd.relaxng.compile(source,
*, syntax="auto", datatype_libraries=None, resource_policy=None, xml_policy=None,
xml_limits=None, limits=None)` returns a `RelaxNGSchema`, and
`RelaxNGSchema.parse(xml, *, xml_policy=None, xml_limits=None, typed=True,
capture="none", capture_xdm=False, limits=None)` returns a
`RelaxNGDocument`. The `syntax` selector is `"auto"`, `"xml"`, or `"compact"`:
`"auto"` (the default) selects compact only for a named root whose path
component ends in a case-insensitive `.rnc` suffix, anonymous streams and every
other named source stay XML, and explicit values override the name. Selection
applies to the root only; includes and external references inherit it. The
schema also provides `stub`, `from_data`, `from_json`, `json_schema`,
`projection`, `projection_classes`, `dependencies`, `require_valid`, and
`iter_parse`. The document provides `to_dict`, `to_data`, `to_json`,
`annotations`, `revalidate`, `locate`, `write`, `to_string`, `to_xdm`, `xpath`,
`querySelector`, `querySelectorAll`, `walk`, and `transform`.

Scalar alternatives use `AlternativeValue`; correlated list assignments use
`ListInterpretation`; pattern capture returns `NodeAnnotations`. Datatype
protocols and custom-library registrations live in `pyxsd.relaxng.datatypes`.
Grammar introspection lives in `pyxsd.relaxng.introspection`, structural
comparison in `pyxsd.relaxng.comparison.compare_relaxng_structure`, budget
declarations in `RelaxNGLimits`, and RELAX NG-specific exceptions in
`pyxsd.relaxng.errors`.

See {doc}`relax-ng` for compilation, validation and recovery, typed access,
alternatives and lists, annotations, all five data formats, JSON Schema,
stubs and introspection, integrations, comparison, CLI/MCP, resources, and
deliberate exclusions.

## XML 1.0 DTDs

Use `pyxsd.dtd` to compile an external subset with `DTDSchema.compile()`,
parse XML with that grammar, or use `validate()` to follow the document's
own `DOCTYPE`. See {doc}`dtd` for examples and the
{doc}`package reference <autoapi/pyxsd/dtd/index>` for declaration records.

## Schematron

Schematron has its own compiler and report type.
{py:func}`pyxsd.schematron.compile` returns a `SchematronSchema` for standalone
ISO/IEC 19757-3:2025 schemas using the `xslt`, `xslt2`, or `xslt3` query-binding
profile. The {doc}`schematron` guide records binding support and composition rules.

`SchematronSchema.validate()` runs the selected phase and returns a
`SchematronReport`. Its `parameters` channel supplies top-level `sch:param`
values; `stylesheet_parameters` supplies top-level library `xsl:param` values.
These declarations can share an expanded name because the channels are
separate. Each value is converted through its declaration's type.

The report exposes native outcomes, `to_svrl()`, `to_json()`, and
`to_validation_report()`. {py:func}`pyxsd.schematron.schematron_error_to_svrl`
serializes a caught native error as a root-level `svrl:error`; validation
itself never turns an error into a report.

See {doc}`schematron` for the executed 2025 support matrix, schema/library composition, typed parameters, groups, visit-each, phases, serializers, and deliberate limits.

```{eval-rst}
.. autosummary::
   :signatures: none

   ~pyxsd.schematron.compile
   ~pyxsd.schematron.schematron_error_to_svrl

```

```{eval-rst}
.. autoclass:: pyxsd.schematron.SchematronSchema

.. autoclass:: pyxsd.schematron.SchematronReport
   :members:

.. autoclass:: pyxsd.schematron.SchematronCompileLimits

.. autoclass:: pyxsd.schematron.SchematronValidationLimits

.. autoexception:: pyxsd.schematron.SchematronCompileError

.. autoexception:: pyxsd.schematron.SchematronEvaluationError

.. autoexception:: pyxsd.schematron.SchematronLimitError

.. autoexception:: pyxsd.schematron.SchematronSerializationError

.. autofunction:: pyxsd.schematron.schematron_error_to_svrl
```

## Coordinated processing pipelines

{doc}`pyxsd.pipeline <autoapi/pyxsd/pipeline/index>` documents the plan builder,
native adapters, result types, and explicit sinks. `ActionResult.validations`
and `PipelineResult.validations` keep the independent additive rule results per
validation action (slot-aligned with `None` where an outcome has none), while
`present_result` projects rule findings with their `details` and
`location_precision` and MCP `pyxsd_pipeline_run` also exposes per-action
`validations` stage summaries. See {doc}`pipelines` for executable Python
examples that combine validators and gate transforms.

## Strict NVDL validation

`pyxsd.nvdl.compile(source, *, resource_policy=None, catalog=None,
resource_store=None, uri_resolver=None, adapters=None, limits=None)` returns
a reusable `NvdlProgram`. `program.dispatch(document)` inspects sections,
interpretations, and candidates without validating; `program.compile_plan`
and `Pipeline.compile(program, document=document)` build the ordinary
processing plan for the exact dispatch-time document. See {doc}`nvdl` for
the action and adapter matrix, schema sources and media types, resource
policies, limits, concurrency, and boundaries, and
{doc}`pyxsd.nvdl <autoapi/pyxsd/nvdl/index>` for the supported exports and
signatures.

## XSLT

`pyxsd.xslt` is a Python-native XSLT processor with schema-aware XSLT 2.0 and
3.0 profiles. XSD 1.1 types, `xsl:import-schema`, and typed XPath expressions
use the same schema model as validation and Python binding. It compiles a
stylesheet once and runs independent transformations from the immutable result.
The default identity is XSLT 3.0 with XPath 3.1; pass
`XsltProcessor(language="2.0", xpath="2.0")` for native XSLT 2.0 or
`XsltProcessor(language="1.0", xpath="1.0")` for native XSLT 1.0. See
{doc}`xslt` for the measured profiles, support boundaries, CLI/MCP distinction,
resources, and concurrency rules.

The main signatures are:

```text
XsltProcessor.compile(
    source, *, static_parameters=None, schema=None, extensions=None,
) -> CompiledStylesheet

CompiledStylesheet.transform(
    source=<omitted>, *, parameters=None, global_context_item=<omitted>,
    initial_match_selection=<omitted>, template_parameters=None,
    tunnel_parameters=None, initial_template=None, initial_mode=None,
    initial_function=None, initial_function_arguments=(), output_uri=None,
    delivery="stylesheet", principal_serialization=None, limits=None,
    validation=None, validation_type=None,
) -> TransformationResult

TransformationResult.to_document(schema, *, uri=None) -> Document
TransformationResult.to_json_document(*, uri=None) -> JsonDocument
TransformationResult.serialize(uri=None, *, parameters=None) -> str
TransformationResult.write(destination, uri=None, *, parameters=None) -> None
```

`compile()` accepts a path, bytes-like value, readable stream, or an
`EffectiveModule` prepared by the compiler. `transform()` also accepts an XDM
document or subtree, or a common `Document` through its coherent XDM tree.
Omit the source for an initial-template invocation. `delivery="stylesheet"`
serializes the principal and every secondary result; `"document"` builds a
document tree for tree-shaped results; `"raw"` retains the raw XDM sequence.
`principal_serialization` overrides principal output attributes for one call.

`CompiledStylesheet.as_transform(target_schema=..., on_result=...)` adapts the
compiled stylesheet for `Document.transform()`. `target_schema` is a compiled
`Schema`, `RelaxNGSchema`, or `None`; `on_result` receives the complete
`TransformationResult`.

`TransformationResult` keeps the principal entry, a mapping of absolute
secondary URIs, messages, and warnings. A result performs no I/O.
`to_document()` validates the selected result against the supplied schema and
raises `ValidationError` when it is invalid; pass `None` for a schemaless
document. `to_json_document()` converts raw XDM to a native JSON document.
`serialize()` returns a string. `write()` is an explicit write after the output
policy authorizes the destination again, and it spends the same
`max_output_bytes` budget as delivery.

`ExecutionLimits(max_frames=100_000, max_steps=None, max_documents=None,
max_output_nodes=None, max_output_bytes=None, max_resource_bytes=None,
max_annotations=262_144)` bounds one transformation and its nested
`fn:transform` calls. Nested calls share the ledger and may narrow but not
loosen a limit. `None` disables that limit; a non-positive integer is invalid.
Exhaustion raises an uncatchable `XsltDynamicError` with code
`PYXSD-XSLT-001`.

`OutputPolicy` is a protocol with one method,
`authorize(uri, *, principal)`. It authorizes an absolute output URI before the
principal or secondary content is constructed and again in
`TransformationResult.write()`. Authorization does not write.

The CLI's `pyxsd xslt` command and MCP `pyxsd_preview_transform` also use these
types, but each keeps its own output and worker boundaries. See {doc}`cli` and
{doc}`mcp`.

```{eval-rst}
.. autosummary::
   :signatures: none

   ~pyxsd.xslt.XsltProcessor.compile
   ~pyxsd.xslt.CompiledStylesheet.transform
   ~pyxsd.xslt.CompiledStylesheet.as_transform
   ~pyxsd.xslt.TransformationResult.to_document
   ~pyxsd.xslt.TransformationResult.to_json_document
   ~pyxsd.xslt.TransformationResult.serialize
   ~pyxsd.xslt.TransformationResult.write
   ~pyxsd.xslt.ExecutionLimits
   ~pyxsd.xslt.OutputPolicy
   ~pyxsd.xslt.ResultShapeError
```

## XDM values and document transforms

`Document.to_xdm()` exposes the stored tree as XDM nodes, and
`Document.transform()` runs a schema-bound document transform.

```{eval-rst}
.. autoclass:: pyxsd.xdm.nodes.XdmDocument

.. autoclass:: pyxsd.xdm.nodes.XdmNode

.. autoexception:: pyxsd.xdm.errors.XdmInputError

.. autoclass:: pyxsd.document_transform.DocumentTransform
```

## Querying a document

Common document entry points; full signatures and contracts are in the
`Document` reference above.

```{eval-rst}
.. autosummary::
   :signatures: none

   ~pyxsd.document.Document.find
   ~pyxsd.document.Document.findall
   ~pyxsd.document.Document.xpath
   ~pyxsd.document.Document.querySelector
   ~pyxsd.document.Document.querySelectorAll
   ~pyxsd.document.Document.to_dict
   ~pyxsd.document.Document.to_data
   ~pyxsd.document.Document.to_json
   ~pyxsd.document.Document.to_string
   ~pyxsd.document.Document.transform
   ~pyxsd.document.Document.revalidate
   ~pyxsd.document.Document.write
   ~pyxsd.document.Document.require_valid

```

`find(path, *, namespaces=None)` returns a bound node or `None`;
`findall(...)` returns a list. Both use ElementTree paths relative to the
document root. `xpath(expr, *, namespaces=None)` returns original bound
nodes for node results and passes scalar results through. Absolute XPath
paths include the root name. `querySelector(selector, *, namespaces=None)`
returns the first matching bound element or `None`, and `querySelectorAll(...)`
returns a static list of matching bound elements using CSS selectors (see
{ref}`css`). See {doc}`data-model` for whitespace, namespace, and
source-fidelity limits, and {doc}`quickstart` for runnable queries.

## JSON data conversion

See {doc}`data-conversion` for all five format contracts, executable round
trips, root selection, fidelity, and JSON Schema validation limits.

- `Document.to_data()` returns JSON-safe Python values; `to_json()` encodes
  the same data, with optional `indent`. Both default to `format="pyxsd"`,
  `fidelity="best-effort"`, `typed=True`, and `always_list=False`. Export
  reads the current tree without revalidation; `to_dict()` retains raw
  Python/XSD values instead.
- `Schema.from_data()` and `from_json()` return a normally bound `Document`
  with a validation report. Both default to `format="pyxsd-json"` and
  `fidelity="strict"`, and accept `element` and `namespaces`. JSON input is
  content, not a filename. Conversion failures raise `PyXSDError`; XSD
  findings remain on the report until `require_valid()` is called.
- `Schema.json_schema()` constructs Draft 2020-12 JSON Schema for any of the
  five export formats, without instance data or optional dependencies. It
  defaults to `format="pyxsd-json"`, `element=None`, `fidelity="strict"`,
  `typed=True`, and `always_list=False`. Root-absorbed native/Parker require
  one concrete global root or explicit selection; the other formats describe
  all concrete globals when unselected. Native options must match export;
  both generation fidelities currently yield the same structural description.
  This is not full XSD validation or the separate Pydantic projection.

The following type aliases describe conversion annotations, not additional
runtime entry points:

```{eval-rst}
.. py:type:: FormatName

   One of ``"pyxsd"``, ``"pyxsd-json"``, ``"parker"``, ``"badgerfish"``,
   or ``"jsonml"``.

.. py:type:: Fidelity

   ``"strict"`` or ``"best-effort"``; representation policy, not XSD validity.

.. py:type:: JsonValue

   A recursive JSON-compatible value: ``None``, boolean, integer, finite
   float, string, list of such values, or string-keyed dictionary of them.
```

## Schemaless XML, native JSON, and native TOML

See {doc}`schemaless-data` for schemaless XML, native JSON, native TOML,
native YAML, XDM maps and arrays, typing and profiles, node mappings, explicit
XML projection, explicit JSON projection, JSON Schema guidance, and OpenAPI
XML metadata.

`pyxsd.schemaless` exports `parse_xml`, `from_json`, `from_data`, `from_toml`,
`from_toml_data`, `from_yaml`, `from_yaml_stream`, `SchemalessDocument`,
`JsonDocument`, `TomlDocument`, `YamlDocument`, `YamlStream`, `NativeView`,
`NativeLocation`, `TypePolicy`,
`TomlLimits`, `TomlJsonProjection`, `YamlLimits`, `YamlJsonProjection`,
`XmlMapping`, `MappingRule`, `NodeMapping`, the `attribute`/`text`/`child`/
`children` descriptors, profile records, scalar adapters, and the family's
error types, including `TomlParseError`, `TomlLimitError`,
`TomlProjectionError`, `YamlParseError`, `YamlLimitError`, and
`YamlProjectionError`. `SchemalessDocument.schema` is `None`; schema-directed
operations fail explicitly rather than implying validation. Native JSON values
remain mappings, lists, `int`/`Decimal`, booleans, strings, or null until
`to_xdm()` or an explicit `to_xml()` projection is requested. Native TOML
values keep their TOML scalar kinds, including native temporals and non-finite
floats, until the same explicit views are requested. Native YAML is a safe
YAML 1.1 model with lazy `PyYAML>=6` (extra `pyxsd[yaml]`), no schema
validation, owned alias-preserving copies, XDM conversion, explicit JSON
projection, and pipeline import; see {doc}`formats` for packaged format and
conversion adapters.

```{eval-rst}
.. py:function:: pyxsd.schemaless.parse_xml

   Read schemaless XML from a path, bytes, stream, or caller-built element.

.. py:function:: pyxsd.schemaless.from_json

   Decode JSON text, bytes, or a stream into a native JSON document.

.. py:function:: pyxsd.schemaless.from_data

   Copy Python data into a native JSON document.

.. py:function:: pyxsd.schemaless.from_toml

   Decode TOML text, bytes, bytearray, memoryview, or a stream into a native
   TOML document.

.. py:function:: pyxsd.schemaless.from_toml_data

   Copy Python data into a native TOML document.

.. py:class:: pyxsd.schemaless.SchemalessDocument

   Editable lexical XML document with no XSD or RELAX NG binding.

.. py:class:: pyxsd.schemaless.JsonDocument

   Native JSON document addressed by RFC 6901 JSON Pointers.

.. py:class:: pyxsd.schemaless.TomlDocument

   Native TOML root table addressed by the shared RFC 6901 pointer syntax.

.. py:class:: pyxsd.schemaless.TypePolicy

   Immutable, document-local scalar interpretation policy.

.. py:class:: pyxsd.schemaless.TomlLimits

   Optional byte, depth, and value budgets for native TOML input.

.. py:class:: pyxsd.schemaless.TomlJsonProjection

   Explicit policy for encoding TOML temporals and non-finite floats as JSON.

.. py:class:: pyxsd.schemaless.XmlMapping

   Root name and per-pointer rules for native JSON/TOML-to-XML projection.

.. py:class:: pyxsd.schemaless.TomlParseError

   Malformed, non-native, or unrepresentable TOML input or output.

.. py:class:: pyxsd.schemaless.TomlLimitError

   A native TOML input that exceeds a configured byte, depth, or value budget.

.. py:class:: pyxsd.schemaless.TomlProjectionError

   A native TOML value that the selected JSON projection policy rejects.

.. py:class:: pyxsd.schemaless.NodeMapping

   Document-local registry of descriptor mixins for XML occurrences.
```

## Native YAML documents

See {doc}`schemaless-data` for the complete YAML value, limit, XDM, JSON
projection, and pipeline import contracts. See {doc}`formats` for packaged
DOCX/EPUB/MXL, catalog HTML recovery, and sandboxed Pandoc conversion
adapters.

```{eval-rst}
.. py:function:: pyxsd.schemaless.from_yaml

   Decode exactly one safe YAML 1.1 document from text, bytes, a buffer, or a
   readable stream without treating text as a path.

.. py:function:: pyxsd.schemaless.from_yaml_stream

   Decode zero or more safe YAML 1.1 documents into an immutable
   :class:`~pyxsd.schemaless.YamlStream` with source reports and indexes.

.. py:type:: pyxsd.schemaless.NativeYamlValue

   A safe native YAML value: null, boolean, integer, binary64 float, string,
   ``!!binary`` bytes, date, date-time, list, or scalar-key mapping.

.. py:class:: pyxsd.schemaless.YamlDocument

   One owned native YAML value with source, index, source report, RFC 6901
   reads, XDM conversion, and explicit JSON projection.

.. py:class:: pyxsd.schemaless.YamlDocumentReport

   Source evidence for one YAML document: stream index, source name, and
   optional one-based root line and column.

.. py:class:: pyxsd.schemaless.YamlStream

   Immutable sequence of YAML documents with parallel reports and source
   indexes.

.. py:class:: pyxsd.schemaless.YamlLimits

   Optional positive budgets for YAML bytes, documents, aliases, depth, nodes,
   mapping entries, scalar bytes, and projection values.

.. py:class:: pyxsd.schemaless.YamlJsonProjection

   Explicit policy for encoding YAML binary, temporal, non-finite, and
   non-string scalar-key values as JSON; each field defaults to reject.

.. py:class:: pyxsd.schemaless.YamlParseError

   Malformed, ambiguous, or unsupported YAML input with optional source mark.

.. py:class:: pyxsd.schemaless.YamlLimitError

   YAML input or projection that exceeds a configured budget.

.. py:class:: pyxsd.schemaless.YamlProjectionError

   A native YAML value that the selected JSON projection policy rejects.
```

## Modes and the node protocol

See {doc}`binding` for `BindingPolicy` and `ParseModes`. Some complex child
descriptors read as `None` after parsing even when the node exists in
`_children_`; use the query methods to retrieve it.

```{eval-rst}
.. autoclass:: pyxsd.binding.BindingPolicy
   :members:

.. autoclass:: pyxsd.binding.ParseModes

.. py:attribute:: pyxsd.binding.ParseModes.STRICT

   Drop invalid values; retain explicit legacy local-name binding.

.. py:attribute:: pyxsd.binding.ParseModes.LAX

   Retain best-effort values with explicit legacy local-name binding, without
   suppressing findings.

.. py:attribute:: pyxsd.binding.ParseModes.NAMESPACED

   Match expanded XML names with strict value retention. This is the default
   policy.

.. py:attribute:: pyxsd.binding.ParseModes.LAX_NAMESPACED

   Match expanded XML names and retain best-effort values without suppressing
   findings.

.. py:class:: pyxsd.schema_base.SchemaBase

   Base of generated complex binding classes. See the data-model guide.

.. autoclass:: pyxsd.nodes.XMLNode
   :members:

.. autofunction:: pyxsd.nodes.expanded_name

.. autofunction:: pyxsd.nodes.index_by_id
```

`pyxsd.nodes.expanded_name(node)` returns an element node's Clark-notation
name, using the bound descriptor when legacy local-name binding stored only
the local part. `pyxsd.nodes.index_by_id(root, *, attribute="id")` groups
matching nodes in document order, preserving duplicates and ignoring blank
values. These helpers do not implement XML ID typing, XLink, or XInclude.
For inspection and composition, see {ref}`xlink` and {ref}`xinclude`.

(xlink)=
## XLink inspection and local references

Use `pyxsd.xlink` on an existing XSD, RELAX NG, or schemaless XML tree.
`attributes` reads the seven Simple XLink attributes as stored, and
`LinkAttributes.is_simple` recognizes explicit and implied simple links
under the chosen XLink edition. `select_href` lets a vocabulary choose its
preferred attribute by expanded name, distinguishing empty from absent.

```python
from pyxsd.schemaless import parse_xml
from pyxsd.xlink import LocalIndex, analyze_expansions, attributes

doc = parse_xml(
    b'<root xmlns:x="http://www.w3.org/1999/xlink"><shape id="box"/><use x:href="#box"/></root>'
)
link = attributes(doc.view_at("/root/use"))
assert link is not None and link.is_simple("1.1")
index = LocalIndex(doc.root, ids=("id",))
assert index.resolve(link.href).target is doc.view_at("/root/shape").node

report = analyze_expansions(doc, element_names=("use",), ids=("id",))
assert report.cycles == report.unresolved == ()
```

The index selects `xml:id` by default. Pass the vocabulary's expanded ID
attributes or a selector if you have schema typing evidence. An index is a
snapshot that keeps the target elements; rebuild it after editing. A
duplicate ID yields ambiguity without a preferred target. Local fragments
match literal IDs without decoding escapes or interpreting base URIs.

Only select elements whose links expand subtrees when asking for cycle
analysis. The detached report records exact occurrences, and the caller
chooses how to treat them. These Python operations never open referenced
resources. See the [generated XLink reference](autoapi/pyxsd/xlink/index)
for signatures and result types.

(css)=
## CSS selection and inspection

Select elements with CSS selectors and inspect CSS declarations and
stylesheets from Python on XSD, RELAX NG, and schemaless XML documents.
Selector matching uses [cssselect2](https://github.com/Kozea/cssselect2) in
XML mode; CSS syntax parsing uses
[tinycss2](https://github.com/Kozea/tinycss2). Both are pure-Python base
dependencies, and CSS modules import them lazily.

### Selecting bound XML elements

`Document.querySelector(selector, *, namespaces=None)` returns the first
matching bound element or `None`. `Document.querySelectorAll(selector, *,
namespaces=None)` returns a static `list` of matching bound elements in
document order (possibly empty). Both are inherited by XSD `Document`,
`pyxsd.relaxng.RelaxNGDocument`, and schemaless XML documents. Each match is
the original bound Python object, so its XSD types, RELAX NG bindings,
extension methods, and identity are preserved. `None` is returned for no
match; test with `is not None` rather than truthiness, because some typed
XSD values compare equal to zero.

```python
from pyxsd import css, lexical_attribute
from pyxsd.schemaless import parse_xml

doc = parse_xml(
    b'<svg xmlns="http://www.w3.org/2000/svg" xmlns:z="http://www.w3.org/1999/xlink">'
    b'<g id="shapes"><rect id="a" width="10" style="fill: red; stroke-width: 2"/></g>'
    b'<use z:href="#a"/></svg>'
)
ns = {"s": "http://www.w3.org/2000/svg", "x": "http://www.w3.org/1999/xlink"}

rect = doc.querySelector("s|g > s|rect", namespaces=ns)
assert rect is not None
assert rect is doc.querySelectorAll("s|rect", namespaces=ns)[0]
uses = doc.querySelectorAll("s|use[x|href]", namespaces=ns)
assert len(uses) == 1
assert lexical_attribute(uses[0], "{http://www.w3.org/1999/xlink}href") == "#a"
assert doc.querySelector("s|missing", namespaces=ns) is None

style = lexical_attribute(rect, "style")
assert style is not None
decls = css.inspect_declarations(style)
assert [(d.name, d.important) for d in decls.declarations] == [
    ("fill", False),
    ("stroke-width", False),
]
```

Matching observes the current bound tree, including committed mutations,
and builds a fresh projection for each call; the returned list is a snapshot,
while the element objects themselves stay live. A comma-separated selector
list is one query, and an element matched by several branches appears once per
occurrence. The document element is a candidate. Two equal-valued sibling
occurrences stay distinct results. A document without a root element raises
`PyXSDError`.

Namespace and name rules in XML mode:

- Selector prefixes come from the `namespaces` mapping, not from prefixes in
  the XML source. In `namespaces={"x": "http://www.w3.org/1999/xlink"}`,
  `x|href` matches an attribute in the XLink namespace whether the source
  spelled it `xlink:href` or `z:href`.
- An unprefixed type selector such as `rect` matches any namespace unless
  `namespaces` contains a `None` key, which sets the default namespace for
  unprefixed type selectors. Write `s|rect` for one namespace, `|rect` for
  elements in no namespace, and `*|rect` or unprefixed `rect` for any
  namespace.
- Unprefixed attribute selectors such as `[width]` match unqualified
  attributes only. Use a namespace prefix for namespaced attributes, as in
  `[x|href]` above.
- Element and attribute names are case-sensitive. `#id` and `.cls` match
  literal unqualified `id` and `class` attributes; `#id` does not match
  `xml:id`. For `xml:id`, pass the XML namespace URI in `namespaces` and use
  an attribute selector such as `[xml|id="box"]`. Duplicate IDs match each
  occurrence; use {ref}`xlink` `LocalIndex` when you need uniqueness checks
  and reference resolution.

Only document-level query methods are provided. Element-scoped CSS queries
are not methods on bound elements, avoiding schema attribute name
collisions and the ancestry, sibling-position, and language-inheritance
differences of element-scoped selectors. Matching is static over elements:
pseudo-classes that require an interactive browser state (such as `:hover`)
or pseudo-elements (such as `::before`) do not select tree elements, and
selectors do not compute styles.

Selectors are passed to cssselect2 without pyxsd-specific rewrites or feature
guards. Invalid syntax, unsupported selector forms, and cssselect2 syntax
errors raise `pyxsd.css.SelectorError`, a `PyXSDError` subclass with
`message` and optional one-based `line` and `column` (populated when
cssselect2 reports an offending token, otherwise `None`; `__cause__` holds
the upstream exception):

```python
from pyxsd import PyXSDError, css
from pyxsd.schemaless import parse_xml

doc = parse_xml(b"<root><item/></root>")
try:
    doc.querySelector("item::unknown")
except css.SelectorError as exc:
    assert isinstance(exc, PyXSDError)
    assert exc.line == 1 and exc.column is not None and exc.column > 1
else:
    raise AssertionError("expected SelectorError")
```

### Inspecting inline CSS declarations
`css.inspect_declarations(text)` parses a Unicode declaration list, such as a
`style` attribute obtained with `pyxsd.lexical_attribute`. Pass decoded text,
never raw document bytes or re-encoded XML attribute values.

The returned `DeclarationList` holds the exact input `source`,
`declarations`, and `issues`:

- Each `Declaration` has `name` (original spelling and case, so custom
  properties such as `--ThemeColor` and `FILL` are distinguished from
  `fill`), `value` (serialized CSS component values without `!important`;
  token spelling and spacing can be normalized, such as a leading space
  after the colon, and malformed tokens serialize with tinycss2 placeholders
  such as `url([bad url])`), `important` (`bool`), and one-based `line` and
  `column` of the property name. Declaration order and duplicates are
  preserved.
- Each `CssIssue` has `code`, `message`, `line`, and `column`. `issues` are
  sorted by source position and include both malformed list items and
  component-value token errors nested inside kept declarations' values (for
  example `bad-url` in `fill:url(bad value)` or `var(--x, url(bad value))` —
  the declaration is still returned alongside its diagnostic). At-rules or
  qualified rules found inside a declaration list produce code
  `"unexpected-rule"`, and tinycss2 error-recovery codes such as `"invalid"`
  and `"bad-url"` are passed through.

```python
from pyxsd import css

parsed = css.inspect_declarations("fill: red; fill: blue !important; --MiX: 4")
assert [d.name for d in parsed.declarations] == ["fill", "fill", "--MiX"]
assert parsed.declarations[1].important is True
assert parsed.source == "fill: red; fill: blue !important; --MiX: 4"
assert parsed.issues == ()
```

Inspection parses CSS syntax only. It does not validate property values
against SVG or CSS property grammars, compute specificity, apply inheritance,
or evaluate custom-property `var()` references.

### Inspecting stylesheets and web encodings

`css.inspect_stylesheet(source, *, protocol_encoding=None)` accepts Unicode
`str` or `bytes` and returns a `Stylesheet` with `source`, `encoding`,
`rules`, `references`, and `issues`. It never reads files, opens network
connections, resolves base URLs, or applies rules.

```python
from pyxsd import css

sheet = css.inspect_stylesheet(
    b'@charset "ISO-8859-1"; @import "theme.css"; rect { fill: url(grad.svg#red); }'
)
assert sheet.encoding == "windows-1252"
assert [(r.kind, r.name) for r in sheet.rules] == [
    ("at-rule", "charset"),
    ("at-rule", "import"),
    ("qualified-rule", None),
]
assert [(r.kind, r.href) for r in sheet.references] == [
    ("import", "theme.css"),
    ("url", "grad.svg#red"),
]
assert sheet.issues == ()
```

For `bytes`, encoding follows CSS byte-stream precedence: a byte-order mark,
then a recognized `protocol_encoding` label, then a leading `@charset` rule,
then UTF-8. Encoding labels follow WHATWG rules via webencodings, so
`ISO-8859-1` selects `windows-1252` (where byte `0x80` decodes as `€`, not a
control character) and unrecognized labels fall through to the next source.
An unknown encoding label in `@charset` falls back the same way, and malformed
byte sequences decode with replacement characters. `encoding` reports the
chosen encoding's canonical web name. For `str` input, `encoding` is `None`
and `protocol_encoding` is ignored: XML encoding declarations and HTTP
headers for XML documents are handled by XML parsers, not CSS byte decoding.

`rules` contains top-level rules in source order. A `Rule` has `kind`
(`"qualified-rule"` or `"at-rule"`), `name` (the lowercased at-rule keyword
without `@`, or `None` for a qualified rule), `prelude` (serialized prelude
tokens), `content` (the serialized interior of a `{...}` block without the
braces, `""` for an empty block, or `None` for a rule with no block), and
one-based `line` and `column`. Nested rules inside conditional group rules
such as `@media` remain in their parent rule's serialized `content`.

`references` lists literal external references in document order, without
deduplication, including references inside nested blocks and selector-free
preludes:

- `kind="import"`: the literal target string or `url(...)` of a top-level
  `@import` rule (its first non-whitespace, non-comment token). The
  `@import` target is counted once as `"import"`, not a second time as
  `"url"`. A `@import` whose first token is not a literal string or literal
  `url(...)` produces no `"import"` reference.
- `kind="url"`: literal `url(...)` tokens (including quoted `url("...")`
  function forms), with CSS escapes decoded and surrounding whitespace
  stripped.

Each `Reference` records `href` (the CSS-decoded URL text, not resolved
against a base URL and not checked for safety), `line`, and `column` of the
URL or string token. Dynamic URLs (for example `var(--icon-url)` or computed
`attr()` values) are not resolved, and plain strings inside CSS values (such
as `content: "https://..."`) are not reported as references. `issues`
combines top-level parser errors and nested token errors in source-position
order as `CssIssue` records.

A literal URL inventory is an inspection aid, not a security verdict. It
cannot enumerate every URL an engine might compute, and parsing CSS never
certifies that a document or stylesheet is safe to render.

### Where CSS selection runs

CSS selection and `pyxsd.css` inspection are Python API features on bound XML
documents. They are not part of the formula language, XDM snapshots, or
non-XML JSON, TOML, and YAML documents. General CSS selector strings are not
CLI query flags or `pyxsd_query_document` parameters (`pyxsd_query_document`
accepts `xpath` or `location`).

Published XML vocabulary operations can use `querySelector` and
`querySelectorAll` inside their Python methods and return ordinary
serializable results, exposing CSS-driven logic through authorized CLI and
MCP operation calls without adding a general CSS query parameter to those
surfaces. See {doc}`extensions` and {doc}`xml-security` for authorization and
resource-use boundaries.

See the [generated CSS reference](autoapi/pyxsd/css/index) for all result
record fields and signatures.

## Errors

`PyXSDError` signals fatal input problems, such as unreadable or malformed
files. `ValidationError` is raised by `require_valid()` and carries the failing
report. See {doc}`validation` for report classes, issue codes, and locations.

```{eval-rst}
.. autoclass:: pyxsd.exceptions.PyXSDError
   :undoc-members:

.. autoclass:: pyxsd.exceptions.ValidationError
   :members:

.. autoclass:: pyxsd.exceptions.PyXSDWarning
   :undoc-members:
```

## Batch parsing

See {doc}`batch` for stop/report policies, sequential reuse, and resource limits.

```{eval-rst}
.. autoclass:: pyxsd.batch.DocumentSource
   :members:

.. autoclass:: pyxsd.batch.ParseOutcome
   :members:

.. autoclass:: pyxsd.batch.InputFailure
   :members:

.. autoclass:: pyxsd.batch.BatchParseError
   :members:

.. autofunction:: pyxsd.batch.iter_parse
```

### Optional Parquet datasets

See {doc}`integrations` for the optional adapter entry points and
{doc}`batch` for dataset publication and failure behavior.

```{eval-rst}
.. autoclass:: pyxsd.integrations.dataset.DatasetResult
   :members:

.. autoclass:: pyxsd.integrations.dataset.DatasetExportError
   :members:
```

## Type stubs for generated classes

`Schema.stub(*, compact=False, component_ids=None, depth=None) -> str`
and `RelaxNGSchema.stub(...)` render the live generated classes, including
effective direct extension mixin methods when the schema was compiled with
`extensions=`. They do not call `require_valid()`. View-only methods are
listed separately as conditional-view guidance comments. See {doc}`stubs`
for consumption, annotations, filtering, and limitations.

```{eval-rst}
.. autofunction:: pyxsd.stubs.emit_stub

.. autofunction:: pyxsd.relaxng.stubs.emit_relaxng_stub
```

### Native schema exploration and filtered views

`pyxsd.introspection` describes declarations without optional dependencies:

```{eval-rst}
.. autofunction:: pyxsd.introspection.describe_schema

.. autofunction:: pyxsd.introspection.find_components

.. autofunction:: pyxsd.introspection.describe_component

.. autofunction:: pyxsd.introspection.related_components
```

Global IDs combine kind and expanded name. Local/anonymous IDs use declaration
addresses rather than Python object identities. Duplicate globals retain all
occurrences, with `#2`, `#3`, etc. on later IDs. Unknown IDs raise `KeyError`.
Descriptions are cached frozen snapshots; recompile after schema or overlay
changes. Origins refer to the original schema before composition.

Descriptions include facets, assertions, derivation, substitution/identity
constraints, accessors, and particle trees. Member occurrence summaries are
conservative; exact choice/group relationships are in `particle`. Attribute-use
bounds are exact. Pattern facets preserve their AND-of-OR restriction groups.
These descriptions cover shapes the optional data adapters cannot project.

(the-two-modes)=
(truthfulness-contract)=
(the-overlay-extension-loop)=
(example-full-mode)=
(example-compact-mode)=
The stub tutorial previously on this page is in {doc}`stubs`.

## Mixin extensions, operations, views and additive checks

See {doc}`extensions` for selectors, precedence, legacy hook behavior, view and
`methods_at` semantics, and policy rules. Metadata records and inventories are
data-only; inspecting them or rendering stubs never invokes properties,
descriptors or supplier functions. The decorators `pyxsd.operation` and
`pyxsd.validation_rule` and the rule record `ExtensionRule` are documented in
{doc}`pyxsd.operations <autoapi/pyxsd/operations/index>` (including
`ExtensionInventory`, `ExtensionMember`, `OperationSpec`, `OperationParameter`
and `OperationType`) and
{doc}`pyxsd.extension_validation <autoapi/pyxsd/extension_validation/index>`
(including `ExtensionRule`). Published operations are described and invoked
through `pyxsd.operation_service` (`describe_operations` and `call_operation`)
on compiled schemas or bound documents, and additive validation policies use
`pyxsd.ExtensionPolicy` with `pyxsd.extension_policy` as their public module.

Rule evidence keeps its native `ValidationIssue.details`, `location_precision`,
and `related_locations` through pipeline presentation:
`pyxsd.pipeline.adapters.project_rule_diagnostics` projects the rule stage
without modifying either native report, and `present_result` emits those
diagnostics with `details` and `location_precision` (not only `native_present`)
even on valid report-mode runs. `ActionResult.validations` and
`PipelineResult.validations` on {doc}`pyxsd.pipeline.results <autoapi/pyxsd/pipeline/results/index>`
retain the native `ExtensionValidation` slots. MCP `pyxsd_validate_document`,
`pyxsd_validate_documents`, `pyxsd_query_document`, and `pyxsd_explain_issue`
expose the same separation and retained rule findings over the wire (see
{doc}`mcp`); standalone Schematron stays on its own API and tools.

```{eval-rst}
.. autoclass:: pyxsd.extensions.Extensions
   :members:

.. autoclass:: pyxsd.extension_policy.ExtensionPolicy
   :members:

.. autoclass:: pyxsd.operations.ExtensionMember

.. autoclass:: pyxsd.operations.OperationSpec
   :members:

.. autoclass:: pyxsd.operations.OperationParameter
   :members:

.. autoclass:: pyxsd.operations.OperationType

.. autoclass:: pyxsd.extension_validation.ExtensionValidation
   :members:

.. autoexception:: pyxsd.extension_validation.ExtensionValidationIncompleteError

.. autofunction:: pyxsd.operation_service.describe_operations

.. autofunction:: pyxsd.operation_service.call_operation

.. autoclass:: pyxsd.operation_service.OperationBatch

.. autoclass:: pyxsd.operation_service.OperationItem

.. autofunction:: pyxsd.pipeline.adapters.project_rule_diagnostics

.. autoclass:: pyxsd.pipeline.results.ActionResult

.. autoclass:: pyxsd.pipeline.results.PipelineResult

.. autoclass:: pyxsd.extension_views.XmlView
   :members:

.. autoclass:: pyxsd.extension_views.NativeView
   :members:

.. autoclass:: pyxsd.extension_views.NativeLocation

.. autoclass:: pyxsd.extension_views.AppliedSchema

.. autofunction:: pyxsd.extension_views.lexical_attribute
```

## Parser and resource policies

See {doc}`xml-security` for profile choices, defaults, remote authorization,
and the `ResourcePolicy` protocol. A policy replaces parsing and cannot be
combined with `xml_policy` or `xml_limits`.

```{eval-rst}
.. autoclass:: pyxsd.xml_policy.XmlParserPolicy
   :members:

.. autoclass:: pyxsd.xml_policy.XmlLimits
   :members:

.. autoclass:: pyxsd.remote.RemoteResourcePolicy
   :members:

.. autoclass:: pyxsd.remote.RemoteLimits
   :members:

.. autoclass:: pyxsd.remote.RemoteTransport
   :members:

.. autoclass:: pyxsd.remote.HttpClientTransport
   :members:

.. autoclass:: pyxsd.resource_policy.ResourcePolicy
   :members:

.. autoclass:: pyxsd.resource_policy.ResourcePolicyError
   :undoc-members:
```

## Source spans

`SourceIndex` indexes exact original-byte ranges without building another
tree. It underlies MCP source-subtree queries; `Document` does not expose
spans directly. The whole input is parsed and policy-checked before returning
a span. Paths use expanded names and same-name sibling indexes, as issue
locations do.

Compact RELAX NG diagnostics instead carry a `SourceTextSpan`, whose offsets
address decoded source text rather than original bytes.

```{eval-rst}
.. autoclass:: pyxsd.source_spans.SourceIndex
   :members:

.. autoclass:: pyxsd.source_spans.SourceSpan
   :members:

.. autoclass:: pyxsd.locations.SourceTextSpan

.. autoclass:: pyxsd.locations.PathStep

.. autoclass:: pyxsd.locations.IssueLocation

.. autoclass:: pyxsd.locations.ConstraintInfo

.. autoclass:: pyxsd.locations.NodeLookup
```

## Transforms

See {doc}`transforms/using` for return and revalidation behavior and
{doc}`transforms/class` for `Transform`, `Displayer`, `iter_tree`, and built-ins.

`Document.transform()` dispatches a `DocumentTransform` before treating a
callable as a root transform.

`doc.transform(ToData(...))` uses the same options and defaults as
`Document.to_data()`. `ToData` is also available through the CLI transform
loader; call-time keyword options override its construction options.

```{eval-rst}
.. autoclass:: pyxsd.transforms.to_data.ToData
   :members: __call__
```

### Supporting records and entry-point aliases

These records describe introspection and resource-policy results. The aliases
below point to the same implementations documented above.

```{eval-rst}
.. autoclass:: pyxsd.introspection.SchemaDescription

.. autoclass:: pyxsd.introspection.ComponentDescription

.. autoclass:: pyxsd.introspection.MemberDescription

.. autoclass:: pyxsd.introspection.ParticleDescription

.. autoclass:: pyxsd.introspection.FacetDescription

.. autoclass:: pyxsd.introspection.WildcardDescription

.. autoclass:: pyxsd.introspection.IdentityDescription

.. autoclass:: pyxsd.resource_policy.ResourceData

.. autoclass:: pyxsd.remote.RemoteResponse

.. autoclass:: pyxsd.remote.RemoteTransportError

.. autofunction:: pyxsd.schema.load_overlay_classes

.. autofunction:: pyxsd.dict_export.bound_to_dict

.. autofunction:: pyxsd.data_conversion.export.bound_to_data

.. py:module:: pyxsd.introspection

.. py:module:: pyxsd.version_gates

.. py:currentmodule:: None

.. py:function:: pyxsd.compile
   :canonical: pyxsd.schema.compile

.. py:function:: pyxsd.parse
   :canonical: pyxsd.schema.parse

.. py:class:: pyxsd.ValidationError
   :canonical: pyxsd.exceptions.ValidationError

.. py:class:: Document
   :canonical: pyxsd.document.Document

   Alias for :class:`pyxsd.document.Document`.

.. py:class:: Schema
   :canonical: pyxsd.schema.Schema

   Alias for :class:`pyxsd.schema.Schema`.

.. py:method:: to_dict

   See :meth:`pyxsd.document.Document.to_dict` for dictionary export.

.. py:method:: to_data

   See :meth:`pyxsd.document.Document.to_data` for JSON-safe data export.

.. py:method:: from_data

   See :meth:`pyxsd.schema.Schema.from_data` for document data import.

.. py:method:: XmlParserPolicy.strict
   :canonical: pyxsd.xml_policy.XmlParserPolicy.strict

.. py:method:: pyxsd.transforms.Transform.makeElemObj
   :canonical: pyxsd.transforms.transform.Transform.makeElemObj
```
