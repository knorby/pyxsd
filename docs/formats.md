(packaged-formats)=

# Packaged formats, HTML recovery, and conversion adapters

```{eval-rst}
.. meta::
   :description: Import DOCX, EPUB, and compressed MusicXML packages, recover HTML5 through the catalog, run sandboxed Pandoc AST routes, and import native YAML documents without extraction or implicit I/O.
```

pyxsd's input layer turns selected document values into XDM without an XML
schema or an implicit file system operation. A bounded package reader covers
DOCX, EPUB, compressed MusicXML, and generic ZIP metadata; catalog adapters
add lazy HTML5 recovery and sandboxed Pandoc conversion; and the native YAML
path imports safe YAML 1.1 documents and streams. Every path keeps the
original package parts or native value as inspectable evidence and reports
operational failures separately from schema validation.

These capabilities do not install optional dependencies, launch an executable
without an explicit request, fetch referenced resources, execute scripts, or
process DTDs. Optional Python dependencies and external tools are lazy and
remain outside the base `pyxsd` requirements.

## Adapters and formats

| Entry point | Selected occurrence | Result and format | Native evidence | Requirement |
| --- | --- | --- | --- | --- |
| `DocxImportAdapter` (`pyxsd.formats.docx`) | `xs:base64Binary` atomic or base64 text node | WordprocessingML main part as `xdm-document`; media type `application/vnd.openxmlformats-officedocument.wordprocessingml.document` | `DocxPackageInfo` with `main_part`, `PackageRelationship` tuple, and binary `FormatRef` | Base installation |
| `EpubImportAdapter` (`pyxsd.formats.epub`) | `xs:base64Binary` atomic or base64 text node | Selected OPF package document as `xdm-document`; media type `application/epub+zip` | `EpubPackageInfo` with metadata, manifest, spine, guide, navigation, and mimetype issues | Base installation |
| `MxlImportAdapter` (`pyxsd.formats.mxl`) | `xs:base64Binary` atomic or base64 text node | First MusicXML rootfile as `xdm-document`; score media type `application/vnd.recordare.musicxml+xml`; `MXL_FORMAT` | `MxlPackageInfo` with `rootfile`, `root_name`, `mimetype`, and issue codes | Base installation; package media type `application/vnd.recordare.musicxml` |
| `HtmlImportAdapter` (`pyxsd_catalog.html.adapters.html5lib`) | Text node or genuine `xs:string`/`xs:untypedAtomic` atomic | Recovered XHTML-namespaced XDM as `xdm-document`; media type `text/html`; `HTML_FORMAT` | `HtmlImportReport` with parser version, encoding evidence, and located `HtmlImportIssue` values | `pyxsd-catalog[html5lib]` (`html5lib>=1.1`) |
| `YamlImportAdapter` (`pyxsd.pipeline`) | Text node or `xs:string`/`xs:untypedAtomic` atomic | Native YAML value as XDM with `application/yaml` and representation `xdm-sequence` | `YamlDocument` and its source report | `pyxsd[yaml]` (`PyYAML>=6`) |
| `PandocProvider` → `PandocImportAdapter` / `PandocExportAdapter` / `PandocJsonToXmlAdapter` / `PandocXmlToJsonAdapter` (`pyxsd_catalog.pandoc.adapters`) | One text, binary, or XML item for import; validated Pandoc AST map or XML AST document for export | `PANDOC_AST_FORMAT` (`application/vnd.pandoc.ast+json`, representation `xdm-map`), `PANDOC_XML_AST_FORMAT` (`application/vnd.pandoc.ast+xml`, representation `xdm-document`), or caller target | Result document provenance and adapter diagnostics | Installed Pandoc 3 or later (3.8 with `xml` reader and writer for the XML AST edges), explicit `cli` transport |

Adapter IDs are part of run provenance: `import.docx.xdm`, `import.epub.xdm`,
`import.musicxml.mxl`, `import.html5.xdm`, `import.yaml.document`, and
`pyxsd-catalog-pandoc`. YAML details, limits, and executable examples live in
{doc}`schemaless-data`.

