"""Immutable catalog provenance, records, and profile actions."""

from __future__ import annotations

import re
from abc import abstractmethod
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import KW_ONLY, dataclass, field
from datetime import date, datetime, time
from ipaddress import AddressValueError, IPv6Address
from pathlib import PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    ClassVar,
    Literal,
    NamedTuple,
    Never,
    Protocol,
    TypeAlias,
    TypeGuard,
    cast,
    runtime_checkable,
)
from urllib.parse import urlsplit

from pyxsd.binding import BindingPolicy, ParseModes
from pyxsd.catalog.errors import (
    CatalogDefinitionError,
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
    "FormulaRecord",
    "ManifestProvenance",
    "NativeInput",
    "NativeScalar",
    "NativeValue",
    "PackageLocator",
    "ProfileRecord",
    "ProviderRecord",
    "RequirementRecord",
    "ResourceRecord",
    "SchemaAcquisition",
    "SchemaBinding",
    "SchemaRecord",
    "SchemaResolver",
    "TransformMode",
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
_LANGUAGES = ("xsd", "rng", "rnc", "dtd", "schematron", "nvdl", "json-schema")
_REPRESENTATIONS = ("xdm-document", "xdm-map", "xdm-sequence", "resource-package", "binary")
_MALFORMED_URL = re.compile(r"[#\\\x00-\x20\x7f-\U0010ffff]|%(?![A-Fa-f0-9]{2})")
_HTTPS_AUTHORITY = re.compile(
    r"(?:[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.?|\[(?P<ipv6>[A-Fa-f0-9:.]+)\])"
    r"(?::(?P<port>[0-9]+))?"
)
_NATIVE_SCALAR_TYPES = (str, int, float, bool, date, time)
_IDENTITY_FIELDS = ("namespace", "name", "revision")
_OPTIONAL_TEXT = (str, type(None))
_REF_TYPES = (CatalogRef, str)
_Path: TypeAlias = tuple[str | int, ...]


class _ReferenceField(NamedTuple):
    """One typed record reference: its constructor field and target kind.

    ``kind`` may name several kinds. ``array`` marks a sequence of references
    and ``mapping`` a named table of them. ``nested`` names the reference
    attribute of each object in the ``name`` tuple; those objects normalize
    their own references, so only the catalog's target walk reads them.
    ``member`` names the one key of the ``name`` table that holds a reference,
    which keeps its text spelling.
    """

    name: str
    kind: CatalogKind | tuple[CatalogKind, ...]
    array: bool = False
    mapping: bool = False
    nested: str | None = None
    member: str | None = None
    attribute: str | None = None

    def values(self, record: CatalogRecord) -> Iterator[tuple[object, _Path]]:
        """Yield each reference of ``record`` with its path relative to it."""
        value = getattr(record, self.name)
        if self.attribute is not None:
            if value is not None:
                yield getattr(value, self.attribute), (self.name, self.attribute)
        elif self.nested is not None:
            for index, item in enumerate(value):
                for offset, reference in enumerate(getattr(item, self.nested)):
                    yield reference, (self.name, index, self.nested, offset)
        elif self.mapping:
            for key, reference in value.items():
                yield reference, (self.name, key)
        elif self.member is not None:
            if self.member in value:
                yield value[self.member], (self.name, self.member)
        elif self.array:
            for index, reference in enumerate(value):
                yield reference, (self.name, index)
        elif value is not None:
            yield value, (self.name,)

    def write(self, record: _Record, references: Mapping[_Path, CatalogRef]) -> None:
        """Store normalized references in the field that owns them."""
        if self.mapping:
            named = {path[-1]: reference for path, reference in references.items()}
            object.__setattr__(record, self.name, MappingProxyType(named))
        elif self.array:
            object.__setattr__(record, self.name, tuple(references.values()))
        elif self.member is None and self.nested is None and references:
            object.__setattr__(record, self.name, next(iter(references.values())))


def _reference_label(path: _Path) -> str:
    """Name a reference position, such as ``steps[0]`` or ``modes[0].requirements[1]``."""
    label = ""
    previous: str | int | None = None
    for part in path:
        if isinstance(part, int):
            label += f"[{part}]"
        elif previous is None:
            label = str.__str__(part)
        elif isinstance(previous, int):
            label += f".{part}"
        else:
            label += f"[{part}]"
        previous = part
    return label


# The one table behind both the record constructors' kind checks and the
# catalog's target walk. Field order is the validation order.
_REFERENCE_FIELDS: Mapping[CatalogKind, tuple[_ReferenceField, ...]] = {
    CatalogKind.SCHEMA: (
        _ReferenceField("resource", CatalogKind.RESOURCE),
        _ReferenceField("suggested_for", CatalogKind.FORMAT, array=True),
        _ReferenceField("closure", CatalogKind.RESOURCE, array=True),
        _ReferenceField("resolver", CatalogKind.RESOURCE, attribute="resource"),
    ),
    CatalogKind.FORMAT: (
        _ReferenceField("importer", CatalogKind.TRANSFORM),
        _ReferenceField("exporter", CatalogKind.TRANSFORM),
        _ReferenceField("suggested_schemas", CatalogKind.SCHEMA, array=True),
        _ReferenceField("resource_bag", CatalogKind.RESOURCE, array=True),
    ),
    CatalogKind.PROFILE: (_ReferenceField("source_format", CatalogKind.FORMAT),),
    CatalogKind.TRANSFORM: (
        _ReferenceField("input", CatalogKind.FORMAT),
        _ReferenceField("output", CatalogKind.FORMAT),
        _ReferenceField("provider", CatalogKind.PROVIDER),
        _ReferenceField("resources", CatalogKind.RESOURCE, mapping=True),
        _ReferenceField("modes", CatalogKind.REQUIREMENT, nested="requirements"),
    ),
    CatalogKind.FORMULA: (
        _ReferenceField("input", CatalogKind.FORMAT),
        _ReferenceField("output", CatalogKind.FORMAT),
        _ReferenceField("profile", CatalogKind.PROFILE),
        _ReferenceField("resources", CatalogKind.RESOURCE, mapping=True),
        _ReferenceField("requirements", CatalogKind.REQUIREMENT, array=True),
    ),
    # The one key a requirement may reference agrees with _REQUIRES below.
    # Content resources are named by formula, transform, and schema records,
    # never wrapped in a requirement.
    CatalogKind.REQUIREMENT: (_ReferenceField("requires", CatalogKind.FORMULA, member="formula"),),
}


@contextmanager
def _prefix_path(*prefix: str | int) -> Iterator[None]:
    try:
        yield
    except (CatalogDefinitionError, CatalogIdentityError) as error:
        raise type(error)(error.message, path=prefix + error.path) from error


def _nonblank_text(value: str, label: str, path: _Path) -> str:
    text = str.__str__(value)
    if not text.strip():
        raise CatalogDefinitionError(f"{label} must be a nonblank string", path=path)
    return text


def _optional_text(value: str | None, label: str) -> str | None:
    return None if value is None else _nonblank_text(value, label, (label,))


def _text_array(value: Sequence[str], label: str) -> tuple[str, ...]:
    return tuple(_nonblank_text(item, label, (label, index)) for index, item in enumerate(value))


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


@dataclass(frozen=True, slots=True)
class _OptionalShape:
    shape: _Shape


# In a shape, None allows native TOML data of any shape.
_Shape: TypeAlias = type | tuple[type, ...] | _ArrayOf | _TableOf | _OptionalShape | None
_NATIVE_TABLE = _TableOf()
_NATIVE_ARRAY = _ArrayOf(None)
_SCALAR_TABLE = _TableOf(_NATIVE_SCALAR_TYPES)


class _Argument(NamedTuple):
    label: str
    value: object
    shape: _Shape
    path: _Path
    report_misplaced_actions: bool


class _ArgumentTypes:
    """Collect the first type mismatch, with non-native values taking precedence."""

    def __init__(self) -> None:
        self.error: CatalogDefinitionError | CatalogIdentityError | None = None
        self.ancestors: set[int] = set()

    def check(
        self,
        label: str,
        value: object,
        shape: _Shape,
        path: _Path,
        *,
        report_misplaced_actions: bool = False,
    ) -> None:
        # Keep the next member of each open container on the stack. The
        # suspended iterators also retain the active cycle-detection path.
        stack = [self._check(_Argument(label, value, shape, path, report_misplaced_actions))]
        while stack:
            child = next(stack[-1], None)
            if child is None:
                stack.pop()
            else:
                stack.append(self._check(child))

    def _check(self, argument: _Argument) -> Iterator[_Argument]:
        label, value, shape, path, report_misplaced_actions = argument
        if isinstance(shape, _OptionalShape):
            if value is None:
                return
            shape = shape.shape
        if shape is None:
            if isinstance(value, Mapping):
                shape = _NATIVE_TABLE
            elif _is_array(value):
                shape = _NATIVE_ARRAY
            elif isinstance(value, _NATIVE_SCALAR_TYPES):
                return
            elif report_misplaced_actions and isinstance(value, ActionSpec):
                self._mismatch(label, "native TOML data outside group.actions", path)
                return
            else:
                raise TypeError(f"{label} must contain native TOML values")

        if isinstance(shape, _TableOf):
            if isinstance(value, Mapping):
                yield from self._table(
                    label, value, shape, path, report_misplaced_actions=report_misplaced_actions
                )
                return
            expected = "a table"
        elif isinstance(shape, _ArrayOf):
            if _is_array(value) and isinstance(value, shape.container):
                yield from self._array(
                    label,
                    value,
                    shape.item,
                    path,
                    report_misplaced_actions=report_misplaced_actions,
                )
                return
            expected = "a tuple" if shape.container is tuple else "an array"
        else:
            types = cast(
                tuple[type, ...],
                shape if isinstance(shape, tuple) else (shape,),
            )
            if isinstance(value, types) and (type(value) is not bool or bool in types):
                return
            names = ("string" if cls is str else cls.__name__ for cls in types)
            expected = " or ".join(names)

        # A wrong-shaped container may still contain a non-native value.
        yield _Argument(label, value, None, path, report_misplaced_actions)
        self._mismatch(label, expected, path)

    def _mismatch(self, label: str, expected: str, path: _Path) -> None:
        if self.error is None:
            error = CatalogIdentityError if label in _IDENTITY_FIELDS else CatalogDefinitionError
            self.error = error(f"{label} must be {expected}", path=path)

    def _enter(self, label: str, value: object) -> None:
        if id(value) in self.ancestors:
            raise TypeError(f"{label} contains a cycle")
        self.ancestors.add(id(value))

    def _table(
        self,
        label: str,
        value: Mapping[object, object],
        shape: _TableOf,
        path: _Path,
        *,
        report_misplaced_actions: bool,
    ) -> Iterator[_Argument]:
        self._enter(label, value)
        if shape is _REQUIREMENT_TABLE:
            shape = self._requirement_shape(value, path)
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{label} keys must be strings")
            member = str.__str__(key)
            member_shape = shape.fields.get(member, shape.item)
            # Malformed group members must be TOML-representable in their entirety.
            yield _Argument(
                f"{label}.{member}",
                item,
                member_shape,
                (*path, member),
                report_misplaced_actions and member_shape is not _GROUP_ACTIONS,
            )
        self.ancestors.remove(id(value))

    def _requirement_shape(self, value: Mapping[object, object], path: _Path) -> _TableOf:
        kind = value.get("kind")
        if not isinstance(kind, str):
            return _REQUIREMENT_TABLE
        kind = str.__str__(kind)
        if kind not in _REQUIREMENT_TABLES:
            return _REQUIREMENT_TABLE
        expected = _REQUIREMENT_KEYS[kind]
        if self.error is None:
            for key in value:
                if isinstance(key, str) and str.__str__(key) not in expected:
                    self.error = _unknown_requirement(str.__str__(key), expected, path)
                    break
        # Unknown-key values still get checked for native representability;
        # their types cannot replace the key diagnostic for native input.
        return _REQUIREMENT_TABLES[kind]

    def _array(
        self,
        label: str,
        value: Sequence[object],
        shape: _Shape,
        path: _Path,
        *,
        report_misplaced_actions: bool,
    ) -> Iterator[_Argument]:
        self._enter(label, value)
        for index, item in enumerate(value):
            yield _Argument(label, item, shape, (*path, index), report_misplaced_actions)
        self.ancestors.remove(id(value))

    def finish(self) -> None:
        if self.error is not None:
            raise self.error


def _check_types(value: object, **fields: _Shape) -> None:
    check = _ArgumentTypes()
    for label, shape in fields.items():
        check.check(label, getattr(value, label), shape, (label,))
    check.finish()


def _scalar(value: NativeScalar) -> NativeScalar:
    return str.__str__(value) if isinstance(value, str) else value


@dataclass(frozen=True, slots=True)
class _FreezeContainer:
    keys: tuple[str, ...] | None
    count: int


def _freeze(value: NativeInput) -> NativeValue:
    """Own native data in postorder without using the Python call stack."""
    pending: list[NativeInput | _FreezeContainer] = [value]
    frozen: list[NativeValue] = []
    while pending:
        item = pending.pop()
        if isinstance(item, _FreezeContainer):
            start = len(frozen) - item.count
            children = frozen[start:]
            del frozen[start:]
            if item.keys is None:
                frozen.append(tuple(children))
            else:
                frozen.append(MappingProxyType(dict(zip(item.keys, children, strict=True))))
        elif isinstance(item, _NATIVE_SCALAR_TYPES):
            frozen.append(_scalar(item))
        elif isinstance(item, Mapping):
            members = tuple(item.items())
            keys = tuple(str.__str__(key) for key, _ in members)
            pending.append(_FreezeContainer(keys, len(members)))
            pending.extend(child for _, child in reversed(members))
        else:
            array = tuple(item)
            pending.append(_FreezeContainer(None, len(array)))
            pending.extend(reversed(array))
    return frozen[0]


def _native_table(value: Mapping[str, NativeInput]) -> Mapping[str, NativeValue]:
    return cast(Mapping[str, NativeValue], _freeze(value))


def _freeze_extensions(
    value: Mapping[str, Mapping[str, NativeInput]],
) -> Mapping[str, Mapping[str, NativeValue]]:
    return cast(Mapping[str, Mapping[str, NativeValue]], _freeze(value))


def _scalar_table(value: Mapping[str, NativeScalar]) -> Mapping[str, NativeScalar]:
    return MappingProxyType({str.__str__(key): _scalar(item) for key, item in value.items()})


def _sha256(value: str, label: str) -> str:
    digest = str.__str__(value)
    if _DIGEST.fullmatch(digest) is None:
        raise CatalogDefinitionError(
            f"{label} must contain exactly 64 lowercase hex digits", path=(label,)
        )
    return digest


def _media_type(value: str) -> str:
    text = str.__str__(value).strip()
    if _MEDIA_TYPE.fullmatch(text) is None:
        raise CatalogDefinitionError(
            "media_type must be an ASCII type/subtype without parameters", path=("media_type",)
        )
    return text.lower()


def _manifest_id(value: str, path: _Path = ()) -> str:
    """Return a clean package-relative POSIX logical manifest identity."""
    identity = str.__str__(value)
    if (
        not identity.strip()
        or identity.startswith("/")
        or "\\" in identity
        or "\0" in identity
        or any(part in ("", ".", "..") for part in identity.split("/"))
    ):
        raise CatalogDefinitionError(
            "manifest_id must be a nonblank package-relative POSIX identity", path=path
        )
    return identity


def validate_archive_entry(value: str) -> str:
    """Return a canonical relative POSIX archive name.

    Empty, dot, and parent segments, backslashes, and NUL are forbidden.
    Invalid names raise :exc:`CatalogDefinitionError`; non-native values
    raise :exc:`TypeError`.
    """
    check = _ArgumentTypes()
    check.check("archive_entry", value, str, ("archive_entry",))
    check.finish()
    name = str.__str__(value)
    if "\\" in name or "\0" in name or any(part in ("", ".", "..") for part in name.split("/")):
        raise CatalogDefinitionError(
            "archive_entry must be a canonical relative POSIX name", path=("archive_entry",)
        )
    return name


def _valid_port(text: str) -> bool:
    """Check a decimal port lexically, without an integer-digit limit."""
    digits = text.lstrip("0")
    return len(digits) <= 5 and int(digits or "0") <= 65535


def _resource_url(value: str) -> str:
    url = str.__str__(value)
    message = "url must be a valid absolute HTTPS URL with a host and no userinfo or fragment"
    if _MALFORMED_URL.search(url):
        raise CatalogDefinitionError(message, path=("url",))
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise CatalogDefinitionError(message, path=("url",)) from exc
    authority = _HTTPS_AUTHORITY.fullmatch(parts.netloc)
    if parts.scheme.lower() != "https" or authority is None:
        raise CatalogDefinitionError(message, path=("url",))
    port = authority["port"]
    if port is not None and not _valid_port(port):
        raise CatalogDefinitionError(message, path=("url",))
    ipv6 = authority["ipv6"]
    if ipv6 is not None:
        try:
            IPv6Address(ipv6)
        except AddressValueError as exc:
            raise CatalogDefinitionError(message, path=("url",)) from exc
    return url


def _resource_path(value: str) -> str:
    path = str.__str__(value)
    if not path or "\0" in path or ".." in re.split(r"[/\\]", path):
        raise CatalogDefinitionError(
            "path must be non-empty and contain no NUL or parent segment", path=("path",)
        )
    return path


def _absolute_path(value: str) -> bool:
    """Return whether a resource path is absolute under POSIX or Windows rules.

    Drive-relative (``C:name``) and rooted (``\\\\name``, ``/name``) Windows
    forms count as absolute: a host would resolve each of them outside the
    package that declared it, whichever platform reads the manifest.
    """
    windows = PureWindowsPath(value)
    return PurePosixPath(value).is_absolute() or bool(windows.drive) or bool(windows.root)


def _package_relative_path(path: str, provenance: ManifestProvenance | None) -> None:
    """Require a package-relative path for a resource of a package-backed manifest.

    A package-backed manifest resolves ``path`` through its package anchor, so
    an absolute path could only name a host file outside that package. Local
    file manifests and records built in code keep their host paths.

    :raises CatalogDefinitionError: ``provenance`` is package-backed and ``path``
        is absolute under POSIX or Windows rules.
    """
    if provenance is not None and provenance.package is not None and _absolute_path(path):
        raise CatalogDefinitionError(
            "path must be package-relative for a package-backed manifest resource",
            path=("path",),
        )


def _target_kinds(kind: CatalogKind | tuple[CatalogKind, ...]) -> tuple[CatalogKind, ...]:
    return (kind,) if isinstance(kind, CatalogKind) else kind


def _ref(
    value: _RefInput,
    namespace: str | None,
    kind: CatalogKind | tuple[CatalogKind, ...],
    label: str,
    *indices: str | int,
) -> CatalogRef:
    if isinstance(value, str):
        try:
            ref = CatalogRef.parse(value, default_namespace=namespace)
        except CatalogIdentityError as exc:
            raise CatalogDefinitionError(f"{label}: {exc}", path=(label, *indices)) from exc
    else:
        ref = value
    if ref.kind not in _target_kinds(kind):
        names = " or ".join(target.value for target in _target_kinds(kind))
        raise CatalogDefinitionError(
            f"{label} must refer to a {names} record", path=(label, *indices)
        )
    return ref


def _refs(
    value: Sequence[_RefInput],
    namespace: str | None,
    kind: CatalogKind | tuple[CatalogKind, ...],
    label: str,
) -> tuple[CatalogRef, ...]:
    return tuple(_ref(ref, namespace, kind, label, index) for index, ref in enumerate(value))


def _normalize_references(record: _Record) -> None:
    """Check and normalize the record's typed references from the shared table."""
    for reference_field in _REFERENCE_FIELDS.get(record._catalog_kind, ()):
        if reference_field.attribute is not None:
            continue
        normalized = {
            path: _ref(
                cast(_RefInput, value),
                record.namespace,
                reference_field.kind,
                reference_field.name,
                *path[1:],
            )
            for value, path in reference_field.values(record)
        }
        reference_field.write(record, normalized)


def _text_value(value: object, label: str, path: _Path) -> str:
    """Return a plain nonblank string or raise :exc:`CatalogDefinitionError`."""
    if not isinstance(value, str) or not value.strip():
        raise CatalogDefinitionError(f"{label} must be a nonblank string", path=path)
    return str.__str__(value)


def _named(values: Mapping[str, object], label: str) -> dict[str, object]:
    """Copy a named table, requiring nonblank names that occur once."""
    result: dict[str, object] = {}
    for raw_name, item in values.items():
        name = _text_value(raw_name, f"{label} name", (label, str.__str__(raw_name)))
        if name in result:
            raise CatalogDefinitionError(f"duplicate {label} name {name!r}", path=(label, name))
        result[name] = item
    return result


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
            raise CatalogDefinitionError("anchor must be a dotted module name", path=("anchor",))
        directory = str.__str__(self.directory)
        if directory.startswith("/") or "\\" in directory or "\0" in directory:
            raise CatalogDefinitionError(
                "directory must be a package-relative POSIX directory", path=("directory",)
            )
        if ".." in directory.split("/"):
            raise CatalogDefinitionError(
                "directory must not contain a parent segment", path=("directory",)
            )
        object.__setattr__(self, "anchor", anchor)
        object.__setattr__(self, "directory", directory)


@dataclass(frozen=True, slots=True)
class ManifestProvenance:
    """Evidence identifying the source and bytes of a manifest.

    Text fields are nonblank strings. ``sha256`` is 64 lowercase hex digits,
    ``manifest_revision`` is an identity token, and ``manifest_id`` is the
    clean package-relative POSIX logical identity declared by the manifest.
    At most one of the local ``base_directory`` and the
    :class:`PackageLocator` ``package`` may be set. ``manifest_path`` records
    the physical manifest location as diagnostic evidence rather than logical
    identity, and ``distribution_version`` is informational.

    :raises CatalogDefinitionError: A native value violates an evidence rule.
    :raises TypeError: A value has an unsupported Python type.
    """

    source_id: str
    _: KW_ONLY
    sha256: str
    manifest_revision: str
    manifest_id: str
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
            manifest_id=str,
            base_directory=_OPTIONAL_TEXT,
            package=(PackageLocator, type(None)),
            distribution=_OPTIONAL_TEXT,
            distribution_version=_OPTIONAL_TEXT,
            entry_point=_OPTIONAL_TEXT,
            manifest_path=_OPTIONAL_TEXT,
        )
        object.__setattr__(
            self, "source_id", _nonblank_text(self.source_id, "source_id", ("source_id",))
        )
        object.__setattr__(self, "sha256", _sha256(self.sha256, "sha256"))
        with _prefix_path("manifest_revision"):
            revision = _token(
                self.manifest_revision, "manifest_revision", error=CatalogDefinitionError
            )
        object.__setattr__(self, "manifest_revision", revision)
        with _prefix_path("manifest_id"):
            manifest_id = _manifest_id(self.manifest_id, ())
        object.__setattr__(self, "manifest_id", manifest_id)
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
        for label in _IDENTITY_FIELDS:
            with _prefix_path(label):
                object.__setattr__(self, label, _token(getattr(self, label), label))
        object.__setattr__(self, "description", str.__str__(self.description))
        object.__setattr__(
            self,
            "extension_data",
            _freeze_extensions(self.extension_data),
        )

    @property
    def id(self) -> CatalogId:
        """Return the canonical identifier computed from the record's identity fields."""
        return CatalogId(self.namespace, self._catalog_kind, self.name, self.revision)


