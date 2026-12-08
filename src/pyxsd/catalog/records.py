"""Immutable catalog provenance, records, and profile actions."""

from __future__ import annotations

import re
from abc import abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import KW_ONLY, dataclass, field
from datetime import date, datetime, time
from ipaddress import AddressValueError, IPv6Address
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    ClassVar,
    Never,
    Protocol,
    TypeAlias,
    TypeGuard,
    cast,
    runtime_checkable,
)
from urllib.parse import urlsplit

from pyxsd.catalog.errors import (
    CatalogDefinitionError,
    CatalogError,
    CatalogIdentityError,
    Remediation,
)
from pyxsd.catalog.ids import CatalogId, CatalogKind, CatalogRef, _token

__all__ = [
    "ActionInput",
    "ActionSpec",
    "ActionValue",
    "CatalogRecord",
    "FormatRecord",
    "ManifestProvenance",
    "NativeInput",
    "NativeScalar",
    "NativeValue",
    "PackageLocator",
    "ProfileRecord",
    "ProviderRecord",
    "ResourceRecord",
    "SchemaRecord",
    "TransformRecord",
    "validate_archive_entry",
]

NativeScalar: TypeAlias = str | int | float | bool | datetime | date | time
NativeValue: TypeAlias = NativeScalar | tuple["NativeValue", ...] | Mapping[str, "NativeValue"]
NativeInput: TypeAlias = NativeScalar | Sequence["NativeInput"] | Mapping[str, "NativeInput"]
_RefInput: TypeAlias = CatalogRef | str
if TYPE_CHECKING:
    _EMPTY_INPUT: Mapping[str, Never] = MappingProxyType({})

_DIGEST = re.compile(r"[0-9a-f]{64}")
_LOWER_TOKEN = re.compile(r"[a-z0-9][a-z0-9._-]*")
_MEDIA_TOKEN = r"[A-Za-z0-9!#$%&'*+.^_`|~-]+"
_MEDIA_TYPE = re.compile(rf"{_MEDIA_TOKEN}/{_MEDIA_TOKEN}")
_LANGUAGES = ("xsd", "rng", "rnc", "schematron", "nvdl", "json-schema")
_REPRESENTATIONS = ("xdm-document", "xdm-map", "xdm-sequence", "resource-package", "binary")
_MALFORMED_URL = re.compile(r"[#\\\x00-\x20\x7f-\U0010ffff]|%(?![A-Fa-f0-9]{2})")
_HTTPS_AUTHORITY = re.compile(
    r"(?:[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.?|\[(?P<ipv6>[A-Fa-f0-9:.]+)\])(?::[0-9]+)?"
)
_NATIVE_SCALAR_TYPES = (str, int, float, bool, date, time)
_IDENTITY_FIELDS = ("namespace", "name", "revision")
_OPTIONAL_TEXT = (str, type(None))
_REF_TYPES = (CatalogRef, str)


def _nonblank_text(value: str, label: str) -> str:
    text = str.__str__(value)
    if not text.strip():
        raise CatalogDefinitionError(f"{label} must be a nonblank string")
    return text


def _optional_text(value: str | None, label: str) -> str | None:
    return None if value is None else _nonblank_text(value, label)


def _text_array(value: Sequence[str], label: str) -> tuple[str, ...]:
    return tuple(_nonblank_text(item, label) for item in value)


def _is_array(value: object) -> TypeGuard[Sequence[object]]:
    return isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray, memoryview)
    )


@dataclass(frozen=True, slots=True)
class _ArrayOf:
    item: _Shape
    container: type = Sequence


@dataclass(frozen=True, slots=True)
class _TableOf:
    item: _Shape = None
    fields: Mapping[str, _Shape] = field(default_factory=dict)


# In a shape, None allows native TOML data of any shape.
_Shape: TypeAlias = type | tuple[type, ...] | _ArrayOf | _TableOf | None
_NATIVE_TABLE = _TableOf()
_NATIVE_ARRAY = _ArrayOf(None)
_SCALAR_TABLE = _TableOf(_NATIVE_SCALAR_TYPES)


