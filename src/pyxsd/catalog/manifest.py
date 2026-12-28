"""Read the versioned native TOML catalog contract."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import MISSING, Field, dataclass, fields
from hashlib import sha256
from io import BytesIO
from types import MappingProxyType
from typing import BinaryIO, Literal, NamedTuple, TypeAlias, cast

from pyxsd.catalog.errors import (
    CatalogCompatibilityError,
    CatalogDefinitionError,
    CatalogIdentityError,
)
from pyxsd.catalog.extensions import (
    BINDINGS_NAMESPACE,
    ManifestBindings,
    parse_bindings_namespace,
)
from pyxsd.catalog.ids import CatalogId, CatalogKind, CatalogRef, _token
from pyxsd.catalog.records import (
    _BINDING_FIELDS,
    ActionInput,
    ActionSpec,
    CatalogRecord,
    FormatRecord,
    FormulaRecord,
    ManifestProvenance,
    NativeValue,
    PackageLocator,
    ProfileRecord,
    ProviderRecord,
    RequirementRecord,
    ResourceRecord,
    SchemaAcquisition,
    SchemaBinding,
    SchemaRecord,
    SchemaResolver,
    TransformMode,
    TransformRecord,
    _freeze_extensions,
    _manifest_id,
    _nonblank_text,
    _ref,
)
from pyxsd.pipeline.errors import Remediation
from pyxsd.schemaless.toml_document import from_toml
from pyxsd.schemaless.toml_values import NativeTomlValue, TomlLimits, _check_byte_budget

__all__ = ["Manifest", "ManifestReader"]

_Table: TypeAlias = dict[str, NativeTomlValue]
_Extensions: TypeAlias = Mapping[str, Mapping[str, NativeValue]]
_RecordType: TypeAlias = type[
    ResourceRecord
    | SchemaRecord
    | FormatRecord
    | ProfileRecord
    | TransformRecord
    | ProviderRecord
    | FormulaRecord
    | RequirementRecord
]
_RECORDS: dict[str, _RecordType] = {
    CatalogKind.RESOURCE.plural: ResourceRecord,
    CatalogKind.SCHEMA.plural: SchemaRecord,
    CatalogKind.FORMAT.plural: FormatRecord,
    CatalogKind.PROFILE.plural: ProfileRecord,
    CatalogKind.TRANSFORM.plural: TransformRecord,
    CatalogKind.PROVIDER.plural: ProviderRecord,
    CatalogKind.FORMULA.plural: FormulaRecord,
    CatalogKind.REQUIREMENT.plural: RequirementRecord,
}
_ENVELOPE_KEYS = (
    "catalog_version",
    "manifest_id",
    "namespace",
    "manifest_revision",
    "aliases",
    "required_extensions",
    "extensions",
)
_ROOT_KEYS = (
    *_ENVELOPE_KEYS,
    *(kind.plural for kind in CatalogKind),
)
_RECORD_CONTEXT = frozenset(("namespace", "name", "revision", "provenance", "extension_data"))
_REMEDIATION_ARRAYS = ("capabilities", "configuration_keys", "documentation_links", "alternatives")
_REMEDIATION_KEYS = ("summary", "adapter_id", *_REMEDIATION_ARRAYS)
_MODE_KEYS = ("transport", "requirements")


@dataclass(frozen=True, slots=True, init=False)
class Manifest:
    """An immutable manifest snapshot returned by :meth:`ManifestReader.read`.

    Obtain a manifest through :meth:`ManifestReader.read`; direct construction
    raises :exc:`TypeError`. Records retain document order and share this
    snapshot's provenance and extension mapping. ``manifest_id`` is the
    logical package-relative identity; physical location evidence lives in
    :attr:`provenance`. Alias targets are parsed but have not been resolved.
    ``extension_bindings`` is the parsed ``pyxsd.bindings.v1`` contract when
    the reader supports it and the manifest carries that namespace, otherwise
    ``None``.
    """

    manifest_id: str
    namespace: str
    manifest_revision: str
    provenance: ManifestProvenance
    aliases: Mapping[str, CatalogRef]
    required_extensions: tuple[str, ...]
    extension_data: Mapping[str, Mapping[str, NativeValue]]
    records: Mapping[CatalogId, CatalogRecord]
    extension_bindings: ManifestBindings | None

    def __init__(self) -> None:
        raise TypeError("obtain a Manifest through ManifestReader.read()")


def _new_manifest(
    manifest_id: str,
    namespace: str,
    manifest_revision: str,
    provenance: ManifestProvenance,
    aliases: Mapping[str, CatalogRef],
    required_extensions: tuple[str, ...],
    extension_data: _Extensions,
    records: Mapping[CatalogId, CatalogRecord],
    extension_bindings: ManifestBindings | None = None,
) -> Manifest:
    manifest = object.__new__(Manifest)
    object.__setattr__(manifest, "manifest_id", manifest_id)
    object.__setattr__(manifest, "namespace", namespace)
    object.__setattr__(manifest, "manifest_revision", manifest_revision)
    object.__setattr__(manifest, "provenance", provenance)
    object.__setattr__(manifest, "aliases", aliases)
    object.__setattr__(manifest, "required_extensions", required_extensions)
    object.__setattr__(manifest, "extension_data", extension_data)
    object.__setattr__(manifest, "records", records)
    object.__setattr__(manifest, "extension_bindings", extension_bindings)
    return manifest


class ManifestReader:
    """Read one native TOML catalog manifest without resolving references."""

    @staticmethod
    def read(
        source: bytes | bytearray | memoryview,
        *,
        source_id: str,
        base_directory: str | None = None,
        supported_extensions: Collection[str] | None = None,
        limits: TomlLimits | None = None,
        package: PackageLocator | None = None,
        distribution: str | None = None,
        distribution_version: str | None = None,
        entry_point: str | None = None,
        manifest_path: str | None = None,
    ) -> Manifest:
        """Decode *source* and validate the version-1 catalog contract.

        Only ``catalog_version = 1`` is accepted; every other version raises
        :exc:`CatalogCompatibilityError`. The required root ``manifest_id`` is
        a clean package-relative POSIX logical identity. The reader accepts
        the catalog record tables listed in its unknown-key diagnostics and
        rejects every other root key. Records of one table are read in
        document order.

        ``source_id`` names the input in TOML diagnostics. Records share the
        SHA-256 of the exact input bytes and the optional location and
        installation evidence: ``base_directory`` for a local file, or the
        :class:`PackageLocator` ``package`` with its physical
        ``manifest_path``. At most one of ``base_directory`` and ``package``
        may be given; ``manifest_path`` remains location evidence rather than
        the logical ``manifest_id``. ``distribution``, ``distribution_version``,
        and ``entry_point`` are informational.
        Required extensions must occur as whole names in the collection
        ``supported_extensions``; optional extension data is preserved
        regardless of support. ``supported_extensions=None`` (the default)
        supports ``pyxsd.bindings.v1``, parsing and validating its namespace
        contract once per manifest; pass an explicit collection such as
        ``()`` to simulate a reader unaware of that namespace, which rejects
        manifests requiring it and ignores it when optional.

        Default budgets are 4,194,304 source bytes, 64 levels and 100,000
        values. Non-``None`` fields in ``limits`` override those defaults
        individually.

        :raises TypeError: The source is not a byte buffer, a provenance
            argument has an unsupported Python type, or supported extensions
            are supplied as a string, a byte string, or contain non-strings.
        :raises TomlParseError: The source is not valid native TOML.
        :raises TomlLimitError: The source exceeds a TOML parsing budget.
        :raises CatalogCompatibilityError: The version or a required
            extension is unsupported. The message includes its pointer.
        :raises CatalogIdentityError: An identity token is invalid.
        :raises CatalogDefinitionError: An entry violates the manifest
            contract, or both ``base_directory`` and ``package`` are given.
            ``pointer`` identifies a manifest-content error; an error raised
            from a reader argument keeps its ``path`` and has ``pointer=None``.
        """
        if not isinstance(source, (bytes, bytearray, memoryview)):
            raise TypeError("manifest source must be bytes, bytearray, or memoryview")
        return _read_manifest_bytes(
            source,
            source_id=source_id,
            base_directory=base_directory,
            supported_extensions=supported_extensions,
            budgets=_budgets(limits),
            package=package,
            distribution=distribution,
            distribution_version=distribution_version,
            entry_point=entry_point,
            manifest_path=manifest_path,
        )


class _Budgets(NamedTuple):
    """The effective parse budgets, with every default already applied."""

    max_bytes: int
    max_depth: int
    max_values: int


def _budgets(limits: TomlLimits | None) -> _Budgets:
    if limits is not None and not isinstance(limits, TomlLimits):
        raise TypeError("limits must be a TomlLimits or None")
    overrides = limits or TomlLimits()
    return _Budgets(
        overrides.max_bytes or 4_194_304,
        overrides.max_depth or 64,
        overrides.max_values or 100_000,
    )


def _read_manifest_bytes(
    source: bytes | bytearray | memoryview,
    *,
    source_id: str,
    base_directory: str | None = None,
    supported_extensions: Collection[str] | None = None,
    budgets: _Budgets,
    package: PackageLocator | None = None,
    distribution: str | None = None,
    distribution_version: str | None = None,
    entry_point: str | None = None,
    manifest_path: str | None = None,
) -> Manifest:
    """Read one manifest snapshot after its byte budget has been applied."""
    limits = TomlLimits(budgets.max_bytes, budgets.max_depth, budgets.max_values)
    with memoryview(source) as view:
        _check_byte_budget(view.nbytes, limits.max_bytes)
        snapshot = source if isinstance(source, bytes) else bytes(view)
    with BytesIO(snapshot) as stream:
        stream.name = source_id
        root = from_toml(stream, limits=limits).to_data()
        digest = sha256(stream.getbuffer()).hexdigest()

    version = _required(root, "catalog_version", "")
    if type(version) is not int or version != 1:
        raise CatalogCompatibilityError(
            f"found catalog_version {version!r}; supported version is 1 at /catalog_version"
        )
    _reject_unknown(root, _ROOT_KEYS, "")
    namespace_value = _required(root, "namespace", "")
    revision_value = _required(root, "manifest_revision", "")
    namespace = _identity_token(namespace_value, "namespace", "/namespace")
    revision = _identity_token(revision_value, "manifest_revision", "/manifest_revision")
    manifest_id_value = _text(
        _required(root, "manifest_id", ""), "manifest_id", _pointer("", "manifest_id")
    )
    with _at("/manifest_id"):
        manifest_id = _manifest_id(manifest_id_value)
    supported_names = _supported_names(supported_extensions)
    required_extensions = _required_extensions(root.get("required_extensions", []), supported_names)
    extension_data = _extensions(root.get("extensions", {}))
    aliases = _aliases(root.get("aliases", {}), namespace)
    provenance = ManifestProvenance(
        source_id,
        sha256=digest,
        manifest_revision=revision,
        manifest_id=manifest_id,
        base_directory=base_directory,
        package=package,
        distribution=distribution,
        distribution_version=distribution_version,
        entry_point=entry_point,
        manifest_path=manifest_path,
    )
    raw_extensions = _table(root.get("extensions", {}), "/extensions")
    extension_bindings: ManifestBindings | None = None
    if BINDINGS_NAMESPACE in raw_extensions and BINDINGS_NAMESPACE in supported_names:
        extension_bindings = parse_bindings_namespace(
            raw_extensions[BINDINGS_NAMESPACE], namespace=namespace, provenance=provenance
        )
    records = _records(root, namespace, provenance, extension_data)
    return _new_manifest(
        manifest_id,
        namespace,
        revision,
        provenance,
        aliases,
        required_extensions,
        extension_data,
        records,
        extension_bindings,
    )


def _read_manifest_stream(
    opener: Callable[[], BinaryIO],
    *,
    source_id: str,
    base_directory: str | None = None,
    supported_extensions: Collection[str] | None = None,
    limits: TomlLimits | None = None,
    package: PackageLocator | None = None,
    distribution: str | None = None,
    distribution_version: str | None = None,
    entry_point: str | None = None,
    manifest_path: str | None = None,
) -> Manifest:
    """Read one manifest from a bounded binary stream.

    ``opener`` is called once; the stream it returns is closed after at most
    ``max_bytes + 1`` bytes have been read, so an oversized input fails with
    the same :class:`~pyxsd.schemaless.errors.TomlLimitError` the bytes path
    raises before the rest of the stream is acquired. The accepted bytes are
    hashed exactly, as in :meth:`ManifestReader.read`.
    """
    budgets = _budgets(limits)
    data = _bounded_bytes(opener, budgets.max_bytes)
    return _read_manifest_bytes(
        data,
        source_id=source_id,
        base_directory=base_directory,
        supported_extensions=supported_extensions,
        budgets=budgets,
        package=package,
        distribution=distribution,
        distribution_version=distribution_version,
        entry_point=entry_point,
        manifest_path=manifest_path,
    )


def _bounded_bytes(opener: Callable[[], BinaryIO], max_bytes: int) -> bytes:
    """Read a binary stream in full, stopping at the first byte over budget."""
    parts: list[bytes] = []
    total = 0
    with opener() as stream:
        while total <= max_bytes:
            chunk = stream.read(max_bytes + 1 - total)
            if not chunk:
                break
            parts.append(chunk)
            total += len(chunk)
    _check_byte_budget(total, max_bytes)
    return b"".join(parts)


def _pointer(parent: str, *parts: str | int) -> str:
    return parent + "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in parts)


@contextmanager
def _at(pointer: str) -> Iterator[None]:
    try:
        yield
    except (CatalogDefinitionError, CatalogIdentityError) as error:
        raise type(error)(
            error.message, pointer=_pointer(pointer, *error.path), path=error.path
        ) from error


def _required(table: _Table, key: str, pointer: str) -> NativeTomlValue:
    if key not in table:
        raise CatalogDefinitionError(
            f"{key!r} is required", pointer=_pointer(pointer, key), path=(key,)
        )
    return table[key]


def _reject_unknown(table: _Table, keys: Iterable[str], pointer: str) -> None:
    expected = tuple(keys)
    label = "unknown root key" if not pointer else "unknown key"
    for key in table:
        if key not in expected:
            raise CatalogDefinitionError(
                f"{label} {key!r}; expected keys: {', '.join(expected)}",
                pointer=_pointer(pointer, key),
            )


def _table(value: NativeTomlValue, pointer: str) -> _Table:
    if not isinstance(value, dict):
        raise CatalogDefinitionError("expected a table", pointer=pointer)
    return value


def _array(value: NativeTomlValue, pointer: str) -> list[NativeTomlValue]:
    if not isinstance(value, list):
        raise CatalogDefinitionError("expected an array", pointer=pointer)
    return value


def _text(value: NativeTomlValue, label: str, pointer: str) -> str:
    if not isinstance(value, str):
        raise CatalogDefinitionError(f"{label} must be a string", pointer=pointer)
    return value


def _identity_token(value: NativeTomlValue, part: str, pointer: str) -> str:
    with _at(pointer):
        return _token(value, part)


def _supported_names(supported: Collection[str] | None) -> set[str]:
    if supported is None:
        return {BINDINGS_NAMESPACE}
    if isinstance(supported, (str, bytes, bytearray)):
        raise TypeError("supported_extensions must be a collection of strings")
    supported_names = set()
    for name in supported:
        if not isinstance(name, str):
            raise TypeError("supported_extensions members must be strings")
        supported_names.add(str.__str__(name))
    return supported_names


def _required_extensions(value: NativeTomlValue, supported_names: set[str]) -> tuple[str, ...]:
    result = []
    for index, member in enumerate(_array(value, "/required_extensions")):
        pointer = _pointer("/required_extensions", index)
        with _at(pointer):
            namespace = _token(member, "required extension namespace", error=CatalogDefinitionError)
        if namespace not in supported_names:
            raise CatalogCompatibilityError(
                f"unsupported required extension {namespace!r} at {pointer}"
            )
        result.append(namespace)
    return tuple(result)


def _extensions(value: NativeTomlValue) -> _Extensions:
    extensions = {}
    for key, content in _table(value, "/extensions").items():
        pointer = _pointer("/extensions", key)
        with _at(pointer):
            _token(key, "extension namespace", error=CatalogDefinitionError)
        extensions[key] = _table(content, pointer)
    return _freeze_extensions(extensions)


def _aliases(value: NativeTomlValue, namespace: str) -> Mapping[str, CatalogRef]:
    aliases = {}
    for key, target in _table(value, "/aliases").items():
        pointer = _pointer("/aliases", key)
        target_text = _text(target, "alias target", pointer)
        try:
            alias = CatalogRef.parse(key, default_namespace=namespace)
            ref = CatalogRef.parse(target_text, default_namespace=namespace)
        except CatalogIdentityError as error:
            raise CatalogDefinitionError(
                f"invalid alias {key!r}: {error}", pointer=pointer
            ) from error
        # Alias keys are relative and unversioned; targets are versioned and
        # share the declaring namespace's kind.
        if alias.revision is not None or not alias.relative:
            raise CatalogDefinitionError(
                "alias key must be a relative unversioned reference", pointer=pointer
            )
        if ref.revision is None or ref.kind is not alias.kind or ref.namespace != namespace:
            raise CatalogDefinitionError(
                "alias target must be versioned and have the same kind and namespace",
                pointer=pointer,
            )
        aliases[key] = ref
    return MappingProxyType(aliases)


def _record_fields(record_type: _RecordType) -> dict[str, Field[object]]:
    return {
        field.name: field
        for field in fields(record_type)
        if field.init and field.name not in _RECORD_CONTEXT
    }


def _records(
    root: _Table, namespace: str, provenance: ManifestProvenance, extension_data: _Extensions
) -> Mapping[CatalogId, CatalogRecord]:
    records: dict[CatalogId, CatalogRecord] = {}
    entry_points: dict[str, CatalogId] = {}
    for plural, definitions in root.items():
        if plural not in _RECORDS:
            continue
        record_type = _RECORDS[plural]
        plural_pointer = _pointer("", plural)
        for name, definition in _table(definitions, plural_pointer).items():
            pointer = _pointer(plural_pointer, name)
            _identity_token(name, "name", pointer)
            record = _record(
                record_type, _table(definition, pointer), namespace, name, provenance, pointer
            )
            # Attach the reader's owned, deeply frozen envelope data before
            # publishing the record. Public record constructors copy inputs.
            object.__setattr__(record, "extension_data", extension_data)
            identity = record.id
            if isinstance(record, ProviderRecord):
                if record.entry_point in entry_points:
                    first = entry_points[record.entry_point]
                    raise CatalogDefinitionError(
                        f"duplicate provider entry_point {record.entry_point!r} in {first} and {identity}",
                        pointer=_pointer(pointer, "entry_point"),
                    )
                entry_points[record.entry_point] = identity
            records[identity] = record
    return MappingProxyType(records)


def _record(
    record_type: _RecordType,
    table: _Table,
    namespace: str,
    name: str,
    provenance: ManifestProvenance,
    pointer: str,
) -> CatalogRecord:
    revision = _identity_token(
        _required(table, "revision", pointer), "revision", _pointer(pointer, "revision")
    )
    allowed = _record_fields(record_type)
    _reject_unknown(table, ("revision", *allowed), pointer)
    for key, field in allowed.items():
        if field.default is MISSING and field.default_factory is MISSING:
            _required(table, key, pointer)
    values: dict[str, object] = {key: value for key, value in table.items() if key != "revision"}
    if record_type is ProfileRecord:
        values["actions"] = _actions(table["actions"], _pointer(pointer, "actions"))
    if record_type is ProviderRecord and "remediation" in table:
        values["remediation"] = _remediation(table["remediation"], _pointer(pointer, "remediation"))
    if record_type is TransformRecord and "modes" in table:
        values["modes"] = _modes(table["modes"], _pointer(pointer, "modes"), namespace)
    if record_type is SchemaRecord:
        if "binding" in table:
            values["binding"] = _schema_binding(table["binding"], _pointer(pointer, "binding"))
        if "acquisition" in table:
            values["acquisition"] = _schema_acquisition(
                table["acquisition"], _pointer(pointer, "acquisition")
            )
        if "resolver" in table:
            values["resolver"] = _schema_resolver(table["resolver"], _pointer(pointer, "resolver"))
    # Dynamic keys and required arguments were checked against the selected
    # dataclass; its constructor validates and freezes arrays such as
    # guarantees and preserves just as it does for direct Python callers.
    construct: Callable[..., CatalogRecord] = record_type
    with _at(pointer):
        return construct(namespace, name, revision, provenance=provenance, **values)


def _schema_binding(value: NativeTomlValue, pointer: str) -> SchemaBinding:
    table = _table(value, pointer)
    _reject_unknown(table, ("preset", *_BINDING_FIELDS), pointer)
    preset = (
        _text(table["preset"], "preset", _pointer(pointer, "preset"))
        if "preset" in table
        else "namespaced"
    )
    overrides: dict[str, str] = {}
    for key, item in table.items():
        if key == "preset":
            continue
        field_pointer = _pointer(pointer, key)
        text = _text(item, key, field_pointer)
        allowed = _BINDING_FIELDS[key]
        if text not in allowed:
            raise CatalogDefinitionError(
                f"binding override {key} must be one of {', '.join(allowed)}",
                pointer=field_pointer,
                path=(key,),
            )
        overrides[key] = text
    try:
        return SchemaBinding(
            cast(
                Literal["strict", "lax", "namespaced", "lax-namespaced"],
                preset,
            ),
            overrides,
        )
    except CatalogDefinitionError as error:
        raise CatalogDefinitionError(
            error.message,
            pointer=_pointer(pointer, *error.path),
            path=error.path,
        ) from error


def _schema_acquisition(value: NativeTomlValue, pointer: str) -> SchemaAcquisition:
    table = _table(value, pointer)
    _reject_unknown(table, ("origins", "max_response_bytes"), pointer)
    origins: list[str] = []
    if "origins" in table:
        origins_pointer = _pointer(pointer, "origins")
        for index, item in enumerate(_array(table["origins"], origins_pointer)):
            origins.append(_text(item, f"origins[{index}]", _pointer(origins_pointer, index)))
    max_response: int | None = None
    if "max_response_bytes" in table:
        max_pointer = _pointer(pointer, "max_response_bytes")
        raw_max = table["max_response_bytes"]
        if type(raw_max) is not int:
            raise CatalogDefinitionError(
                "max_response_bytes must be a positive integer",
                pointer=max_pointer,
                path=("max_response_bytes",),
            )
        max_response = raw_max
    try:
        return SchemaAcquisition(tuple(origins), max_response)
    except CatalogDefinitionError as error:
        raise CatalogDefinitionError(
            error.message,
            pointer=_pointer(pointer, *error.path),
            path=error.path,
        ) from error


def _schema_resolver(value: NativeTomlValue, pointer: str) -> SchemaResolver:
    table = _table(value, pointer)
    _reject_unknown(table, ("kind", "resource", "base_uri"), pointer)
    kind = _text(
        _required(table, "kind", pointer),
        "kind",
        _pointer(pointer, "kind"),
    )
    resource = (
        _text(table["resource"], "resource", _pointer(pointer, "resource"))
        if "resource" in table
        else None
    )
    base_uri = (
        _text(table["base_uri"], "base_uri", _pointer(pointer, "base_uri"))
        if "base_uri" in table
        else None
    )
    try:
        return SchemaResolver(kind, resource=resource, base_uri=base_uri)
    except CatalogDefinitionError as error:
        raise CatalogDefinitionError(
            error.message,
            pointer=_pointer(pointer, *error.path),
            path=error.path,
        ) from error


def _modes(value: NativeTomlValue, pointer: str, namespace: str) -> tuple[TransformMode, ...]:
    result = []
    for index, member in enumerate(_array(value, pointer)):
        mode_pointer = _pointer(pointer, index)
        table = _table(member, mode_pointer)
        _reject_unknown(table, _MODE_KEYS, mode_pointer)
        transport = _text(
            _required(table, "transport", mode_pointer),
            "transport",
            _pointer(mode_pointer, "transport"),
        )
        requirements = _array(table.get("requirements", []), _pointer(mode_pointer, "requirements"))
        # Mode errors carry a path relative to their mode, like action errors.
        with _at(mode_pointer):
            result.append(
                TransformMode(
                    cast(Literal["in-process", "cli", "runner", "http"], transport),
                    _mode_requirements(requirements, namespace),
                )
            )
    return tuple(result)


def _mode_requirements(values: list[NativeTomlValue], namespace: str) -> tuple[CatalogRef, ...]:
    refs = []
    for offset, item in enumerate(values):
        if not isinstance(item, str):
            raise CatalogDefinitionError(
                f"requirements[{offset}] must be a string", path=("requirements", offset)
            )
        refs.append(_ref(item, namespace, CatalogKind.REQUIREMENT, "requirements", offset))
    return tuple(refs)


def _actions(value: NativeTomlValue, pointer: str) -> tuple[ActionSpec, ...]:
    result = []
    for index, member in enumerate(_array(value, pointer)):
        action_pointer = _pointer(pointer, index)
        table = _table(member, action_pointer)
        identity = _text(
            _required(table, "id", action_pointer), "action id", _pointer(action_pointer, "id")
        )
        kind = _text(
            _required(table, "kind", action_pointer),
            "action kind",
            _pointer(action_pointer, "kind"),
        )
        values: dict[str, ActionInput] = {
            key: value for key, value in table.items() if key not in ("id", "kind")
        }
        if kind == "group" and "actions" in table:
            values["actions"] = _actions(table["actions"], _pointer(action_pointer, "actions"))
        with _at(action_pointer):
            result.append(ActionSpec(identity, kind, values))
    return tuple(result)


def _remediation(value: NativeTomlValue, pointer: str) -> Remediation:
    table = _table(value, pointer)
    _reject_unknown(table, _REMEDIATION_KEYS, pointer)
    if "summary" not in table:
        raise CatalogDefinitionError(
            "remediation requires 'summary'", pointer=pointer, path=("summary",)
        )

    def text(value: NativeTomlValue, key: str, field_pointer: str) -> str:
        with _at(field_pointer):
            return _nonblank_text(_text(value, key, field_pointer), key, ())

    summary = text(table["summary"], "summary", _pointer(pointer, "summary"))
    adapter_id = None
    if "adapter_id" in table:
        adapter_id = text(table["adapter_id"], "adapter_id", _pointer(pointer, "adapter_id"))
    arrays = {}
    for key in _REMEDIATION_ARRAYS:
        field_pointer = _pointer(pointer, key)
        arrays[key] = tuple(
            text(member, key, _pointer(field_pointer, index))
            for index, member in enumerate(_array(table.get(key, []), field_pointer))
        )
    return Remediation(summary, adapter_id=adapter_id, **arrays)