@dataclass(frozen=True, slots=True, kw_only=True)
class ResourceRecord(_Record):
    """A checksummed resource at exactly one HTTPS URL or local path.

    The absolute HTTPS URL must have a valid host and no userinfo or fragment;
    a local path cannot contain NUL or parent segments. A resource declared by
    a package-backed manifest must use a package-relative path, because an
    absolute path of any platform's spelling could only name a host file
    outside the package; local file manifests and records built in code may
    name an absolute host path. Digests are 64 lowercase
    hex digits. ``entry_sha256`` requires a canonical POSIX ``archive_entry``.
    ``media_type`` is a normalized ASCII type/subtype without parameters,
    ``byte_size`` is a non-negative integer excluding booleans, and optional
    license and role text must be nonblank. Extension tables accept native
    data including dictionaries and lists; all containers are copied and frozen.

    :raises CatalogIdentityError: An identity part is not a valid token.
    :raises CatalogDefinitionError: A native value violates a resource rule,
        or a package-backed record declares an absolute path.
    :raises TypeError: A value has an unsupported Python type.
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
            path = _resource_path(self.path)
            _package_relative_path(path, self.provenance)
            object.__setattr__(self, "path", path)
        object.__setattr__(self, "sha256", _sha256(self.sha256, "sha256"))
        object.__setattr__(self, "media_type", _media_type(self.media_type))
        if self.archive_entry is not None:
            object.__setattr__(self, "archive_entry", validate_archive_entry(self.archive_entry))
        if self.entry_sha256 is not None:
            object.__setattr__(self, "entry_sha256", _sha256(self.entry_sha256, "entry_sha256"))
        if self.byte_size is not None and self.byte_size < 0:
            raise CatalogDefinitionError("byte_size must be non-negative", path=("byte_size",))
        object.__setattr__(self, "license", _optional_text(self.license, "license"))
        object.__setattr__(self, "role", _optional_text(self.role, "role"))
        if (self.url is None) == (self.path is None):
            raise CatalogDefinitionError("resource requires exactly one of url or path", path=())
        if self.entry_sha256 is not None and self.archive_entry is None:
            raise CatalogDefinitionError(
                "entry_sha256 requires an archive_entry", path=("archive_entry",)
            )


_BINDING_PRESETS: Mapping[str, str] = {
    "strict": "STRICT",
    "lax": "LAX",
    "namespaced": "NAMESPACED",
    "lax-namespaced": "LAX_NAMESPACED",
}
_BINDING_FIELDS: Mapping[str, tuple[str, ...]] = {
    "invalid_value": ("drop", "raw"),
    "unresolved_type": ("error", "generic"),
    "undeclared_content": ("error", "generic"),
    "whitespace": ("xsd", "compat"),
    "namespaces": ("legacy", "strict"),
    "facets": ("strict", "off"),
}


@dataclass(frozen=True, slots=True)
class SchemaBinding:
    """Declarative XSD binding preset and per-field overrides.

    ``preset`` is ``strict``, ``lax``, ``namespaced``, or ``lax-namespaced``.
    ``overrides`` keys are :class:`~pyxsd.binding.BindingPolicy` fields and
    values must be valid for that field. :meth:`to_policy` builds the frozen
    policy passed to :meth:`pyxsd.Schema.compile`.

    :raises CatalogDefinitionError: The preset or an override is invalid.
    :raises TypeError: A value has an unsupported Python type.
    """

    preset: Literal["strict", "lax", "namespaced", "lax-namespaced"] = "namespaced"
    overrides: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _check_types(self, preset=str, overrides=_TableOf(str))
        preset = str.__str__(self.preset)
        if preset not in _BINDING_PRESETS:
            raise CatalogDefinitionError(
                "binding preset must be one of strict, lax, namespaced, lax-namespaced",
                path=("preset",),
            )
        normalized: dict[str, str] = {}
        for raw_key, raw_value in self.overrides.items():
            key = str.__str__(raw_key)
            value = str.__str__(raw_value)
            if key not in _BINDING_FIELDS:
                raise CatalogDefinitionError(
                    f"unknown binding override {key!r}; expected keys: "
                    + ", ".join(_BINDING_FIELDS),
                    path=("overrides", key),
                )
            allowed = _BINDING_FIELDS[key]
            if value not in allowed:
                raise CatalogDefinitionError(
                    f"binding override {key} must be one of {', '.join(allowed)}",
                    path=("overrides", key),
                )
            normalized[key] = value
        object.__setattr__(self, "preset", preset)
        object.__setattr__(self, "overrides", MappingProxyType(normalized))

    def to_policy(self) -> BindingPolicy:
        """Return the :class:`~pyxsd.binding.BindingPolicy` this binding selects."""
        preset = getattr(ParseModes, _BINDING_PRESETS[self.preset])
        if not self.overrides:
            return preset
        return preset.replace(**dict(self.overrides))


def _https_origin(value: str, path: _Path) -> str:
    """Validate and canonicalize one bare HTTPS origin."""
    origin = str.__str__(value)
    message = "origins must contain HTTPS origins without path, query, fragment, or userinfo"
    if _MALFORMED_URL.search(origin):
        raise CatalogDefinitionError(message, path=path)
    try:
        parts = urlsplit(origin)
    except ValueError as exc:
        raise CatalogDefinitionError(message, path=path) from exc
    authority = _HTTPS_AUTHORITY.fullmatch(parts.netloc)
    if (
        parts.scheme.lower() != "https"
        or authority is None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise CatalogDefinitionError(message, path=path)
    port = authority["port"]
    if port is not None and (not _valid_port(port) or int(port) == 0):
        raise CatalogDefinitionError(message, path=path)
    ipv6 = authority["ipv6"]
    if ipv6 is not None:
        try:
            IPv6Address(ipv6)
        except AddressValueError as exc:
            raise CatalogDefinitionError(message, path=path) from exc
    host = parts.hostname
    assert host is not None, "matched HTTPS authority has a host"
    display = f"[{host}]" if ":" in host else host
    if port is not None and int(port) != 443:
        display = f"{display}:{int(port)}"
    return f"https://{display}"


@dataclass(frozen=True, slots=True)
class SchemaAcquisition:
    """Declared HTTPS origins and response-byte limit for explicit fetching.

    ``origins`` are canonical bare HTTPS origins and ``max_response_bytes`` is
    an optional positive response-byte limit. A remote closure needs both for
    the convenience fetch; inspection alone never fetches.

    :raises CatalogDefinitionError: An origin or response limit is invalid.
    :raises TypeError: A value has an unsupported Python type.
    """

    origins: tuple[str, ...] = ()
    max_response_bytes: int | None = None

    def __post_init__(self) -> None:
        _check_types(
            self,
            origins=_ArrayOf(str),
            max_response_bytes=(int, type(None)),
        )
        normalized: list[str] = []
        seen: set[str] = set()
        for index, raw in enumerate(self.origins):
            origin = _https_origin(raw, ("origins", index))
            if origin in seen:
                raise CatalogDefinitionError(
                    f"duplicate acquisition origin {origin!r}",
                    path=("origins", index),
                )
            seen.add(origin)
            normalized.append(origin)
        if self.max_response_bytes is not None and self.max_response_bytes <= 0:
            raise CatalogDefinitionError(
                "max_response_bytes must be a positive integer",
                path=("max_response_bytes",),
            )
        object.__setattr__(self, "origins", tuple(normalized))


@dataclass(frozen=True, slots=True)
class SchemaResolver:
    """Declarative location resolver naming one pinned catalog resource.

    ``kind`` is currently ``oasis-xml-catalog``. ``resource`` refers to a
    resource record whose URL supplies the upstream base URI, or whose local
    path uses the explicit ``base_uri`` when declared.

    :raises CatalogDefinitionError: The resolver kind or fields are invalid.
    :raises TypeError: A value has an unsupported Python type.
    """

    kind: str
    resource: CatalogRef | str | None = None
    base_uri: str | None = None

    def __post_init__(self) -> None:
        _check_types(
            self,
            kind=str,
            resource=(*_REF_TYPES, type(None)),
            base_uri=_OPTIONAL_TEXT,
        )
        kind = str.__str__(self.kind)
        if kind != "oasis-xml-catalog":
            raise CatalogDefinitionError(
                f"unsupported resolver kind {kind!r}; supported kind is oasis-xml-catalog",
                path=("kind",),
            )
        if self.resource is None:
            raise CatalogDefinitionError("resolver requires a resource", path=("resource",))
        if isinstance(self.resource, str) and not self.resource.strip():
            raise CatalogDefinitionError("resource must be a nonblank string", path=("resource",))
        if isinstance(self.resource, CatalogRef) and self.resource.kind is not CatalogKind.RESOURCE:
            raise CatalogDefinitionError(
                "resource must refer to a resource record", path=("resource",)
            )
        base_uri = (
            None
            if self.base_uri is None
            else _nonblank_text(self.base_uri, "base_uri", ("base_uri",))
        )
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "base_uri", base_uri)


@dataclass(frozen=True, slots=True, kw_only=True)
class SchemaRecord(_Record):
    """A schema grammar, ordered resource closure, and direct-compile recipe.

    ``language`` is ``xsd``, ``rng``, ``rnc``, ``dtd``, ``schematron``, ``nvdl``, or
    ``json-schema``. Reference values take a :class:`CatalogRef` or a string
    parsed relative to this namespace; ``resource`` refers to the entry
    resource and ``suggested_for`` to formats. ``closure`` is the ordered
    complete resource closure, defaulting to the entry resource alone, and
    must include the entry resource exactly once. ``binding`` selects an XSD
    binding policy, ``acquisition`` declares explicit-fetch origins and limits,
    ``resolver`` names a declarative location resolver, and ``extensions`` may
    reference the existing declared default extension selection with
    ``"declared"``. ``engine_settings`` and ``extension_data`` accept native
    TOML data, copied and frozen.

    :raises CatalogIdentityError: An identity part is not a valid token.
    :raises CatalogDefinitionError: A native value violates a schema rule.
    :raises TypeError: A value has an unsupported Python type.
    """

    _catalog_kind: ClassVar[CatalogKind] = CatalogKind.SCHEMA
    language: str
    resource: CatalogRef
    namespaces: tuple[str, ...] = ()
    engine_settings: Mapping[str, NativeValue] = field(default_factory=dict)
    suggested_for: tuple[CatalogRef, ...] = ()
    closure: tuple[CatalogRef, ...] | None = None
    binding: SchemaBinding | None = None
    acquisition: SchemaAcquisition | None = None
    resolver: SchemaResolver | None = None
    extensions: str | None = None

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
            closure: Sequence[_RefInput] | None = None,
            binding: SchemaBinding | None = None,
            acquisition: SchemaAcquisition | None = None,
            resolver: SchemaResolver | None = None,
            extensions: str | None = None,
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
            closure=_OptionalShape(_ArrayOf(_REF_TYPES)),
            binding=(SchemaBinding, type(None)),
            acquisition=(SchemaAcquisition, type(None)),
            resolver=(SchemaResolver, type(None)),
            extensions=_OPTIONAL_TEXT,
        )
        _Record.__post_init__(self)
        language = str.__str__(self.language)
        if language not in _LANGUAGES:
            raise CatalogDefinitionError(
                f"language must be one of {', '.join(_LANGUAGES)}", path=("language",)
            )
        object.__setattr__(self, "language", language)
        if self.closure is None:
            object.__setattr__(self, "closure", (self.resource,))
        _normalize_references(self)
        closure = tuple(cast(tuple[CatalogRef, ...], self.closure))
        seen: set[CatalogRef] = set()
        for index, reference in enumerate(closure):
            if reference in seen:
                raise CatalogDefinitionError(
                    f"closure contains duplicate resource {reference}", path=("closure", index)
                )
            seen.add(reference)
        if not closure or (
            self.resource.revision is not None
            and all(reference.revision is not None for reference in closure)
            and self.resource not in seen
        ):
            raise CatalogDefinitionError(
                "closure must include the schema entry resource exactly once",
                path=("closure",),
            )
        object.__setattr__(self, "closure", closure)
        if self.binding is not None and language != "xsd":
            raise CatalogDefinitionError(
                f"binding is not supported for schema language {language!r}",
                path=("binding",),
            )
        if self.extensions is not None:
            if language == "dtd":
                raise CatalogDefinitionError(
                    "dtd: extensions are unsupported", path=("extensions",)
                )
            extension_ref = _nonblank_text(self.extensions, "extensions", ("extensions",))
            if extension_ref != "declared":
                raise CatalogDefinitionError(
                    "extensions must refer to the existing declared default selection as 'declared'",
                    path=("extensions",),
                )
            object.__setattr__(self, "extensions", extension_ref)
        if self.resolver is not None:
            resource_ref = _ref(
                cast(_RefInput, self.resolver.resource),
                self.namespace,
                CatalogKind.RESOURCE,
                "resolver",
                "resource",
            )
            object.__setattr__(
                self,
                "resolver",
                SchemaResolver(
                    self.resolver.kind,
                    resource=resource_ref,
                    base_uri=self.resolver.base_uri,
                ),
            )
        object.__setattr__(self, "namespaces", _text_array(self.namespaces, "namespaces"))
        object.__setattr__(self, "engine_settings", _native_table(self.engine_settings))


def _extension(value: str, index: int) -> str:
    extension = value.removeprefix(".").lower()
    if _LOWER_TOKEN.fullmatch(extension) is None:
        raise CatalogDefinitionError(
            "extensions must contain valid file suffixes", path=("extensions", index)
        )
    return extension


def _package_member(value: str, index: int) -> str:
    try:
        return validate_archive_entry(value)
    except CatalogDefinitionError as exc:
        raise CatalogDefinitionError(
            f"package_members: {exc}", path=("package_members", index)
        ) from exc


def _package_members(values: Sequence[str]) -> tuple[str, ...]:
    members = tuple(_package_member(value, index) for index, value in enumerate(values))
    seen: set[str] = set()
    for index, member in enumerate(members):
        if member in seen:
            raise CatalogDefinitionError(
                f"duplicate package_members entry {member!r}", path=("package_members", index)
            )
        seen.add(member)
    return members


@dataclass(frozen=True, slots=True, kw_only=True)
class FormatRecord(_Record):
    """A format representation and optional media and document selectors.

    ``representation`` is ``xdm-document``, ``xdm-map``, ``xdm-sequence``,
    ``resource-package``, or ``binary``. The optional media type is a
    normalized ASCII type/subtype without parameters. Selectors accept lists
    of nonblank strings. File suffixes lose one leading dot, are lowercased,
    and must be ASCII tokens. Package members are canonical POSIX names.
    Importers and exporters refer to
    transforms; suggested schemas and resource bag entries accept lists of
    references to their named kinds. Reference strings are parsed relative
    to this namespace. Extension tables accept dictionaries and lists of
    native data, copied into read-only containers.

    :raises CatalogIdentityError: An identity part is not a valid token.
    :raises CatalogDefinitionError: A native value violates a format rule.
    :raises TypeError: A value has an unsupported Python type.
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
                f"representation must be one of {', '.join(_REPRESENTATIONS)}",
                path=("representation",),
            )
        object.__setattr__(self, "representation", representation)
        if self.media_type is not None:
            object.__setattr__(self, "media_type", _media_type(self.media_type))
        extensions = _text_array(self.extensions, "extensions")
        object.__setattr__(
            self,
            "extensions",
            tuple(_extension(value, index) for index, value in enumerate(extensions)),
        )
        object.__setattr__(
            self, "root_namespaces", _text_array(self.root_namespaces, "root_namespaces")
        )
        object.__setattr__(
            self, "root_local_names", _text_array(self.root_local_names, "root_local_names")
        )
        object.__setattr__(
            self,
            "package_members",
            _package_members(self.package_members),
        )
        _normalize_references(self)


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
        return _nonblank_text(value, key, (key,))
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
            _ACTION_VALUE_SHAPES.get(str.__str__(self.kind), _ACTION_VALUES)
            if isinstance(self.kind, str)
            else _ACTION_VALUES
        )
        check = _ArgumentTypes()
        check.check("id", self.id, str, ("id",))
        check.check("kind", self.kind, str, ("kind",))
        has_table = isinstance(self.values, Mapping)
        check.check(
            "values",
            self.values,
            shape,
            () if has_table else ("values",),
            report_misplaced_actions=has_table,
        )
        check.finish()

        action_id = _nonblank_text(self.id, "id", ("id",))
        kind = str.__str__(self.kind)
        if kind not in _ACTION_FIELDS:
            raise CatalogDefinitionError(f"unknown action kind {kind!r}", path=("kind",))
        required, optional = _ACTION_FIELDS[kind]
        values: dict[str, ActionValue] = {}
        for raw_key, value in self.values.items():
            key = str.__str__(raw_key)
            if key in required + optional:
                values[key] = _action_value(key, value)
        for key in map(str.__str__, self.values):
            if key not in values:
                expected = ", ".join(("id", "kind", *required, *optional))
                raise CatalogDefinitionError(
                    f"unknown {kind} action field {key!r}; expected keys: {expected}", path=(key,)
                )
        for key in required:
            if key not in values:
                raise CatalogDefinitionError(f"{kind} action requires {key!r}", path=(key,))
        object.__setattr__(self, "id", action_id)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "values", MappingProxyType(values))