class _ArgumentTypes:
    """Collect the first type mismatch, with non-native values taking precedence."""

    def __init__(self) -> None:
        self.error: CatalogError | None = None
        self.ancestors: set[int] = set()

    def check(
        self, label: str, value: object, shape: _Shape, *, report_misplaced_actions: bool = False
    ) -> None:
        if shape is None:
            if isinstance(value, Mapping):
                shape = _NATIVE_TABLE
            elif _is_array(value):
                shape = _NATIVE_ARRAY
            elif isinstance(value, _NATIVE_SCALAR_TYPES):
                return
            elif report_misplaced_actions and isinstance(value, ActionSpec):
                self._mismatch(label, "native TOML data outside group.actions")
                return
            else:
                raise TypeError(f"{label} must contain native TOML values")

        if isinstance(shape, _TableOf):
            if isinstance(value, Mapping):
                self._table(label, value, shape, report_misplaced_actions=report_misplaced_actions)
                return
            expected = "a table"
        elif isinstance(shape, _ArrayOf):
            if _is_array(value) and isinstance(value, shape.container):
                self._array(
                    label, value, shape.item, report_misplaced_actions=report_misplaced_actions
                )
                return
            expected = "a tuple" if shape.container is tuple else "an array"
        else:
            types = shape if isinstance(shape, tuple) else (shape,)
            if isinstance(value, types) and (type(value) is not bool or bool in types):
                return
            names = ("string" if cls is str else cls.__name__ for cls in types)
            expected = " or ".join(names)

        # A wrong-shaped container may still contain a non-native value.
        self.check(label, value, None, report_misplaced_actions=report_misplaced_actions)
        self._mismatch(label, expected)

    def _mismatch(self, label: str, expected: str) -> None:
        if self.error is None:
            error = CatalogIdentityError if label in _IDENTITY_FIELDS else CatalogDefinitionError
            self.error = error(f"{label} must be {expected}")

    def _enter(self, label: str, value: object) -> None:
        if id(value) in self.ancestors:
            raise TypeError(f"{label} contains a cycle")
        self.ancestors.add(id(value))

    def _table(
        self,
        label: str,
        value: Mapping[object, object],
        shape: _TableOf,
        *,
        report_misplaced_actions: bool,
    ) -> None:
        self._enter(label, value)
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{label} keys must be strings")
            member = str.__str__(key)
            member_shape = shape.fields.get(member, shape.item)
            # Malformed group members must be TOML-representable in their entirety.
            self.check(
                f"{label}.{member}",
                item,
                member_shape,
                report_misplaced_actions=report_misplaced_actions
                and member_shape is not _GROUP_ACTIONS,
            )
        self.ancestors.remove(id(value))

    def _array(
        self,
        label: str,
        value: Sequence[object],
        shape: _Shape,
        *,
        report_misplaced_actions: bool,
    ) -> None:
        self._enter(label, value)
        for item in value:
            self.check(label, item, shape, report_misplaced_actions=report_misplaced_actions)
        self.ancestors.remove(id(value))

    def finish(self) -> None:
        if self.error is not None:
            raise self.error


def _check_types(value: object, **fields: _Shape) -> None:
    check = _ArgumentTypes()
    for label, shape in fields.items():
        check.check(label, getattr(value, label), shape)
    check.finish()


def _scalar(value: NativeScalar) -> NativeScalar:
    return str.__str__(value) if isinstance(value, str) else value


def _freeze(value: NativeInput) -> NativeValue:
    if isinstance(value, _NATIVE_SCALAR_TYPES):
        return _scalar(value)
    if isinstance(value, Mapping):
        return _native_table(value)
    return tuple(_freeze(item) for item in value)


def _native_table(value: Mapping[str, NativeInput]) -> Mapping[str, NativeValue]:
    return MappingProxyType({str.__str__(key): _freeze(item) for key, item in value.items()})


def _scalar_table(value: Mapping[str, NativeScalar]) -> Mapping[str, NativeScalar]:
    return MappingProxyType({str.__str__(key): _scalar(item) for key, item in value.items()})


def _sha256(value: str, label: str) -> str:
    digest = str.__str__(value)
    if _DIGEST.fullmatch(digest) is None:
        raise CatalogDefinitionError(f"{label} must contain exactly 64 lowercase hex digits")
    return digest


def _media_type(value: str) -> str:
    text = str.__str__(value).strip()
    if _MEDIA_TYPE.fullmatch(text) is None:
        raise CatalogDefinitionError("media_type must be an ASCII type/subtype without parameters")
    return text.lower()


def validate_archive_entry(value: str) -> str:
    """Return a canonical relative POSIX archive name.

    Empty, dot, and parent segments, backslashes, and NUL are forbidden.
    Invalid names raise :exc:`CatalogDefinitionError`; non-native values
    raise :exc:`TypeError`.
    """
    check = _ArgumentTypes()
    check.check("archive_entry", value, str)
    check.finish()
    name = str.__str__(value)
    if "\\" in name or "\0" in name or any(part in ("", ".", "..") for part in name.split("/")):
        raise CatalogDefinitionError("archive_entry must be a canonical relative POSIX name")
    return name


