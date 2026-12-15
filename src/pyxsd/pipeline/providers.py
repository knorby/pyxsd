"""Execute trusted provider adapters through the D2 transform contract."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, ClassVar, Protocol, runtime_checkable

from pyxsd.pipeline.errors import CapabilityUnavailable, Remediation
from pyxsd.providers.base import ProviderAdapter
from pyxsd.xdm.nodes import XdmNode

if TYPE_CHECKING:
    from pyxsd.associations.model import StylesheetCandidate
    from pyxsd.catalog.records import TransformRecord
    from pyxsd.catalog.resources import ResolvedResource
    from pyxsd.pipeline.adapters import AdapterContext, TransformAdapter, TransformInput
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.resources import ResourceBag
    from pyxsd.pipeline.values import FormatRef
    from pyxsd.providers.base import ProviderContext, ProviderProbe
    from pyxsd.providers.registry import ProviderRegistry
    from pyxsd.resource_policy import ResourceData, ResourcePolicy, ResourcePurpose

__all__ = [
    "ExecutableProviderAdapter",
    "PolicyResourceFetcher",
    "ProviderExecutionContext",
    "ProviderTransform",
]


@runtime_checkable
class PolicyResourceFetcher(Protocol):
    """The read-only portion of a resource policy used by provider fetchers."""

    def read(self, source: str, *, base: str | None, purpose: ResourcePurpose) -> ResourceData:
        """Authorize and read bytes, returning their canonical resource identity."""
        ...


@dataclass(frozen=True, slots=True)
class ProviderExecutionContext:
    """Explicit source identity, policy, configuration, and evidence for one provider call.

    The context copies its budgets and override mappings. ``collect_probe``
    can record an execution-time probe, including observed version diagnostics.
    ``stylesheet`` is an explicitly selected D5 candidate, and ``output_format``
    is the caller's resolved runtime target. Neither is inferred from paths or
    from the provider's observed version. ``transport`` is set for a formula
    step and is the mode the adapter must use for that invocation.
    """

    resource_policy: ResourcePolicy | None = None
    budgets: Mapping[str, int] = field(default_factory=dict)
    source_id: str | None = None
    base_uri: str | None = None
    resource_bag: ResourceBag | None = None
    paths: Mapping[str, str] = field(default_factory=dict)
    environment: Mapping[str, str] = field(default_factory=dict)
    collect_probe: Callable[[ProviderProbe], None] | None = None
    output_format: FormatRef | None = None
    stylesheet: StylesheetCandidate | None = None
    transport: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "budgets", MappingProxyType(dict(self.budgets)))
        object.__setattr__(self, "paths", MappingProxyType(dict(self.paths)))
        object.__setattr__(self, "environment", MappingProxyType(dict(self.environment)))


@runtime_checkable
class ExecutableProviderAdapter(ProviderAdapter, Protocol):
    """A probeable provider that constructs a typed transform adapter.

    A provider can additionally implement
    ``supports_transport(transport, policy) -> bool``. Return ``True`` only
    when the mode is available and can enforce the supplied resource policy.
    The check must not start a conversion. A provider whose transport
    availability depends on its configured probe context may accept that
    context as an optional third argument,
    ``supports_transport(transport, policy, context)``; callers pass the
    snapshot's :class:`~pyxsd.providers.base.ProviderContext` only to
    providers that accept it. Without that method, the adapter can run
    through D6 directly but has no eligible formula modes. A formula
    invocation passes the selected mode in ``context.transport``. The
    adapter must honor it without falling back to another mode.
    """

    def transform(
        self,
        record: TransformRecord,
        *,
        resources: Mapping[str, ResolvedResource],
        context: ProviderExecutionContext,
    ) -> TransformAdapter:
        """Construct an adapter from authorized resources and explicit run configuration."""
        ...


def _supports_transport(
    adapter: ExecutableProviderAdapter | None,
    transport: str,
    policy: ResourcePolicy | None,
    context: ProviderContext | None = None,
) -> bool:
    """Ask *adapter* about *transport*, passing *context* only when accepted."""
    supports = getattr(adapter, "supports_transport", None)
    if not callable(supports):
        return False
    parameters: Mapping[str, inspect.Parameter]
    try:
        parameters = inspect.signature(supports).parameters
    except (TypeError, ValueError):
        parameters = {}
    positional = sum(
        parameter.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        for parameter in parameters.values()
    )
    accepts_context = (
        "context" in parameters
        or positional >= 3
        or any(
            parameter.kind is inspect.Parameter.VAR_POSITIONAL for parameter in parameters.values()
        )
    )
    if accepts_context:
        return supports(transport, policy, context) is True
    return supports(transport, policy) is True


_ProviderSnapshot = tuple["ProviderProbe", "ProviderContext", ExecutableProviderAdapter]
_TransportSnapshot = tuple[
    "ProviderProbe", "ProviderContext | None", "ExecutableProviderAdapter | None"
]


def _transport_failures(
    snapshots: Iterable[_TransportSnapshot],
    transport: str,
    policy: ResourcePolicy | None,
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    """Return unsupported provider IDs and capability-check errors for *transport*."""
    unsupported: list[str] = []
    errors: list[tuple[str, str]] = []
    for probe, context, adapter in snapshots:
        try:
            supported = _supports_transport(adapter, transport, policy, context)
        except Exception as error:
            errors.append((str(probe.provider_id), str(error)))
            supported = False
        if not supported:
            unsupported.append(str(probe.provider_id))
    return tuple(dict.fromkeys(unsupported)), tuple(dict.fromkeys(errors))


@dataclass(frozen=True, slots=True)
class ProviderTransform:
    """Run a catalog transform through the registry's current provider configuration.

    ``resources`` is copied at construction. The run's policy and budgets take
    precedence over configured defaults, and document identity comes from the
    input's provenance. Registry paths and environment override defaults.
    ``config_digest`` is ``None``: caller policies and provider code are not
    catalog lock inputs. Unexpected provider errors propagate to the executor.

    :raises CapabilityUnavailable: The current probe lacks the logical capability.
    :raises ProviderRegistryError: The installed adapter is probe-only.
    """

    registry: ProviderRegistry
    record: TransformRecord
    resources: Mapping[str, ResolvedResource] = field(default_factory=dict, kw_only=True)
    execution_context: ProviderExecutionContext = field(
        default_factory=ProviderExecutionContext, kw_only=True
    )
    _snapshot: _ProviderSnapshot | None = field(default=None, kw_only=True, repr=False)
    config_digest: ClassVar[None] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "resources", MappingProxyType(dict(self.resources)))

    @property
    def adapter_id(self) -> str:
        """The canonical ID of the transform record."""
        return str(self.record.id)

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        """Recheck capability and derive a document using the selected provider."""
        capability = self.record.capability
        if self._snapshot is None:
            probe, configuration, adapter = self.registry._execution_snapshot(
                self.record.provider, capability
            )
        else:
            probe, configuration, adapter = self._snapshot
        if adapter is None:
            remediation = probe.remediation
            if remediation is None:
                remediation = Remediation(
                    f"Provider {probe.provider_id} does not provide {capability!r}; "
                    "select a provider that supports this capability.",
                    adapter_id=str(probe.provider_id),
                    capabilities=(capability,),
                )
            if type(remediation) is not Remediation:
                remediation = Remediation(
                    remediation.summary,
                    adapter_id=remediation.adapter_id,
                    capabilities=remediation.capabilities,
                    configuration_keys=remediation.configuration_keys,
                    documentation_links=remediation.documentation_links,
                    alternatives=remediation.alternatives,
                )
            raise CapabilityUnavailable(
                "capability-unavailable",
                remediation.summary,
                capabilities=(capability,),
                adapter_id=str(probe.provider_id),
                remediation=remediation,
            )
        defaults = self.execution_context
        if defaults.collect_probe is not None:
            defaults.collect_probe(probe)
        source = input.document.provenance.source
        base_uri = source.base_uri
        items = input.document.xdm
        if base_uri is None and len(items) == 1 and isinstance(items[0], XdmNode):
            node = items[0]
            base_uri = node.base_uri or node.owner_document_uri
        bag = input.document.resources
        execution = replace(
            defaults,
            resource_policy=(
                defaults.resource_policy
                if context.resource_policy is None
                else context.resource_policy
            ),
            budgets={**defaults.budgets, **context.budgets},
            source_id=source.source_id,
            base_uri=base_uri or defaults.base_uri,
            resource_bag=defaults.resource_bag if bag is None else bag,
            paths={**defaults.paths, **configuration.paths},
            environment={**defaults.environment, **configuration.environment},
        )
        transform = adapter.transform(self.record, resources=self.resources, context=execution)
        return transform.transform(input, context)
