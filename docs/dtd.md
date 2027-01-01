# Inspect and validate XML 1.0 DTDs

Compile a vocabulary's original DTD, inspect its declarations, and reuse
the grammar offline. You can select the grammar in your application or
validate each document against the subsets named in its own `DOCTYPE`.
Both workflows return a `DTDDocument` with the effective XML tree,
declaration sources, attribute origins, and a validation report.

## Choose the grammar in Python

Use **application-selected** validation when your application knows the
grammar, even if the producer omits the `DOCTYPE`. Supply the expected
lexical `root` name in that case. Pass paths for files and streams for
in-memory XML or DTD text.

```python
from io import StringIO
from pyxsd.dtd import DTDSchema

grammar = DTDSchema.compile(
    StringIO("""
<!ELEMENT note (#PCDATA)>
<!ATTLIST note state (draft|sent) "draft">
""")
)
grammar.require_valid()
assert grammar.attributes["note", "state"].values == ("draft", "sent")

note = grammar.parse(StringIO("<note>Hello</note>"), root="note")
note.require_valid()
assert note.attribute_values[0].origin == "default"
assert note.to_string() == '<note state="draft">Hello</note>'

bad = grammar.parse(StringIO('<note state="lost"/>'), root="note")
assert not bad.is_valid
assert bad.report.issues[0].code == "dtd-attribute-value"
```

`grammar.declarations.events` preserves declaration order. The read-only
`elements`, `attributes`, `entities`, and `notations` indexes expose the
first effective declaration for each key. Look up an entity with
`grammar.entities["general", "author"]` or `("parameter", "common")`.
Each declaration has a `source`; `grammar.dependencies` records the
authorized resources, canonical identities, and SHA-256 digests.

Each parse composes a fresh internal subset with the selected declarations.
The supplied root and any authored `DOCTYPE` name must agree. An external
identifier must resolve to the selected grammar, directly or through an
OASIS mapping. For legacy documents only, passing
`allow_external_subset_override=True` lets the application use its grammar
without opening the conflicting subset. Inspect `note.doctype` for the
original identifiers and `note.report.metadata["dtd_external_subset_override"]`
for the decision.

Keep file-backed resources available: reuse checks the external closure's
identities and digests. Compile again after a change. Use separate schema
objects for concurrent parses.

## Follow the document's DOCTYPE

Use **document-declared** validation when the document determines the
grammar. `validate()` requires a `DOCTYPE`, reads any permitted external
subset, and checks the combined declarations for this document.

```python
from io import StringIO
from pyxsd.dtd import validate

doc = validate(
    StringIO("""<!DOCTYPE list [
  <!ELEMENT list (item+)>
  <!ELEMENT item EMPTY>
  <!ATTLIST item id ID #REQUIRED>
]><list><item id="first"/></list>""")
)
doc.require_valid()
assert doc.mode == "document-declared"
assert doc.grammar is None
assert doc.declarations.elements["item"].source.subset == "internal"
```

The validator checks content models, attribute types and defaults, fixed
values, ID uniqueness and IDREF targets, entities, and notations.
For `standalone="yes"` it also checks dependencies on external declarations
such as defaults, token normalization, and element-content whitespace.

## Work with the result

Names are lexical: `p:item` and `q:item` are distinct even if their prefixes
identify the same namespace. `root`, `walk()`, `locate()`, and `to_string()`
work on the lexical document. Serialization writes effective XML, including
defaults and expanded content. It does not reconstruct the original DTD.

`schemaless`, `to_xdm()`, and namespace-aware queries require a successful
namespace projection. For example, an unbound prefix can be legal in the
DTD and prevent projection. `CapabilityUnavailable` leaves the lexical
tree and verdict available. Reparse edited XML before requesting a new
XDM view.

For an existing XDM document or element, `validate_candidate(grammar, node)`
returns a report. Defaults apply logically without changing the node.
IDs and references are **candidate-scoped**. These checks cannot recover
an original `DOCTYPE`, entity boundaries, or standalone evidence.
{doc}`nvdl`, {doc}`associations`, and {doc}`pipelines` use this scope
for node inputs.

## Resources, limits, and failures

Direct Python calls can read local external subsets and parameter entities.
For untrusted XML, restrict those reads with `resource_policy` or reject
external references with `xml_policy`. An external parsed general entity
always needs explicit instance-read authority. An identifier mapping
(`uri_resolver`) changes the target; the resource policy still controls
access. For verified offline resources see {doc}`catalog` and
{doc}`xml-security`.

`DTDLimits()` has finite defaults for declarations, model size and depth,
entity processing, bytes and characters, validation steps, and diagnostics.
Pass `limits=DTDLimits(max_declarations=5000)` to tighten a limit.
For trusted inputs, an explicit `None` disables one budget and
`DTDLimits.unlimited()` disables all DTD budgets. XML parser limits,
resource policy, and Expat's own protections apply independently.

- Semantic findings appear in `grammar.report` or `doc.report`. Use
  `require_valid()` to raise on errors. An invalid grammar cannot be reused
  for parsing. When diagnostic retention truncates details,
  `diagnostics_complete` is false and the report still counts findings.
- `DTDInputError` reports an incompatible input or grammar selection.
  `DTDSyntaxError` reports malformed XML or DTD syntax.
  `DTDIncompleteError` signals missing evidence, for example a changed
  dependency or an unavailable tokenized attribute literal in generated
  markup. `DTDLimitError` identifies an exhausted budget. These exceptions
  derive from `DTDError`; resource-policy failures remain separate.

## XML 1.0 profile and conformance

The profile targets [XML 1.0 Fifth Edition](https://www.w3.org/TR/xml/).
XML 1.1 documents are unsupported. `exclusions` records
`proper-group-pe-nesting` (Proper Group/PE Nesting). Proper Declaration/PE
Nesting is a separate validity check. Expat can silently drop undeclared
references inside attribute defaults or entity values, including declarations
generated by parameter entities. Such inputs can escape diagnosis.
The extended Fifth Edition name handling uses finite alias tables for UTF-8;
other byte encodings use Expat's name tables.

To reproduce the optional [W3C XML test suite](https://www.w3.org/XML/Test/)
checks from a source checkout, fetch the pinned archive once. The tests
then run offline. The baseline lists the four excluded invalid cases.

```bash
uv run python -m tests.xmlts.support fetch
uv run pytest tests/conformance/test_dtd_xmlts_fetch.py tests/conformance/test_dtd_xmlts.py -q
```

See the {doc}`pyxsd.dtd API <autoapi/pyxsd/dtd/index>` for declaration
fields, limit defaults, and entry points.