ActionValue: TypeAlias = NativeValue | tuple[ActionSpec, ...]
ActionInput: TypeAlias = NativeInput | tuple[ActionSpec, ...]
_ACTION_VALUES = _TableOf(fields=_ACTION_FIELD_TYPES)
_GROUP_ACTIONS = _ArrayOf(ActionSpec, tuple)
_KNOWN_ACTION_FIELD_TYPES = {**_ACTION_FIELD_TYPES, "actions": _GROUP_ACTIONS}
_ACTION_VALUE_SHAPES = {
    kind: _TableOf(fields={key: _KNOWN_ACTION_FIELD_TYPES[key] for key in (*required, *optional)})
    for kind, (required, optional) in _ACTION_FIELDS.items()
}


@dataclass(frozen=True, slots=True, kw_only=True)
class ProfileRecord(_Record):
    """A profile for a source format and its ordered action tree.

    The source format takes a :class:`CatalogRef` or a string parsed relative
    to this namespace. Actions accept an ordered list of :class:`ActionSpec`
    objects, possibly empty, with IDs unique throughout the tree. Bindings
    and outputs accept lists of nonblank strings. ``metadata`` is a mapping of
    native scalars, and ``extension_data`` maps extension namespaces to native
    tables. All containers are copied and frozen.

    :raises CatalogIdentityError: An identity part is not a valid token.
    :raises CatalogDefinitionError: A native value violates a profile rule.
    :raises TypeError: A value has an unsupported Python type.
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
        _normalize_references(self)
        actions = tuple(self.actions)
        object.__setattr__(self, "actions", actions)
        object.__setattr__(self, "bindings", _text_array(self.bindings, "bindings"))
        object.__setattr__(self, "outputs", _text_array(self.outputs, "outputs"))
        object.__setattr__(self, "metadata", _scalar_table(self.metadata))
        seen: set[str] = set()
        pending: list[tuple[ActionSpec, _Path]] = [
            (action, ("actions", index)) for index, action in enumerate(actions)
        ]
        pending.reverse()
        while pending:
            action, path = pending.pop()
            if action.id in seen:
                raise CatalogDefinitionError(
                    f"actions contains duplicate action ID {action.id!r}", path=path
                )
            seen.add(action.id)
            if action.kind == "group":
                children = cast(tuple[ActionSpec, ...], action.values["actions"])
                pending.extend(
                    (children[index], (*path, "actions", index))
                    for index in reversed(range(len(children)))
                )


_Transport = Literal["in-process", "cli", "runner", "http"]
_TRANSPORTS: tuple[_Transport, ...] = ("in-process", "cli", "runner", "http")


@dataclass(frozen=True, slots=True)
class TransformMode:
    """One transport a transform declares and the requirements it needs.

    ``transport`` is ``in-process``, ``cli``, ``runner``, or ``http``.
    ``requirements`` keeps its order and takes :class:`CatalogRef` values or
    absolute reference strings of requirements. Direct construction does not
    resolve relative strings; a manifest reader resolves relative strings
    against the manifest namespace before constructing a mode.

    :raises CatalogDefinitionError: The transport is unknown or a reference
        names another kind.
    :raises TypeError: A value has an unsupported Python type.
    """

    transport: Literal["in-process", "cli", "runner", "http"]
    requirements: tuple[CatalogRef, ...] = ()

    if TYPE_CHECKING:

        def __init__(
            self,
            transport: Literal["in-process", "cli", "runner", "http"],
            requirements: Sequence[_RefInput] = (),
        ) -> None: ...

    def __post_init__(self) -> None:
        check = _ArgumentTypes()
        check.check("transport", self.transport, str, ("transport",))
        check.check("requirements", self.requirements, _ArrayOf(_REF_TYPES), ("requirements",))
        check.finish()
        transport = next((name for name in _TRANSPORTS if str.__eq__(name, self.transport)), None)
        if transport is None:
            raise CatalogDefinitionError(
                "transport must be one of in-process, cli, runner, http", path=("transport",)
            )
        object.__setattr__(self, "transport", transport)
        object.__setattr__(
            self,
            "requirements",
            _refs(self.requirements, None, CatalogKind.REQUIREMENT, "requirements"),
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class TransformRecord(_Record):
    """A capability that transforms one format into another.

    Input and output refer to formats, and ``provider`` refers to a provider;
    each takes a :class:`CatalogRef` or a string parsed relative to this
    namespace. ``cost`` is a non-negative number excluding booleans. The
    capability and any supplied fidelity or loss text must be nonblank.
    ``resources`` maps nonblank unique names to resources. ``guarantees``
    lists facts established by this transform; ``preserves`` lists properties
    it carries through unchanged. ``modes`` declares each supported
    transport at most once. An omitted or empty ``modes`` normalizes to one
    ``in-process`` mode without requirements; no other transport is implicit.
    Bindings accept lists of nonblank strings; settings and extension tables
    accept dictionaries and lists of native data, copied and frozen.

    :raises CatalogIdentityError: An identity part is not a valid token.
    :raises CatalogDefinitionError: A native value violates a transform rule.
    :raises TypeError: A value has an unsupported Python type.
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
    resources: Mapping[str, CatalogRef] = field(default_factory=dict)
    guarantees: tuple[str, ...] = ()
    preserves: tuple[str, ...] = ()
    modes: tuple[TransformMode, ...] = ()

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
            resources: Mapping[str, _RefInput] = _EMPTY_INPUT,
            guarantees: Sequence[str] = (),
            preserves: Sequence[str] = (),
            modes: Sequence[TransformMode] = (),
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
            resources=_TableOf(_REF_TYPES),
            guarantees=_ArrayOf(str),
            preserves=_ArrayOf(str),
            modes=_ArrayOf(TransformMode),
        )
        _Record.__post_init__(self)
        object.__setattr__(self, "resources", _named(self.resources, "resources"))
        _normalize_references(self)
        object.__setattr__(
            self, "capability", _nonblank_text(self.capability, "capability", ("capability",))
        )
        object.__setattr__(self, "fidelity", _optional_text(self.fidelity, "fidelity"))
        object.__setattr__(self, "loss", _optional_text(self.loss, "loss"))
        if self.cost is not None and not self.cost >= 0:
            raise CatalogDefinitionError("cost must be non-negative", path=("cost",))
        object.__setattr__(
            self, "required_bindings", _text_array(self.required_bindings, "required_bindings")
        )
        object.__setattr__(self, "settings", _native_table(self.settings))
        object.__setattr__(self, "guarantees", _text_array(self.guarantees, "guarantees"))
        object.__setattr__(self, "preserves", _text_array(self.preserves, "preserves"))
        modes = tuple(self.modes)
        seen: set[str] = set()
        for index, mode in enumerate(modes):
            if mode.transport in seen:
                raise CatalogDefinitionError(
                    f"modes contains duplicate transport {mode.transport!r}",
                    path=("modes", index),
                )
            seen.add(mode.transport)
        object.__setattr__(self, "modes", modes or (TransformMode("in-process"),))