## Read packaged documents

`PackageContents.from_bytes(data, *, media_type=None, limits=None)` snapshots
one `bytes`, `bytearray`, or `memoryview` ZIP without extracting it. It
supports stored and deflated regular files, including ZIP64, and records
entries in central-directory order. Before returning an index it validates
container metadata and directory geometry, rejecting split archives,
encryption or unsupported flags, unsupported compression, links or other
non-regular entries, unsafe, non-canonical, duplicate, or colliding names,
inconsistent local/central headers or overlapping records, and excess budgets
assessed from declared sizes and ratios. Unsafe or malformed package metadata
raises `PackageError`; an exceeded budget raises `PackageLimitError`. Empty
directory markers count toward `max_entries` but are not parts.

Payload verification is lazy: expanded size, CRC, and deflate integrity are
verified when a member is read through `PackageEntry.read()` (including
`sha256`, `as_xdm()`, `resource_bag()`, and adapter imports), and a mismatch
raises `PackageError` at that read rather than during indexing.

`PackageLimits` validates every bound as a positive integer (or a finite
ratio of at least one):

| Field | Default | Bound |
| --- | --- | --- |
| `max_archive_bytes` | 64 MiB (67,108,864 bytes) | Input archive size |
| `max_entries` | 4,096 | Central-directory records, including directory markers |
| `max_entry_bytes` | 32 MiB (33,554,432 bytes) | Expanded size of one part |
| `max_total_bytes` | 128 MiB (134,217,728 bytes) | Sum of expanded sizes |
| `max_ratio` | 100.0 | Expanded bytes divided by stored bytes per entry |
| `max_xml_bytes` | 32 MiB (33,554,432 bytes) | Bytes parsed for one XML part |
| `max_xml_depth` | 64 | XML element nesting for one parsed part |

`PackageContents.entries` exposes immutable `PackageEntry` views with
`name`, `uncompressed_size`, `compressed_size`, `compression_method`,
`media_type`, `read()`, `sha256`, and `as_xdm(xml_policy=None,
xml_limits=None)`. `entry(name)` and `read(name)` address exact logical names;
`resolve(base, reference)` resolves a relative logical part reference,
including internal dot segments, and rejects escapes, absolute paths, URLs,
URI decoding, and missing parts. `resource_bag(limits=None)` verifies every
member and returns immutable resources named
`package/<archive_sha256>/<logical name>` with the archive digest and each
verified member SHA-256 in origin evidence; no extraction writes files or
leaves a temporary directory behind, and there is no network access.

`as_xdm()` parses only the chosen part with the strict XML policy, package
byte and depth limits, and an optional element budget. A caller XML policy
must be strict; caller byte and depth limits can only narrow the package
budget. The adapters parse their required metadata and primary document under
this policy and load every archive part as resource-bag bytes on import.
Other parts are available as raw immutable resource bytes without XML
parsing; only the selected metadata parts and primary document are parsed as
XML, and only the primary document becomes XDM.

### DOCX

`DocxImportAdapter` reads `[Content_Types].xml` and `_rels/.rels`, requires
exactly one internal `officeDocument` relationship to `word/document.xml`
(accepting the strict Office relationship type as well), resolves root
relationship targets from the package root, and retains every relationship,
including external targets as declared evidence without fetching them. It
applies declared content types to resource metadata and parses only the main
part as WordprocessingML XDM.

### EPUB

`EpubImportAdapter` reads `META-INF/container.xml` and the selected OPF
package document. A single declared rootfile is selected automatically; when
several are declared, pass `rootfile=` with a normalized logical package path
that the container declares. The OPF requires exactly one `metadata`,
`manifest`, and `spine` element, while `guide` is optional. Metadata keeps
direct children in source order as `(local-name, stripped text)` pairs;
manifest items require unique IDs, `href`, and `media-type`; spine items
require `idref` and accept `yes`, `no`, or default linear behavior; guide
references require `type` and `href`. Navigation evidence orders manifest
items carrying the `nav` property before guide references. Manifest media
types are applied to safe relative package members, while external and
missing links remain evidence only.