def _resource_url(value: str) -> str:
    url = str.__str__(value)
    message = "url must be a valid absolute HTTPS URL with a host and no userinfo or fragment"
    if _MALFORMED_URL.search(url):
        raise CatalogDefinitionError(message)
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError as exc:
        raise CatalogDefinitionError(message) from exc
    authority = _HTTPS_AUTHORITY.fullmatch(parts.netloc)
    if parts.scheme.lower() != "https" or authority is None:
        raise CatalogDefinitionError(message)
    ipv6 = authority["ipv6"]
    if ipv6 is not None:
        try:
            IPv6Address(ipv6)
        except AddressValueError as exc:
            raise CatalogDefinitionError(message) from exc
    return url


def _resource_path(value: str) -> str:
    path = str.__str__(value)
    if not path or "\0" in path or ".." in re.split(r"[/\\]", path):
        raise CatalogDefinitionError("path must be non-empty and contain no NUL or parent segment")
    return path


def _ref(value: _RefInput, namespace: str, kind: CatalogKind, label: str) -> CatalogRef:
    if isinstance(value, str):
        try:
            ref = CatalogRef.parse(value, default_namespace=namespace)
        except CatalogIdentityError as exc:
            raise CatalogDefinitionError(f"{label}: {exc}") from exc
    else:
        ref = value
    if ref.kind is not kind:
        raise CatalogDefinitionError(f"{label} must refer to a {kind.value} record")
    return ref


def _refs(
    value: Sequence[_RefInput], namespace: str, kind: CatalogKind, label: str
) -> tuple[CatalogRef, ...]:
    return tuple(_ref(ref, namespace, kind, label) for ref in value)


@dataclass(frozen=True, slots=True)
class PackageLocator:
    """Package resource location relative to a dotted module ``anchor``.

    The POSIX ``directory`` is empty for the package root. An absolute path,
    backslash, NUL, or parent segment raises :exc:`CatalogDefinitionError`.
    Construction does not import the package or consult the filesystem.
    """

    anchor: str
    directory: str = ""

    def __post_init__(self) -> None:
        _check_types(self, anchor=str, directory=str)
        anchor = str.__str__(self.anchor)
        if not all(part.isidentifier() for part in anchor.split(".")):
            raise CatalogDefinitionError("anchor must be a dotted module name")
        directory = str.__str__(self.directory)
        if directory.startswith("/") or "\\" in directory or "\0" in directory:
            raise CatalogDefinitionError("directory must be a package-relative POSIX directory")
        if ".." in directory.split("/"):
            raise CatalogDefinitionError("directory must not contain a parent segment")
        object.__setattr__(self, "anchor", anchor)
        object.__setattr__(self, "directory", directory)


@dataclass(frozen=True, slots=True)
class ManifestProvenance:
    """Evidence identifying the source and bytes of a manifest.

    At most one of ``base_directory`` and ``package`` may be set.
    ``distribution_version`` describes an installed distribution; it does
    not control the catalog or manifest revision. Invalid manifest evidence
    raises :exc:`CatalogDefinitionError`.
    """

    source_id: str
    _: KW_ONLY
    sha256: str
    manifest_revision: str
    base_directory: str | None = None
    package: PackageLocator | None = None
    distribution: str | None = None
    distribution_version: str | None = None
    entry_point: str | None = None
    manifest_path: str | None = None

    def __post_init__(self) -> None:
        _check_types(
            self,
            source_id=str,
            sha256=str,
            manifest_revision=str,
            base_directory=_OPTIONAL_TEXT,
            package=(PackageLocator, type(None)),
            distribution=_OPTIONAL_TEXT,
            distribution_version=_OPTIONAL_TEXT,
            entry_point=_OPTIONAL_TEXT,
            manifest_path=_OPTIONAL_TEXT,
        )
        object.__setattr__(self, "source_id", _nonblank_text(self.source_id, "source_id"))
        object.__setattr__(self, "sha256", _sha256(self.sha256, "sha256"))
        revision = _token(self.manifest_revision, "manifest_revision", error=CatalogDefinitionError)
        object.__setattr__(self, "manifest_revision", revision)
        for label in (
            "base_directory",
            "distribution",
            "distribution_version",
            "entry_point",
            "manifest_path",
        ):
            object.__setattr__(self, label, _optional_text(getattr(self, label), label))
        if self.base_directory is not None and self.package is not None:
            raise CatalogDefinitionError("base_directory and package are mutually exclusive")


@runtime_checkable
class CatalogRecord(Protocol):
    """Read-only identity, description, and evidence shared by catalog records."""

    @property
    @abstractmethod
    def id(self) -> CatalogId:
        """Return the record's canonical ID, including its kind and revision."""

    @property
    @abstractmethod
    def description(self) -> str:
        """Return the record's optional description as text, possibly empty."""

    @property
    @abstractmethod
    def provenance(self) -> ManifestProvenance | None:
        """Return manifest evidence, or ``None`` for records constructed in code."""

    @property
    @abstractmethod
    def extension_data(self) -> Mapping[str, Mapping[str, NativeValue]]:
        """Return the manifest's namespaced extension tables as read-only data."""


