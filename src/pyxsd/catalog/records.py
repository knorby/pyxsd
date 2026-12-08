"""Immutable catalog provenance, records, and profile actions."""

from __future__ import annotations

import re
from abc import abstractmethod
from collections.abc import Mapping
from dataclasses import KW_ONLY, dataclass, field
from datetime import date, datetime, time
from types import MappingProxyType
from typing import TYPE_CHECKING, ClassVar, Protocol, TypeAlias, TypeVar, cast, runtime_checkable
from urllib.parse import urlsplit

from pyxsd.catalog.errors import (
    CatalogDefinitionError,
    CatalogIdentityError,
    Remediation,
    _invalid_type,
)
from pyxsd.catalog.ids import CatalogId, CatalogKind, CatalogRef, _token

if TYPE_CHECKING:
    from pyxsd.schemaless import NativeTomlValue

__all__ = [
    "ActionSpec",
    "ActionValue",
    "CatalogRecord",
    "FormatRecord",
    "ManifestProvenance",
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

_T = TypeVar("_T")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_LOWER_TOKEN = re.compile(r"[a-z0-9][a-z0-9._-]*")
_MEDIA_TOKEN = r"[A-Za-z0-9!#$%&'*+.^_`|~-]+"
_MEDIA_TYPE = re.compile(rf"{_MEDIA_TOKEN}/{_MEDIA_TOKEN}")
_LANGUAGES = ("xsd", "rng", "rnc", "schematron", "nvdl", "json-schema")
_REPRESENTATIONS = ("xdm-document", "xdm-map", "xdm-sequence", "resource-package", "binary")


def _text(value: object, label: str) -> str:
    if not isinstance(value, str):
        _invalid_type(value, label, "a string")
    return str.__str__(value)


def _nonempty_text(value: object, label: str) -> str:
    text = _text(value, label)
    if not text:
        raise CatalogDefinitionError(f"{label} must be a non-empty string")
    return text


def _optional_text(value: object, label: str) -> str | None:
    return None if value is None else _text(value, label)


def _instance(value: object, expected: type[_T], label: str) -> _T:
    if not isinstance(value, expected):
        _invalid_type(value, label, f"a {expected.__name__}")
    return value


def _array(value: object, label: str) -> tuple[object, ...]:
    if not isinstance(value, (list, tuple)):
        _invalid_type(value, label, "an array")
    return tuple(value)


def _text_array(value: object, label: str) -> tuple[str, ...]:
    return tuple(_nonempty_text(item, label) for item in _array(value, label))


def _table(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        _invalid_type(value, label, "a table")
    return value


def _key(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} keys must be strings")
    return str.__str__(value)


def _scalar(value: object, label: str) -> NativeScalar:
    if isinstance(value, str):
        return str.__str__(value)
    if not isinstance(value, (int, float, bool, date, time)):
        _invalid_type(value, label, "a native TOML scalar")
    return value


def _freeze(
    value: object,
    label: str,
    *,
    action_value: bool = False,
    ancestors: frozenset[int] = frozenset(),
) -> NativeValue:
    if id(value) in ancestors:
        raise TypeError(f"{label} contains a cycle")
    if isinstance(value, Mapping):
        ancestors = ancestors | {id(value)}
        return MappingProxyType(
            {
                _key(key, label): _freeze(
                    item, label, action_value=action_value, ancestors=ancestors
                )
                for key, item in value.items()
            }
        )
    if isinstance(value, (list, tuple)):
        ancestors = ancestors | {id(value)}
        return tuple(
            _freeze(item, label, action_value=action_value, ancestors=ancestors) for item in value
        )
    if action_value and isinstance(value, ActionSpec):
        raise CatalogDefinitionError(f"{label} cannot contain an action outside group.actions")
    return _scalar(value, label)


def _native_table(
    value: Mapping[str, NativeTomlValue | NativeValue], label: str
) -> Mapping[str, NativeValue]:
    return MappingProxyType(
        {_key(key, label): _freeze(item, label) for key, item in _table(value, label).items()}
    )


def _scalar_table(value: object, label: str) -> Mapping[str, NativeScalar]:
    return MappingProxyType(
        {_key(key, label): _scalar(item, label) for key, item in _table(value, label).items()}
    )


def _sha256(value: object, label: str) -> str:
    digest = _text(value, label)
    if _DIGEST.fullmatch(digest) is None:
        raise CatalogDefinitionError(f"{label} must contain exactly 64 lowercase hex digits")
    return digest


def _media_type(value: object) -> str:
    text = _text(value, "media_type").strip()
    if _MEDIA_TYPE.fullmatch(text) is None:
        raise CatalogDefinitionError("media_type must be an ASCII type/subtype without parameters")
    return text.lower()


def validate_archive_entry(value: str) -> str:
    """Return a canonical relative POSIX archive name.

    Empty, dot, and parent segments, backslashes, and NUL are forbidden.
    Invalid names raise :exc:`CatalogDefinitionError`; non-native values
    raise :exc:`TypeError`.
    """
    name = _text(value, "archive_entry")
    if "\\" in name or "\0" in name or any(part in ("", ".", "..") for part in name.split("/")):
        raise CatalogDefinitionError("archive_entry must be a canonical relative POSIX name")
    return name


def _resource_url(value: str) -> str:
    url = _text(value, "url")
    message = "url must be an absolute https:// URL with a host and no userinfo or fragment"
    if not url.startswith("https://") or re.search(r"[#\\\s\x00-\x1f\x7f]", url):
        raise CatalogDefinitionError(message)
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError as exc:
        raise CatalogDefinitionError(message) from exc
    if not parts.hostname or "@" in parts.netloc:
        raise CatalogDefinitionError(message)
    return url


def _resource_path(value: str) -> str:
    path = _nonempty_text(value, "path")
    if "\0" in path or ".." in re.split(r"[/\\]", path):
        raise CatalogDefinitionError("path must not contain NUL or a parent segment")
    return path


def _ref(value: object, namespace: str, kind: CatalogKind, label: str) -> CatalogRef:
    if isinstance(value, str):
        try:
            ref = CatalogRef.parse(value, default_namespace=namespace)
        except CatalogIdentityError as exc:
            raise CatalogDefinitionError(f"{label}: {exc}") from exc
    else:
        ref = _instance(value, CatalogRef, label)
    if ref.kind is not kind:
        raise CatalogDefinitionError(f"{label} must refer to a {kind.value} record")
    return ref


def _refs(value: object, namespace: str, kind: CatalogKind, label: str) -> tuple[CatalogRef, ...]:
    return tuple(_ref(ref, namespace, kind, label) for ref in _array(value, label))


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
        anchor = _text(self.anchor, "anchor")
        if not all(part.isidentifier() for part in anchor.split(".")):
            raise CatalogDefinitionError("anchor must be a dotted module name")
        directory = _text(self.directory, "directory")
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
        object.__setattr__(self, "source_id", _nonempty_text(self.source_id, "source_id"))
        object.__setattr__(self, "sha256", _sha256(self.sha256, "sha256"))
        revision = _token(self.manifest_revision, "manifest_revision", error=CatalogDefinitionError)
        object.__setattr__(self, "manifest_revision", revision)
        if self.package is not None:
            _instance(self.package, PackageLocator, "package")
            if self.base_directory is not None:
                raise CatalogDefinitionError("base_directory and package are mutually exclusive")
        for label in (
            "base_directory",
            "distribution",
            "distribution_version",
            "entry_point",
            "manifest_path",
        ):
            object.__setattr__(self, label, _optional_text(getattr(self, label), label))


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

    def __post_init__(self) -> None:
        identity = self.id
        object.__setattr__(self, "namespace", identity.namespace)
        object.__setattr__(self, "name", identity.name)
        object.__setattr__(self, "revision", identity.revision)
        object.__setattr__(self, "description", _text(self.description, "description"))
        if self.provenance is not None:
            _instance(self.provenance, ManifestProvenance, "provenance")
        _table(self.extension_data, "extension_data")
        object.__setattr__(
            self,
            "extension_data",
            MappingProxyType(
                {
                    _key(key, "extension_data"): _native_table(value, f"extension_data.{key}")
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

    def __post_init__(self) -> None:
        _Record.__post_init__(self)
        if (self.url is None) == (self.path is None):
            raise CatalogDefinitionError("resource requires exactly one of url or path")
        if self.url is not None:
            object.__setattr__(self, "url", _resource_url(self.url))
        else:
            object.__setattr__(self, "path", _resource_path(cast(str, self.path)))
        object.__setattr__(self, "sha256", _sha256(self.sha256, "sha256"))
        object.__setattr__(self, "media_type", _media_type(self.media_type))
        if self.archive_entry is not None:
            object.__setattr__(self, "archive_entry", validate_archive_entry(self.archive_entry))
        if self.entry_sha256 is not None:
            if self.archive_entry is None:
                raise CatalogDefinitionError("entry_sha256 requires an archive_entry")
            object.__setattr__(self, "entry_sha256", _sha256(self.entry_sha256, "entry_sha256"))
        if self.byte_size is not None:
            if isinstance(self.byte_size, bool) or not isinstance(self.byte_size, int):
                _invalid_type(self.byte_size, "byte_size", "a non-negative integer")
            if self.byte_size < 0:
                raise CatalogDefinitionError("byte_size must be non-negative")
        object.__setattr__(self, "license", _optional_text(self.license, "license"))
        object.__setattr__(self, "role", _optional_text(self.role, "role"))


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

    def __post_init__(self) -> None:
        _Record.__post_init__(self)
        language = _text(self.language, "language")
        if language not in _LANGUAGES:
            raise CatalogDefinitionError(f"language must be one of {', '.join(_LANGUAGES)}")
        object.__setattr__(self, "language", language)
        object.__setattr__(
            self, "resource", _ref(self.resource, self.namespace, CatalogKind.RESOURCE, "resource")
        )
        object.__setattr__(self, "namespaces", _text_array(self.namespaces, "namespaces"))
        object.__setattr__(
            self, "engine_settings", _native_table(self.engine_settings, "engine_settings")
        )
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


def _package_member(value: object) -> str:
    try:
        return validate_archive_entry(_text(value, "package_members"))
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

    def __post_init__(self) -> None:
        _Record.__post_init__(self)
        representation = _text(self.representation, "representation")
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
        members = _array(self.package_members, "package_members")
        object.__setattr__(
            self, "package_members", tuple(_package_member(value) for value in members)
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
_ACTION_FIELD_TYPES: dict[str, tuple[type, ...]] = {
    "schema": (str,),
    "select": (str,),
    "importer": (str,),
    "input": (str,),
    "from": (str,),
    "adapter": (str,),
    "name": (str,),
    "transform": (str,),
    "output": (str,),
    "destination": (str,),
    "mode": (str,),
    "required": (bool,),
    "overwrite": (bool,),
    "require_valid": (bool, str),
    "options": (Mapping,),
    "settings": (Mapping,),
    "capability_fallback": (Mapping,),
}


def _action_value(key: str, value: object) -> ActionValue:
    if key == "actions":
        if not isinstance(value, tuple):
            _invalid_type(value, key, "a tuple of ActionSpec values")
        return tuple(_instance(item, ActionSpec, key) for item in value)
    native = _freeze(value, key, action_value=True)
    if key == "require":
        if not isinstance(native, tuple) or not all(isinstance(item, str) for item in native):
            raise CatalogDefinitionError("require must be an array of strings")
    elif not isinstance(native, _ACTION_FIELD_TYPES[key]):
        types = " or ".join(expected.__name__ for expected in _ACTION_FIELD_TYPES[key])
        raise CatalogDefinitionError(f"{key} must be {types}")
    return native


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

    def __post_init__(self) -> None:
        action_id = _nonempty_text(self.id, "id")
        kind = _text(self.kind, "kind")
        if kind not in _ACTION_FIELDS:
            raise CatalogDefinitionError(f"unknown action kind {kind!r}")
        required, optional = _ACTION_FIELDS[kind]
        values: dict[str, ActionValue] = {}
        for raw_key, value in _table(self.values, "values").items():
            key = _key(raw_key, "values")
            if key not in required + optional:
                raise CatalogDefinitionError(f"unknown {kind} action field {key!r}")
            values[key] = _action_value(key, value)
        for key in required:
            if key not in values:
                raise CatalogDefinitionError(f"{kind} action requires {key!r}")
        object.__setattr__(self, "id", action_id)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "values", MappingProxyType(values))


ActionValue: TypeAlias = NativeValue | tuple[ActionSpec, ...]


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

    def __post_init__(self) -> None:
        _Record.__post_init__(self)
        object.__setattr__(
            self,
            "source_format",
            _ref(self.source_format, self.namespace, CatalogKind.FORMAT, "source_format"),
        )
        actions = tuple(
            _instance(item, ActionSpec, "actions") for item in _array(self.actions, "actions")
        )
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
        object.__setattr__(self, "actions", actions)
        object.__setattr__(self, "bindings", _text_array(self.bindings, "bindings"))
        object.__setattr__(self, "outputs", _text_array(self.outputs, "outputs"))
        object.__setattr__(self, "metadata", _scalar_table(self.metadata, "metadata"))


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

    def __post_init__(self) -> None:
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
        object.__setattr__(self, "capability", _nonempty_text(self.capability, "capability"))
        object.__setattr__(self, "fidelity", _optional_text(self.fidelity, "fidelity"))
        object.__setattr__(self, "loss", _optional_text(self.loss, "loss"))
        if self.cost is not None:
            if isinstance(self.cost, bool) or not isinstance(self.cost, (int, float)):
                _invalid_type(self.cost, "cost", "a non-negative number")
            if not self.cost >= 0:
                raise CatalogDefinitionError("cost must be non-negative")
        object.__setattr__(
            self, "required_bindings", _text_array(self.required_bindings, "required_bindings")
        )
        object.__setattr__(self, "settings", _native_table(self.settings, "settings"))


_REQUIREMENT_TARGET = {"python": "distribution", "executable": "name"}


def _requirement(value: object) -> Mapping[str, NativeScalar]:
    table = _table(value, "requirements")
    if "kind" not in table:
        raise CatalogDefinitionError("requirements must specify kind")
    kind = _text(table["kind"], "requirements.kind")
    if kind not in _REQUIREMENT_TARGET:
        raise CatalogDefinitionError("requirements.kind must be python or executable")
    target = _REQUIREMENT_TARGET[kind]
    if target not in table:
        raise CatalogDefinitionError(f"requirements for {kind} must specify {target}")
    fields = ("kind", target, "version", "incompatible_with")
    result: dict[str, NativeScalar] = {}
    for raw_key, item in table.items():
        key = _key(raw_key, "requirements")
        if key not in fields:
            raise CatalogDefinitionError(f"unknown requirements field {key!r}")
        result[key] = _nonempty_text(item, f"requirements.{key}")
    if "version" in result and "incompatible_with" not in result:
        raise CatalogDefinitionError("requirements.version requires incompatible_with")
    return MappingProxyType(result)


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderRecord(_Record):
    """Provider metadata for capability detection and reporting.

    ``kind`` is the provider-kind token, such as ``python``; the catalog
    kind is :attr:`CatalogKind.PROVIDER` on the record ID. Requirements
    and remediation describe capabilities without installing anything.
    """

    _catalog_kind: ClassVar[CatalogKind] = CatalogKind.PROVIDER
    kind: str
    distribution: str
    entry_point: str
    capabilities: tuple[str, ...]
    requirements: tuple[Mapping[str, NativeScalar], ...] = ()
    remediation: Remediation | None = None
    settings: Mapping[str, NativeValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _Record.__post_init__(self)
        kind = _text(self.kind, "kind")
        if _LOWER_TOKEN.fullmatch(kind) is None:
            raise CatalogDefinitionError("kind must be a lowercase provider-kind token")
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "distribution", _text(self.distribution, "distribution"))
        object.__setattr__(self, "entry_point", _text(self.entry_point, "entry_point"))
        capabilities = _text_array(self.capabilities, "capabilities")
        if not capabilities or len(capabilities) != len(set(capabilities)):
            raise CatalogDefinitionError("capabilities must be non-empty and have no duplicates")
        object.__setattr__(self, "capabilities", capabilities)
        requirements = _array(self.requirements, "requirements")
        object.__setattr__(self, "requirements", tuple(_requirement(item) for item in requirements))
        if self.remediation is not None:
            _instance(self.remediation, Remediation, "remediation")
        object.__setattr__(self, "settings", _native_table(self.settings, "settings"))