@dataclass(frozen=True, slots=True, kw_only=True)
class FormulaRecord(_Record):
    """A typed conversion goal and its route-wide constraints.

    ``input`` and ``output`` refer to formats. The optional ``profile`` is the
    profile that validates the input and supplies bindings. ``resources`` maps
    nonblank, unique names to resources. ``required_bindings`` names the
    bindings the conversion needs. Each fact in ``guarantees`` must be
    established by at least one transform in the route; each property in
    ``preserves`` must be declared by every transform. ``requirements`` names
    shared requirement references. Reference strings are parsed relative to
    this namespace.
    Lists accept nonblank strings, and the resource table is copied into a
    read-only mapping that keeps its declaration order.

    :raises CatalogIdentityError: An identity part is not a valid token.
    :raises CatalogDefinitionError: A native value violates a formula rule.
    :raises TypeError: A value has an unsupported Python type.
    """

    _catalog_kind: ClassVar[CatalogKind] = CatalogKind.FORMULA
    input: CatalogRef
    output: CatalogRef
    profile: CatalogRef | None = None
    resources: Mapping[str, CatalogRef] = field(default_factory=dict)
    required_bindings: tuple[str, ...] = ()
    guarantees: tuple[str, ...] = ()
    preserves: tuple[str, ...] = ()
    requirements: tuple[CatalogRef, ...] = ()

    if TYPE_CHECKING:

        def __init__(
            self,
            namespace: str,
            name: str,
            revision: str,
            *,
            input: _RefInput,
            output: _RefInput,
            profile: _RefInput | None = None,
            resources: Mapping[str, _RefInput] = _EMPTY_INPUT,
            required_bindings: Sequence[str] = (),
            guarantees: Sequence[str] = (),
            preserves: Sequence[str] = (),
            requirements: Sequence[_RefInput] = (),
            description: str = "",
            provenance: ManifestProvenance | None = None,
            extension_data: Mapping[str, Mapping[str, NativeInput]] = _EMPTY_INPUT,
        ) -> None: ...

    def __post_init__(self) -> None:
        self._check_record_types(
            input=_REF_TYPES,
            output=_REF_TYPES,
            profile=(*_REF_TYPES, type(None)),
            resources=_TableOf(_REF_TYPES),
            required_bindings=_ArrayOf(str),
            guarantees=_ArrayOf(str),
            preserves=_ArrayOf(str),
            requirements=_ArrayOf(_REF_TYPES),
        )
        _Record.__post_init__(self)
        object.__setattr__(self, "resources", _named(self.resources, "resources"))
        _normalize_references(self)
        object.__setattr__(
            self, "required_bindings", _text_array(self.required_bindings, "required_bindings")
        )
        object.__setattr__(self, "guarantees", _text_array(self.guarantees, "guarantees"))
        object.__setattr__(self, "preserves", _text_array(self.preserves, "preserves"))


