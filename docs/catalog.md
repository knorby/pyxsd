(catalog-and-resources)=

# Catalog records and verified resources

```{eval-rst}
.. meta::
   :description: Load versioned formats, profiles, and formulas, and reuse verified offline resources with locks and bundles.
```

A pyxsd catalog describes how to recognize and validate a document format,
what a conversion promises, and which implementations can deliver that result.
Share these definitions across projects, lock the records and resources you
select, and reuse verified content offline.

## How catalog records fit together

A **format** describes a document or artifact: its representation, how to
recognize it (for example, by media type or XML root name), and any
associated schemas or profiles. A **schema** identifies validation rules and
their language. A **profile** can combine schema checks and produce named
bindings for later steps.

A **formula** names the input and output formats and declares what the
conversion must guarantee. It can also name a profile, require bindings, and
give names to resources such as stylesheets or templates. Two conversions
that produce the same file type can have different contracts.

An **implementation** names the formula it implements and supplies an
ordered chain. Each step is a transform or a reference to another formula's
implementation. A **transform** names a **provider** and the capability it
needs. An independent catalog can add an implementation under its own
versioned ID without editing the formula.

Resolving a formula checks that each chain connects its formats and declares
its guarantees. This step needs no installed provider. When planning a
route for a formula, pyxsd uses the declared chains and checks which
execution modes are available.

A **requirement** describes a prerequisite, such as a verified resource,
an installed Python distribution, or a system executable. A formula can
declare prerequisites shared by all its implementations. An implementation
can declare different prerequisites for each of its execution modes. The
setup report tells the operator what is missing and how to provision it.

## Declare records in native TOML

A manifest starts with the catalog contract and one plural table for each record
kind: `resources`, `schemas`, `formats`, `profiles`, `transforms`, and
`providers`.

```toml
catalog_version = 1
namespace = "example"
manifest_revision = "2026-12-06"

[resources.invoice]
revision = "1"
url = "https://example.invalid/invoice.xsd"
sha256 = "0000000000000000000000000000000000000000000000000000000000000000"
media_type = "application/xml"

[schemas.invoice]
revision = "1"
language = "xsd"
resource = "resource/invoice@1"

[formats.invoice]
revision = "1"
representation = "xdm-document"

[profiles.invoice]
revision = "1"
source_format = "format/invoice@1"
actions = [
  { id = "check", kind = "validate", schema = "schema/invoice@1" },
]

[transforms.normalize]
revision = "1"
input = "format/invoice@1"
output = "format/invoice@1"
provider = "provider/normalize@1"
capability = "normalize-xml"

[providers.normalize]
revision = "1"
kind = "python"
distribution = "example-normalizer"
entry_point = "normalize"
capabilities = ["normalize-xml"]

[aliases]
"schema/legacy" = "schema/invoice@1"
```

The six version-1 record types are `ResourceRecord`, `SchemaRecord`, `FormatRecord`,
`ProfileRecord`, `TransformRecord`, and `ProviderRecord`. Each concrete record
carries its namespace, name, and revision, and `CatalogRecord` exposes its
`id`, `description`, `provenance`, and immutable extension data.

Catalog version `2` also supports formulas, implementations, and setup
requirements. Unknown ordinary keys fail with the exact RFC 6901 pointer and
the expected keys. Optional extension data lives under
`[extensions.<namespace>]`; `required_extensions` may name extensions the reader
must support, and unsupported optional extension data is preserved without
affecting core semantics.

Canonical IDs use the form
`catalog:<namespace>/<kind>/<name>@<record-revision>`. Record revisions version
the catalog contract, not an installed provider release.

## Index extension collections

`pyxsd.bindings.v1` is a supported optional extension namespace for describing
Python method libraries and additive checks as data. `pyxsd` readers parse and
validate `[extensions."pyxsd.bindings.v1"]` once per manifest into
`Manifest.extension_bindings` and index its declarations after overrides and
aliases into `Catalog.extension_index`, without importing supplier Python or
running factories, transports, or provider probes. A reader given an explicit
`supported_extensions` collection that omits `pyxsd.bindings.v1` treats the
namespace as unsupported: it rejects manifests that list it in
`required_extensions` with `CatalogCompatibilityError` and ignores it (leaving
`extension_data` untouched) when it is optional. Keep mandatory workflows in
their own manifests declaring `required_extensions = ["pyxsd.bindings.v1"]`;
leave optional inventories in ordinary manifests.

