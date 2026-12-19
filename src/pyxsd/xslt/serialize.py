"""Supported arbitrary-XDM serialization entry points.

These functions are the supported facade over the internal serializer. They
coerce serialization parameters and delegate to the existing serializer, so
parameter validation, encoding, byte-order marks, and serialization error
semantics stay consistent with stylesheet output.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from pyxsd.xdm import XdmItem
from pyxsd.xslt.serialization.parameters import SerializationParameters
from pyxsd.xslt.serialization.serializer import Serializer

__all__ = ["encode_xdm", "serialize_xdm"]


def serialize_xdm(
    sequence: Iterable[XdmItem],
    parameters: SerializationParameters | Mapping[str, object] | None = None,
    *,
    result_tree: bool = False,
) -> str:
    """Serialize an XDM sequence to an unencoded string without I/O.

    *parameters* is a ``SerializationParameters`` value, a mapping of
    ``xsl:output`` attribute names to values, or ``None`` for the default XML
    parameters. Set ``result_tree=True`` when *sequence* is a delivered result
    tree that may contain more than one top-level element. This function never
    reads or writes files or touches the network.

    Invalid parameters, unsupported output methods or versions, and sequences
    the selected method cannot serialize raise ``XsltSerializationError`` with
    the same codes as stylesheet output.
    """
    return Serializer.serialize(sequence, parameters, result_tree=result_tree)


def encode_xdm(
    sequence: Iterable[XdmItem],
    parameters: SerializationParameters | Mapping[str, object] | None = None,
    *,
    result_tree: bool = False,
) -> bytes:
    """Serialize and encode an XDM sequence to bytes without I/O.

    This applies the same serialization as ``serialize_xdm`` and then encodes
    that string: *parameters* is a ``SerializationParameters`` value, a
    mapping of ``xsl:output`` attribute names to values, or ``None`` for the
    default XML parameters. Set ``result_tree=True`` when *sequence* is a
    delivered result tree that may contain more than one top-level element.
    The declared encoding and byte-order mark are applied, and no files or
    network resources are touched.

    Raises ``XsltSerializationError`` for invalid parameters, unsupported
    output methods or versions, sequences the selected method cannot
    serialize, and characters the selected encoding cannot represent.
    """
    resolved = Serializer._parameters(parameters)
    return Serializer.encode(
        Serializer.serialize(sequence, resolved, result_tree=result_tree), resolved
    )