@dataclass(frozen=True, slots=True)
class _Record:
    namespace: str
    name: str
    revision: str
    _: KW_ONLY
    description: str = ""
    provenance: ManifestProvenance | None = None
    extension_data: Mapping[str, Mapping[str, NativeValue]] = field(default_factory=dict)
    _catalog_kind: ClassVar[CatalogKind]

    def _check_record_types(self, **fields: _Shape) -> None:
        _check_types(
            self,
            namespace=str,
            name=str,
            revision=str,
            description=str,
            provenance=(ManifestProvenance, type(None)),
            extension_data=_TableOf(_NATIVE_TABLE),
            **fields,
        )

    def __post_init__(self) -> None:
        identity = self.id
        object.__setattr__(self, "namespace", identity.namespace)
        object.__setattr__(self, "name", identity.name)
        object.__setattr__(self, "revision", identity.revision)
        object.__setattr__(self, "description", str.__str__(self.description))
        object.__setattr__(
            self,
            "extension_data",
            MappingProxyType(
                {
                    str.__str__(key): _native_table(value)
                    for key, value in self.extension_data.items()
                }
            ),
        )

    @property
    def id(self) -> CatalogId:
        """Return the canonical identifier computed from the record's identity fields."""
        return CatalogId(self.namespace, self._catalog_kind, self.name, self.revision)


@dataclass(frozen=True, slots=True, kw_only=True)
class ResourceRecord(_Record):
    """A checksummed resource at exactly one HTTPS URL or local path.

    ``sha256`` identifies the source bytes. ``entry_sha256`` is permitted
    only when ``archive_entry`` selects a canonical POSIX member.
    Construction validates metadata without opening the resource.
    """

    _catalog_kind: ClassVar[CatalogKind] = CatalogKind.RESOURCE
    sha256: str
    media_type: str
    url: str | None = None
    path: str | None = None
    archive_entry: str | None = None
    entry_sha256: str | None = None
    license: str | None = None
    role: str | None = None
    byte_size: int | None = None

    if TYPE_CHECKING:

        def __init__(
            self,
            namespace: str,
            name: str,
            revision: str,
            *,
            sha256: str,
            media_type: str,
            url: str | None = None,
            path: str | None = None,
            archive_entry: str | None = None,
            entry_sha256: str | None = None,
            license: str | None = None,
            role: str | None = None,
            byte_size: int | None = None,
            description: str = "",
            provenance: ManifestProvenance | None = None,
            extension_data: Mapping[str, Mapping[str, NativeInput]] = _EMPTY_INPUT,
        ) -> None: ...

    def __post_init__(self) -> None:
        self._check_record_types(
            sha256=str,
            media_type=str,
            url=_OPTIONAL_TEXT,
            path=_OPTIONAL_TEXT,
            archive_entry=_OPTIONAL_TEXT,
            entry_sha256=_OPTIONAL_TEXT,
            license=_OPTIONAL_TEXT,
            role=_OPTIONAL_TEXT,
            byte_size=(int, type(None)),
        )
        _Record.__post_init__(self)
        if self.url is not None:
            object.__setattr__(self, "url", _resource_url(self.url))
        if self.path is not None:
            object.__setattr__(self, "path", _resource_path(self.path))
        object.__setattr__(self, "sha256", _sha256(self.sha256, "sha256"))
        object.__setattr__(self, "media_type", _media_type(self.media_type))
        if self.archive_entry is not None:
            object.__setattr__(self, "archive_entry", validate_archive_entry(self.archive_entry))
        if self.entry_sha256 is not None:
            object.__setattr__(self, "entry_sha256", _sha256(self.entry_sha256, "entry_sha256"))
        if self.byte_size is not None and self.byte_size < 0:
            raise CatalogDefinitionError("byte_size must be non-negative")
        object.__setattr__(self, "license", _optional_text(self.license, "license"))
        object.__setattr__(self, "role", _optional_text(self.role, "role"))
        if (self.url is None) == (self.path is None):
            raise CatalogDefinitionError("resource requires exactly one of url or path")
        if self.entry_sha256 is not None and self.archive_entry is None:
            raise CatalogDefinitionError("entry_sha256 requires an archive_entry")


