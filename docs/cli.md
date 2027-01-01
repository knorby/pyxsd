# Command-line reference

```{code-block} text
:class: no-copy

pyxsd [options]
```

`pyxsd` is the console script installed by the package (equivalent to
`python -m pyxsd`).

Use `pyxsd pipeline`, `pyxsd catalog`, and `pyxsd providers` for catalog-backed
plans, routes, and provider probes. The {doc}`pipelines` guide covers their
shared catalog, cache, network, and byte-limit options. To compose a plan that
uses your own Python adapters or sinks, use the Python pipeline API.

## Catalog discovery and overrides

With no `--catalog`, the catalog-backed commands discover installed catalogs.
Pass `--catalog PATH` to read only the specified manifest files or directories,
or add `--installed-catalogs` to include installed catalogs in the same command:

```bash
pyxsd catalog list --catalog ./project/catalog.toml --installed-catalogs
```

If the local manifest defines the same record as an installed catalog, select
the local definition with its full, versioned ID:

```bash
pyxsd catalog show catalog:demo/format/invoice@1 --catalog ./project/catalog.toml --installed-catalogs --catalog-override catalog:demo/format/invoice@1
```

Repeat `--catalog-override` for distinct IDs. Each ID must have exactly one
definition among the supplied local manifests; installed catalogs cannot
declare overrides. These options apply per command. Supply the same catalog
paths, discovery flag, and override IDs when creating, verifying, or updating
a lock.

## Flags

