# Rendering real XML formats

pyxsd compiles a schema, binds an XML document to a typed Python tree, and
reports validation findings. Application code reads that tree and chooses
how to present each value. Reuse the compiled schema across documents and
inspect `schema.report` and `document.report` before rendering. See
{doc}`validation` and {doc}`transforms/writing` for those interfaces.

The core [DOCX example](https://github.com/knorby/pyxsd/tree/develop/examples/docx)
converts ECMA-376 WordprocessingML to Markdown. Its README documents how
to fetch the schema set and run the transform. For other core workflows,
see {doc}`data-workflows`, {doc}`batch`, and {doc}`demo`.

The [catalog application guide](https://github.com/knorby/pyxsd-catalog/blob/main/docs/examples.md)
covers BPMN diagrams, CityGML building plans and 3D plots, OpenDRIVE road
maps and profiles, UBL XRechnung invoices, and MusicXML score previews.
These applications live with the pinned resources, source notices and
renderers they use. Their README files document how to fetch each schema
or sample explicitly and run the corresponding renderer or local server.
