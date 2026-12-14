(providers-and-capabilities)=

# Provider discovery and capability probes

```{eval-rst}
.. meta::
   :description: Use lazy provider probes to inspect declared and observed capabilities and read remediation when a provider is absent or broken.
```

## What provider probes enable

Provider discovery is lazy. Constructing a `ProviderRegistry` enumerates
nothing, and an adapter loads only when its provider is probed. A probe reports
the capabilities a provider declares and the capabilities it observes, and it
separates expected absence from a broken adapter. When a provider is
unavailable, the probe carries display-only remediation the caller can show
without guessing at installation steps.

Observed names and versions are diagnostics. The registry never installs a
distribution, never runs a package manager, and never executes manifest text or
a document transform. An adapter may run a bounded probe or version command to
observe a provider; when it does, it enforces the configured probe budget on
that process.

## Declare a provider record

A `ProviderRecord` names one provider entry point and the capabilities callers
may request:

```toml
[providers.render]
revision = "1"
kind = "python"
distribution = "example-renderer"
entry_point = "render"
capabilities = ["render-pdf"]
```

The record may also carry `requirements`, `remediation`, and `settings`.
Requirements are structured display and probe data such as a Python
distribution or an executable name; they never trigger an installation, and a
version constraint is legal only beside a concrete incompatibility note.

## Register an adapter

`ProviderAdapter` is a protocol with one method: `probe(context)` returns a
`ProviderProbe`. An {py:class}`~pyxsd.pipeline.ExecutableProviderAdapter`
also implements `transform()` for typed pipeline execution. The adapter is a
zero-argument factory result. Call `register(record, factory)` to supply an
explicit factory for that exact record ID.

The registry discovers factories in the installed `pyxsd.providers` entry-point
group. Discovery lists metadata without loading the adapters. In MCP, only the
enabled trusted-local worker can load external entry points; the clean worker
uses built-in XSLT. Declaring a capability alone cannot make a provider available.

## Probe and cache

`ProviderRegistry.probe` accepts a `ProviderRecord`, a canonical provider ID, or
a record string. It returns a `ProviderProbe` with `provider_id`, `available`,
`capabilities`, observed name and version, details, and optional `Remediation`.
A probe result is cached per provider and configuration token. Probes within one
registry are serialized, and the registry holds a non-reentrant lock for the
whole probe, so an adapter must not call `register()`, `configure()`, or
`invalidate()` on the same registry from inside a probe.

The registry measures the elapsed time of a normal probe return and cannot
interrupt a running probe; the adapter enforces the budget on any process it
starts. A malformed adapter, an invalid probe result, or an unexpected probe
exception raises `ProviderProbeError`, preserving the cause, and is not cached.

## Override paths and invalidate probes

`ProviderEntry` describes one installed entry point: its name, value,
distribution, and version. A `ProviderRegistry` accepts per-provider `paths=`
and `environment=` slices keyed by canonical provider ID, and
`configure(provider, paths=..., environment=...)` replaces a slice later. Both
forms drop that provider's cached probes. `invalidate(provider)` drops them
without changing configuration.

A path change for one provider invalidates only that provider's probes. The new
configuration produces a new token; other providers keep their cached results.
The registry owns copies of every slice and exposes them immutably through
`ProviderContext`.

## Distinguish absence from breakage

Expected absence such as a missing distribution, a missing executable, or an
unsupported declared capability returns an unavailable `ProviderProbe` with
`available` set to `False` and a `Remediation`. A malformed factory, a factory
that is not callable, a probe that breaks its contract, or an unexpected
exception raises `ProviderProbeError` instead.

A probe never installs a distribution, never runs a package manager to install
or remove one, and does not execute a document transform. Capability detection
is separate from execution: the catalog layer reports capabilities only.

## Run a bounded local process

Trusted adapters that must invoke an installed executable use
{py:func}`~pyxsd.providers.local.run_local` from `pyxsd.providers.local`
instead of starting processes themselves. The caller supplies a
{py:class}`~pyxsd.providers.local.LocalInvocation` naming one absolute
executable, its argument tuple, a scoped workspace directory, the exact
environment mapping the child receives, and an `enforcement` token naming
the confinement profile the caller has already applied. The environment is
never merged with the parent process environment, no shell is used, and
`run_local` records the enforcement token in its errors without itself
sandboxing the child.

Input reaches the child on stdin by default. In file mode the input is
staged as `<workspace>/<input_name>` with mode `0o644`, and the exact argv
token `"{input}"` is replaced with that absolute path.

A trusted adapter that holds a confinement profile for its host wraps its
invocation with {py:func}`~pyxsd.providers.local.confine_local` and a
{py:class}`~pyxsd.providers.local.ConfinementProfile` instead of launching
the tool directly. The profile carries the complete confinement argv
prefix (for example a `sandbox-exec` profile or a `bwrap` invocation), an
environment merged over the invocation's curated environment, the
display-only read, write, and denied roots, and whether the profile
permits network access. `confine_local` only constructs the wrapped
invocation; adapters supply the host-specific profile text themselves, and
`run_local` still never merges the parent environment or uses a shell.