# Requirement layer -> the kinds it admits. Content resources are declared by
# formula, transform, and schema records; the data layer only composes formulas.
_LAYERS: Mapping[str, tuple[str, ...]] = {
    "data": ("bundle",),
    "python": ("extra", "distribution", "runner"),
    "non-python": ("executable", "native-library", "service"),
}
# Requirement kind -> its required and optional ``requires`` keys. The one
# reference key agrees with the requirement entry in _REFERENCE_FIELDS.
_REQUIRES: Mapping[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "bundle": (("formula",), ()),
    "extra": (("distribution", "extra"), ()),
    "distribution": (("distribution",), ("version",)),
    "runner": (("distribution", "extra", "module", "protocol"), ()),
    "executable": (("executable",), ("version",)),
    "native-library": (("library",), ()),
    "service": (("configuration_key",), ("scheme",)),
}
_REQUIRES_DEFAULTS: Mapping[str, Mapping[str, str]] = {"service": {"scheme": "http"}}
# Guidance appended to the definition error for a requirement kind that the
# version-1 grammar no longer admits.
_REMOVED_KINDS: Mapping[str, str] = {
    "resource": "; name content resources in a formula's or transform's resources",
}
_SETUP_TEXT = ("summary", "extra", "package", "project", "uvx")


def _requires(kind: str, values: Mapping[str, object]) -> Mapping[str, str]:
    """Validate the ``requires`` table of one requirement kind."""
    required, optional = _REQUIRES[kind]
    expected = (*required, *optional)
    for key in values:
        if key not in expected:
            raise CatalogDefinitionError(
                f"unknown requires field {key!r} for kind {kind}; "
                f"expected keys: {', '.join(expected)}",
                path=(key,),
            )
    for key in required:
        if key not in values:
            raise CatalogDefinitionError(f"{kind} requirements must specify {key!r}", path=(key,))
    return MappingProxyType(
        {
            **_REQUIRES_DEFAULTS.get(kind, {}),
            **{key: _text_value(item, f"requires.{key}", (key,)) for key, item in values.items()},
        }
    )