The EPUB `mimetype` entry is optional inspection evidence, never a rejection
reason by itself. `EpubPackageInfo` holds immutable tuples of
`EpubManifestItem`, `EpubSpineItem`, and `EpubGuideReference` values with
metadata pairs, navigation hrefs, mimetype evidence, and `mimetype_issues`
recording `mimetype-missing`, `mimetype-not-first`, `mimetype-compressed`,
and `mimetype-wrong-value` in that deterministic order. EPUB 2 and EPUB 3
metadata, NCX or navigation items, spine documents, and assets remain
inspectable; the adapter never concatenates spine content, executes scripts,
or evaluates XHTML.

### Compressed MusicXML

`MxlImportAdapter` reads `META-INF/container.xml`, requires exactly one
`rootfiles` element with at least one rootfile, and selects the first
declared rootfile. The container root accepts the unnamespaced MusicXML form
and the OASIS container namespace; every declared rootfile needs an existing
resolved path, and the first rootfile's media type must normalize to
`application/vnd.recordare.musicxml+xml` when present. Only the container and
selected rootfile are parsed as XML. The score root local name must be
`score-partwise`, `score-timewise`, or `opus`, recorded in
`MxlPackageInfo.root_name`. Alternate scores, PDF or audio renditions,
images, and other assets remain byte-exact package resources without parsing.

`MxlPackageInfo.mimetype` and `mimetype_issues` use the same four issue codes
and ordering as EPUB. Legacy packages without `mimetype` remain inspectable.
`MXL_PACKAGE_MEDIA_TYPE` (`application/vnd.recordare.musicxml`) is the
compressed binary package format, while `MXL_SCORE_MEDIA_TYPE`
(`application/vnd.recordare.musicxml+xml`) and `MXL_FORMAT`
(`xdm-document`) identify the uncompressed score document.

```python
import hashlib
from io import BytesIO
from zipfile import ZIP_STORED, ZipFile

from pyxsd.formats.docx import DocxImportAdapter
from pyxsd.formats.package import PackageContents
from pyxsd.pipeline import AdapterContext, DocumentProvenance, Occurrence, SourceRef
from pyxsd.xdm import as_xdm

relationships = (
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="word/document.xml"/></Relationships>'
).encode("utf-8")
content_types = (
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    "</Types>"
).encode("utf-8")
main = (
    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    "<w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body></w:document>"
).encode("utf-8")
stream = BytesIO()
with ZipFile(stream, "w", compression=ZIP_STORED) as archive:
    archive.writestr("[Content_Types].xml", content_types)
    archive.writestr("_rels/.rels", relationships)
    archive.writestr("word/document.xml", main)
data = stream.getvalue()

package = PackageContents.from_bytes(
    data,
    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
)
assert [entry.name for entry in package.entries] == [
    "[Content_Types].xml",
    "_rels/.rels",
    "word/document.xml",
]
assert package.read("word/document.xml") == main
assert package.entry("word/document.xml").sha256 == hashlib.sha256(main).hexdigest()

(item,) = as_xdm(data)
occurrence = Occurrence(
    item,
    "select",
    DocumentProvenance(SourceRef("sample.docx")),
    0,
    None,
    None,
)
docx_outcome = DocxImportAdapter().import_occurrence(occurrence, AdapterContext("import"))
assert docx_outcome.native.main_part == "word/document.xml"
assert docx_outcome.document.format.representation == "xdm-document"
assert docx_outcome.document.tree.string_value == "Hello"
```

### Format detection and package members

