"""Caller-supplied destinations and explicit file sinks."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from io import BytesIO
from types import MappingProxyType
from typing import ClassVar

import pyxsd.pipeline as _pipeline

__all__ = ["BinaryFileSink", "Destination", "FileDestination", "SinkReceipt", "XmlFileSink"]


@dataclass(frozen=True, slots=True)
class Destination:
    """Base value for a caller-authorized destination."""


@dataclass(frozen=True, slots=True, init=False)
class FileDestination(Destination):
    """A caller-supplied file path, stored without accessing the filesystem.

    :raises TypeError: If ``path`` does not resolve to a string via
        :func:`os.fspath`.
    :raises ValueError: If the path is empty or contains a NUL.
    """

    path: str

    def __init__(self, path: str | os.PathLike[str]) -> None:
        try:
            name = os.fspath(path)
        except TypeError as exc:
            raise TypeError(
                "path must be a string or a path-like object returning a string"
            ) from exc
        if not isinstance(name, str):
            raise TypeError("path must be a string or a path-like object returning a string")
        name = str.__str__(name)
        if not name or "\0" in name:
            raise ValueError("path must be non-empty and not contain NUL")
        object.__setattr__(self, "path", name)


@dataclass(frozen=True, slots=True)
class SinkReceipt:
    """Delivery details for one completed sink.

    The path and media type are optional. The byte count is an exact
    non-negative integer or ``None`` when unavailable. Invalid field types
    raise :exc:`TypeError`; a negative byte count raises :exc:`ValueError`.
    """

    sink_id: str
    destination_key: str
    path: str | None = field(default=None, kw_only=True)
    bytes_written: int | None = field(default=None, kw_only=True)
    media_type: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        from pyxsd.pipeline.values import _nonempty_string

        object.__setattr__(self, "sink_id", _nonempty_string(self.sink_id, "sink_id"))
        object.__setattr__(
            self, "destination_key", _nonempty_string(self.destination_key, "destination_key")
        )
        for name, value in (("path", self.path), ("media_type", self.media_type)):
            if value is not None:
                if not isinstance(value, str):
                    raise TypeError(f"{name} must be a string or None")
                object.__setattr__(self, name, str.__str__(value))
        count = self.bytes_written
        if count is not None:
            if type(count) is not int:
                raise TypeError("bytes_written must be an integer or None")
            if count < 0:
                raise ValueError("bytes_written must be non-negative")


def _file_input(
    artifact: _pipeline.PipelineDocument | _pipeline.BindingView,
    destination: Destination,
    adapter_id: str,
) -> tuple[_pipeline.PipelineDocument, FileDestination]:
    if type(artifact) is not _pipeline.PipelineDocument:
        raise _pipeline.AdapterExecutionError(
            "artifact must be an exact PipelineDocument", adapter_id=adapter_id, reason="shape"
        )
    if type(destination) is not FileDestination:
        raise _pipeline.AdapterExecutionError(
            f"destination must be an exact FileDestination; got {type(destination).__name__}",
            adapter_id=adapter_id,
            reason="shape",
        )
    return artifact, destination


def _write_bytes(
    path: str, data: bytes, media_type: str, context: _pipeline.AdapterContext
) -> SinkReceipt:
    destination_key = context.destination_key
    if destination_key is None:
        raise TypeError("sink context must provide destination_key")
    with open(path, "wb") as stream:
        count = stream.write(data)
    return SinkReceipt(
        context.action_id, destination_key, path=path, bytes_written=count, media_type=media_type
    )


@dataclass(frozen=True, slots=True, init=False)
class XmlFileSink:
    """Serialize a document or element to an explicit :class:`FileDestination`.

    Parameters use plain strings for keys and plain strings, booleans,
    integers, floats, or ``None`` for values. Only the XML serialization
    method is accepted. Serialization and encoding complete before the file
    opens. A file write failure can leave a partial file.
    """

    adapter_id: ClassVar[str] = "pyxsd.xml-file-sink"
    parameters: Mapping[str, object] = field(hash=False)
    config_digest: str

    def __init__(self, parameters: Mapping[str, object] | None = None) -> None:
        copied: dict[str, object] = {}
        if parameters is not None:
            if not isinstance(parameters, Mapping):
                raise TypeError("parameters must be a mapping or None")
            for key, value in parameters.items():
                value_type = type(value)
                if type(key) is not str or not any(
                    value_type is base_type for base_type in (str, bool, int, float, type(None))
                ):
                    raise TypeError("parameters must use plain string keys and scalar values")
                copied[key] = value
        if copied.get("method", "xml") != "xml":
            raise ValueError("method must be 'xml'")
        copied = dict(sorted(copied.items()))
        payload = json.dumps(copied, separators=(",", ":"), ensure_ascii=True)
        object.__setattr__(self, "parameters", MappingProxyType(copied))
        object.__setattr__(
            self, "config_digest", hashlib.sha256(payload.encode("ascii")).hexdigest()
        )

    def write(
        self,
        artifact: _pipeline.PipelineDocument | _pipeline.BindingView,
        destination: Destination,
        context: _pipeline.AdapterContext,
    ) -> SinkReceipt:
        """Prepare the XML bytes and write them to the caller's path."""
        from pyxsd.xdm.nodes import NodeKind, XdmDocument
        from pyxsd.xslt.serialization.parameters import SerializationParameters
        from pyxsd.xslt.serialization.serializer import Serializer

        document, file = _file_input(artifact, destination, self.adapter_id)
        try:
            tree = document.tree
        except TypeError as exc:
            raise _pipeline.AdapterExecutionError(
                "XML output requires a document or element node",
                adapter_id=self.adapter_id,
                reason="shape",
            ) from exc
        if isinstance(tree, XdmDocument):
            elements = sum(child.kind is NodeKind.ELEMENT for child in tree.children)
            valid_tree = elements == 1
        else:
            valid_tree = tree.kind is NodeKind.ELEMENT
        if not valid_tree:
            raise _pipeline.AdapterExecutionError(
                "XML output requires an element node or a document with exactly one element child",
                adapter_id=self.adapter_id,
                reason="shape",
            )
        parameters = SerializationParameters.from_attributes(self.parameters)
        with BytesIO() as buffer:
            Serializer.write(document.xdm, parameters, buffer)
            data = buffer.getvalue()
        return _write_bytes(
            file.path, data, f"application/xml; charset={parameters.encoding}", context
        )


