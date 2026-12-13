(pyxsd-documentation)=

# pyxsd: XML schema processing in Python

```{eval-rst}
.. meta::
   :description: XML schema processing in Python: XSD and RELAX NG bindings, Schematron validation, and schema-aware XSLT.
```

pyxsd compiles and inspects XSD and RELAX NG schemas, validates XML, and binds
documents to Python objects. XSD compilation derives runtime classes from the
schema's type hierarchy, without generated Python source. XSD types and
`xsl:import-schema` connect XPath and schema-aware XSLT to the same model used
for validation and binding. Schematron supplies rule-based validation and SVRL;
XSLT 1.0/2.0/3.0 and Python callables transform the resulting documents.

Schema-bound JSON codecs, schemaless XML trees, native JSON and TOML documents,
and optional Pydantic and Arrow adapters extend that model into data workflows.
Read {doc}`why-pyxsd` for the strengths of this approach and when to choose it.
Start with {doc}`quickstart` to parse,
query, edit, and save a document with supplied inputs. For a runnable custom
transform, follow {doc}`demo`.

(release-specific-sources)=

This site follows the `develop` branch and may include unreleased behavior.
Check `pyxsd --version`; for release-specific documentation sources, select
the matching tag in the [repository](https://github.com/knorby/pyxsd/tags).

## Choose a task

- Inspect errors and their source occurrences: {doc}`validation`.
- Understand namespaces and retained data: {doc}`binding` and {doc}`data-model`.
- Load XML without a schema or work with native JSON or TOML:
  {doc}`schemaless-data`.
- Import or export XML/JSON conventions and generate JSON Schema:
  {doc}`data-conversion`.
- Use native RELAX NG schemas, alternatives, and grammar introspection:
  {doc}`relax-ng`.
- Validate standalone ISO Schematron schemas and inspect native outcomes:
  {doc}`schematron`.
- Validate one document with several schema languages, inspect and select
  its format explicitly, enumerate typed routes to a target, and choose what
  to write: {doc}`pipelines`.
- Validate compound documents with coordinated NVDL validation, dispatching
  sections to their schema languages: {doc}`nvdl`.
- Discover a document's own schema, stylesheet, and catalog associations
  under explicit resource policy: {doc}`associations`.
- Resolve catalog records and reuse verified offline resources: {doc}`catalog`.
- Discover installed provider capabilities, run built-in XSLT, and see how
  the official catalog selects WeasyPrint for XHTML-to-PDF routes:
  {doc}`providers`.
- Run XSLT stylesheets with XSD types and source/target validation: {doc}`xslt`.
- Process several files: {doc}`batch`.
- Export Pydantic models, Arrow tables, or Parquet: {doc}`integrations`.
- Find an application workflow: {doc}`data-workflows` or {doc}`rendering-examples`.
- Work through an MCP client: {doc}`mcp`.

Read {doc}`supported` for XSD coverage and {doc}`xml-security` before
processing untrusted input. Validation, binding retention, and parser
protection are separate choices.

```{toctree}
:maxdepth: 1
:caption: Start here

why-pyxsd
quickstart
demo
```

```{toctree}
:maxdepth: 2
:caption: Library comparisons

comparison-xmlschema
comparison-lxml
comparison-xsdata
```

```{toctree}
:maxdepth: 1
:caption: Work with documents

binding
schema-resolution
data-model
validation
schemaless-data
relax-ng
schematron
pipelines
nvdl
associations
catalog
providers
xslt
transforms/index
batch
extensions
stubs
```

```{toctree}
:maxdepth: 1
:caption: Connect tools and examples

integrations
data-workflows
rendering-examples
mcp
mcp-deployment
skills
```

```{toctree}
:maxdepth: 1
:caption: Reference and limits

api
Python API <autoapi/pyxsd/index>
cli
supported
xml-security
```

```{toctree}
:maxdepth: 1
:caption: Understand and contribute

xsd-validation
xsts
architecture
contributing
migration-1.0
history/index
```

```{toctree}
:maxdepth: 1
:caption: Project

License <https://github.com/knorby/pyxsd/blob/develop/LICENSE>
Source <https://github.com/knorby/pyxsd>
```

## Indices and tables

- {ref}`genindex`
- {ref}`search`
