"""Explicit hint-mode composition into immutable association programs.

:class:`AssociationCompiler` is the only operation that turns a
discovery report into a program.  It applies the hint-mode matrix:
``OFF`` discards every program addition, ``INSPECT`` reports schema
associations only (``validations`` stays empty; they remain in the
report) with disabled stylesheet candidates, and
``ADDITIVE``/``DOCUMENT`` resolve selected associations through policy
and append them as ordered validations.  ``DOCUMENT`` with a supplied
profile behaves exactly like
``ADDITIVE`` and never replaces that profile; the profile reference and
its actions are frozen by identity in every mode.

Enabled resolution is delegated to
:class:`~pyxsd.associations.resolution.AssociationResolver` inside its
non-root ``schema-hint`` scope, with the document's XDM
``base_uri``/``document_uri`` passed explicitly so relative hrefs never
depend on the report-source fallback.  The enabled resolver (and any
composed catalog policy) is constructed lazily on the first
``ADDITIVE``/``DOCUMENT`` compilation: ``OFF`` and ``INSPECT`` perform
zero catalog, resolver, policy, transport, or content reads.  A
selected unsupported or ambiguous validation in an enabled mode raises
:class:`~pyxsd.associations.errors.AssociationResolutionError` with the
partial report; unsupported stylesheets remain disabled candidates.
Association compilation never executes a stylesheet, compiles a schema,
or writes output.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from pyxsd.associations.discovery import discover
from pyxsd.associations.errors import AssociationError
from pyxsd.associations.model import (
    AssociationLimits,
    AssociationProgram,
    AssociationSettings,
    AssociationValidation,
    HintMode,
    StylesheetCandidate,
)
from pyxsd.associations.resolution import (
    AssociationResolutionProvenance,
    AssociationResolver,
    ResolvedCatalogAssociation,
    ResolvedStylesheetAssociation,
    ResolvedValidation,
)
from pyxsd.catalog.errors import CatalogDefinitionError
from pyxsd.catalog.overlays import ResolvedProfile
from pyxsd.pipeline.documents import PipelineDocument
from pyxsd.resource_policy import ResourcePolicy
from pyxsd.xdm.nodes import XdmDocument, XdmNode

if TYPE_CHECKING:
    from pyxsd.catalog import Catalog, VerifiedResourceStore
    from pyxsd.catalog.oasis import XmlCatalogResolver
    from pyxsd.catalog.records import ActionSpec

__all__ = ["AssociationCompiler"]

#: The shared immutable default settings (``INSPECT`` mode).
_DEFAULT_SETTINGS = AssociationSettings()


def _document_and_base(
    document: PipelineDocument | XdmNode,
) -> tuple[XdmDocument, str | None]:
    """The XDM document for *document* and its base URI, if any.

    The base is the document node's ``base_uri`` when present, else its
    ``document_uri``.  Callers that know the document's real base should
    always let resolution see it explicitly; ``report.source`` is only a
    fallback identity inside the resolver.
    """
    if isinstance(document, PipelineDocument):
        tree = document.tree
        xdm_document = tree if isinstance(tree, XdmDocument) else tree.document
    elif isinstance(document, XdmNode):
        xdm_document = document.document
    else:
        raise TypeError("document must be a PipelineDocument, XdmDocument, or XdmNode")
    base_uri = (
        xdm_document.base_uri if xdm_document.base_uri is not None else xdm_document.document_uri
    )
    return xdm_document, base_uri


def _profile_action_ids(profile: ResolvedProfile) -> set[str]:
    """Every action ID in *profile*, including IDs nested in groups."""
    ids: set[str] = set()
    pending = list(profile.actions)
    while pending:
        action = pending.pop()
        ids.add(action.id)
        if action.kind == "group":
            pending.extend(cast("tuple[ActionSpec, ...]", action.values["actions"]))
    return ids


def _to_validation(resolved: ResolvedValidation) -> AssociationValidation:
    """Map one resolved validation to its program shape, unchanged."""
    return AssociationValidation(
        id=resolved.id,
        language=resolved.language,
        href=resolved.href,
        resolved_uri=resolved.resolved_uri,
        namespace=resolved.namespace,
        phase=resolved.phase,
        options=dict(resolved.options),
        provenance=resolved.provenance,
    )


def _to_candidate(resolved: ResolvedStylesheetAssociation) -> StylesheetCandidate:
    """Map one resolved stylesheet candidate to its program shape, unchanged."""
    return StylesheetCandidate(
        id=resolved.id,
        association=resolved.association,
        resolved_uri=resolved.resolved_uri,
        enabled=resolved.enabled,
        supported=resolved.supported,
        content_sha256=resolved.content_sha256,
        unsupported_reason=resolved.unsupported_reason,
        provenance=resolved.provenance,
    )


class AssociationCompiler:
    """Compile document associations under an explicit hint mode.

    The constructor keeps the D3 pieces separate, exactly like
    :class:`~pyxsd.associations.resolution.AssociationResolver`: a
    ``catalog`` and a ``verified_store`` each require the caller's
    explicit underlying ``resource_policy`` and are rejected without one
    before anything is read.  Composition of the catalog policy is
    delegated to the resolver (including reuse of a pre-composed
    policy for the same catalog and store) and happens lazily on the
    first enabled compilation, so ``OFF``/``INSPECT`` never construct
    or read through the configured catalog, policy, resolver, or
    transport.  ``verified_store`` is the resolver's ``resource_store``.

    One compiler is sequential, like the underlying catalog and schema
    contracts: concurrent work uses separate compiler objects.

    :raises CatalogDefinitionError: A catalog or verified store is
        supplied without an explicit underlying ``resource_policy``.
    """

    def __init__(
        self,
        *,
        catalog: Catalog | None = None,
        verified_store: VerifiedResourceStore | None = None,
        resource_policy: ResourcePolicy | None = None,
        uri_resolver: XmlCatalogResolver | None = None,
    ) -> None:
        if catalog is not None and resource_policy is None:
            raise CatalogDefinitionError(
                "catalog compilation requires an explicit resource_policy",
                path=("resource_policy",),
            )
        if verified_store is not None and resource_policy is None:
            raise CatalogDefinitionError(
                "store compilation requires an explicit resource_policy",
                path=("resource_policy",),
            )
        self._catalog = catalog
        self._verified_store = verified_store
        self._resource_policy = resource_policy
        self._uri_resolver = uri_resolver
        self._resolver: AssociationResolver | None = None

    def _enabled_resolver(self) -> AssociationResolver:
        """The lazily composed enabled resolver, built exactly once."""
        if self._resolver is None:
            self._resolver = AssociationResolver(
                resource_policy=self._resource_policy,
                catalog=self._catalog,
                resource_store=self._verified_store,
                uri_resolver=self._uri_resolver,
            )
        return self._resolver

    def compile(
        self,
        document: PipelineDocument | XdmNode,
        *,
        profile: ResolvedProfile | None = None,
        settings: AssociationSettings = _DEFAULT_SETTINGS,
    ) -> AssociationProgram:
        """Compile *document*'s associations into an immutable program.

        ``settings.group`` and ``settings.limits`` feed discovery.
        ``OFF`` returns the unchanged profile with no validations,
        stylesheets, or catalogs.  ``INSPECT`` returns no validations
        (schema associations stay in the report) and disabled
        candidates with zero reads.  ``ADDITIVE`` and
        ``DOCUMENT`` resolve selected associations through policy;
        ``allow_document_catalogs`` is honored only in those modes.
        ``DOCUMENT`` with *profile* behaves exactly like ``ADDITIVE``.
        A supplied profile is frozen by identity and never replaced;
        an ``association-NNNN`` ID colliding with any profile action ID
        (including nested group actions) raises
        :class:`~pyxsd.associations.errors.AssociationError` instead of
        silently overwriting anything.

        :raises TypeError: *document*, *profile*, or a settings field
            has the wrong type.
        :raises AssociationResolutionError: A selected enabled
            validation is denied, unsupported, or ambiguous.  The error
            carries the report, the partial result, and remediation.
        """
        if not isinstance(settings, AssociationSettings):
            raise TypeError("settings must be an AssociationSettings")
        if not isinstance(settings.hints, HintMode):
            raise TypeError("settings.hints must be a HintMode")
        if settings.group is not None and not isinstance(settings.group, str):
            raise TypeError("settings.group must be a string or None")
        if type(settings.allow_document_catalogs) is not bool:
            raise TypeError("settings.allow_document_catalogs must be a bool")
        if not isinstance(settings.limits, AssociationLimits):
            raise TypeError("settings.limits must be an AssociationLimits")
        if profile is not None and not isinstance(profile, ResolvedProfile):
            raise TypeError("profile must be a ResolvedProfile or None")
        _, base_uri = _document_and_base(document)
        report = discover(document, group=settings.group, limits=settings.limits)

        if settings.hints is HintMode.OFF:
            validations: tuple[AssociationValidation, ...] = ()
            stylesheets: tuple[StylesheetCandidate, ...] = ()
            catalogs: tuple[ResolvedCatalogAssociation, ...] = ()
            provenance = AssociationResolutionProvenance(enabled=False)
        elif settings.hints is HintMode.INSPECT:
            # A policy-free resolver: the unresolved path reads nothing
            # from the configured catalog, policy, resolver, or transport,
            # and yields no validations (reported only, in the report).
            resolved = AssociationResolver().resolve_unresolved(report, base_uri=base_uri)
            validations = ()
            stylesheets = tuple(_to_candidate(s) for s in resolved.stylesheets)
            catalogs = resolved.catalogs
            provenance = resolved.provenance
        else:
            resolved = self._enabled_resolver().resolve_enabled(
                report,
                allow_document_catalogs=settings.allow_document_catalogs,
                base_uri=base_uri,
            )
            validations = tuple(_to_validation(v) for v in resolved.validations)
            stylesheets = tuple(_to_candidate(s) for s in resolved.stylesheets)
            catalogs = resolved.catalogs
            provenance = resolved.provenance

        if profile is not None:
            profile_ids = _profile_action_ids(profile)
            for action_id in (
                *(validation.id for validation in validations),
                *(candidate.id for candidate in stylesheets),
            ):
                if action_id in profile_ids:
                    raise AssociationError(
                        f"association action ID {action_id!r} collides with a profile "
                        "action ID; rename the profile action or remove the association"
                    )
        return AssociationProgram(
            profile=profile,
            validations=validations,
            stylesheets=stylesheets,
            catalogs=catalogs,
            report=report,
            provenance=provenance,
        )