The namespace table accepts three optional array keys and rejects every other
key with an RFC 6901 `pointer` on `CatalogDefinitionError`:

- `collections` entries name a collection in the declaring manifest's
  namespace with `name` and `revision` (collection key `namespace:name@revision`),
  plus `target` (a `schema` or `format` reference), `binding` (`xsd`, `rng`,
  `xml`, `json`, `toml`, or `yaml`, compatible with the target's language or
  format), `supplier`, `implementation_revision`, and `inventory`. Optional
  `entry_point` names an entry in the `pyxsd.bindings` group for later grant
  resolution, and optional `requirements` lists setup `requirement` references
  in declared order. `inventory` is the table emitted by
  `ExtensionInventory.to_manifest()`: `members`, `operations`, `selectors`,
  `rules`, and `prerequisites`, with absent optional fields omitted and
  explicit null parameter defaults encoded as `{ type = "null" }` (a parameter
  with no `default` key is required).
- `defaults` entries declare `{ target = ..., keys = [...] }` for a target
  owned by the declaring namespace and effective in the finished index.
  `keys` are ordered collection keys (`namespace:name@revision` or relative
  `name@revision`); their precedence order is preserved and never sorted.
  Only one defaults entry may exist per resolved target. An explicit
  `keys = []` declares that the target has no default collections, which is
  distinct from omitting a `defaults` entry (see `ExtensionIndex.has_defaults`).
  Rules inside `inventory` have unique `local_id` values within the collection
  and are indexed under the owning collection's origin and revision.
- `selections` entries declare `owner` (a `profile` or `implementation`
  reference owned by the declaring namespace), exactly one of `action` or
  `binding`, and `policy` (`operations`, `extension_validation`, `collections`,
  `operation_ids`, `rule_ids`, `exclude`, matching `ExtensionPolicy` fields).
  Relative catalog references resolve against the declaring manifest's
  namespace and the finished index. Policy collection lists keep their
  declared order and, for profile selections, must target the schema of the
  selected validate action (a named XML bind resolves back to its `from`
  validate action first).

`Catalog.methods_for(ref, extension_policy=...)` returns an
`ExtensionInventory` of matching operations, members, and rules rebuilt from
stored descriptors (never an `Extensions` builder). Explicit
`extension_policy.collections` order is used as the result's collection
precedence order when given instead of `"defaults"`. Results carry `claims` with
one `ExtensionClaim` per candidate collection (default flag, selection status,
reason, operation/validation availability, requirements, and provenance).
Operation and rule member references in policy IDs are `#member` local names,
`collection#member`, or disambiguated by kind and receiver as
`kind:receiver:name` and `collection#kind:receiver:name` (`operation` and
`rule` kinds; `direct`, `view`, or `document` receiver for document rules).
T12's `Catalog.extension_selection` and `extensions_for` handle host grants
and factory materialization separately.

`pyxsd catalog list` includes each indexed collection with its target,
binding, and default flag; `pyxsd catalog show` on a schema or format adds
its `methods` inventory and claims. For example:

```bash
pyxsd catalog list --installed-catalogs --json
pyxsd catalog show catalog:demo/schema/shapes@1 --installed-catalogs
pyxsd operations describe --target catalog:demo/schema/shapes@1 --installed-catalogs
pyxsd operations call drawing.xml --target catalog:demo/schema/shapes@1 --select '/drawing/rect' --many --operation 'demo:shapes@1#operation:direct:scaled' --arg factor=1.50 --installed-catalogs --trust-extension demo:shapes@1=shapes.bindings:registrations
pyxsd validate drawing.xml --target catalog:demo/schema/shapes@1 --installed-catalogs
```

Metadata listing, showing, and `operations describe` without an input run no
supplier code and read no schema resource. Validation uses
`pyxsd validate INPUT --target REF`, or `--target REF` with the classic
`-i` input, and routes native data through its format or JSON Schema target
rather than an XML reader. `--operations`, `--extension-validation`, and
collection include/exclude options select policy; `--trust-extension` is the
only host authorization flag and names an installed binding entry.
See {doc}`cli`.

## Inspect formula setup

`catalog info` shows a version-2 formula's declared setup without probing the
environment. Run `catalog check` in the environment that will execute the
formula to check local data, installed Python distributions, and system tools.
Use `--implementation REF` and `--transport` to narrow the report.

```bash
pyxsd catalog info catalog:demo/formula/bar-to-foo@1 --catalog tests/catalog/fixtures/formulas
pyxsd catalog check catalog:demo/formula/bar-to-foo@1 --catalog tests/catalog/fixtures/formulas --transport cli --json
```