A catalog `FormatRecord` can declare `package_members`. During
`FormatRegistry.inspect()`, a binary ZIP input is indexed through the same
bounded `PackageContents.from_bytes()` reader; when every declared member is
present in the central directory, each produces `package-member` detection
evidence with origin `zip-central-directory`. Inspection never reads member
payloads, extraction never occurs, and a malformed or over-budget ZIP adds no
package-member evidence. Suffix or media-type evidence alone never identifies
DOCX, EPUB, or MXL, and a generic ZIP is not DOCX without the declared
members. Compressed MusicXML and uncompressed MusicXML keep distinct
representations and media types, so `.mxl` or `mimetype` evidence never
selects the score format. Detection returns ranked evidence only; select a
candidate explicitly or pass `source_format=`, as described in {doc}`pipelines`.

## Compose a strict XHTML resource package

Use `pyxsd.formats.xhtml` to inspect an XHTML tree and package it with a
stylesheet and caller-supplied assets. This works with the base installation;
no catalog distribution or renderer is required. Recognition identifies an
`html` root in the XHTML namespace and reports the head, title, metadata, and
literal references with available source locations. It does not validate XHTML
conformance. Parse the input as XML; use the separate HTML5 recovery adapter
when the input needs recovery.

```python
from pyxsd.formats.xhtml import compose_xhtml, inspect_xhtml, inspect_xhtml_package
from pyxsd.pipeline import (
    DocumentProvenance,
    FormatRef,
    PipelineDocument,
    PipelineResource,
    SourceRef,
)

source = SourceRef("article.xhtml")
markup = PipelineResource.from_bytes(
    "article.xhtml",
    b'<html xmlns="http://www.w3.org/1999/xhtml">'
    b"<head><title>Cloud guide</title></head><body><p>Look up.</p></body></html>",
    media_type="application/xhtml+xml",
    origin=source,
)
article = PipelineDocument(
    (markup.to_xdm(),),
    FormatRef("application/xhtml+xml", representation="xdm-document"),
    provenance=DocumentProvenance(source),
)
stylesheet = PipelineResource.from_bytes(
    "styles/site.css",
    b"p { color: navy; }",
    media_type="text/css",
    origin=SourceRef("site.css"),
)
assert inspect_xhtml(article).title == "Cloud guide"
package = compose_xhtml(article, document_uri="articles/guide/index.xhtml", stylesheet=stylesheet)
snapshot = inspect_xhtml_package(package)
assert snapshot.base_uri == "https://pyxsd.invalid/articles/guide/index.xhtml"
assert snapshot.resources.get("styles/site.css") is stylesheet
assert snapshot.primary_bytes.startswith(b"\xef\xbb\xbf")
```

The package retains a fresh XHTML tree and its primary bytes together. The
primary uses XHTML 5, UTF-8 with a BOM, and no XML declaration. Editing the
tree requires recomposition: `inspect_xhtml_package` rejects stale bytes. The
document member and logical base identify the same path; neither is a
filesystem staging location. The caller-selected logical base is authoritative.
Composition and package inspection reject XHTML `<base>` elements. References
resolve against their owning response URI, so a stylesheet at `styles/site.css`
can refer to `../assets/figure.svg`.
Inspection covers literal asset attributes and literal `url()` and `@import`
references in linked UTF-8 stylesheets. It does not evaluate CSS escapes,
inline CSS, or responsive image lists. Unresolved references at
`pyxsd.invalid` raise a located error; other unresolved references are reported
without reading the filesystem or the network.

## Recover HTML5 through the catalog

`HtmlImportAdapter` in `pyxsd_catalog.html.adapters.html5lib` is the
`pyxsd-catalog` distribution's optional HTML recovery path. Installing the
extra `pyxsd-catalog[html5lib]` (`html5lib>=1.1`) provides the provider entry
point `pyxsd_catalog.html.adapters.html5lib:provider` and capability
`parse.html5.xdm`, described by the installed records:

- `catalog:pyxsd-catalog/format/html@1` — representation `xdm-document`,
  media type `text/html`, extensions `html` and `htm`;
