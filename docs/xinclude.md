(xinclude)=

# Compose XML with XInclude

Assemble XML and literal text from explicitly supplied resources. Inspect
authored `xi:include` instructions before composition, select fragments with
XPointer, and trace validation findings back to the source and include
occurrence that supplied them.

## Inspect and compose

```python
from pyxsd.xinclude import Source, compose, inspect

source = Source(
    b'<book xmlns:xi="http://www.w3.org/2001/XInclude">'
    b'<xi:include href="chapter.xml" fragid="intro"/>'
    b"</book>",
    uri="https://books.example/book.xml",
)

(site,) = inspect(source, version="1.1")
result = compose(
    source,
    version="1.1",
    resources={"https://books.example/chapter.xml": b'<chapter xml:id="intro">Start</chapter>'},
)
assert site.href == "chapter.xml"
assert result.document.root_element.children[0].name == "chapter"
xml = result.to_bytes()
```

Inspection does not open inclusion targets or evaluate selectors. Composition
accepts a mapping of absolute resource URIs to bytes or an explicit `Reader`
which authorizes each abstract request and opens its granted representation.
Both accept a coherent XDM snapshot as a primary source. Use `Source` when
including text from the primary document itself; a supplied snapshot does
not establish that the original bytes are available.

## Editions and pointers

Both editions use `http://www.w3.org/2001/XInclude`. Select the edition
explicitly, according to the authored document's contract.

| Feature | 1.0 | 1.1 |
| --- | --- | --- |
| XML selection | `xpointer` | `xpointer` or `fragid`; `xpointer` takes precedence |
| `parse` | `xml` or `text` | Aliases plus XML and text media types, including `+xml` |
| Text fragments | Whole decoded text | RFC 5147 `char=` and `line=`, with zero-based, half-open ranges |
| Authored attributes | Standard inclusion attributes | Also copy qualified non-`xml` attributes; the `local-attributes` namespace becomes unqualified |
| `set-xml-id` | Ignored | Set or remove `xml:id` on the top-level included elements |

`pyxsd.xpointer.select()` operates on a supplied XDM document without
resource access. The `standard` profile supports shorthand IDs, `element()`,
and `xmlns()`. The default `xpath` profile also supports bounded XPath 1.0
node selection in `xpath1()`, `xpath()`, and `xpointer()`. Pointer parts run
left to right until one selects nodes. IDs depend on captured evidence;
an arbitrary attribute spelled `id` is insufficient. Draft points and
ranges, dynamic or resource-reading XPath functions, and CSV-specific
fragment processing are outside these profiles. Optional RFC 5147 integrity
hints are reported as unverified.

## Failures and limits

External XML is expanded before selection. A same-document selector sees
the original authored tree, and selected instructions expand at that point.
Missing or denied resources, unavailable original text bytes, unsupported
encodings and selectors with no target can activate the local `xi:fallback`.
Fatal markup, malformed included XML, invalid bytes in a supported encoding,
illegal XML characters, loops and forbidden result node kinds raise
`XIncludeError`. Parser policy, work limits and integrity failures stop the
operation with `XIncludeAbort`; they cannot activate a fallback.

`XIncludeLimits` controls depth (64), attempts (4,096), reads (1,024), aggregate
input (64 MiB), output (128 MiB), constructed nodes (1,000,000), charged work
(10,000,000), and nested pointer limits. XML policy is at least protected:
external declarations are not acquired. The serialized result preserves XML
content and context, not original formatting or a DOCTYPE. An evidenced
entity or notation attribute that requires a DTD aborts serialization.
Use the XDM view
for navigation and the byte view for validation or export.

## Find the source of a validation issue

```python
checked = result.bind(schema)  # an existing XSD or RELAX NG schema
for issue in checked.document.report:
    explanation = checked.explain(issue)
    if explanation.origin is not None:
        print(explanation.origin.source_location, explanation.origin.chain)
```

Each composed copy has its own result address and outermost-first include
chain, even when two copies came from identical source bytes. Copied
attributes point to their authoring instruction; generated attributes identify
their fixup. Element excerpts are original input bytes where available;
use `result.origin(node)` for source spans on the constructed tree.
Adjacent text forms one XDM node; its `text_segments` retain each source's
character interval and include chain.
The join is scoped to the current result of that binding. A foreign or stale
issue does not identify an occurrence.

For DocBook 5.2, validate authored includes with `docbookxi.rng` and
validate the composed result with `docbook.rng`. The offline controls
exercise both grammars, including an unexpected attribute copied from
the second of two includes. See also {doc}`cli` and {doc}`mcp` for the
explicit commands and tools.