Both commands exit successfully when setup is missing. Read each mode's state
to see which implementations are usable. The check is offline and performs no
installation or conversion.

The same report is available in Python:

```python
from pyxsd.catalog import Catalog, FileCatalogSource, FormulaPreflight
from pyxsd.catalog import ResourceCache, VerifiedResourceStore
from pyxsd.providers import ProviderRegistry

catalog = Catalog.load([FileCatalogSource("tests/catalog/fixtures/formulas")])
store = VerifiedResourceStore(ResourceCache(".pyxsd-cache"))
preflight = FormulaPreflight(catalog, store, providers=ProviderRegistry(catalog=catalog))
report = preflight.check("catalog:demo/formula/bar-to-foo@1", transport="cli")
```

## Load explicit and installed sources

`FileCatalogSource` reads one explicit TOML file or a directory whose immediate
`*.toml` children are read in sorted filename order. `PackageCatalogSource`
reads sorted TOML resources through `importlib.resources` and never assumes a
filesystem path. Neither scans recursively, the current directory, or the home
directory.

`Catalog.load` is explicit-only and never enumerates entry points.
`Catalog.discover` owns installed discovery: with `installed=True` it enumerates
the `pyxsd.catalog` entry-point group and appends those sources after the
explicit ones. `discover(installed=False)` reads only the explicit sources.
Enumeration order never selects a duplicate winner: two sources that define the
same canonical ID fail with both source identities.

## Apply exact local overrides

A local explicit source may pass `overrides=` with a tuple of full canonical
IDs. Installed sources cannot override a record; only an explicit local source
may list the exact full canonical IDs in `overrides=`, and two explicit sources
cannot override the same ID. An override replaces only those exact IDs and is
recorded in resolution provenance.

## Layer settings and structural overlays

`CatalogSettings.layer(core, catalog, user, project, explicit)` applies five
layers in that order. Later non-`None` values win, and alias and mirror maps
merge by key. `mirrors` and `cache_root` are validated and carried for later
use, but the catalog layer does not consume them; the resource store is always passed
explicitly. There is no process-global mutable configuration.

A `ProfileOverlay` changes profile structure rather than configuration. It names
one full base profile and an ordered operation tuple of `AddAction`,
`RemoveAction`, and `ReplaceAction`; `apply()` returns a `ResolvedProfile`.
Ordinary settings cannot remove validation; only an explicit `RemoveAction`
inside an ordered `ProfileOverlay` over one full base profile can.

## Fetch explicitly or reuse offline

`CatalogResourcePolicy` serves a cache hit only after the recorded origins are
authorized again, and every later byte or archive-member read of an issued view
repeats that check against the current policy. Possession of cache bytes
therefore never bypasses a currently denied URI. The default is
`FetchMode.OFFLINE`. An offline miss raises
`ResourceUnavailable`, whose remediation names `Catalog.fetch`. `ON_DEMAND`
lets a miss consult the configured policy, but constructing a catalog or
building a plan never enables network access by itself.

`Catalog.fetch` is the explicit bulk operation. It may use the supplied policy's
transport, verifies every returned byte against the manifest, and records the
final URL, digest, and retrieval chain. `refresh=True` deliberately re-fetches
and verifies; ordinary reads never mutate a resolved resource.

## Verify resources and ZIP archives

`VerifiedResourceStore` hashes the selected bytes and compares them with the
expected source or member SHA-256 on every authoritative read. Provenance
metadata cannot authorize altered bytes, and a corrupt object fails instead of
being silently overwritten. `ResourceCache` stores immutable objects, extracted
members, and provenance under a caller-supplied root; the caller never receives
a mutable cache directory to modify.

`ResourceLimits` bounds source bytes, member bytes, entry count, total expanded
bytes, expansion ratio, materialized files, and fetch time. ZIP is supported as
a resource container with POSIX entry names, duplicate and traversal rejection,
and scoped extraction. ZIP support is not DOCX, EPUB, or TAR semantics, and
executable permission bits are stripped.

`resolve_cache_root(settings=None, override=None)` returns the absolute cache
root for callers that build a store: an explicit *override*, else
`CatalogSettings.cache_root`, else `<system temp>/pyxsd-pipeline-cache`. It
returns an absolute path and creates no directory.

```python
from pyxsd.catalog import CatalogSettings, ResourceCache, resolve_cache_root

root = resolve_cache_root(CatalogSettings(cache_root="/var/cache/pyxsd"), None)
cache = ResourceCache(root)
```