def _setup(values: Mapping[str, object]) -> Mapping[str, NativeValue]:
    """Validate the display-only ``setup`` table of a requirement."""
    expected = (*_SETUP_TEXT, "channels")
    for key in values:
        if key not in expected:
            raise CatalogDefinitionError(
                f"unknown setup field {key!r}; expected keys: {', '.join(expected)}",
                path=(key,),
            )
    if "summary" not in values:
        raise CatalogDefinitionError("setup must specify 'summary'", path=("summary",))
    result: dict[str, NativeValue] = {
        key: _text_value(values[key], f"setup.{key}", (key,))
        for key in _SETUP_TEXT
        if key in values
    }
    if "channels" in values:
        channels = values["channels"]
        if not isinstance(channels, Mapping):
            raise CatalogDefinitionError(
                "setup.channels must be a table of channel guidance", path=("channels",)
            )
        result["channels"] = MappingProxyType(
            {
                name: _text_value(item, f"setup.channels.{name}", ("channels", name))
                for name, item in _named(channels, "channels").items()
            }
        )
    return MappingProxyType(result)


@dataclass(frozen=True, slots=True, kw_only=True)
class RequirementRecord(_Record):
    """One thing an execution environment needs, with setup display data.

    ``layer`` is ``data``, ``python``, or ``non-python``, and ``kind`` is one
    of the kinds that layer admits. ``requires`` holds exactly the keys of that
    kind, each a nonblank string: a ``bundle`` names a formula whose content
    composes the selection, an ``extra`` a distribution and extra, a
    ``runner`` a distribution, extra, module, and protocol, an ``executable``
    an executable and optional version, a ``native-library`` a library, and a
    ``service`` a configuration key with the scheme ``http`` unless given.
    Content resources are never requirements: a formula, transform, or schema
    names them in its own ``resources`` or closure. Reference strings are
    checked relative to this namespace and kept as written. ``setup``
    requires ``summary`` and accepts ``extra``, ``package``, ``project``,
    ``uvx``, and ``channels``; it is display data that nothing evaluates. No
    other key is accepted, so no requirement can carry a command or an
    endpoint. Both tables are copied into read-only mappings.

    :raises CatalogIdentityError: An identity part is not a valid token.
    :raises CatalogDefinitionError: A native value violates a requirement rule.
    :raises TypeError: A value has an unsupported Python type.
    """

    _catalog_kind: ClassVar[CatalogKind] = CatalogKind.REQUIREMENT
    layer: str
    kind: str
    requires: Mapping[str, NativeValue]
    setup: Mapping[str, NativeValue]

    if TYPE_CHECKING:

        def __init__(
            self,
            namespace: str,
            name: str,
            revision: str,
            *,
            layer: str,
            kind: str,
            requires: Mapping[str, NativeInput],
            setup: Mapping[str, NativeInput],
            description: str = "",
            provenance: ManifestProvenance | None = None,
            extension_data: Mapping[str, Mapping[str, NativeInput]] = _EMPTY_INPUT,
        ) -> None: ...

    def __post_init__(self) -> None:
        self._check_record_types(layer=str, kind=str, requires=_NATIVE_TABLE, setup=_NATIVE_TABLE)
        _Record.__post_init__(self)
        layer = str.__str__(self.layer)
        if layer not in _LAYERS:
            raise CatalogDefinitionError(
                "layer must be one of data, python, non-python", path=("layer",)
            )
        kind = str.__str__(self.kind)
        if kind not in _LAYERS[layer]:
            raise CatalogDefinitionError(
                f"kind must be one of {', '.join(_LAYERS[layer])} for the {layer} layer"
                + _REMOVED_KINDS.get(kind, ""),
                path=("kind",),
            )
        object.__setattr__(self, "layer", layer)
        object.__setattr__(self, "kind", kind)
        with _prefix_path("requires"):
            object.__setattr__(self, "requires", _requires(kind, _named(self.requires, "requires")))
        with _prefix_path("setup"):
            object.__setattr__(self, "setup", _setup(_named(self.setup, "setup")))
        _normalize_references(self)