@dataclass(frozen=True, slots=True, kw_only=True)
class SchemaRecord(_Record):
    """A schema language and resource, with optional native engine settings.

    Reference strings are parsed relative to this record's namespace.
    The resource must be a resource reference; ``suggested_for`` takes
    format references. References are not looked up during construction.
    """

    _catalog_kind: ClassVar[CatalogKind] = CatalogKind.SCHEMA
    language: str
    resource: CatalogRef
    namespaces: tuple[str, ...] = ()
    engine_settings: Mapping[str, NativeValue] = field(default_factory=dict)
    suggested_for: tuple[CatalogRef, ...] = ()

    if TYPE_CHECKING:

        def __init__(
            self,
            namespace: str,
            name: str,
            revision: str,
            *,
            language: str,
            resource: _RefInput,
            namespaces: Sequence[str] = (),
            engine_settings: Mapping[str, NativeInput] = _EMPTY_INPUT,
            suggested_for: Sequence[_RefInput] = (),
            description: str = "",
            provenance: ManifestProvenance | None = None,
            extension_data: Mapping[str, Mapping[str, NativeInput]] = _EMPTY_INPUT,
        ) -> None: ...

    def __post_init__(self) -> None:
        self._check_record_types(
            language=str,
            resource=_REF_TYPES,
            namespaces=_ArrayOf(str),
            engine_settings=_NATIVE_TABLE,
            suggested_for=_ArrayOf(_REF_TYPES),
        )
        _Record.__post_init__(self)
        language = str.__str__(self.language)
        if language not in _LANGUAGES:
            raise CatalogDefinitionError(f"language must be one of {', '.join(_LANGUAGES)}")
        object.__setattr__(self, "language", language)
        object.__setattr__(
            self, "resource", _ref(self.resource, self.namespace, CatalogKind.RESOURCE, "resource")
        )
        object.__setattr__(self, "namespaces", _text_array(self.namespaces, "namespaces"))
        object.__setattr__(self, "engine_settings", _native_table(self.engine_settings))
        object.__setattr__(
            self,
            "suggested_for",
            _refs(self.suggested_for, self.namespace, CatalogKind.FORMAT, "suggested_for"),
        )


def _extension(value: str) -> str:
    extension = value.removeprefix(".").lower()
    if _LOWER_TOKEN.fullmatch(extension) is None:
        raise CatalogDefinitionError("extensions must contain valid file suffixes")
    return extension


def _package_member(value: str) -> str:
    try:
        return validate_archive_entry(value)
    except CatalogDefinitionError as exc:
        raise CatalogDefinitionError(f"package_members: {exc}") from exc


@dataclass(frozen=True, slots=True, kw_only=True)
class FormatRecord(_Record):
    """A format representation and optional media and document selectors.

    File suffixes lose one leading dot and are lowercased. Package members
    are canonical POSIX names. Importers and exporters refer to transforms;
    suggested schemas and resource bag entries refer to their named kinds.
    """

    _catalog_kind: ClassVar[CatalogKind] = CatalogKind.FORMAT
    representation: str
    media_type: str | None = None
    extensions: tuple[str, ...] = ()
    root_namespaces: tuple[str, ...] = ()
    root_local_names: tuple[str, ...] = ()
    package_members: tuple[str, ...] = ()
    importer: CatalogRef | None = None
    exporter: CatalogRef | None = None
    suggested_schemas: tuple[CatalogRef, ...] = ()
    resource_bag: tuple[CatalogRef, ...] = ()

    if TYPE_CHECKING:

        def __init__(
            self,
            namespace: str,
            name: str,
            revision: str,
            *,
            representation: str,
            media_type: str | None = None,
            extensions: Sequence[str] = (),
            root_namespaces: Sequence[str] = (),
            root_local_names: Sequence[str] = (),
            package_members: Sequence[str] = (),
            importer: _RefInput | None = None,
            exporter: _RefInput | None = None,
            suggested_schemas: Sequence[_RefInput] = (),
            resource_bag: Sequence[_RefInput] = (),
            description: str = "",
            provenance: ManifestProvenance | None = None,
            extension_data: Mapping[str, Mapping[str, NativeInput]] = _EMPTY_INPUT,
        ) -> None: ...

    def __post_init__(self) -> None:
        self._check_record_types(
            representation=str,
            media_type=_OPTIONAL_TEXT,
            extensions=_ArrayOf(str),
            root_namespaces=_ArrayOf(str),
            root_local_names=_ArrayOf(str),
            package_members=_ArrayOf(str),
            importer=(*_REF_TYPES, type(None)),
            exporter=(*_REF_TYPES, type(None)),
            suggested_schemas=_ArrayOf(_REF_TYPES),
            resource_bag=_ArrayOf(_REF_TYPES),
        )
        _Record.__post_init__(self)
        representation = str.__str__(self.representation)
        if representation not in _REPRESENTATIONS:
            raise CatalogDefinitionError(
                f"representation must be one of {', '.join(_REPRESENTATIONS)}"
            )
        object.__setattr__(self, "representation", representation)
        if self.media_type is not None:
            object.__setattr__(self, "media_type", _media_type(self.media_type))
        extensions = _text_array(self.extensions, "extensions")
        object.__setattr__(self, "extensions", tuple(_extension(value) for value in extensions))
        object.__setattr__(
            self, "root_namespaces", _text_array(self.root_namespaces, "root_namespaces")
        )
        object.__setattr__(
            self, "root_local_names", _text_array(self.root_local_names, "root_local_names")
        )
        object.__setattr__(
            self, "package_members", tuple(_package_member(value) for value in self.package_members)
        )
        for label in ("importer", "exporter"):
            value = getattr(self, label)
            if value is not None:
                object.__setattr__(
                    self, label, _ref(value, self.namespace, CatalogKind.TRANSFORM, label)
                )
        object.__setattr__(
            self,
            "suggested_schemas",
            _refs(self.suggested_schemas, self.namespace, CatalogKind.SCHEMA, "suggested_schemas"),
        )
        object.__setattr__(
            self,
            "resource_bag",
            _refs(self.resource_bag, self.namespace, CatalogKind.RESOURCE, "resource_bag"),
        )