## Bundle verified content offline

`build_bundle` writes one resolved formula's declared content closure —
every resource its implementations reach — as a deterministic
`.tar.zst` bundle containing only verified cache bytes: complete upstream
archives (so relative includes still resolve offline), shared bytes stored
once by digest, a canonical `bundle.json` index, a deterministic `NOTICE`,
and upstream license members. `import_bundle` streams the bundle through
bounded Zstandard decoding, verifies the whole input against the trusted
catalog records (and an optional `CatalogLock`), and only then publishes
each object through the verified store, so a bad bundle publishes nothing
new and a repeat import reports what was already present. Bundles carry
content only — never code, installers, or runtime environments — and both
operations are offline. The Zstandard codec comes from the standard
library on Python 3.14+ and from the optional `pyxsd[bundles]` extra
(`backports.zstd`) on Python 3.11–3.13; setup checks report it as a
`bundle` data requirement.

An installed catalog package can also name one exact release asset per
formula in its shipped `release.json` index — one exact tag, one HTTPS
origin, and a pinned digest and size. `install_bundle` downloads only that
asset through the caller's authorized resource policy, verifies its digest,
size, and same-origin final URL, and imports it through the same offline
verification; it never resolves a floating `latest` reference and never
runs an installer. `catalog install` is the explicit CLI form and requires
`--allow-network`; a catalog without a release index reports the local
import and fetch commands instead. The tag selects the asset for the
installed catalog release and does not replace catalog resource locks or
the bundle's own digest checks.

## Lock manifest and resource identity

`CatalogLock` is deterministic, sorted, UTF-8 JSON. A lock for a formula
selection is written with lock version `2`: it records the formula, the
locked implementation (or no implementation, meaning the formula's full
declared closure), the resolved closure's records, its `resource_refs`
(each formula resource binding and the resource record it resolves to), and
its resolved `steps` order, together with the manifest, alias, and resource
identities below. A lock for a profile selection is written with lock
version `1` and records the profile and overlay instead. Version-`1` locks
remain readable and re-emit byte for byte; the reader accepts both versions
and rejects any other. For each contributing manifest, the lock records its
source identity, revision, and exact SHA-256. For an archive it records the
selected entry and the verified member SHA-256, and for a direct resource
the expected content digest. When an archive pin declares no `entry_sha256`
(and no verified view pinned one), `member_sha256` is `null`: the pinned source
archive digest still verifies the content, an unpinned member digest is not
compared on verify/resolve, and adding `entry_sha256` to the record later
fails `verify`. A distribution version is informational
provenance and never makes a lock stale by itself.

The lock stores no provider release pin; observed provider versions are
diagnostics and are never inputs to a lock. Neither version contains a
provider release, an executable path, or environment data, so changing an
installed provider version never makes a lock stale by itself.
`CatalogLock.verify` checks the normative manifest, alias, record, overlay,
formula, implementation, resource, and step identity and stops at the first
mismatch; a version-`2` lock also re-resolves its formula selection and
checks that the locked implementation still implements it and that the
locked records, resource refs, and step order still match.
`CatalogLock.resolve` never falls back to a new alias or manifest after a
mismatch. `CatalogLock.update` is a separate deliberate operation with
before and after provenance.

The CLI forms of these operations are:

```sh
pyxsd catalog list --catalog catalog.toml --kind format
pyxsd catalog show catalog:example/format/invoice@1 --catalog catalog.toml
pyxsd catalog fetch catalog:example/resource/invoice-xsd@1 --catalog catalog.toml --cache-root .cache
pyxsd catalog verify catalog:example/resource/invoice-xsd@1 --catalog catalog.toml --cache-root .cache
pyxsd catalog lock create example.lock catalog:example/profile/invoice@1 catalog:example/resource/invoice-xsd@1 --catalog catalog.toml --cache-root .cache
pyxsd catalog lock verify example.lock --catalog catalog.toml --cache-root .cache
pyxsd catalog lock update example.lock catalog:example/resource/invoice-xsd@1 --catalog catalog.toml --cache-root .cache
pyxsd catalog bundle build catalog:example/formula/normalize@1 --output normalize.tar.zst --catalog catalog.toml --cache-root .cache
pyxsd catalog import normalize.tar.zst --catalog catalog.toml --cache-root .cache
pyxsd catalog install catalog:example/formula/normalize@1 --catalog catalog.toml --cache-root .cache --allow-network
```

