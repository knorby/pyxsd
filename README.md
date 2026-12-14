# pyxsd

<!-- mcp-name: io.github.knorby/pyxsd -->

[![CI](https://github.com/knorby/pyxsd/actions/workflows/ci.yml/badge.svg)](https://github.com/knorby/pyxsd/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/knorby/pyxsd/branch/develop/graph/badge.svg)](https://codecov.io/gh/knorby/pyxsd)
[![PyPI](https://img.shields.io/pypi/v/pyxsd)](https://pypi.org/project/pyxsd/)
[![Docs](https://img.shields.io/badge/docs-pyxsd.knorby.com-blue)](https://pyxsd.knorby.com/)
[![License](https://img.shields.io/badge/license-BSD--3--Clause-blue)](LICENSE)

**XML schema processing in Python: XSD and RELAX NG bindings, Schematron
validation, and schema-aware XSLT.**

pyxsd compiles and inspects XSD and RELAX NG schemas, validates XML, and binds
documents to Python objects without generated source files. XSD compilation
builds runtime classes from the schema's type hierarchy. The same XSD type
model connects validation and binding to XPath, `xsl:import-schema`, and
schema-aware XSLT 2.0/3.0. Schematron adds rule-based validation with native
reports and SVRL; XSLT 1.0/2.0/3.0 and Python callables transform documents.
Compile once, then query, edit, revalidate, or export many documents.

The document APIs also import and export five XML/JSON conventions, load XML
without a schema, and retain native JSON numbers and native TOML values,
including temporal kinds and exact float identity, without precision loss.
Optional Pydantic and Arrow/Parquet adapters project the schema model into
application models and analytical records.

## Install

Requires Python 3.11 or newer:

```sh
pip install pyxsd
```

For the MCP server, `pip install 'pyxsd[mcp]'` provides the `pyxsd-mcp`
command, or configure your client to launch the server with `uvx`. Install
`pyxsd[mcp-all]` instead for Pydantic, Arrow, and JSON Schema integrations.
Native XML/JSON/TOML processing needs no integration extra. Trusted-local Python
transformation execution remains disabled by default; clean XSLT previews still run.

```json
{
  "mcpServers": {
    "pyxsd": {
      "command": "uvx",
      "args": ["--from", "pyxsd[mcp]", "pyxsd-mcp"]
    }
  }
}
```

For the bundled agent skills:

```sh
npx skills add knorby/pyxsd
```

See [MCP setup](https://pyxsd.knorby.com/mcp.html) for storage and trust
options and [agent skills](https://pyxsd.knorby.com/skills.html) for other
clients. MCP Python transformation execution is disabled by default; clean
XSLT previews still run.

## Quickstart

This example runs without any files or downloads:

```python
from io import StringIO

from pyxsd import Schema

schema = Schema.compile(
    StringIO("""
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="quantity" type="xs:positiveInteger"/>
</xs:schema>
""")
)
schema.require_valid()
document = schema.parse(StringIO("<quantity>42</quantity>"))
document.require_valid()
print(document.to_dict()["$"])  # 42
```

Compilation generates Python classes at runtime; no separate code-generation
step is needed. Parsing records recoverable validation errors rather than
raising them automatically. `require_valid()` raises `ValidationError` when
the report contains errors.

The [quickstart](https://pyxsd.knorby.com/quickstart.html) supplies a complete
file-based example with queries, edits, and fresh validation. The same install
also provides a CLI:

```sh
pyxsd -i inventory.xml -s inventory.xsd --namespaces strict --strict
```

Use that command with your own files or the quickstart's fixtures. `--strict`
makes validation errors fail the command; a bare run does not write XML.

## Work with your data

- [Validate and diagnose XML](https://pyxsd.knorby.com/validation.html): inspect
  issue codes, phases, and exact source occurrences.
- [Validate RELAX NG schemas](https://pyxsd.knorby.com/relax-ng.html): compile
  XML or compact-syntax grammars and reuse the validation and export workflows.
- [Validate Schematron rules](https://pyxsd.knorby.com/schematron.html): compile
  standalone ISO/IEC 19757-3:2025 schemas with `pyxsd.schematron` or
  `pyxsd schematron`, or validate captured inputs with
  `pyxsd_schematron_validate` and `pyxsd_schematron_validate_documents`.
  Completed validations produce native reports, SVRL, or JSON.
- [Coordinate processing pipelines](https://pyxsd.knorby.com/pipelines.html):
  check one document with several validators, pass named bindings to gated
  transforms, inspect and select a source format explicitly, enumerate
  ranked typed routes to a target, run one selected route or an exact
  ordered transform chain, and write through explicit sinks — from Python,
  the `pyxsd pipeline` CLI, or the MCP pipeline tools.
- [Discover document associations](https://pyxsd.knorby.com/associations.html):
  inspect a document's `xml-model`, XSD instance-hint, stylesheet, and OASIS
  catalog associations without resolving them, then compile an immutable,
  policy-gated program under an explicit hint mode. Discovery fetches
  nothing by default, executes no stylesheet, and never replaces an
  authoritative profile.
- [Validate compound documents with NVDL](https://pyxsd.knorby.com/nvdl.html):
  compile a strict NVDL script once, dispatch each document by section, and
  validate every candidate with XSD, RELAX NG, Schematron, predefined, or
  nested NVDL schemas while the original document stays authoritative.
- [Resolve catalog records](https://pyxsd.knorby.com/catalog.html): declare
  schemas, formats, profiles, transforms, providers, and resources in native
  TOML, apply exact overrides and structural overlays, and reuse verified
  offline resources behind portable locks.
- [Probe installed providers](https://pyxsd.knorby.com/providers.html): discover
  provider entry points lazily, inspect declared and observed capabilities, and
  read remediation for absent or broken adapters. Built-in XSLT routes run in
  the clean MCP worker. The official `pyxsd-catalog` selects WeasyPrint as the
  external provider for its XHTML-to-PDF formula (`render.xhtml.pdf`). Probes never
  install providers or execute documents.
- [Run schema-aware XSLT](https://pyxsd.knorby.com/xslt.html): compile XSLT
  1.0/2.0/3.0 stylesheets, use XSD types and `xsl:import-schema`, validate
  XSD/RELAX NG sources and targets, and use `pyxsd.xslt`, `pyxsd xslt`, or
  `pyxsd_preview_transform` with `kind: xslt` in clean MCP workers.
- [Query and edit documents](https://pyxsd.knorby.com/quickstart.html#query-the-document):
  use XPath or ElementTree paths, export dictionaries/JSON, and revalidate edits.
- [Convert JSON data](https://pyxsd.knorby.com/data-conversion.html): import and
  export [Parker][parker], [BadgerFish][badgerfish], [JsonML][jsonml], native
  `pyxsd`, and `pyxsd-json` formats, and generate JSON Schema. `pyxsd-json`
  uses the schema for value types and tags ambiguous alternatives.
- [Work without an XML schema](https://pyxsd.knorby.com/schemaless-data.html):
  edit lexical XML trees, work with native JSON or TOML, project JSON or TOML
  into XML with explicit mappings, project TOML explicitly into JSON, and use
  JSON Schema/OpenAPI guidance for JSON documents.
- [Write transforms](https://pyxsd.knorby.com/transforms/writing.html): apply
  Python functions or reusable transform classes to the bound tree.
- [Process multiple documents](https://pyxsd.knorby.com/batch.html): reuse a
  compiled schema sequentially and choose whether to stop or report failures.
- [Connect Pydantic and Arrow](https://pyxsd.knorby.com/integrations.html):
  generate access models or schema-derived tables and Parquet with optional extras.
- [Use MCP tools](https://pyxsd.knorby.com/mcp.html): explore schemas and inspect
  XML diagnostics through a local stdio server. Trusted-local Python transform
  execution is disabled by default; clean XSLT previews still run, and
  trusted-local previews require explicit opt-in.

For runnable applications, browse the [examples](examples/README.md): GPX
statistics, document and diagram rendering, healthcare conversion and diagnosis,
and analytical workflows. Each family documents its inputs and setup.

## Scope and limits

pyxsd supports XSD 1.1 with an optional XSD 1.0 mode, native RELAX NG 1.0,
standalone ISO/IEC 19757-3:2025 Schematron for the XSLT query bindings, and
Python-native XSLT 1.0/2.0/3.0 with schema-aware XSLT 2.0 and 3.0 profiles.
[Processing pipelines](https://pyxsd.knorby.com/pipelines.html) combine validators
and transforms in one Python plan, with typed routes to explicit targets
across XSD, RELAX NG, Schematron, NVDL, and JSON Schema documents.
The XSLT capability matrix identifies the measured profiles and selected-case
results; streaming is outside the declared profiles. Schematron support is
standalone and evidence-backed for the documented XSLT query-binding profiles;
it does not claim ISO certification or add a format to generic MCP validation.
Namespace-aware binding is the default (`ParseModes.NAMESPACED` and CLI
`--namespaces strict`). Pass `ParseModes.STRICT`, `ParseModes.LAX`, or
`--namespaces legacy` explicitly when a document needs the historical
local-name matching. See
[binding modes](https://pyxsd.knorby.com/binding.html),
[supported features and gaps](https://pyxsd.knorby.com/supported.html), and
[W3C test-suite results](https://pyxsd.knorby.com/xsts.html) before choosing
it for a particular schema.

Parsing materializes the XML tree. Validation does not repair invalid input,
and the Python object tree is not a lossless source representation. Read the
[data model](https://pyxsd.knorby.com/data-model.html) for access and export limits.
For untrusted input, configure parser protections and resource limits as
described in [XML security](https://pyxsd.knorby.com/xml-security.html).

## Documentation and contributing

[Full documentation](https://pyxsd.knorby.com/) ·
[Python API](https://pyxsd.knorby.com/api.html) ·
[Processing pipelines](https://pyxsd.knorby.com/pipelines.html) ·
[CLI reference](https://pyxsd.knorby.com/cli.html) ·
[Contributing](https://pyxsd.knorby.com/contributing.html) ·
[Changelog](CHANGELOG.md)

The documentation site follows `develop` and may describe unreleased behavior.
For release-specific sources, select the matching tag in this repository.

pyxsd began at Oak Ridge National Laboratory in 2006 and was revived for
Python 3 in 2026. See the [project history](https://pyxsd.knorby.com/history/origins.html).

## License

BSD 3-Clause. [LICENSE](LICENSE) includes the original ORNL provenance note.

[parker]: https://wiki.open311.org/JSON_and_XML_Conversion/#the-parker-convention
[badgerfish]: http://www.sklar.com/badgerfish/
[jsonml]: https://jsonml.org/