| Flag | Long form(s) | Meaning |
| ---- | ------------ | ------- |
| `--version` | | Print the version and exit. |
| `-i FILE` | `--inputXml` | Filename of the XML document to read in. Reads from **stdin** by default. |
| `-s FILE` | `--inputXsd`, `--schema` | Filename of the schema, in the language selected by `--schema-language`. For XSD, pyxsd tries to determine the location from the instance document (schema hints) when this is omitted. RELAX NG requires this option. |
| `--schema-language {xsd,relax-ng}` | | Schema language to compile: `xsd` (default) or `relax-ng`. A filename extension never selects the language. See [Schema language](#schema-language). |
| `--schema-syntax {auto,xml,compact}` | | RELAX NG root syntax. `auto` (default) selects compact only for a root path ending in `.rnc`, case-insensitively; `xml` and `compact` override the filename; anonymous streams stay XML. A nondefault value with `--schema-language xsd` is a usage error. See [Schema language](#schema-language). |
| `-p FILE` | `--parsedXml`, `--parsedOutput` | Filename for parsed (pre-transform) output when `-k` is enabled. Default: input stem + `Parsed.xml` beside the input. |
| `-k` | `--ParsedFile` | Write the parsed tree even when transforms are given. Off by default. |
| `-o FILE` | `--transformOutput` | Output after parsing and transforming. **stdout** by default. `stdout` may also be given explicitly as the value. |
| `-d` | `--useDefaultFile` | Use the default filename for transformed output instead of stdout. |
| `-t CALLS` | `--transform` | Transform call(s): `Class(args...)`, chained with `>` when multiple. |
| `-T FILE` | `--transformFile` | File with transform calls, one per line. Mutually exclusive with `-t`. |
| `-c FILE` | `--overlayClassesFile` | *Experimental XSD overlay.* Overlay class file that extends/overrides generated classes. Not available with `--schema-language relax-ng`. |
| `--mode` | | XSD binding mode: `strict` (default) reports invalid values and drops them; `lax` retains best-effort values (raw strings, generic subtrees), subject to fidelity limits. See {doc}`binding`. |
| `--namespaces` | | XSD namespace handling: `strict` (default) resolves QNames and matches by expanded name; `legacy` matches by local name and ignores namespace URIs for compatibility. See {doc}`binding`. |
| `--xsd-version VERSION` | | XSD version to process: `1.1` (default) or `1.0`. In `1.0` mode the XSD 1.1-only vocabulary is rejected (`xsd11-construct`) and the 1.0/1.1 semantic differences are applied. With `--schema-language relax-ng` only the default `1.1` is accepted. See {doc}`supported`. |
| `--emit-stubs [PATH]` | | Compile the schema selected by `--schema-language` and write a `.pyi` type stub for its generated classes to `PATH` — or to **stdout** when `PATH` is omitted — then exit without reading any XML input. Requires `-s`; a catalog schema named by `--target REF` can be used instead. See {doc}`api` and {doc}`stubs`. |
| `--stubs-compact` | | Emit the compact, agent-oriented stub description instead of the full `.pyi` document. Requires `--emit-stubs`. |
| `-v` | `--verbose` | Verbose logging (DEBUG). |
| `-q` | `--quiet` | Quiet logging (CRITICAL). Validation issues are still printed. `-v` and `-q` are mutually exclusive. |
| `--strict` | | Exit with status 1 if the validation report contains errors. With a catalog target, applies the selected effective verdict. |

## Catalog-aware validation and operations

Pass `--target REF` to validate through a catalog schema or native format
instead of a local `-s` schema. `pyxsd validate INPUT --target REF` is the
equivalent command-tree entry point. Native JSON, YAML, and TOML data use
their own readers and catalog validation route; JSON Schema verdicts stay in
the base report and additive rule findings stay separate.

```bash
pyxsd validate drawing.xml --target catalog:svg/schema/tiny@1 --installed-catalogs
pyxsd validate drawing.xml --target catalog:svg/schema/tiny@1 --strict --extension-validation enforce --trust-extension svg:tiny@1=svg.bindings:registrations
```

`pyxsd operations describe` lists advertised operations and checks from
metadata without importing a supplier or fetching resources. With an input
document and `--select PATH` (XML) or repeated `--pointer POINTER` (native),
it resolves concrete receivers. XML selectors use Clark names and optional
one-based sibling indices, such as `/{http://www.w3.org/2000/svg}svg/{http://www.w3.org/2000/svg}rect[2]`;
prefix syntax such as `svg:rect` is rejected. `pyxsd operations call INPUT
--target REF --operation ID` invokes one operation; choose exactly one
occurrence or add `--many`. Named inputs use `--arg NAME=VALUE` according to
the advertised operation contract. Every call returns per-item values or
attributed failures with exact locations and revisions.

```bash
pyxsd operations describe --target catalog:svg/schema/tiny@1 --installed-catalogs
pyxsd operations call drawing.xml --target catalog:svg/schema/tiny@1 --select '/{http://www.w3.org/2000/svg}svg/{http://www.w3.org/2000/svg}rect' --many --operation 'svg:tiny@1#operation:direct:contains_point' --arg x=35 --arg y=80 --installed-catalogs --trust-extension svg:tiny@1=svg.bindings:registrations
```

Extension controls are independent of parse mode and schema language:
`--operations off|auto|selected`, `--extension-validation off|report|enforce`,
repeatable `--collection`, `--include-operation`, `--include-rule`,
`--exclude-rule`, and host-only `--trust-extension COLLECTION=MODULE:FACTORY`.
Only the explicit trust flag authorizes an installed `pyxsd.bindings` entry;
project manifests and documents never grant suppliers. With
`--extension-validation report`, rule findings are shown without changing a
valid grammar verdict; `enforce` includes them in `--strict`, while an
unavailable required rule is a setup failure (exit 3). Metadata inspection
lists advertised descriptions without `--trust-extension` and loads no
supplier. `--json` returns structured inventories, batches, verdicts, and
errors in the same modes.

Published XML operations can use `Document.querySelector()` /
`querySelectorAll()` and `pyxsd.css` internally and return their results
through `pyxsd operations call` under the same `--trust-extension` rules
({ref}`css`). General CSS selector strings are not CLI query flags;
`operations call --select` takes Clark-name occurrence paths, not CSS
selectors.

`pyxsd --emit-stubs --target REF` compiles a catalog schema with the selected
policy and emits extension member signatures without requiring an instance. The
declarative schema record supplies its binding preset and engine settings;
nondefault `--mode`, `--namespaces`, and `--xsd-version` overrides are rejected
for catalog targets so the compiled stub matches the record. Plain `-s`
validation and its `--strict` base verdict are unchanged.

## Exit codes

- `0` — run completed (validation issues are non-fatal).
- `1` — `--strict` and the report contains errors, or a fatal error occurred
  (missing schema, unreadable input, malformed schema).
- `2` — command-line usage error (argparse) or conflicting catalog options.
- `3` — catalog-aware setup failure, such as an unavailable required rule or
  an uncached resource in offline mode.

## Schema language

`--schema-language` selects exactly one compiler:

- `xsd` (default) keeps the existing XSD workflow: schema hints, binding
  modes, namespace handling, XSD version selection, and overlay classes.
- `relax-ng` compiles the schema with `pyxsd.relaxng.compile` and parses the
  instance through the compiled schema. RELAX NG has no
  `schemaLocation`/`noNamespaceSchemaLocation` hint, so `-s/--inputXsd` is
  required; omitting it is a usage error.

For a DTD check, use `pyxsd pipeline compile` with a catalog profile whose
validation action references a `language = "dtd"` schema. The pipeline
checks XML nodes at candidate scope. For direct grammar inspection or
document-declared validation, use {doc}`dtd` in Python.

XSLT and Schematron are not `--schema-language` values. XSLT has a dedicated
`pyxsd xslt` command, and Schematron has a dedicated `pyxsd schematron` command
documented in {doc}`schematron`. A Schematron schema passed to the default `xsd`
language is compiled as XSD and fails with XSD structure errors.

`--schema-syntax` is the RELAX NG root-frontend selector. `auto` (the
default) selects compact only for a root path ending in `.rnc`,
case-insensitively; `xml` and `compact` override the filename; anonymous
streams stay XML. Every include and external reference inherits the root
syntax, so one closure never mixes XML and compact resources. With
`--schema-language xsd`, only the default `auto` is accepted; any other value
is a usage error and exits `2`. The option also applies to `--emit-stubs`.

The filename extension never selects the language. Naming a RELAX NG schema
`.xsd`, or an XSD schema `.rng`, does not change the selected language. Within
RELAX NG, `--schema-syntax auto` consults only the root filename, and an
explicit `--schema-syntax` value overrides it.

The standard workflows apply to both languages: validation reports, parsed
output (`-k`/`-p`), transforms (`-t`/`-T`) through the shared document pipeline,
transform output selection (`-o`/`-d`), stdin/stdout, quiet/verbose logging, and
`--strict` exit status. `PrintData()` and `ToDict()` work on RELAX NG
documents. Native `ToData()` (the default `format="pyxsd"`) also works on RELAX
NG and writes the generic lexical grouped export, without RELAX NG typed
wrappers or tags; `fidelity="strict"` reports representation losses. The
schema-directed formats `"pyxsd-json"`, `"parker"`, `"badgerfish"`, and
`"jsonml"` use the current document's RELAX NG codec:
`-t 'ToData(format="jsonml")'`. In Python, use
`RelaxNGDocument.to_data(format=...)`; a root-only `ToData` call lacks the
grammar context for these formats. The CLI does not expose RELAX NG model, record, or
JSON-input commands. See {doc}`relax-ng` for the full capability contract.

Given an instance document and a RELAX NG schema supplied by the caller:

```bash
pyxsd -i instance.xml -s schema.rng --schema-language relax-ng --strict
pyxsd -i instance.xml -s schema.rng --schema-language relax-ng -t 'PrintData()'
```

`--mode`, `--namespaces`, `--xsd-version`, and `-c/--overlayClassesFile` are
XSD-only. With `--schema-language relax-ng`, the default values (`--mode strict`,
`--namespaces strict`, and `--xsd-version 1.1`) are accepted and ignored; any
other value, and any use of `-c`, is a usage error.

## XInclude commands

```bash
pyxsd xinclude inspect book.xml --version 1.1
pyxsd xinclude compose book.xml --version 1.1 --source-root . -o composed.xml
```

Inspection reports authored sites as JSON. Composition writes XML to stdout
unless `-o` is supplied. Secondary local reads require `--source-root`;
the primary input grants no secondary access. See {ref}`xinclude` for
edition and fragment behavior.

## XSLT command

The XSLT processor has its own command. Its syntax is:

```text
pyxsd xslt [options] STYLESHEET [INPUT]
```

`STYLESHEET` is required. An omitted source means the source is absent, which
is valid for a stylesheet that invokes an initial template. `-` reads XML from
stdin; any other INPUT is a source path. `--initial-mode` and `--source-schema`
require INPUT.

With the {ref}`XSLT workflow files <xslt-workflow-files>`, run these commands
individually. The first writes `<summary>2</summary>` to stdout and `full` to
`results/detail.txt`. The remaining commands demonstrate exits `1`, `2`, and
`3`: an invalid target, a missing stylesheet argument, and an unknown initial
template. They write no result bytes.

[example: xslt-cli-results]: #
```bash
pyxsd xslt report.xsl orders.xml --param ex:mode=full --result-dir results
pyxsd xslt report.xsl orders.xml --target-schema orders.xsd --result-dir rejected
pyxsd xslt
pyxsd xslt report.xsl --initial-template missing
```

| Option | Meaning |
| --- | --- |
| `-o PATH` | Write the principal result to PATH instead of stdout. |
| `--result-dir DIR` | Write secondary results beneath DIR. Without it, they stay in memory and their URIs are printed to stderr. |
| `--overwrite` | Replace an existing output destination. |
| `--output-uri URI` | Absolute base URI for principal and secondary result identities. |
| `--base-uri URI` | Base URI for the source document. |
| `--param NAME=VALUE` | Repeatable runtime stylesheet parameter. The value is a string, not an XPath expression. |
| `--static-param NAME=VALUE` | Repeatable static stylesheet parameter. The value is a string. |
| `--initial-template NAME` | Invoke a named template. Mutually exclusive with `--initial-mode`. |
| `--initial-mode NAME` | Apply templates in a mode; requires INPUT. |
| `--source-schema PATH` | Validate INPUT before execution; requires INPUT. |
| `--source-schema-format FORMAT` | Source schema language: `xsd` (default) or `relax-ng`. |
| `--target-schema PATH` | Validate the principal result before publishing output. |
| `--target-schema-format FORMAT` | Target schema language: `xsd` (default) or `relax-ng`. |
| `--method METHOD` | Principal method: `xml`, `xhtml`, `html`, `text`, `json`, or `adaptive`. |
| `--encoding NAME` | Principal output encoding. |
| `--indent yes\|no` | Indent serialized markup. |
| `--omit-xml-declaration yes\|no` | Omit the XML declaration from serialized markup. |
| `--allow-network` | Permit bounded HTTPS retrieval; the default is local-only. |
| `--wall-time SECONDS` | Bound the whole command with an interval timer on the main thread. |
| `--max-frames N` | Maximum live execution frames. |
| `--max-steps N` | Maximum scheduler dispatches; it does not interrupt one dispatch. |
| `--max-documents N` | Maximum runtime documents. |
| `--max-output-nodes N` | Maximum result nodes. |
| `--max-output-bytes N` | Maximum encoded bytes across delivery and writes. |
| `--max-resource-bytes N` | Maximum runtime input bytes and bytes per stylesheet module. |
| `--max-annotations N` | Maximum runtime type annotations. |

The numeric limits are the `ExecutionLimits` fields. A CLI limit must be a
positive integer; `None` is a library-only setting that disables a limit.

Parameter names may use a Clark name (`{uri}local`), an EQName
(`Q{uri}local`), or a lexical QName whose prefix the principal stylesheet binds.
The value remains a string. A duplicate name within one channel, or the same
expanded name across `--param` and `--static-param`, exits `2`.

`--source-schema` validates the exact admitted source tree; invalid source
prevents execution and exits `1`. `--target-schema` validates the principal
document after transformation and before output; invalid target writes no CLI
output and exits `1`. A bare atomic sequence with no document element
normalizes to a text-only document, so target binding fails with `result_shape`
and exits `3`. Arrays, maps, and function items also fail the document-shape
check. An atomic value inside a result element validates normally (`0` or `1`).
A schema that fails to compile exits `3`.

The command uses native output and resource policies. `--allow-network` selects
bounded HTTPS; `--result-dir` governs secondary destinations; and
`--max-resource-bytes` bounds runtime input and stylesheet-module bytes. The
command completes serialization and byte-budget checks for every requested
destination before publishing any file. With `--result-dir`, it rejects
traversal, symlinks, non-regular files, destination collisions, and existing
files unless `--overwrite` is set. Without `--result-dir`, it writes no secondary
file.

Exit statuses for `pyxsd xslt`:

- `0` — the command completed, including help output.
- `1` — a completed source or target validation verdict is invalid.
- `2` — argument or usage error.
- `3` — stylesheet or schema compilation, transformation, serialization,
  resource/policy, or I/O failure.

See {doc}`xslt` for the processor contract, results, resources, and limits.

(schematron-command)=
## Schematron command

`pyxsd schematron --schema RULES INSTANCE` validates a local XML file with a
standalone Schematron schema. `--phase` accepts an authored name or a selector
such as `#ANY` (quote it in a shell); omitting the option uses the default
phase behavior. Repeat `--param NAME=VALUE` to supply declared schema
parameters as literal strings. `--report svrl` is the default;
`--report json` writes native JSON. Use `-o PATH` to write the report to a
file instead of stdout. The command reads local includes and subordinate
resources through the native policies and denies network access.

Download the {ref}`Schematron workflow files <schematron-workflow-files>`
and run these commands individually. They return `0`, `1`, `2`, and `3`,
in order. The first writes `report.svrl`; the second writes a native JSON
report with the failed `ready` assertion.

[example: sch-cli-verdicts]: #
```bash
pyxsd schematron --schema rules.sch ready.xml --phase '#ANY' --param mode=checked -o report.svrl
pyxsd schematron --schema rules.sch empty.xml --phase checked --param mode=checked --report json
pyxsd schematron ready.xml
pyxsd schematron --schema rules.sch ready.xml --phase missing
```

| Status | Meaning |
| --- | --- |
| `0` | Valid instance; writes the report (or prints help when requested). |
| `1` | Invalid instance; still writes the report. |
| `2` | Usage error; writes a diagnostic to stderr. |
| `3` | Compile, evaluation, policy, resource limit, serialization, or I/O failure; writes a diagnostic to stderr without a verdict or report. |

See {doc}`schematron` for phases, reports, and support boundaries.

## Schema location

When `-s` is omitted and the selected language is `xsd`, pyxsd reads the
instance document first and looks for schema hints — a
`xsi:noNamespaceSchemaLocation` attribute or a `xsi:schemaLocation` pair — and
resolves the schema path relative to the instance file. A malformed hint
produces a warning (`schema-hint` code); no hint at all produces an error unless
`-s` is given. RELAX NG never reads hints, so it always requires `-s`.

## Type stubs

```sh
pyxsd --emit-stubs inventory.pyi -s inventory.xsd
pyxsd --emit-stubs inventory.pyi -s inventory.rng --schema-language relax-ng
```

This schema-only mode compiles the selected language and reads no instance,
printing no report. It writes full `.pyi` text, or a compact description with
`--stubs-compact`; omitting the output path writes to stdout. XSD compilation
options (`--mode`, `--namespaces`, `--xsd-version`, and `-c`) apply normally
with `-s`; a catalog `--target REF` uses the schema record's binding and engine
settings and rejects nondefault overrides of those options. `-s` is required,
and `--stubs-compact` requires `--emit-stubs`; either misuse exits `2`. RELAX NG
stub emission rejects nondefault XSD-only options just like the validation
workflow.

Unreadable schemas, failed compilation, and unwritable output exit `1`.
Recoverable schema findings do not prevent emission, and `--strict` has no
effect in this mode. Use `Schema.require_valid()` for XSD or
`RelaxNGSchema.require_valid()` for RELAX NG through the Python API if schema
findings must stop generation. See {doc}`stubs` for consumption and annotation
limits rather than treating a stub as a validity verdict.

## Examples

Create `inventory.xsd` and `inventory.xml` from {doc}`quickstart`. Run these
commands from their directory. For the `-T` command, first save this as
`transforms.txt`:

```text
PrintData()
```

```bash
# Round-trip: parse and write the parsed tree back out
pyxsd -i inventory.xml -s inventory.xsd --namespaces strict -k -p parsed.xml

# Validate against an explicit schema, strict mode (CI-friendly)
pyxsd -i inventory.xml -s inventory.xsd --namespaces strict --strict

# Transform pipeline: both transforms run, final tree to stdout
pyxsd -i inventory.xml -s inventory.xsd --namespaces strict -t 'PrintData() > PrintData()'

# Transform calls from a file
pyxsd -i inventory.xml -s inventory.xsd --namespaces strict -T transforms.txt

# Validate an XSD 1.0 schema under the 1.0 processor
pyxsd -i inventory.xml -s inventory.xsd --namespaces strict --xsd-version 1.0 --strict

# Export the bound tree as JSON (the ToDict transform; a dict result is
# written as JSON to the transform output)
pyxsd -i inventory.xml -s inventory.xsd --namespaces strict -t 'ToDict()'
```
