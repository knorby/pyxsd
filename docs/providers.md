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
`ProviderProbe`. The adapter is a zero-argument factory result; the registry
calls the factory only when that provider is probed. Tests may register a local
factory with `register(record, factory)` to replace the entry-point factory for
that exact record ID.

Only the `pyxsd.providers` entry-point group is read. A provider entry point
loads to a callable factory, and the adapter reports capabilities for that one
provider. The registry does not import optional provider stacks at import time
or during discovery.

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

## Built-in provider capabilities

A catalog transform edge names a provider record and the one capability it
needs. These capabilities ship with pyxsd; other records declare their own
capability names, and those names are a record's contract, not a dependency
pin. A provider record never pins a provider release: observed names and
versions are diagnostics, and a lock never records them.

| Capability | Provider | Input to output | Execution boundary |
| --- | --- | --- | --- |
| `transform.xslt` | {py:class}`~pyxsd.pipeline.XsltProvider` | XML `xdm-document` to XML `xdm-document` | Python, CLI, and the clean MCP worker; a verified stylesheet resource is compiled under the caller's policy |
| `render.html.pdf` | {py:class}`~pyxsd.pipeline.WeasyPrintProvider` | XHTML `xdm-document` to `application/pdf` (`binary`) | Optional installed provider; trusted-local execution in MCP |

The XSLT provider advertises `transform.xslt` without importing the XSLT
engine. It executes no Python extensions, writes no files itself, and
refuses stylesheet messages, warnings, and secondary output rather than
dropping them silently. An enabled document stylesheet association maps to
this same capability as a route edge; a disabled or fragment-only candidate
stays blocked with remediation (see {doc}`pipelines`).

## WeasyPrint: XHTML to PDF through the policy fetcher

`WeasyPrintProvider` advertises `render.html.pdf` only when the optional
WeasyPrint distribution and its native libraries load; a failed probe
returns display-only remediation. Rendering serializes the XHTML input in
memory and returns one binary PDF document; no provider filename is used
and no file is overwritten. Renderer subresource URLs never use the
renderer's default fetching: the policy URL fetcher serves matching
resource-bag members first, then reads through the caller's resource
policy — local files only with an explicit policy, and remote reads only
for a pinned catalog resource record — under the configured fetch budgets.

On a macOS machine provisioned through Homebrew, the native libraries may
sit outside dyld's default search path. The operator provisions that
environment before launching, for example with
`DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib` in the launching
environment. pyxsd does not set that variable, never sets it on the
operator's behalf, and does not hardcode the path into shipped code; the
trusted MCP subprocess passes through an operator-set fallback variable so
the same provisioning reaches it.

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
  capabilities, including the built-in XSLT and WeasyPrint edges.
- {doc}`pyxsd.providers API <autoapi/pyxsd/providers/index>`: every supported
  import and its reference.
