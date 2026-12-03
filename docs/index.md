(pyxsd-documentation)=

# pyxsd: XML Schema validation and Python bindings

```{eval-rst}
.. meta::
   :description: Validate XML against XSD, native RELAX NG, or ISO Schematron in Python, run schema-aware XSLT, query and edit bound objects, inspect validation reports, and export records with pyxsd.
```

pyxsd validates XML against XSD and native RELAX NG 1.0, checks it against
standalone ISO/IEC 19757-3:2025 Schematron rules, runs XSLT 1.0/2.0/3.0
stylesheets with schema-aware XSLT 2.0 and 3.0 profiles, and binds documents to
Python objects. XSD types and `xsl:import-schema` connect XPath and XSLT to the
same schema model used for validation and binding. The schema supplies the
classes at runtime, so you can query, extend, and transform typed data without
maintaining generated Python source. Read {doc}`why-pyxsd` for the strengths of
this approach and when to choose it. Start with {doc}`quickstart` to parse,
query, edit, and save a document with supplied inputs. For a runnable custom
transform, follow {doc}`demo`.

(release-specific-sources)=

This site follows the `develop` branch and may include unreleased behavior.
Check `pyxsd --version`; for release-specific documentation sources, select
the matching tag in the [repository](https://github.com/knorby/pyxsd/tags).

## Choose a task

- Inspect errors and their source occurrences: {doc}`validation`.
- Understand namespaces and retained data: {doc}`binding` and {doc}`data-model`.
- Load XML without a schema or work with native JSON: {doc}`schemaless-data`.
- Use native RELAX NG schemas, alternatives, and grammar introspection:
  {doc}`relax-ng`.
- Validate standalone ISO Schematron schemas and inspect native outcomes:
  {doc}`schematron`.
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