- `catalog:pyxsd-catalog/provider/html5lib@1` — distribution
  `pyxsd-catalog`, entry point `html5lib`, capability `parse.html5.xdm`;
- `catalog:pyxsd-catalog/requirement/html5lib-python@1` — Python extra
  `html5lib` on `pyxsd-catalog`, reporting display-only setup remediation as
  `pyxsd-catalog[html5lib]`.

`HtmlImportAdapter` has adapter ID `import.html5.xdm` and accepts a text node
or a genuine `xs:string` or `xs:untypedAtomic` atomic. It recovers the tree
with html5lib's HTML5 parser and ElementTree builder. HTML elements use the XHTML
namespace; SVG and MathML elements and XLink attributes retain their own namespaces.
The adapter sanitizes names, characters, and comments and converts the recovered
tree through the existing XML/XDM parser. `HTML_FORMAT` is
`FormatRef("text/html", representation="xdm-document")`; it remains distinct
from `application/xhtml+xml`, and malformed XHTML stays on the strict XML
parser path rather than falling back to recovery.

`HtmlImportReport` carries `parser_version`, detected `encoding`, and ordered
`HtmlImportIssue` entries with `message` and one-based `line`/`column` where
the parser reports them. Encoding declarations through BOM, `<meta charset>`,
or `<meta http-equiv="Content-Type">` are reported with HTML5 alias
canonicalization (for example `iso-8859-1` to `windows-1252`); text with no
declaration reports `utf-8`. Recovery messages are native report evidence,
not a validation verdict. The doctype is never validated or retrieved.

`Html5libProvider` probes `parse.html5.xdm` without importing the renderers.
The adapter verifies no script is executed, does not fetch referenced
resources or subresources, and performs no DTD validation: a doctype is inert
input. Missing or broken html5lib yields an unavailable probe with remediation
naming `pyxsd-catalog[html5lib]` and raises `CapabilityUnavailable` on import.
The catalog package, adapter module, and provider construct without importing
html5lib or renderers, and importing them never adds an HTML parser to the
base installation. The catalog distribution has no base dependencies; its
optional extras name installable Python backends only.

```python
from pyxsd.pipeline import AdapterContext, DocumentProvenance, Occurrence, SourceRef
from pyxsd.xdm import XdmAtomic
from pyxsd_catalog.html.adapters.html5lib import HtmlImportAdapter

origin = DocumentProvenance(SourceRef("page.html"))
occurrence = Occurrence(
    XdmAtomic.string("<!DOCTYPE html><p>Recovered <b>HTML"),
    "select",
    origin,
    0,
    None,
    None,
)
html_outcome = HtmlImportAdapter().import_occurrence(occurrence, AdapterContext("import"))
assert html_outcome.document.format.media_type == "text/html"
assert html_outcome.document.tree.root_element.name == "{http://www.w3.org/1999/xhtml}html"
assert html_outcome.native.issues
```

## Sandboxed Pandoc AST routes

The catalog records describe Pandoc as an executable-backed provider, not a
Python dependency:

- `catalog:pyxsd-catalog/format/pandoc-ast@1` — the schema-validated XML AST,
  representation `xdm-document`, media type `application/vnd.pandoc.ast+xml`
  with an unnamespaced `Pandoc` root and its `api-version` attribute;
- `catalog:pyxsd-catalog/format/pandoc-json@1` — the JSON AST,
  representation `xdm-map`, media type `application/vnd.pandoc.ast+json`; the
  two AST representations are distinct nodes joined only by explicit conversion
  edges;
- `catalog:pyxsd-catalog/provider/pandoc@1` — distribution
  `pyxsd-catalog`, entry point `pandoc`, capability `transform.pandoc`;
- `catalog:pyxsd-catalog/requirement/pandoc@1` — non-Python requirement for
  executable `pandoc` version `>=3`, and
  `catalog:pyxsd-catalog/requirement/pandoc-xml@1` — executable `pandoc`
  version `>=3.8` with the `xml` reader and writer, both with display-only
  setup guidance.