A digest proves integrity, not publisher trust: it identifies the bytes the
catalog expects, and the caller remains responsible for deciding whether that
publisher is acceptable.

## Map OASIS catalog locations

`XmlCatalog` parses an OASIS XML Catalogs 1.1 document, and
`XmlCatalogResolver` maps URI, system, and public identifiers to candidate
locations. The matrix lists the supported constructs.

| Construct | Behavior |
| --- | --- |
| `catalog` | Root in the OASIS catalog namespace. Foreign elements and their subtrees are ignored. |
| `group` | Scopes base and preference for its descendants without changing document order. |
| `xml:base` | Resolves targets against the inherited base of the entry. Each chained document starts with its own document URI as base. Invalid bases, including relative bases that cannot be made absolute, are definition errors. |
| `prefer` | A catalog or group setting overrides the resolver default (`public`). With a system identifier present, `public` allows public fallback after system resolution; `system` suppresses public fallback in that scope. Public-only lookups ignore preference. |
| `uri` | Exact URI match. |
| `rewriteURI` | Longest URI prefix; replace that prefix and append the remainder. |
| `uriSuffix` | Longest URI suffix; use the entry's target. |
| `delegateURI` | Send the URI lookup to catalogs whose URI prefixes match. |
| `system` | Exact system identifier match. |
| `rewriteSystem` | Longest system identifier prefix; replace that prefix and append the remainder. |
| `systemSuffix` | Longest system identifier suffix; use the entry's target. |
| `delegateSystem` | Send the system lookup to catalogs whose system prefixes match. |
| `public` | Exact match after public identifier whitespace normalization. `urn:publicid:` is unwrapped before lookup. |
| `delegatePublic` | Send the public lookup to catalogs whose normalized public prefixes match, subject to `prefer`. |
| `nextCatalog` | Insert catalogs in document order after local matching when no delegation applies. |

Within a URI or system lookup, exact entries precede rewrites, suffixes,
and delegates, in that order. Document order breaks ties. URI and system
keys use OASIS 1.1 section 6.3 lexical escaping and code-point comparison;
host case and an explicit default port are significant for these keys.
Matching delegates are tried longest prefix first, then in document order.
Delegation replaces the remaining search list, carrying only the delegated
identifier; a miss in that list does not resume the discarded search.

Delegation and `nextCatalog` share `XmlCatalogLimits`: by default, up to
eight hops from the root and 32 document visits per lookup, including the
root. An ancestor reached again through a URI alias is a cycle. Separate
visits to a document outside the current ancestry count against the visit
limit; two configured document keys for the same canonical URI are a
definition error. Cycle and limit errors name the canonical chain.

`resolve_uri()`, `resolve_system()`, and `resolve_public()` return candidate
locations. The corresponding `locate_*()` methods also return the ordered
`ResolutionStep` evidence for the winning path. Each step identifies the
entry kind, its containing catalog, the matched key, and the resolved
target. Steps display file URIs and absolute paths as `file:<local>`;
the returned location and catalog URI chain retain their operational
values. The resolver reads only supplied catalog documents; the application
uses `CatalogResourcePolicy` for verified reads and authorization, including
cache hits. Mapping an identifier does not fetch or authorize its target.

This mapping does not parse or validate DTDs or implement DTD Compatibility.
The XML parser's handling of `DOCTYPE` declarations and external entities is
unchanged; catalog mappings do not grant permission to load them.

The resolver deliberately fails closed when a delegate or `nextCatalog`
document is missing or unreadable. It raises `CatalogDefinitionError` naming
the catalog URI. This deviation from OASIS 1.1 section 8 keeps a broken chain
from silently falling back to the original reference.

## Keep local manifests safe

A local resource `path` may be absolute; an absolute path is used as-is. A
relative `path` resolves against the manifest source directory, must remain
inside it, and may not contain a parent (`..`) segment or NUL. Archive entries
must be canonical relative POSIX names, so absolute paths, backslashes, NUL,
and empty, dot, or parent segments are rejected. An installed manifest requires
a package anchor and a nonblank package-relative path, and rejects a leading
`/`, backslashes, NUL, and parent (`..`) segments. Duplicate archive names and
encrypted archive members are also rejected. Installed code that supplies a
source is trusted machine code; the manifests it offers remain declarative.

## Consume declarative schema sources