_REQUIREMENT_TARGET = {"python": "distribution", "executable": "name"}
_REQUIREMENT_FIELDS = ("kind", "distribution", "name", "version", "incompatible_with")
_REQUIREMENT_TABLE = _TableOf(fields=dict.fromkeys(_REQUIREMENT_FIELDS, str))
_REQUIREMENT_KEYS = {
    kind: ("kind", target, "version", "incompatible_with")
    for kind, target in _REQUIREMENT_TARGET.items()
}
_REQUIREMENT_TABLES = {
    kind: _TableOf(fields=dict.fromkeys(keys, str)) for kind, keys in _REQUIREMENT_KEYS.items()
}


def _unknown_requirement(
    key: str, expected: tuple[str, ...], path: _Path = ()
) -> CatalogDefinitionError:
    return CatalogDefinitionError(
        f"unknown requirements field {key!r}; expected keys: {', '.join(expected)}",
        path=(*path, key),
    )


def _requirement(value: Mapping[str, NativeScalar]) -> Mapping[str, str]:
    result: dict[str, str] = {}
    for raw_key, item in value.items():
        key = str.__str__(raw_key)
        if key not in _REQUIREMENT_FIELDS:
            raise _unknown_requirement(key, _REQUIREMENT_FIELDS)
        text = _nonblank_text(cast(str, item), f"requirements.{key}", (key,))
        if key == "kind" and text not in _REQUIREMENT_TARGET:
            raise CatalogDefinitionError(
                "requirements.kind must be python or executable", path=("kind",)
            )
        result[key] = text
    return MappingProxyType(result)