The provider entry point is `pyxsd_catalog.pandoc.adapters:provider`, exported
as `PandocProvider`; `PandocProvider`, `PandocLimits`, `PandocImportAdapter`,
`PandocExportAdapter`, `PandocJsonToXmlAdapter`, `PandocXmlToJsonAdapter`,
`PANDOC_AST_FORMAT`, and `PANDOC_XML_AST_FORMAT` are its public module names.
`PandocProvider` probes an explicit absolute `paths["pandoc"]` or `pandoc` on
`PATH` with a bounded observation of its version and supported reader and
writer tokens. It requires Pandoc 3 or later and reports the observed
version plus observed input and output format tokens as diagnostics; an
observed `pdf` token does not advertise a PDF capability. Only the explicit
`cli` transport is supported, and the provider is available only on POSIX
hosts. It never installs Pandoc or falls back to another provider. Missing or
failed probes return remediation, and transport or setting failures are
operational errors.

Each catalog transform edge is one Pandoc invocation: a reader edge turns a
source format into an AST node and a writer edge turns an AST node into a
target format, so every declared reader composes with every declared writer
without authored conversion chains. Conversions use only `--sandbox`,
`--from=<reader>`, `--to=<writer>`, `-o -`, and optional `--standalone`. The
child process runs without a shell in a fresh temporary working directory
with an empty curated environment, and stdin receives the source bytes or
serialized AST. A JSON AST conversion names `json` as exactly one endpoint.
Import reads the configured source format and asks Pandoc to write `json`,
producing an XDM map with `PANDOC_AST_FORMAT` and the observed
`pandoc-api-version` such as `1.23`. The XML reader and writer edges
(`requirement/pandoc-xml@1`) instead write and validate the schema-backed
`PANDOC_XML_AST_FORMAT` document. Export requires a Pandoc AST whose API
version matches any declared target version, serializes it through native
JSON conversion, and asks Pandoc to write the caller's target format.

| Target representation | Result |
| --- | --- |
| `xdm-sequence` or unspecified | One `xs:string` atomic decoded from UTF-8 |
| `binary` | One `xs:base64Binary` atomic |
| `xdm-document` | One parsed `XdmDocument`; XML fragments are rejected |

`application/xhtml+xml` document targets require an `html` root in the XHTML namespace.
Import accepts one text node, string atomic, base64 binary atomic, or XML
document/element serialized with the existing serializer.

Allowed `TransformRecord.settings` are restricted to `from` and `to` format
tokens, `standalone`, `extensions`, `limits`, and the verified `schema`
resource of the XML AST edges. Filters, Lua filters, templates, defaults files,
includes, `extract-media`, resource paths, URLs, extra arguments, and `pdf` or
`chunkedhtml` writers are rejected before a process starts. `PandocLimits`
bounds each conversion:

| Field | Default | Bound |
| --- | --- | --- |
| `max_stdin_bytes` | 16 MiB (16,777,216 bytes) | Input passed on stdin |
| `max_stdout_bytes` | 64 MiB (67,108,864 bytes) | Captured stdout |
| `max_stderr_bytes` | 1 MiB (1,048,576 bytes) | Captured stderr |
| `max_time_seconds` | 30.0 | Wall-clock conversion budget |

Timeouts, nonzero exits, over-budget streams, malformed strict JSON, invalid
AST envelopes or versions, incompatible output targets, and invalid UTF-8
raise operational `AdapterExecutionError` or `CapabilityUnavailable` values,
never document invalidity. Catalog routing still applies its ordinary
planning, provenance, and policy checks; no document resources or network are
passed to Pandoc, and there is no automatic installation.

### XHTML to DOCX through a validated XML AST