`Catalog.schema_source(ref, *, cache_root=None, remote_policy=None,
resource_policy=None)` returns an immutable `SchemaSource` for one schema record
without fetching, importing a supplier, or compiling. `source.fetch()`
explicitly acquires the declared resource closure into the verified store.
`source.compile()` compiles the declared grammar offline using the record's
binding, engine settings, resolver, and extension policy;
`compile(allow_network=True)` is the explicit fetch-first convenience. Compile
accepts `engine_settings` to override the record's native settings for that
compilation and `relaxng_limits` to bound RELAX NG compilation and later instance
parses. Compilation is grammar-only by default, while `extensions="declared"`
opts into the catalog's declared extension selection and
`extension_policy="off"` forces grammar-only compilation without importing a
supplier. Successful compilations are cached per process unless `fresh=True` is
passed; caller-supplied extension builders bypass the shared cache.

A host surface can pass an authorized `resource_policy` instead of selecting a
cache root or narrowing the remote policy. That policy's verified store and
underlying `RemoteResourcePolicy` own reads and authorization, declared
acquisition origins are still checked when present, cached grant resources
without acquisition declarations can still compile, and shared process caching
is bypassed. CLI validation and operations build this host policy from the
configured response, source, and member budgets plus the union of explicit
cross-origin grants, declared acquisition origins, and closure origins. MCP
validation and operation execution pass their capture/grant policy so catalog
cache grants authorize remote schema bytes.

The same declarative source drives CLI validation and operation commands and
MCP validation and operation execution, so binding, extension, cache, and
offline policy stay consistent across surfaces. Native JSON Schema validation
remains on the verified catalog resource policy instead of `SchemaSource`,
because `SchemaSource.compile` compiles XSD and RELAX NG XML or compact
grammars. The separate `pyxsd-catalog` distribution supplies records through
the `pyxsd-catalog` source entry point; external distributions use the
`pyxsd.catalog` entry-point seam.

## Type aliases

The following describe native TOML action values, not additional runtime entry
points:

```{eval-rst}
.. py:type:: pyxsd.catalog.ActionValue

   One immutable action value: a native TOML scalar, list, or table, or an
   ordered tuple of :class:`~pyxsd.catalog.ActionSpec` values for a group
   action's ``actions`` field.

.. py:type:: pyxsd.catalog.NativeScalar

   A native TOML scalar: string, integer, float, boolean, or date/time value.

.. py:type:: pyxsd.catalog.NativeValue

   A recursive native TOML value made of scalars, lists, and string-keyed
   tables.
```

## Resolve a record

```python
from pyxsd.catalog import Catalog, CatalogSettings, FetchMode, FileCatalogSource

catalog = Catalog.load(
    [FileCatalogSource("catalog.toml")],
    settings=CatalogSettings(fetch_mode=FetchMode.OFFLINE),
)
record = catalog.get("catalog:example/schema/invoice@1")
```

## Failure matrix

| Situation | What the caller gets |
| --- | --- |
| A manifest names an unknown ordinary key | `CatalogDefinitionError` with the exact RFC 6901 pointer. |
| Two sources define one canonical ID | `CatalogConflict` naming both source identities. |
| An installed source declares an override, or two local sources override one ID | `CatalogConflict`. |
| An offline read misses the cache | `ResourceUnavailable` whose remediation names `Catalog.fetch`. |
| Cached bytes no longer match their pin | `ResourceVerificationError`; the object is not refreshed implicitly. |
| An archive has a duplicate, traversal, or encrypted member | `ResourceVerificationError` or `CatalogDefinitionError` before member use. |
| A resource exceeds a byte, entry, expansion, or time budget | `ResourceVerificationError` under the configured `ResourceLimits`. |
| A lock's manifest, alias, record, overlay, or resource identity changed | `CatalogLockError` with a JSON Pointer; no fallback. |
| A delegate or `nextCatalog` document is missing, unreadable, or malformed | `CatalogDefinitionError` naming the URI for retrieval and catalog definition failures; XML policy denials propagate. |
| A catalog walk encounters a cycle or exceeds a traversal limit | `CatalogDefinitionError` naming the canonical chain. |
| Two configured document keys identify the same catalog | `CatalogDefinitionError` naming the canonical URI and the conflicting keys. |

## References

- {doc}`providers`: provider records, lazy probes, and remediation.
- {doc}`pipelines`: plans that consume resolved records and resources.
- {doc}`xml-security`: parser and resource policy limits for untrusted input.
- {doc}`supported`: supported schema languages and format boundaries.
- {doc}`pyxsd.catalog API <autoapi/pyxsd/catalog/index>`: every supported
  import and its reference.