_ACTION_FIELDS = {
    "validate": (("schema",), ("select", "required", "options")),
    "import": (("importer",), ("select", "input", "options")),
    "bind": (("from",), ("adapter", "select", "name")),
    "transform": (("transform",), ("input", "output", "settings", "require_valid")),
    "gate": (("require",), ()),
    "group": (("actions",), ("mode", "capability_fallback")),
    "sink": (("input", "destination"), ("overwrite",)),
}
_ACTION_FIELD_TYPES: dict[str, _Shape] = {
    "schema": str,
    "select": str,
    "importer": str,
    "input": str,
    "from": str,
    "adapter": str,
    "name": str,
    "transform": str,
    "output": str,
    "destination": str,
    "mode": str,
    "required": bool,
    "overwrite": bool,
    "require_valid": (bool, str),
    "options": _NATIVE_TABLE,
    "settings": _NATIVE_TABLE,
    "capability_fallback": _NATIVE_TABLE,
    "require": _ArrayOf(str),
}


def _action_value(key: str, value: ActionValue) -> ActionValue:
    if key == "actions":
        return tuple(cast(tuple[ActionSpec, ...], value))
    if key == "require":
        return _text_array(cast(Sequence[str], value), key)
    if isinstance(value, str):
        return _nonblank_text(value, key)
    return _freeze(cast(NativeInput, value))


@dataclass(frozen=True, slots=True)
class ActionSpec:
    """A named profile action with validated, order-preserving values.

    A group's ``actions`` must contain already constructed :class:`ActionSpec`
    objects. Other values are native TOML data and are copied into immutable
    containers. Invalid fields raise :exc:`CatalogDefinitionError`;
    unsupported Python values raise :exc:`TypeError`.
    """

    id: str
    kind: str
    values: Mapping[str, ActionValue]

    if TYPE_CHECKING:

        def __init__(self, id: str, kind: str, values: Mapping[str, ActionInput]) -> None: ...

    def __post_init__(self) -> None:
        shape = (
            _GROUP_VALUES
            if isinstance(self.kind, str) and str.__str__(self.kind) == "group"
            else _ACTION_VALUES
        )
        check = _ArgumentTypes()
        check.check("id", self.id, str)
        check.check("kind", self.kind, str)
        check.check(
            "values", self.values, shape, report_misplaced_actions=isinstance(self.values, Mapping)
        )
        check.finish()

        action_id = _nonblank_text(self.id, "id")
        kind = str.__str__(self.kind)
        if kind not in _ACTION_FIELDS:
            raise CatalogDefinitionError(f"unknown action kind {kind!r}")
        required, optional = _ACTION_FIELDS[kind]
        values: dict[str, ActionValue] = {}
        for raw_key, value in self.values.items():
            key = str.__str__(raw_key)
            if key in required + optional:
                values[key] = _action_value(key, value)
        for key in map(str.__str__, self.values):
            if key not in values:
                raise CatalogDefinitionError(f"unknown {kind} action field {key!r}")
        for key in required:
            if key not in values:
                raise CatalogDefinitionError(f"{kind} action requires {key!r}")
        object.__setattr__(self, "id", action_id)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "values", MappingProxyType(values))


ActionValue: TypeAlias = NativeValue | tuple[ActionSpec, ...]
ActionInput: TypeAlias = NativeInput | tuple[ActionSpec, ...]
_ACTION_VALUES = _TableOf(fields=_ACTION_FIELD_TYPES)
_GROUP_ACTIONS = _ArrayOf(ActionSpec, tuple)
_GROUP_VALUES = _TableOf(fields={**_ACTION_FIELD_TYPES, "actions": _GROUP_ACTIONS})