The `catalog:pyxsd-catalog/formula/xhtml-docx@1` formula declares the goal
XHTML to DOCX. No chain is authored: the planner discovers the route through
the two atomic edges that connect `format/xhtml@1` to `format/docx@1` through
`format/pandoc-ast@1`, and both use the sandboxed `cli` transport with
`catalog:pyxsd-catalog/requirement/pandoc-xml@1`.

1. `catalog:pyxsd-catalog/transform/xhtml-pandoc-ast@1` reads `html` and
   writes standalone `xml`.
2. `catalog:pyxsd-catalog/transform/pandoc-ast-docx@1` reads `xml` and
   writes `docx`. The result `catalog:pyxsd-catalog/format/docx@1` is `binary`
   (`application/vnd.openxmlformats-officedocument.wordprocessingml.document`).

Both edges validate the AST against
`catalog:pyxsd-catalog/resource/pandoc-xml-validation-rnc@2`
(`application/relax-ng-compact-syntax`). This grammar adjusts the overlapping
attribute wildcards in the byte-exact upstream
`catalog:pyxsd-catalog/resource/pandoc-xml-rnc@3.8`, which the catalog
retains for provenance under the same GPL-2.0-or-later license. Both grammar
records are separately distributed components: their archive carries upstream
attribution, modification notice, and license text, and is never packaged in
the wheel. A selection lock records the validation grammar pin. Each step
records the grammar identity and digest, the Pandoc executable version, and
the exact root API version in document provenance. `FormatRef.version` holds
the dot-separated equivalent for the intermediate. Invalid XML, an invalid
AST, a declared API-version mismatch, or missing XML support fails
operationally without a JSON fallback. Pandoc's PDF writer is not declared as
an edge; `catalog:pyxsd-catalog/requirement/pandoc-pdf-engine@1` records the
display-only PDF-engine setup such a writer edge would need, and a missing
PDF engine never blocks the DOCX, DocBook, LaTeX, or HTML routes.

To inspect the provider without running a conversion:

```python
from pyxsd.catalog import CatalogId
from pyxsd.providers import ProviderContext
from pyxsd_catalog.pandoc.adapters import PandocProvider

probe = PandocProvider().probe(
    ProviderContext(
        CatalogId.parse("catalog:pyxsd-catalog/provider/pandoc@1"),
        {},
        (),
        {},
        10.0,
        "docs-probe",
    )
)
if probe.available:
    assert probe.capabilities == {"transform.pandoc"}
    assert probe.observed_version
else:
    assert probe.remediation is not None
    assert "Pandoc 3" in probe.remediation.summary
```

## Related capability references

- {doc}`schemaless-data`: native YAML documents and streams, safe YAML 1.1
  values, limits, XDM mapping, explicit JSON projection, and pipeline import.
- {doc}`catalog`: catalog records, verified resources, complete OASIS XML
  Catalogs 1.1 mapping entries, `ResolutionStep` evidence, and no DTD
  validation.
- {doc}`nvdl`: strict NVDL validation and opt-in candidate-local
  `NvdlExtensions.BIND_TRANSFORM` post-actions.
- {doc}`rendering-examples`: catalog-backed MusicXML, BPMN, CityGML,
  OpenDRIVE, and XRechnung example families and their `sources.toml` records.
- {doc}`pipelines` and {doc}`providers`: format inspection, route selection,
  and provider probes.
- {doc}`pyxsd.formats API <autoapi/pyxsd/formats/index>`: generated signatures
  and reference pages for `pyxsd.formats.package`, `docx`, `epub`, `mxl`, and
  `xhtml`.

## Verify these paths

```sh
uv run --no-sync pytest tests/formats tests/schemaless/test_yaml_documentation.py tests/pipeline/test_yaml_import.py -q
PYXSD_REQUIRE_HTML5LIB=1 uv run --no-sync pytest tests/catalog/test_html5lib_adapter.py tests/formats/test_html.py -q
PYXSD_REQUIRE_PANDOC=1 uv run --no-sync pytest tests/catalog/test_pandoc_adapter.py -q
```
