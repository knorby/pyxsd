# XML security and untrusted input

pyxsd is a schema processor, not a security boundary. Its defaults favor speed
and compatibility with the stdlib parser. Protections are opt-in, finite, and
documented here so a caller can choose them deliberately.

The short version:

- **Default parsing is the stdlib.** `Schema.compile(..., xml_policy=None)` and
  `Schema.parse(..., xml_policy=None)` use `xml.etree.ElementTree` with its
  current DTD and entity behavior. `defusedxml` is installed, but it is used only
  when a policy selects it.
- **No built-in profile fetches external DTDs or entities.** The stdlib backend
  does not retrieve external references, and `XmlParserPolicy.protected()` and
  `.strict()` reject them.
- **Protections are opt-in per document.** `XmlParserPolicy.protected()` and
  `.strict()` select a defusedxml-backed parser. `XmlLimits` adds byte, depth,
  and element budgets. Neither becomes a process default.
- **Remote XSD loading is opt-in.** `RemoteResourcePolicy` is the only built-in
  way to retrieve a schema over HTTPS. Local and offline operation is the
  default, and there is no persistent remote cache.
- **XPath is code, not a sandbox.** Queries and schema assertions run in-process.
  The MCP server bounds them; the core library does not impose a timeout.

## Parser profiles

`pyxsd.XmlParserPolicy` is an immutable value. Its flags require
`use_defusedxml=True`; asking for declaration denial with the stdlib parser raises
`ValueError` rather than silently ignoring the request.

| Profile | Backend | DOCTYPE | Entity declarations | External DTD/entity references |
| --- | --- | --- | --- | --- |
| `XmlParserPolicy.default()` (or `None`) | stdlib ElementTree | allowed | allowed, expanded | never retrieved |
| `XmlParserPolicy.protected()` | defusedxml | allowed, except `SYSTEM`/`PUBLIC` identifiers | forbidden | forbidden |
| `XmlParserPolicy.strict()` | defusedxml | forbidden | forbidden | forbidden |

`protected()` is the compatibility-minded profile: a harmless internal
`<!DOCTYPE note [...]>` with an `ATTLIST` still parses, but an entity declaration
or any external identifier is refused. `strict()` is the profile for documents
that need no DTD at all.

A denial raises `pyxsd.ResourcePolicyError`, a subclass of
`pyxsd.PyXSDError`. Defusedxml's own exceptions are converted to that error with
the original exception as `__cause__`; the shared declaration guards raise
`ResourcePolicyError` directly. Malformed XML still raises
`xml.etree.ElementTree.ParseError`, which `Schema.parse` maps to `PyXSDError`.

`XmlLimits` is independent of the parser profile. Every bound is inclusive and
counted on the input as supplied:

- `max_bytes` counts a file's or binary stream's bytes. A text stream is counted
  by its UTF-8 encoding, not its character count.
- `max_depth` counts element nesting; the document element is depth 1.
- `max_elements` counts start tags.

```python
import pyxsd

profile = pyxsd.XmlParserPolicy.strict()
limits = pyxsd.XmlLimits(max_bytes=4 * 1024 * 1024, max_depth=64, max_elements=200_000)

schema = pyxsd.Schema.compile("inventory.xsd", xml_policy=profile, xml_limits=limits)
document = schema.parse("inventory.xml", xml_policy=profile, xml_limits=limits)
```

The compile-time policy applies to the main schema and every included or
imported schema it loads. It is compile-scoped: a later `Schema.parse` does not
inherit it, so pass the policy again for instance documents. The module-level
`pyxsd.parse(xml, xsd=..., xml_policy=..., xml_limits=...)` convenience applies
the same values to both the instance and the schema compile.

Use `protected()` when legacy documents may carry harmless DTD syntax but must
not declare entities or external references:

```python
import pyxsd

schema = pyxsd.Schema.compile("legacy.xsd")
document = schema.parse("legacy.xml", xml_policy=pyxsd.XmlParserPolicy.protected())
```