@dataclass(frozen=True, slots=True, kw_only=True)
class ProfileRecord(_Record):
    """A profile for a source format and its ordered action tree.

    Action IDs must be unique throughout the tree. The tree can be empty,
    and metadata entries must be native TOML scalars.
    """

    _catalog_kind: ClassVar[CatalogKind] = CatalogKind.PROFILE
    source_format: CatalogRef
    actions: tuple[ActionSpec, ...]
    bindings: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    metadata: Mapping[str, NativeScalar] = field(default_factory=dict)

    if TYPE_CHECKING:

        def __init__(
            self,
            namespace: str,
            name: str,
            revision: str,
            *,
            source_format: _RefInput,
            actions: Sequence[ActionSpec],
            bindings: Sequence[str] = (),
            outputs: Sequence[str] = (),
            metadata: Mapping[str, NativeScalar] = _EMPTY_INPUT,
            description: str = "",
            provenance: ManifestProvenance | None = None,
            extension_data: Mapping[str, Mapping[str, NativeInput]] = _EMPTY_INPUT,
        ) -> None: ...

    def __post_init__(self) -> None:
        self._check_record_types(
            source_format=_REF_TYPES,
            actions=_ArrayOf(ActionSpec),
            bindings=_ArrayOf(str),
            outputs=_ArrayOf(str),
            metadata=_SCALAR_TABLE,
        )
        _Record.__post_init__(self)
        object.__setattr__(
            self,
            "source_format",
            _ref(self.source_format, self.namespace, CatalogKind.FORMAT, "source_format"),
        )
        actions = tuple(self.actions)
        object.__setattr__(self, "actions", actions)
        object.__setattr__(self, "bindings", _text_array(self.bindings, "bindings"))
        object.__setattr__(self, "outputs", _text_array(self.outputs, "outputs"))
        object.__setattr__(self, "metadata", _scalar_table(self.metadata))
        seen: set[str] = set()
        pending = list(reversed(actions))
        while pending:
            action = pending.pop()
            if action.id in seen:
                raise CatalogDefinitionError(f"actions contains duplicate action ID {action.id!r}")
            seen.add(action.id)
            if action.kind == "group":
                children = cast(tuple[ActionSpec, ...], action.values["actions"])
                pending.extend(reversed(children))


@dataclass(frozen=True, slots=True, kw_only=True)
class TransformRecord(_Record):
    """A capability that transforms one format into another.

    The provider and format references need not exist at construction time.
    ``cost``, when set, is a non-negative number; boolean values are invalid.
    """

    _catalog_kind: ClassVar[CatalogKind] = CatalogKind.TRANSFORM
    input: CatalogRef
    output: CatalogRef
    provider: CatalogRef
    capability: str
    fidelity: str | None = None
    loss: str | None = None
    cost: int | float | None = None
    required_bindings: tuple[str, ...] = ()
    settings: Mapping[str, NativeValue] = field(default_factory=dict)

    if TYPE_CHECKING:

        def __init__(
            self,
            namespace: str,
            name: str,
            revision: str,
            *,
            input: _RefInput,
            output: _RefInput,
            provider: _RefInput,
            capability: str,
            fidelity: str | None = None,
            loss: str | None = None,
            cost: int | float | None = None,
            required_bindings: Sequence[str] = (),
            settings: Mapping[str, NativeInput] = _EMPTY_INPUT,
            description: str = "",
            provenance: ManifestProvenance | None = None,
            extension_data: Mapping[str, Mapping[str, NativeInput]] = _EMPTY_INPUT,
        ) -> None: ...

    def __post_init__(self) -> None:
        self._check_record_types(
            input=_REF_TYPES,
            output=_REF_TYPES,
            provider=_REF_TYPES,
            capability=str,
            fidelity=_OPTIONAL_TEXT,
            loss=_OPTIONAL_TEXT,
            cost=(int, float, type(None)),
            required_bindings=_ArrayOf(str),
            settings=_NATIVE_TABLE,
        )
        _Record.__post_init__(self)
        object.__setattr__(
            self, "input", _ref(self.input, self.namespace, CatalogKind.FORMAT, "input")
        )
        object.__setattr__(
            self, "output", _ref(self.output, self.namespace, CatalogKind.FORMAT, "output")
        )
        object.__setattr__(
            self, "provider", _ref(self.provider, self.namespace, CatalogKind.PROVIDER, "provider")
        )
        object.__setattr__(self, "capability", _nonblank_text(self.capability, "capability"))
        object.__setattr__(self, "fidelity", _optional_text(self.fidelity, "fidelity"))
        object.__setattr__(self, "loss", _optional_text(self.loss, "loss"))
        if self.cost is not None and not self.cost >= 0:
            raise CatalogDefinitionError("cost must be non-negative")
        object.__setattr__(
            self, "required_bindings", _text_array(self.required_bindings, "required_bindings")
        )
        object.__setattr__(self, "settings", _native_table(self.settings))


