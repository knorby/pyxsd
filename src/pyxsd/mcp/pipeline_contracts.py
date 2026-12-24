"""Strict wire models for clean-worker pipeline operations.

These models are deliberately distinct from the trusted execution recipes
(``PythonTransformSpec``/``PipelineStep``): they carry only canonical catalog
identities, captured-file references, association settings, and logical
output names. No Python source, shell command, host destination path, or
serialized program object can cross this boundary.
"""

import re
from typing import Annotated

from pydantic import AfterValidator, Field, field_validator, model_validator

from .contracts import ExtensionGrantSpec, ExtensionPolicyConfig, FileRef, Nonempty, WireModel

__all__ = [
    "MAX_CANONICAL_ID_LENGTH",
    "MAX_OUTPUT_NAME_LENGTH",
    "CatalogOverrides",
    "CatalogRefId",
    "FormatCatalogId",
    "FormulaCatalogId",
    "ImplementationCatalogId",
    "OutputName",
    "PipelineConfig",
    "PipelineOutputRef",
    "ProfileCatalogId",
    "RouteId",
    "TransformCatalogId",
    "validate_document_path",
    "validate_output_directory",
    "validate_output_name",
]

MAX_CANONICAL_ID_LENGTH = 256
MAX_OUTPUT_NAME_LENGTH = 128

_TOKEN = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_ROUTE_ID_PATTERN = r"^(?:route-|formula-route-[0-9a-f]{16}-)[0-9a-f]{64}$"
_DIGEST_PATTERN = r"^[0-9a-f]{64}$"
_OUTPUT_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*$"
_DOCUMENT_BASE_URI_MAX = 2048
_GROUP_MAX = 256
_MEDIA_TYPE_MAX = 128
_OUTPUT_DIRECTORY_MAX = 2048
_MAX_MANIFESTS = 32
_MAX_TRANSFORMS = 32
_MAX_OUTPUTS = 8

_OUTPUT_NAME_RE = re.compile(_OUTPUT_NAME_PATTERN)


def _catalog_id_pattern(kind: str) -> str:
    return rf"^catalog:{_TOKEN}/{kind}/{_TOKEN}@{_TOKEN}$"


CatalogRefId = Annotated[
    str,
    Field(
        pattern=_catalog_id_pattern(
            "(?:resource|schema|format|profile|transform|provider|formula|implementation|requirement)"
        ),
        max_length=MAX_CANONICAL_ID_LENGTH,
    ),
]


def _unique_overrides(ids: tuple[str, ...]) -> tuple[str, ...]:
    if len(set(ids)) != len(ids):
        raise ValueError("catalog_overrides must not contain duplicate IDs")
    return ids


CatalogOverrides = Annotated[
    tuple[CatalogRefId, ...], Field(max_length=32), AfterValidator(_unique_overrides)
]


FormatCatalogId = Annotated[
    str,
    Field(pattern=_catalog_id_pattern("format"), max_length=MAX_CANONICAL_ID_LENGTH),
]
ProfileCatalogId = Annotated[
    str,
    Field(pattern=_catalog_id_pattern("profile"), max_length=MAX_CANONICAL_ID_LENGTH),
]
FormulaCatalogId = Annotated[
    str,
    Field(pattern=_catalog_id_pattern("formula"), max_length=MAX_CANONICAL_ID_LENGTH),
]
ImplementationCatalogId = Annotated[
    str,
    Field(pattern=_catalog_id_pattern("implementation"), max_length=MAX_CANONICAL_ID_LENGTH),
]
TransformCatalogId = Annotated[
    str,
    Field(pattern=_catalog_id_pattern("transform"), max_length=MAX_CANONICAL_ID_LENGTH),
]
RouteId = Annotated[str, Field(pattern=_ROUTE_ID_PATTERN, max_length=95)]
Digest = Annotated[str, Field(pattern=_DIGEST_PATTERN)]
OutputName = Annotated[str, Field(pattern=_OUTPUT_NAME_PATTERN, max_length=MAX_OUTPUT_NAME_LENGTH)]