@dataclass(frozen=True, slots=True)
class BinaryFileSink:
    """Write the bytes of one non-empty ``xs:base64Binary`` atomic value.

    XML Schema whitespace is ignored. The remaining lexical form must be
    canonical base64 and is decoded before the file opens. A file write
    failure can leave a partial file.
    """

    adapter_id: ClassVar[str] = "pyxsd.binary-file-sink"
    config_digest: ClassVar[None] = None

    def write(
        self,
        artifact: _pipeline.PipelineDocument | _pipeline.BindingView,
        destination: Destination,
        context: _pipeline.AdapterContext,
    ) -> SinkReceipt:
        """Decode the atomic value and write its bytes to the caller's path."""
        from pyxsd.xdm.values import XSD_NS, XdmAtomic

        document, file = _file_input(artifact, destination, self.adapter_id)
        items = document.xdm
        if (
            len(items) != 1
            or not isinstance(item := items[0], XdmAtomic)
            or (item.type_name != f"{{{XSD_NS}}}base64Binary")
        ):
            raise _pipeline.AdapterExecutionError(
                "binary output requires one xs:base64Binary atomic value",
                adapter_id=self.adapter_id,
                reason="shape",
            )
        lexical = item.lexical.translate(str.maketrans("", "", "\t\n\r "))
        try:
            data = base64.b64decode(lexical, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise _pipeline.AdapterExecutionError(
                "invalid xs:base64Binary lexical value", adapter_id=self.adapter_id, reason="shape"
            ) from exc
        if lexical != base64.b64encode(data).decode("ascii"):
            raise _pipeline.AdapterExecutionError(
                "non-canonical xs:base64Binary lexical value",
                adapter_id=self.adapter_id,
                reason="shape",
            )
        if not data:
            raise _pipeline.AdapterExecutionError(
                "binary output must not be empty", adapter_id=self.adapter_id, reason="shape"
            )
        return _write_bytes(file.path, data, "application/octet-stream", context)
