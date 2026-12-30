"""Import selected YAML text as an XDM document with its native YAML value."""

from __future__ import annotations

from dataclasses import dataclass, field

from pyxsd.namespaces import XSD_NS
from pyxsd.pipeline.adapters import AdapterContext, ImportOutcome
from pyxsd.pipeline.documents import Occurrence, PipelineDocument
from pyxsd.pipeline.errors import AdapterExecutionError
from pyxsd.pipeline.values import DocumentProvenance, FormatRef
from pyxsd.xdm import XdmAtomic, XdmItem
from pyxsd.xdm.nodes import NodeKind, XdmNode

__all__ = ["YamlImportAdapter"]

YAML_FORMAT = FormatRef("application/yaml", representation="xdm-sequence")

_STRING_ATOMICS = frozenset({f"{{{XSD_NS}}}string", f"{{{XSD_NS}}}untypedAtomic"})


@dataclass(frozen=True, slots=True, init=False)
class YamlImportAdapter:
    """Import a text node or string atomic occurrence as a native YAML document.

    The occurrence text is decoded by :func:`~pyxsd.schemaless.from_yaml`
    into an owned :class:`~pyxsd.schemaless.YamlDocument` and converted to its
    XDM sequence without implicit JSON or TOML conversion. The imported
    pipeline document uses the ``application/yaml`` format with the
    ``xdm-sequence`` representation and provenance whose direct parent is the
    occurrence origin. Optional ``extensions`` and ``extension_policy`` freeze
    a native selection attached only to the retained YAML document; its
    configuration digest changes with that selection.

    :raises TypeError: If the occurrence or context has the wrong type.
    :raises ~pyxsd.pipeline.errors.AdapterExecutionError: If the selected item
        is neither a text node nor an ``xs:string`` or ``xs:untypedAtomic``
        atomic.
    :raises ~pyxsd.schemaless.errors.YamlParseError: If the text is not one
        valid safe YAML document. This operational parse failure is not wrapped
        or converted into document invalidity.
    :raises ~pyxsd.pipeline.errors.CapabilityUnavailable: If PyYAML is missing.
    """

    adapter_id: str
    config_digest: str | None
    _extensions: object = field(default=None, repr=False, compare=False)

    def __init__(
        self,
        adapter_id: str = "import.yaml.document",
        config_digest: str | None = None,
        *,
        extensions: object = None,
        extension_policy: object = None,
    ) -> None:
        frozen = None
        choice = None
        if extensions is not None or extension_policy is not None:
            from pyxsd.pipeline.adapters import (
                _extension_choice_digest,
                _freeze_extension_builder,
            )

            frozen = _freeze_extension_builder(extensions, extension_policy)
            choice = _extension_choice_digest(frozen)
            if config_digest is None:
                config_digest = choice
            else:
                import hashlib

                config_digest = hashlib.sha256(
                    f"{config_digest}\n{choice}".encode("ascii")
                ).hexdigest()
        object.__setattr__(self, "adapter_id", adapter_id)
        object.__setattr__(self, "config_digest", config_digest)
        object.__setattr__(self, "_extensions", frozen)

    def import_occurrence(self, occurrence: Occurrence, context: AdapterContext) -> ImportOutcome:
        """Import one selected YAML occurrence and retain its native document.

        :raises TypeError: If *occurrence* or *context* does not have its exact
            declared type, or the YAML value has no XDM representation.
        """
        if type(occurrence) is not Occurrence:
            raise TypeError("occurrence must be an Occurrence")
        if type(context) is not AdapterContext:
            raise TypeError("context must be an AdapterContext")

        from pyxsd.schemaless import from_yaml

        item = occurrence.item
        text: str | None = None
        if isinstance(item, XdmNode) and item.kind is NodeKind.TEXT:
            text = item.string_value
        if isinstance(item, XdmAtomic) and item.type_name in _STRING_ATOMICS:
            text = item.string_value
        if text is None:
            kind = _item_kind(item)
            raise AdapterExecutionError(
                f"action {context.action_id!r} requires a text node or xs:string atomic; "
                f"got {kind}",
                adapter_id=self.adapter_id,
                reason="shape",
            )
        if self._extensions is not None:
            from typing import Any, cast

            native = from_yaml(text, extensions=cast(Any, self._extensions))
        else:
            native = from_yaml(text)
        provenance = DocumentProvenance(
            occurrence.origin.source, (occurrence.origin,), action_id=context.action_id
        )
        document = PipelineDocument(native.to_xdm(), YAML_FORMAT, provenance=provenance)
        return ImportOutcome(document, native=native)


def _item_kind(item: XdmItem) -> str:
    """Name one unsupported selected item for a shape diagnostic."""
    if isinstance(item, XdmNode):
        return item.kind.value
    if isinstance(item, XdmAtomic):
        local = item.type_name.rsplit("}", 1)[-1]
        return f"xs:{local} atomic"
    return type(item).__name__.removeprefix("Xdm").lower()