_REQUIREMENT_TARGET = {"python": "distribution", "executable": "name"}
_REQUIREMENT_FIELDS = ("kind", "distribution", "name", "version", "incompatible_with")
_REQUIREMENT_TABLE = _TableOf(fields=dict.fromkeys(_REQUIREMENT_FIELDS, str))


def _requirement(value: Mapping[str, NativeScalar]) -> Mapping[str, str]:
    result: dict[str, str] = {}
    for raw_key, item in value.items():
        key = str.__str__(raw_key)
        if key not in _REQUIREMENT_FIELDS:
            raise CatalogDefinitionError(f"unknown requirements field {key!r}")
        text = _nonblank_text(cast(str, item), f"requirements.{key}")
        if key == "kind" and text not in _REQUIREMENT_TARGET:
            raise CatalogDefinitionError("requirements.kind must be python or executable")
        result[key] = text
    return MappingProxyType(result)


def _check_requirement_combinations(table: Mapping[str, str]) -> None:
    if "kind" not in table:
        raise CatalogDefinitionError("requirements must specify kind")
    kind = table["kind"]
    target = _REQUIREMENT_TARGET[kind]
    if target not in table:
        raise CatalogDefinitionError(f"requirements for {kind} must specify {target}")
    fields = ("kind", target, "version", "incompatible_with")
    for key in table:
        if key not in fields:
            raise CatalogDefinitionError(f"unknown requirements field {key!r}")
    if "version" in table and "incompatible_with" not in table:
        raise CatalogDefinitionError("requirements.version requires incompatible_with")


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderRecord(_Record):
    """Provider metadata for capability detection and reporting.

    ``kind`` is the provider-kind token, such as ``python``; the catalog
    kind is :attr:`CatalogKind.PROVIDER` on the record ID. Requirements
    and remediation describe capabilities without installing anything.

    ``settings`` defaults to an empty table. It accepts native TOML values
    and owns a recursive copy with arrays stored as tuples and tables as
    read-only mappings. A TOML value that is not a table raises
    :exc:`CatalogDefinitionError`; non-native values raise :exc:`TypeError`.
    Both errors identify ``settings``.
    """

    _catalog_kind: ClassVar[CatalogKind] = CatalogKind.PROVIDER
    kind: str
    distribution: str
    entry_point: str
    capabilities: tuple[str, ...]
    requirements: tuple[Mapping[str, NativeScalar], ...] = ()
    settings: Mapping[str, NativeValue] = field(default_factory=dict)
    remediation: Remediation | None = None

    if TYPE_CHECKING:

        def __init__(
            self,
            namespace: str,
            name: str,
            revision: str,
            *,
            kind: str,
            distribution: str,
            entry_point: str,
            capabilities: Sequence[str],
            requirements: Sequence[Mapping[str, NativeScalar]] = (),
            settings: Mapping[str, NativeInput] = _EMPTY_INPUT,
            remediation: Remediation | None = None,
            description: str = "",
            provenance: ManifestProvenance | None = None,
            extension_data: Mapping[str, Mapping[str, NativeInput]] = _EMPTY_INPUT,
        ) -> None: ...

    def __post_init__(self) -> None:
        self._check_record_types(
            kind=str,
            distribution=str,
            entry_point=str,
            capabilities=_ArrayOf(str),
            requirements=_ArrayOf(_REQUIREMENT_TABLE),
            remediation=(Remediation, type(None)),
            settings=_NATIVE_TABLE,
        )
        _Record.__post_init__(self)
        kind = str.__str__(self.kind)
        if _LOWER_TOKEN.fullmatch(kind) is None:
            raise CatalogDefinitionError("kind must be a lowercase provider-kind token")
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "distribution", _nonblank_text(self.distribution, "distribution"))
        object.__setattr__(self, "entry_point", _nonblank_text(self.entry_point, "entry_point"))
        capabilities = _text_array(self.capabilities, "capabilities")
        if not capabilities or len(capabilities) != len(set(capabilities)):
            raise CatalogDefinitionError("capabilities must be non-empty and have no duplicates")
        object.__setattr__(self, "capabilities", capabilities)
        requirements = tuple(_requirement(item) for item in self.requirements)
        if self.remediation is not None:
            _nonblank_text(self.remediation.summary, "remediation.summary")
        for requirement in requirements:
            _check_requirement_combinations(requirement)
        object.__setattr__(self, "requirements", requirements)
        object.__setattr__(self, "settings", _native_table(self.settings))