def validate_output_name(name: object) -> str:
    """Return a flat logical output name or raise ``ValueError``.

    The name is a single path segment: no separators, no leading dot, no
    ``..`` spelling, and no trailing dot can reach the scoped directory.
    """
    if not isinstance(name, str) or len(name) > MAX_OUTPUT_NAME_LENGTH:
        raise ValueError("output name exceeds its length budget")
    if _OUTPUT_NAME_RE.match(name) is None:
        raise ValueError("output name must be one portable file-name segment")
    return name


def validate_document_path(path: object) -> str:
    """Return a capture-relative portable path or raise ``ValueError``."""
    if not isinstance(path, str) or not path:
        raise ValueError("document path must be nonempty")
    if "\\" in path or path.startswith("/"):
        raise ValueError("document path must be capture-relative POSIX")
    if any(segment == "" or segment.startswith(".") for segment in path.split("/")):
        raise ValueError("document path segments must be portable")
    return path


def validate_output_directory(value: object) -> str:
    """Return a canonical absolute scoped directory or raise ``ValueError``.

    The coordinator-created scoped directory is an absolute host path (the
    same convention as trusted execution's `output_directory`); empty,
    relative, ``.``, and ``..`` spellings are rejected so outputs can never
    resolve against the worker's working directory or escape the scope.
    """
    if not isinstance(value, str) or not value.startswith("/"):
        raise ValueError("scoped output directory must be an absolute path")
    segments = value.split("/")[1:]
    if not segments or any(segment in ("", ".", "..") for segment in segments):
        raise ValueError("scoped output directory must be a canonical absolute path")
    return value


def _validate_base_uri(value: str | None) -> str | None:
    if value is None:
        return None
    if any(ord(char) <= 32 or ord(char) == 127 for char in value):
        raise ValueError("document base URI must not contain whitespace or controls")
    return value


class PipelineConfig(WireModel):
    """Canonical inputs for rebuilding one configured pipeline in a worker."""

    document: FileRef
    document_digest: Digest
    catalog_manifests: Annotated[tuple[FileRef, ...], Field(max_length=_MAX_MANIFESTS)] = ()
    catalog_overrides: CatalogOverrides = ()
    document_base_uri: Annotated[str | None, Field(max_length=_DOCUMENT_BASE_URI_MAX)] = None
    source_format: FormatCatalogId | None = None
    target_format: FormatCatalogId | None = None
    profile: ProfileCatalogId | None = None
    formula: FormulaCatalogId | None = None
    implementation: ImplementationCatalogId | None = None
    hints: Annotated[
        str | None,
        Field(pattern=r"^(off|inspect|additive|document)$"),
    ] = None
    group: Annotated[str | None, Field(min_length=1, max_length=_GROUP_MAX)] = None
    allow_document_catalogs: bool = False
    extension_policy: ExtensionPolicyConfig | None = None
    host_extension_policy: ExtensionPolicyConfig | None = None
    extension_grants: Annotated[tuple[ExtensionGrantSpec, ...], Field(max_length=64)] = ()

    @field_validator("document_base_uri", mode="after")
    @classmethod
    def check_base_uri(cls, value: str | None) -> str | None:
        return _validate_base_uri(value)

    @model_validator(mode="after")
    def check_document_paths(self) -> "PipelineConfig":
        validate_document_path(self.document.path)
        for ref in self.catalog_manifests:
            validate_document_path(ref.path)
        if self.implementation is not None and self.formula is None:
            raise ValueError("implementation requires a formula selection")
        if len({item.collection for item in self.extension_grants}) != len(self.extension_grants):
            raise ValueError("extension_grants must not repeat a collection")
        return self


def _check_media_type(value: str) -> str:
    if any(ord(char) <= 32 or ord(char) == 127 for char in value):
        raise ValueError("media type must not contain whitespace or controls")
    return value


class PipelineOutputRef(WireModel):
    """Verified metadata for one file written inside a scoped directory."""

    name: OutputName
    media_type: Annotated[Nonempty, Field(max_length=_MEDIA_TYPE_MAX)]
    size: Annotated[int, Field(ge=0)]
    digest: Digest

    @field_validator("media_type", mode="after")
    @classmethod
    def check_media_type(cls, value: str) -> str:
        return _check_media_type(value)