These parser options cannot be combined with a custom `resource_policy`.
A resource policy's `parse()` owns XML parsing and is trusted application code;
see [resource policies](#resource-policies). A pre-parsed
`xml.etree.ElementTree.Element` is also a caller-trusted boundary: no parser
options are applied to it, so validate or harden it before handing it over.

## DTDs, entities, and Expat

Explicit {doc}`dtd` validation has its own resource boundary. Direct
Python calls can open local external subsets and parameter entities,
including files named by the input. Restrict schema reads before accepting
untrusted documents. External parsed general entities require an explicit
resource policy granting instance reads. `DTDLimits` bounds DTD work;
it does not grant access. The ordinary parser profiles below retain their
existing behavior.

The default backend processes the internal DTD subset as far as Expat exposes
it: internal entity declarations are expanded, and `ATTLIST` defaults can apply.
It installs no external-resource resolver, so an external subset, external
parameter entity, or other external entity is not fetched. The document is
nevertheless untrusted input: an internal entity can expand exponentially,
and entity replacement text can consume memory.
That is what `protected()` and `strict()` are for.

DTD syntax and entity declarations are different decisions:

- A plain DOCTYPE with no entity or external identifier is accepted by
  `protected()`.
- Any entity declaration is refused by `protected()` and `strict()`.
- Any DOCTYPE at all is refused by `strict()`.

The `xs:ENTITY`/`xs:ENTITIES` checks can collect unparsed entity declarations
without fetching the named resources. Collection preserves the selected
parser's guards; it is neither DTD validation nor parser hardening. See
[DTD-dependent values](validation.md#dtd-dependent-entity-and-entities-values)
for evidence completeness, input-path limits, and revalidation behavior.

The parser protections are Python-level declaration interception. They do not
replace a patched Expat. Expat has had memory-safety and entity-expansion
vulnerabilities, so run pyxsd on a current CPython patch release with the
operating system's Expat security updates. No parser profile makes an outdated
Expat safe. XML 1.1 documents remain unsupported.

Check the Expat your interpreter actually links against, especially in a
container image or a bundled build:

```console
$ python -c "import pyexpat; print(pyexpat.EXPAT_VERSION)"
expat_2.6.4
```

An old or unknown Expat version is a security finding for untrusted input; no
parser profile compensates for it. `xml.parsers.expat.EXPAT_VERSION` reports the
same string from inside Python.

## Resource policies

`pyxsd.ResourcePolicy` is a protocol for callers that need to control reads:
`read(source, base=..., purpose=...)` supplies original bytes, and
`parse(data, context)` parses them. `base` is the canonical name of the including
document, not its directory. `purpose` is one of:

- `"schema"` — a caller-supplied schema, a `namespace_schemas` entry, or an
  ordinary schema dependency;
- `"schema-hint"` — a schema the instance selected through `xsi:schemaLocation`
  or `xsi:noNamespaceSchemaLocation`;
- `"instance"` — the instance document itself.

A policy is trusted application code, not a sandbox. It is responsible for
confining paths, applying parser hardening, and recording namespace evidence.
Denials should raise `ResourcePolicyError`; an `OSError` is treated as an
unavailable resource and can be downgraded to an advisory warning during schema
composition.

`read` returns `ResourceData(source_id, content)` containing original bytes.
Canonical source IDs establish dependency bases and composition-cycle identity,
including in virtual filesystems. The policy is retained for later parses and
revalidation. Its `parse` method records namespaces in the supplied
`NamespaceContext`. Streams also use it: binary streams preserve encoding and
text streams are encoded as UTF-8. Relative dependencies in schema streams
require a canonical `.name`; anonymous streams have no implicit filesystem base.
Already-parsed `Element` inputs are refused while a resource policy is active.

The default loader resolves local filesystem paths. An untrusted instance can
still name a local schema through its `schemaLocation` hint, and a schema can
name local `xs:include`/`xs:import` files; those reads are normal behavior, not
an authorization decision. If paths must be confined to a directory or a virtual
workspace, supply a `ResourcePolicy` that enforces that boundary. Do not treat a
local file path as trusted merely because it came from XML.

Python {doc}`processing pipelines <pipelines>` accept a run resource policy
and preserve policy refusals alongside the results of completed actions.

### Resource classification and compilation scope

`pyxsd.resource_policy` exports the no-I/O source classification helpers.
`classify_resource(source)` returns a `ResourceRef(kind, value)` whose `kind`
is `"local"`, `"remote"`, or `"memory"` (`ResourceKind`):

- `"local"` covers filesystem paths and virtual paths, including Windows drive
  paths such as `C:\schemas\main.xsd`;
- `"remote"` covers any absolute URI scheme (`https:`, `http:`, `file:`, and
  others), so a `file:` URI is treated as remote rather than a local path;
- `"memory"` is the anonymous-stream name `MEMORY_SOURCE` (`"<memory>"`).

Classification performs no retrieval, file access, or network access; it
inspects only the source name. Passing an object that is neither a string nor
path-like raises `TypeError`. Whether a classified reference may be loaded is
separately the resource policy's decision.

```python
from pyxsd.resource_policy import (
    MEMORY_SOURCE,
    ResourceRef,
    classify_resource,
    policy_compilation,
)

assert classify_resource("https://schemas.example/a.xsd") == ResourceRef(
    "remote", "https://schemas.example/a.xsd"
)
assert classify_resource(r"C:\schemas\a.xsd").kind == "local"
assert classify_resource(MEMORY_SOURCE) == ResourceRef("memory", "<memory>")
with policy_compilation(None, root_read=False):
    pass
```

`policy_compilation(policy, root_read=...)` is a context manager that enters a
policy's optional per-compilation closure scope without reading or parsing any
resource. It calls a policy's `_pyxsd_compilation_scope(root_read=...)` marker
when present, passes `root_read=True` for an explicitly named root source and
`False` for an anonymous stream, and leaves a policy without that marker
unchanged; an unrelated `compilation` attribute is not called. It is safe to
use with `None` or a custom policy that does not implement the scope.

## Remote XSD loading

`pyxsd.RemoteResourcePolicy` is the only built-in remote loader. Selecting it
authorizes the application's remote root schema; it is never enabled implicitly.

```python
import pyxsd

remote = pyxsd.RemoteResourcePolicy(
    allowed_origins={"https://schemas.example.org"},
    allow_local_remote=False,
    allow_remote_hints=False,
    limits=pyxsd.RemoteLimits(
        response_bytes=4 * 1024 * 1024,
        closure_bytes=16 * 1024 * 1024,
        resources=32,
        depth=8,
    ),
)
schema = pyxsd.Schema.compile(
    "https://schemas.example.org/orders/orders.xsd",
    resource_policy=remote,
)
```

**The policy also changes instance parsing.** The compiled schema retains the
policy, so every later `schema.parse()` reads the instance through it and parses
it with `XmlParserPolicy.strict()`, capped at `limits.response_bytes`. That
applies to local instance files as well: a local instance with any DOCTYPE, or
one larger than `response_bytes`, is refused. A policy's `parse()` owns XML
parsing, so `xml_policy`/`xml_limits` cannot override this per instance; compile
a schema without the policy if an instance needs a different posture.

### Trust rules

- Every retrieval is **HTTPS**.
- A compile's remote loads have at most one authorized **root read**: the
  explicit main schema supplied by the caller, or a main schema selected from
  the instance's location hint (which also reads with `base=None`). Selecting
  the policy authorizes a remote root; when the root came from an instance hint,
  `allow_remote_hints=True` is required as well. A remote main hint needs no
  `allowed_origins` entry.
- A dependency of a remote document may stay on the requesting document's
  origin or the root's origin. Any other origin must be listed in
  `allowed_origins` (an HTTPS origin, not a URL).
- An **additional** remote hint resolved from a local schema is not a root read:
  it is also a local-to-remote read, so it requires **both**
  `allow_remote_hints=True` and `allow_local_remote=True`.
- An ordinary remote `xs:include`/`xs:import` referenced by a local schema
  requires `allow_local_remote=True`; once that document is admitted, its own
  cross-origin dependencies need `allowed_origins` as above.
- Remote instance documents are refused. Remote loading is limited to schemas.
- A remote document cannot pivot to a local path, a `file:` URL, or another
  non-HTTPS URL. A remote schema never loads a Python overlay.
- Private or non-global resolved addresses are refused unless
  `allow_private_addresses=True`.
- Redirects are followed one request at a time. The scheme, origin, and
  addresses are revalidated before each hop, up to `limits.redirects` hops.

Once a remote policy is selected, transport and resolver failures abort the
compile, including for a document-authored `xs:include`/`xs:import`. Only the
no-policy path keeps the offline advisory behavior for a missing schema
dependency.

### Budgets and lifetime

`RemoteLimits` defaults are finite. `response_bytes` bounds one response;
`closure_bytes` bounds every downloaded body for one compilation, including
redirect and error bodies. `resources` bounds unique URLs, `depth` bounds
dependency levels, and `redirects` is a closure-wide total, not a
per-resource cap. `connect_timeout`, `read_timeout`, and `request_seconds` bound
connection, each socket read, and the whole request. `xml_depth` and
`xml_elements` bound the strict parser that consumes a downloaded resource.

Each in-flight compilation gets its own closure state, so concurrent compiles
can share one policy without sharing origins or budgets. A direct `read()` call
outside a compilation uses one fallback closure. There is **no persistent remote
cache**: every compilation retrieves what it needs again.

### DNS checking is not rebinding immunity

The policy calls `resolver(host, port)` before every request and rejects
non-global addresses by default. That answer is used only for the preconnection
authorization; the transport then resolves the hostname again to establish the
connection. A DNS answer can therefore change between the check and the
connection. The preconnection check raises the bar; it does not provide
DNS-rebinding immunity.

The public seam cannot fix this by itself: `RemoteTransport.fetch(url, *,
limits)` receives the URL, not the checked addresses, so a transport that
resolves the hostname again performs the same second lookup. To pin the address,
supply a resolver/transport pair that resolves once, validates that answer, and
connects to the exact validated address (or a transport that performs its own
single resolve-check-connect as one step); replacing only the transport or only
the resolver does not close the gap. The built-in `HttpClientTransport` resolves
at connect time and is not pinned.

`RemoteTransport` is the retrieval seam: `fetch(url, *, limits)` performs one
HTTPS request and returns a `RemoteResponse` without following redirects. The
default is `HttpClientTransport`. Both `transport` and `resolver` are policy
constructor arguments; replacing them is how a caller records, audits, or
constrains retrieval.

## XPath and denial-of-service limits

`Document.xpath` evaluates an XPath expression in-process over a projection of
the bound tree. Identity constraints and `xs:assert`/`xs:assertion` evaluate
their supported XPath subsets during validation. These are not sandboxes:

- A caller-supplied XPath expression is code. A pathological expression or a
  large tree can consume CPU and memory, and the core library imposes no
  wall-clock timeout on it.
- XSD identity-constraint XPath is restricted to the specified subset. The
  `xs:assert`/`xs:assertion` subset excludes external-resource functions such as
  `fn:doc` and `fn:collection`; unsupported expressions are reported and not
  evaluated.
- The MCP server rejects `doc()`, `document()`, `collection()`,
  `uri-collection()`, `json-doc()`, `unparsed-text()`, and
  `unparsed-text-lines()` calls in `pyxsd_query_document`, and applies its own
  compile/query deadline, page, depth, element, and output budgets. That is a
  service boundary, not a guarantee for library callers.
- To contain untrusted queries or schemas, run them behind a process boundary
  with an external timeout, or validate/limit the inputs before querying.

## CSS selectors and stylesheet inspection

`Document.querySelector` and `querySelectorAll` evaluate caller-supplied CSS
selectors in-process with cssselect2 over a fresh ElementTree projection of
the bound XML tree. As with XPath, they are not a sandbox and core imposes no
wall-clock timeout:

- Each query projects the tree again, costing time and memory proportional to
  document size even when `querySelector` stops at the first match. Complex
  selectors with descendant or sibling combinators can do repeated subtree or
  sibling scans per candidate element. Build one query or a bounded set of
  queries per batch rather than issuing unbounded selector loops over large
  documents, and use {ref}`xlink` `LocalIndex` when you only need ID lookup.
- cssselect2 compiles selector syntax to Python predicate expressions over
  wrapped elements. Selector syntax comes from its CSS parser, not arbitrary
  Python evaluation, but selector text is still query input. Do not
  automatically evaluate selector strings read from untrusted XML attributes
  or stylesheet preludes, and contain untrusted query workloads behind a
  process boundary with an external timeout.
- CSS selection never resolves URLs, fetches resources, applies styles, or
  executes scripts. It only matches the current bound element tree.
- `pyxsd.css` `inspect_declarations` and `inspect_stylesheet` parse only the
  string or bytes you pass them. They never open files, make network requests,
  fetch `url()` or `@import` targets, execute scripts, or compute cascades,
  inheritance, or property validity. Reported `Reference.href` values are
  untrusted CSS-decoded data, not authorized paths or URLs: apply your own
  path containment and `ResourcePolicy` checks before using any reference to
  retrieve content. Literal URL inventories are not complete for computed CSS
  (`var()`, `attr()`) and parsing CSS does not certify that a file is safe to
  render.
- General CSS selector strings are not accepted by `pyxsd_query_document`
  (which takes `xpath` or `location`), so MCP query timeouts and page budgets
  do not cover CSS selection. CSS selectors inside trusted published XML
  operations run in the worker process authorized for that operation (see
  {doc}`extensions` and {doc}`mcp`).

## XSLT processing

An XSLT stylesheet is executable code. It runs in-process with the caller's
privileges, and a resource policy is not a sandbox. The default module loader
reads local files and refuses remote references; `remote_resource_policy`
separately authorizes stylesheet-driven remote runtime reads with its own origins,
redirects, timeouts, and byte budgets. `collection_resolver` supplies
`fn:collection` values, and `output_policy` authorizes absolute output URIs
before content is constructed and again on an explicit write. Parser profiles
and limits for stylesheet modules are separate from runtime resource budgets,
and `resource_policy` cannot be combined with `xml_policy` or `xml_limits`.

`ExecutionLimits` bounds frames, scheduler dispatches, documents, output nodes
and bytes, resource bytes, and runtime annotations for the transformation and
nested calls. `max_steps` cannot interrupt work inside one XPath dispatch, and
`max_frames` is interpreter-dependent. A budget denial is not catchable by the
stylesheet.

The `pyxsd xslt` command is local-only by default. `--allow-network` opts into
bounded HTTPS retrieval for stylesheet resources and runtime reads. Output is
limited to the explicit principal path and, when requested, destinations
beneath `--result-dir`; the command rejects traversal, symlinks, non-regular
files, collisions, and existing files without `--overwrite`. These checks
protect output publication, not the process from a hostile stylesheet.

The MCP XSLT path runs in a clean worker, but that worker is not a security
sandbox. `XsltTransformSpec.resources` is the declared closure: reads outside
the captured stylesheet and resource files are denied, remote reads are denied,
and there is no host or network fallback. The output budget bounds candidate and
secondary bytes, report issue lists can be shortened with
`diagnostics_complete` and `suppressed_count` markers, and oversized sidecars
fault instead of spilling silently. Python extension instructions are not
accepted through MCP.

## MCP servers

The packaged MCP server is local, offline, and does not use
`RemoteResourcePolicy`. The semantic parse of every schema and instance
document from the input capture uses `defusedxml` with `forbid_dtd=True`,
`forbid_entities=True`, and `forbid_external=True`, under the operator's XML
byte, depth, and element limits. A `result: "subtree"` query additionally runs
`SourceIndex`, a raw Expat pass configured with `XmlParserPolicy.strict()`; it
applies the same declaration policy and limits and never installs an external
resource fetcher. Both parse paths apply the same declaration policy.
The `pyxsd[mcp]` extra no longer declares `defusedxml` separately because it is a
base dependency. See {doc}`mcp-deployment` for the worker and transport
boundaries.

## What these controls do not cover

- Python overlays, mixin extensions, and transforms are executable application
  code. They run with the caller's privileges and are outside the XML loading
  contract.
- A custom `ResourcePolicy` or `RemoteTransport` is trusted code. Its own
  authorization bugs are not fixed by pyxsd.
- Parsing and validation can still be expensive for a large document within its
  budgets. Choose limits for the host, not only for the format.
- Reporting is lax by design: recoverable errors produce a tree and a report
  rather than aborting. A report is not a security decision, and a tree built
  from invalid input is not trusted data.