Default profiles keep a residual global read allow: system libraries,
interpreters, and fonts must remain readable, so reads are broad and
writes, network, and operator-configured denied roots are the
restrictions that carry the confinement guarantee. Denied roots are
exceptions carved out of that global read, canonicalized (resolved)
before they reach the profile — they are not a read allowlist. Operators
who need stricter read confinement supply their own profile file instead
of relying on the default: list only the read subpaths the tool actually
needs, keep writes scoped to the workspace, and always include an
explicit network deny (a supplied profile with no explicit network deny,
or one that allows network directly or by default, is rejected). Where
the adapter substitutes workspace or denied-root placeholders into a
supplied profile, the values are canonicalized and escaped for the
profile's quoted strings; a plural denied-roots placeholder expands to
one complete deny clause per root, and using a singular placeholder
with several denied roots is rejected rather than denying only one.
{py:class}`~pyxsd.providers.local.ProcessLimits` bounds the elapsed time and
each output stream independently. A nonzero exit is returned as a
{py:class}`~pyxsd.providers.local.ProcessResult` with the captured streams;
spawn failures, limit excesses, timeouts, and cancellation raise subclasses
of {py:class}`~pyxsd.providers.local.LocalProcessError` only after the whole
process group has been killed, the child reaped, and every pipe closed.

## Built-in XSLT and external PDF rendering

A catalog transform edge names a provider record and the one capability it
needs. The capability name is part of the record's contract. Provider release
versions are diagnostics and are never recorded in a catalog lock.

| Capability | Provider | Input to output | Execution boundary |
| --- | --- | --- | --- |
| `transform.xslt` | {py:class}`~pyxsd.pipeline.XsltProvider` | XML `xdm-document` to XML `xdm-document` | Python, CLI, and the clean MCP worker; a verified stylesheet resource is compiled under the caller's policy |
| `render.xhtml.pdf` | WeasyPrint, the external provider selected by `pyxsd-catalog` | XHTML `xdm-document` to `application/pdf` (`binary`) | Installed in the execution environment; trusted-local execution in MCP |

The XSLT provider advertises `transform.xslt` without importing the XSLT
engine. It executes no Python extensions, writes no files itself, and
refuses stylesheet messages, warnings, and secondary output rather than
dropping them silently. An enabled document stylesheet association maps to
this same capability as a route edge; a disabled or fragment-only candidate
stays blocked with remediation (see {doc}`pipelines`).

### Provision the external PDF provider

The official `pyxsd-catalog` owns the planned XHTML-to-PDF formula and selects
WeasyPrint as its implementation. Provision WeasyPrint in the execution
environment through the catalog or an explicit provider environment. pyxsd
core ships no renderer adapter, dependency, or extra, and never installs a
provider. Operators supply native prerequisites using the provider's
installation documentation.

The provider resolves renderer subresources under the caller's resource policy.
Matching resource-bag members are used first; local file reads need an explicit
policy, and remote reads need a pinned catalog resource record. Denied, missing,
changed, or over-budget resources are operational failures.

Transport configuration travels in the provider context `paths` and
`environment` slices (keyed by provider record), never in catalog data.
In MCP, the trusted-local worker builds those slices from the server
process environment: only `PATH`, `PYXSD_RUNNER_PYTHON`,
`PYXSD_WEASYPRINT_CLI`, and `PYXSD_WEASYPRINT_SANDBOX_PROFILE` are
forwarded, and only into the trusted execution worker. Availability is
therefore assessed inside the executor: a CLI or interpreter visible in
the caller's terminal or project environment counts only when the server
environment explicitly configures it. The clean worker receives no such
configuration and never loads the external adapter.

Probe providers from the CLI with:

```sh
pyxsd providers list --catalog catalog.toml
pyxsd providers show catalog:example/provider/xslt@1 --catalog catalog.toml
```

## Failure matrix

| Situation | What the caller gets |
| --- | --- |
| The provider distribution is not installed | An unavailable `ProviderProbe` with remediation naming the distribution and entry point. |
| A configured executable is absent | An unavailable `ProviderProbe` with display-only remediation. |
| The adapter lacks a capability the record declares | An unavailable `ProviderProbe` whose remediation names the missing capabilities. |
| The adapter reports an undeclared capability | `ProviderProbeError`; declared capabilities are the contract. |
| The entry point is ambiguous or not a factory | `ProviderRegistryError` or `ProviderProbeError`. |
| The probe raises an unexpected exception | `ProviderProbeError` preserving the original cause; the result is not cached. |
| The probe exceeds its time budget | `ProviderProbeError` after the call returns; the adapter enforces the budget. |
| An adapter calls back into the probing registry | A deadlock risk by contract; use a separate registry. |

## Discover providers

```python
from pyxsd.catalog import CatalogSettings
from pyxsd.providers import ProviderRegistry

registry = ProviderRegistry(settings=CatalogSettings())
entries = registry.discover()
```

## References

- {doc}`catalog`: provider records, catalog sources, and locks.
- {doc}`pipelines`: typed routes and transforms that consume provider
  capabilities, including built-in XSLT and external PDF rendering.
- {doc}`pyxsd.providers API <autoapi/pyxsd/providers/index>`: every supported
  import and its reference.
