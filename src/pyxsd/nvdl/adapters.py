"""Candidate schema adapter protocol and registry.

A candidate adapter compiles one loaded schema input for one detected
language, optionally rewrites it for attribute-section validation, and
validates temporary candidates against the compiled entry.  This module
defines only the protocol and the registry that resolves adapters by
language; it imports no schema engine.  Concrete XSD, RELAX NG,
Schematron, predefined-schema, and nested-NVDL adapters register here in
later stages.

The registry validates adapters structurally at registration: a non-empty
string ``adapter_id``, a non-empty set of non-empty language identifiers,
and callable ``compile``, ``rewrite_attributes``, and ``validate``
methods.  Duplicate adapter identifiers and duplicate language claims
raise :exc:`ValueError`.  Looking up a language with no registered
adapter raises
:class:`~pyxsd.pipeline.errors.CapabilityUnavailable` with remediation
naming the registered alternatives.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from pyxsd.pipeline.errors import CapabilityUnavailable, Remediation

if TYPE_CHECKING:
    from pyxsd.nvdl.schemas import (
        CandidateContext,
        CompiledCandidateSchema,
        SchemaContext,
        SchemaInput,
    )
    from pyxsd.pipeline import ValidationOutcome

__all__ = [
    "CandidateAdapterRegistry",
    "CandidateSchemaAdapter",
]


@runtime_checkable
class CandidateSchemaAdapter(Protocol):
    """Compile and validate candidate schemas for a set of languages.

    ``adapter_id`` is the adapter's stable configuration identity kind and
    ``languages`` is the immutable set of detected language identifiers it
    accepts.  :meth:`compile` receives the loaded schema and its context
    (including the offered options) and returns the compiled entry with
    the effective option values it actually applied.  The default
    :meth:`rewrite_attributes` behavior returns the schema unchanged, as
    clause 8.7.3 requires when no language-specific mechanism exists.
    :meth:`validate` assesses one candidate through the selected compiled
    entry carried by the candidate context.
    """

    adapter_id: str
    languages: frozenset[str]

    def compile(self, schema: SchemaInput, context: SchemaContext) -> CompiledCandidateSchema:
        """Compile *schema* under *context* and return the compiled entry."""
        ...

    def rewrite_attributes(self, schema: SchemaInput) -> SchemaInput:
        """Return *schema* rewritten for attribute candidates, or unchanged."""
        ...

    def validate(self, candidate: Any, context: CandidateContext) -> ValidationOutcome:
        """Validate *candidate* against the entry selected by *context*."""
        ...


def _check_adapter(adapter: CandidateSchemaAdapter) -> tuple[str, frozenset[str]]:
    """Validate one adapter's identity, languages, and protocol methods."""
    adapter_id = getattr(adapter, "adapter_id", None)
    if not isinstance(adapter_id, str):
        raise TypeError("adapter_id must be a non-empty string")
    if not adapter_id:
        raise ValueError("adapter_id must not be empty")
    languages = getattr(adapter, "languages", None)
    if isinstance(languages, str) or not isinstance(languages, Iterable):
        raise TypeError("languages must be an iterable of non-empty strings")
    checked = frozenset(languages)
    if not checked:
        raise ValueError("languages must not be empty")
    for language in checked:
        if not isinstance(language, str):
            raise TypeError("languages must contain only strings")
        if not language:
            raise ValueError("languages must not contain empty identifiers")
    for method in ("compile", "rewrite_attributes", "validate"):
        if not callable(getattr(adapter, method, None)):
            raise TypeError(f"adapter must provide a callable {method}() method")
    return adapter_id, checked


class CandidateAdapterRegistry:
    """The language-to-adapter mapping offered to the schema loader.

    Registration is explicit and deterministic: adapters are validated on
    entry, duplicate identifiers or language claims are rejected, and
    :attr:`adapters` reports registrations sorted by adapter identifier.
    The registry holds no engine state and performs no imports beyond the
    D2 error types.
    """

    def __init__(self, adapters: Iterable[CandidateSchemaAdapter] = ()) -> None:
        self._by_id: dict[str, CandidateSchemaAdapter] = {}
        self._by_language: dict[str, CandidateSchemaAdapter] = {}
        for adapter in adapters:
            self.register(adapter)

    def register(self, adapter: CandidateSchemaAdapter) -> None:
        """Register *adapter* after validating its protocol surface.

        :raises TypeError: The adapter lacks a string ``adapter_id``,
            iterable string ``languages``, or a callable protocol method.
        :raises ValueError: The identifier or a language is empty, or the
            identifier or language is already registered.
        """
        adapter_id, languages = _check_adapter(adapter)
        if adapter_id in self._by_id:
            raise ValueError(f"adapter_id {adapter_id!r} is already registered")
        for language in languages:
            if language in self._by_language:
                raise ValueError(f"language {language!r} is already registered")
        self._by_id[adapter_id] = adapter
        for language in languages:
            self._by_language[language] = adapter

    def get(self, language: str) -> CandidateSchemaAdapter | None:
        """Return the adapter claiming *language*, or ``None``."""
        return self._by_language.get(language)

    def require(self, language: str) -> CandidateSchemaAdapter:
        """Return the adapter for *language* or raise with remediation.

        :raises CapabilityUnavailable: No registered adapter claims the
            language; the remediation lists the registered adapter IDs as
            alternatives.
        """
        adapter = self.get(language)
        if adapter is None:
            summary = f"no candidate adapter is registered for schema language {language!r}"
            raise CapabilityUnavailable(
                "nvdl-unknown-schema-language",
                summary,
                capabilities=(language,),
                remediation=Remediation(
                    summary,
                    capabilities=(language,),
                    alternatives=tuple(sorted(self._by_id)),
                ),
            )
        return adapter

    @property
    def adapters(self) -> tuple[CandidateSchemaAdapter, ...]:
        """The registered adapters sorted by adapter identifier."""
        return tuple(self._by_id[key] for key in sorted(self._by_id))

    @property
    def languages(self) -> frozenset[str]:
        """Every language identifier claimed by a registered adapter."""
        return frozenset(self._by_language)

    def __iter__(self) -> Iterator[CandidateSchemaAdapter]:
        return iter(self.adapters)

    def __len__(self) -> int:
        return len(self._by_id)
