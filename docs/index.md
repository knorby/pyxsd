(pyxsd-documentation)=

# pyxsd: XML schema processing in Python

```{eval-rst}
.. meta::
   :description: XML schema processing in Python: XSD and RELAX NG bindings, DTD and Schematron validation, schema-aware XSLT, packaged formats, HTML recovery, native YAML, and catalog-backed conversion routes.
```

pyxsd compiles and inspects XSD and RELAX NG schemas, validates XML, and binds
documents to Python objects. XSD compilation derives runtime classes from the
schema's type hierarchy, without generated Python source. XSD types and
`xsl:import-schema` connect XPath and schema-aware XSLT to the same model used
for validation and binding. Inspect original DTDs and validate XML against
their declarations. Schematron supplies rule-based validation and SVRL;
XSLT 1.0/2.0/3.0 and Python callables transform the resulting documents.

Use {doc}`pipelines` to combine validators and transforms across XML and
native JSON, YAML, or TOML. The local Model Context Protocol (MCP) server
exposes schema inspection, source-linked diagnostics, and transformation
previews to agent clients. The optional
[pyxsd-catalog companion](https://github.com/knorby/pyxsd-catalog) supplies
verified schemas, vocabulary operations and validation rules, and conversion
formulas and providers.

Start with {doc}`quickstart` to parse, query, edit, and save a document.
Read {doc}`why-pyxsd` to decide whether it fits your workflow.

(release-specific-sources)=

This site follows the `develop` branch and may include unreleased behavior.
Check `pyxsd --version`; for release-specific documentation sources, select
the matching tag in the [repository](https://github.com/knorby/pyxsd/tags).

## Choose a task

- Inspect errors and their source occurrences: {doc}`validation`.
- Understand namespaces and retained data: {doc}`binding` and {doc}`data-model`.
- Inspect Simple XLink attributes, resolve unique local targets, and explain
  expansion cycles: {ref}`xlink`.
- Compose XML and text with XInclude, select fragments with XPointer, and
  trace composed validation findings: {ref}`xinclude`.
- Select elements with CSS selectors and inspect CSS declarations and
  stylesheets: {ref}`css`.
- Load XML without a schema or work with native JSON or TOML, plus native
  YAML: {doc}`schemaless-data`.
- Import DOCX, EPUB, and compressed MusicXML, recover HTML5, convert Pandoc
  JSON or XML syntax trees, or publish XHTML to PDF: {doc}`formats`.
- Import or export XML/JSON conventions and generate JSON Schema:
  {doc}`data-conversion`.
- Use native RELAX NG schemas, alternatives, and grammar introspection:
  {doc}`relax-ng`.
- Inspect a DTD, reuse it offline, or validate against a `DOCTYPE`: {doc}`dtd`.
- Validate standalone ISO Schematron schemas and inspect native outcomes:
  {doc}`schematron`.
- Validate one document with several schema languages, inspect and select
  its format explicitly, enumerate typed routes to a target, and choose what
  to write: {doc}`pipelines`.
- Discover and call published vocabulary operations and run explainable
  additive checks alongside XSD, RELAX NG, or native data grammar validation
  from Python, the CLI, or MCP: {doc}`extensions` and {doc}`mcp`.
- Validate sections of compound documents by namespace with NVDL. Opt in to
  candidate-local bindings and transforms: {doc}`nvdl`.
- Discover a document's own schema, stylesheet, and catalog associations
  under explicit resource policy: {doc}`associations`.
- Declare formats, schemas, and conversion goals, resolve identifiers with
  OASIS XML Catalogs 1.1, and reuse verified resources offline: {doc}`catalog`.
- Discover installed provider capabilities and diagnose missing setup:
  {doc}`providers`.
- Run XSLT stylesheets with XSD types and source/target validation: {doc}`xslt`.
- Process several files: {doc}`batch`.
- Export Pydantic models, Arrow tables, or Parquet: {doc}`integrations`.
- Find an application workflow: {doc}`data-workflows` or
  {doc}`rendering-examples`, with links to MusicXML, BPMN, CityGML, OpenDRIVE,
  and XRechnung applications maintained by the catalog repository.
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
formats
relax-ng
dtd
schematron
pipelines
nvdl
associations
catalog
providers
xslt
xinclude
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
