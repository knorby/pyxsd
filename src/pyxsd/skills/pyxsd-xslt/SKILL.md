---
name: pyxsd-xslt
description: Use when an XSLT stylesheet transformation needs compile reuse, XSD or RELAX NG source/target validation, principal/secondary result handling, diagnosis of namespace, resolver, parameter, result-shape, or limit errors, or routing through CLI/MCP.
---

# XSLT workflow

## Compile once, transform many

Use `XsltProcessor.compile` once per stylesheet closure and static parameter
set. Catch compilation failures as `pyxsd.xslt.errors.XsltStaticError`.
Reuse `CompiledStylesheet.transform` for independent invocations. Give it a
path, bytes, readable stream, or coherent XDM source; omit the source for a
named `initial_template` that can run without it.

Set `resource_policy` for module and document reads and register packages
explicitly with `resolver`. Set `output_policy` to authorize output URIs before
constructing their results and again on write. Pass `ExecutionLimits` before
invocation to bound execution, resources, and cumulative output. A policy
denial or exhausted budget is a fault, not a partial result. See the
[XSLT guide](https://pyxsd.knorby.com/xslt.html) for policy hooks, defaults,
and the measured limits of this experimental, non-streaming processor.

Keep `static_parameters` at compile time and `parameters` at runtime: static
values can change conditional compilation; runtime values supply a compiled
global. CLI `--param` and `--static-param` take `NAME=VALUE`; the `VALUE` and
the values in the MCP parameter maps are literal string values. On the CLI,
a lexical QName resolves against the principal stylesheet root, independent
of the input XML's prefixes or bindings declared only inside a stylesheet
module. Use an EQName (`Q{uri}local`) or Clark name (`{uri}local`) on the CLI
to avoid that dependency. Use Clark names or supported lexical names for
static keys in Python and MCP. Static EQNames do not bind in Python or MCP;
runtime EQNames do bind. Match XML names by namespace URI and local name.

## Validate the tree and handle results

For XSD or RELAX NG source validation, parse with the compiled schema using
`capture_xdm=True` and call `require_valid()` before transformation. For a
document result, use `delivery="document"` and `to_document(target_schema)`
to bind the existing tree without reserialization. Use `to_document(None)`
for schema-less output. The [RELAX NG guide](https://pyxsd.knorby.com/relax-ng.html)
describes the boundary: use a RELAX NG document's lexical XDM as input or a
compiled `RelaxNGSchema` to validate a document-shaped result. RELAX NG
annotations are not XSD type annotations and do not enable schema-aware XSLT.

Target validation needs a document element. An atomic value inside a result
element validates normally (CLI `0` or `1`); a bare atomic value normalizes to
a text-only document and fails target binding with `result_shape`.

Transformation performs no file or network writes. Keep the principal result
and URI-keyed secondary results in memory until an explicit write or artifact
delivery. For `Document.transform`, use
`as_transform(target_schema=target_schema, on_result=None)` when there are no
secondary results or messages. Supply a callback to receive the complete result
when either is present.

## Route through CLI or MCP

The CLI grammar is `pyxsd xslt [options] STYLESHEET [INPUT]`. With the
fixtures linked from the [XSLT guide](https://pyxsd.knorby.com/xslt.html),
these commands show a path, stdin (`-`), and true source absence:

```bash
pyxsd xslt report.xsl orders.xml --param ex:mode=full --static-param 'Q{urn:example}debug=false' --result-dir results
pyxsd xslt summary.xsl - --source-schema orders.rng --source-schema-format relax-ng --target-schema summary.rng --target-schema-format relax-ng < orders.xml
pyxsd xslt report.xsl --initial-template ready --method text
```

`--initial-mode` and `--source-schema` require INPUT. Read principal bytes on
stdout or use `-o PATH`. Secondary files require
`--result-dir`; otherwise only their URIs go to stderr. Reads are local by
default; `--allow-network` authorizes bounded HTTPS retrieval. Check exit
status: `0` success, `1` invalid source or target, `2` usage error, `3`
operational fault (including `result_shape`). Invalid targets prevent CLI
publication. See the [CLI guide](https://pyxsd.knorby.com/cli.html) for
schema-format, serialization, and limit options.

Call `pyxsd_preview_transform` with `"kind": "xslt"` in `transform`. It runs
in a clean worker with `execution_backend=disabled`; Python and pipeline
recipes require `trusted-local`. Declare stylesheet dependencies and runtime
reads in `resources`; there is no host or network fallback. For a source-less
template omit both `document` and `source_schema`. Omit `target_schema` to skip
target validation. Read the `candidate` principal bytes and each
`xslt.secondary` artifact via `pyxsd_read_artifact`.
An invalid target retains the candidate with `valid=false`; a shape fault
does not produce a target verdict. Audit records `cache=bypass`: there is no
result cache. See the [MCP guide](https://pyxsd.knorby.com/mcp.html) for
requests, capture limits, and artifacts.

Before finishing, confirm the source verdict (if requested), the principal
bytes or target verdict, the exact set of secondary URIs and destinations,
and any expected messages. Check that no files appeared outside the selected
destinations.

For standalone [Schematron](https://pyxsd.knorby.com/schematron.html), use
`pyxsd-cli` for `pyxsd schematron --schema RULES INSTANCE` or `pyxsd-mcp` for
`pyxsd_schematron_validate` and `pyxsd_schematron_validate_documents`.
Schematron is separate from `SchemaRef` and `pyxsd_validate_document`.