def _check_requirement_combinations(table: Mapping[str, str]) -> None:
    if "kind" not in table:
        raise CatalogDefinitionError("requirements must specify kind", path=("kind",))
    kind = table["kind"]
    target = _REQUIREMENT_TARGET[kind]
    if target not in table:
        raise CatalogDefinitionError(
            f"requirements for {kind} must specify {target}", path=(target,)
        )
    if "version" in table and "incompatible_with" not in table:
        raise CatalogDefinitionError(
            "requirements.version requires incompatible_with", path=("incompatible_with",)
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ProviderRecord(_Record):
    """Provider metadata for capability detection and reporting.

    ``kind`` is a lowercase provider token, such as ``python``. Distribution
    and entry point names must be nonblank. Capabilities accept a nonempty
    list of unique nonblank strings. Requirements accept a list of dictionaries
    of nonblank strings: ``python`` requires ``distribution``, ``executable``
    requires ``name``, and ``version`` requires ``incompatible_with``.
    Optional :class:`Remediation` is display data with a nonblank summary.
    ``settings`` is a mapping whose values may be native arrays or tables, and
    ``extension_data`` maps extension namespaces to native tables; all
    containers are copied and frozen. No requirement installs anything.

    :raises CatalogIdentityError: An identity part is not a valid token.
    :raises CatalogDefinitionError: A native value violates a provider rule.
    :raises TypeError: A value has an unsupported Python type.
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
            raise CatalogDefinitionError(
                "kind must be a lowercase provider-kind token", path=("kind",)
            )
        object.__setattr__(self, "kind", kind)
        object.__setattr__(
            self,
            "distribution",
            _nonblank_text(self.distribution, "distribution", ("distribution",)),
        )
        object.__setattr__(
            self, "entry_point", _nonblank_text(self.entry_point, "entry_point", ("entry_point",))
        )
        capabilities = _text_array(self.capabilities, "capabilities")
        if not capabilities or len(capabilities) != len(set(capabilities)):
            raise CatalogDefinitionError(
                "capabilities must be non-empty and have no duplicates", path=("capabilities",)
            )
        object.__setattr__(self, "capabilities", capabilities)
        requirements: list[Mapping[str, str]] = []
        for index, item in enumerate(self.requirements):
            with _prefix_path("requirements", index):
                requirements.append(_requirement(item))
        if self.remediation is not None:
            _nonblank_text(
                self.remediation.summary, "remediation.summary", ("remediation", "summary")
            )
        for index, requirement in enumerate(requirements):
            with _prefix_path("requirements", index):
                _check_requirement_combinations(requirement)
        object.__setattr__(self, "requirements", tuple(requirements))
        object.__setattr__(self, "settings", _native_table(self.settings))
