"""The built-in, policy-bound XSLT provider for document-to-document transforms."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from hashlib import sha256
from typing import TYPE_CHECKING, ClassVar

from pyxsd.associations.errors import AssociationResolutionError
from pyxsd.catalog.errors import ResourceVerificationError
from pyxsd.catalog.policy import CatalogResourcePolicy
from pyxsd.pipeline.errors import AdapterExecutionError, CapabilityUnavailable, Remediation
from pyxsd.providers.base import ProviderProbe
from pyxsd.resource_policy import ResourceData, ResourcePolicyError, policy_compilation

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

    from pyxsd.associations.model import StylesheetCandidate
    from pyxsd.catalog.records import TransformRecord
    from pyxsd.catalog.resources import ResolvedResource
    from pyxsd.namespaces import NamespaceContext
    from pyxsd.pipeline.adapters import AdapterContext, TransformAdapter, TransformInput
    from pyxsd.pipeline.documents import PipelineDocument
    from pyxsd.pipeline.providers import ProviderExecutionContext
    from pyxsd.pipeline.values import FormatRef
    from pyxsd.providers.base import ProviderContext
    from pyxsd.resource_policy import ResourcePolicy, ResourcePurpose
    from pyxsd.xslt import CompiledStylesheet, ExecutionLimits

__all__ = ["XsltProvider"]

_CAPABILITY = "transform.xslt"


@dataclass(frozen=True, slots=True)
class _StylesheetInput:
    data: ResourceData

    @property
    def name(self) -> str:
        return self.data.source_id


@dataclass(frozen=True, slots=True)
class _StylesheetPolicy:
    policy: ResourcePolicy

    def read(
        self, source: str | _StylesheetInput, *, base: str | None, purpose: ResourcePurpose
    ) -> ResourceData:
        # The principal module has already been verified. A private input value
        # supplies those exact bytes without exempting any dependency reads.
        data = (
            source.data
            if isinstance(source, _StylesheetInput)
            else self.policy.read(source, base=base, purpose=purpose)
        )
        if purpose == "schema":
            # The XSLT compiler builds its own location-aware XDM. Apply the
            # caller's XML admission rules before handing the bytes to it.
            from pyxsd.namespaces import NamespaceContext

            self.parse(data, NamespaceContext())
        return data

    def parse(self, data: ResourceData, context: NamespaceContext) -> Element:
        return self.policy.parse(data, context)


class _NoOutputDestinations:
    def authorize(self, uri: str, *, principal: bool) -> None:
        raise ResourcePolicyError(
            f"XSLT output destinations, including secondary results, are disabled: {uri!r}"
        )


def _candidate_data(
    candidate: StylesheetCandidate, policy: ResourcePolicy, *, base: str | None
) -> ResourceData:
    if candidate.association.href.startswith("#"):
        code = "embedded-stylesheet-unsupported"
        summary = "Select an external stylesheet; embedded stylesheet resolution is unavailable."
    elif not candidate.enabled:
        code = "stylesheet-disabled"
        summary = "Select an enabled stylesheet candidate."
    else:
        return _read_candidate(candidate, policy, base=base)
    raise CapabilityUnavailable(
        code,
        f"{candidate.id}: {candidate.unsupported_reason or summary}",
        capabilities=(_CAPABILITY,),
        remediation=Remediation(summary, capabilities=(_CAPABILITY,)),
    )


def _read_candidate(
    candidate: StylesheetCandidate, policy: ResourcePolicy, *, base: str | None
) -> ResourceData:
    uri = candidate.resolved_uri.partition("#")[0]
    evidence = candidate.provenance
    digest = candidate.content_sha256

    def changed() -> AssociationResolutionError:
        return AssociationResolutionError(
            "resource-changed",
            f"{candidate.id}: {uri!r} does not match the compiled stylesheet candidate",
            association=candidate.association,
            remediation=Remediation(
                "Restore authorized access to the original stylesheet or compile a new association program."
            ),
        )

    if evidence is None or evidence.final_uri != uri or digest is None:
        raise changed()
    if evidence.content_sha256 != digest:
        raise changed()
    target = uri
    if isinstance(policy, CatalogResourcePolicy) and evidence.record_id is not None:
        # A pinned record can carry the original locator of a redirected URI.
        # Reauthorize through that pin and require the same final URI below.
        target = evidence.record_id
    try:
        data = policy.read(target, base=base, purpose="schema-hint")
    except ResourceVerificationError as exc:
        raise changed() from exc
    if data.source_id != uri or sha256(data.content).hexdigest() != digest:
        raise changed()
    return data


@dataclass(frozen=True, slots=True)
class _XsltTransform:
    stylesheet: CompiledStylesheet
    output_format: FormatRef
    limits: ExecutionLimits
    adapter_id: ClassVar[str] = "pyxsd.xslt"
    config_digest: ClassVar[None] = None

    def transform(self, input: TransformInput, context: AdapterContext) -> PipelineDocument:
        result = self.stylesheet.transform(
            input.document.tree, delivery="document", limits=self.limits
        )
        if result.messages or result.warnings:
            raise AdapterExecutionError(
                "XSLT provider does not accept stylesheet messages or warnings",
                adapter_id=self.adapter_id,
                reason="conversion",
            )
        return input.document.replace_xdm(
            (result.principal_tree,), action_id=context.action_id, format=self.output_format
        )


class XsltProvider:
    """Compile a verified stylesheet and derive a principal XDM document.

    Supply the selected D5 candidate in the execution context or a verified
    catalog resource under ``resources["stylesheet"]``. The context must
    specify a resource policy and target format. Budget names matching
    :class:`~pyxsd.xslt.ExecutionLimits` are forwarded to the invocation.
    Stylesheet messages, warnings, and secondary output are refused. The
    provider does not register Python extensions or automatically write files.
    """

    def probe(self, context: ProviderContext) -> ProviderProbe:
        """Advertise the built-in capability without importing the engine."""
        return ProviderProbe(
            context.provider_id, True, frozenset({_CAPABILITY}), "pyxsd XSLT", None, {}, None
        )

    def transform(
        self,
        record: TransformRecord,
        *,
        resources: Mapping[str, ResolvedResource],
        context: ProviderExecutionContext,
    ) -> TransformAdapter:
        """Compile an authorized stylesheet, checking D5 evidence before parsing it.

        :raises ResourcePolicyError: An explicit policy is missing or denies a resource.
        :raises ValueError: The target format or verified stylesheet is missing.
        :raises CapabilityUnavailable: The selected candidate is disabled or embedded.
        :raises AssociationResolutionError: The association resource has changed.
        """
        policy = context.resource_policy
        if policy is None:
            raise ResourcePolicyError("the XSLT provider requires an explicit resource policy")
        output_format = context.output_format
        if output_format is None:
            raise ValueError("the XSLT provider requires an output format")

        with policy_compilation(policy, root_read=False):
            if context.stylesheet is not None:
                data = _candidate_data(context.stylesheet, policy, base=context.base_uri)
            else:
                stylesheet = resources.get("stylesheet")
                if stylesheet is None:
                    raise ValueError("the XSLT provider requires a verified stylesheet resource")
                data = ResourceData(
                    stylesheet.final_url or stylesheet.source, stylesheet.read_bytes()
                )

            from pyxsd.xslt import ExecutionLimits, XsltProcessor

            limits = ExecutionLimits(
                **{
                    limit.name: context.budgets[limit.name]
                    for limit in fields(ExecutionLimits)
                    if limit.name in context.budgets
                }
            )
            processor_policy = _StylesheetPolicy(policy)
            compiled = XsltProcessor(
                resource_policy=processor_policy,
                remote_resource_policy=processor_policy,
                output_policy=_NoOutputDestinations(),
            ).compile(_StylesheetInput(data))
        return _XsltTransform(compiled, output_format, limits)
