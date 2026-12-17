"""Failures while parsing or interpreting a schemaless document."""

from __future__ import annotations

from pyxsd.exceptions import PyXSDError
from pyxsd.locations import DataLocation, IssueLocation
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.validation import ValidationReport


class JsonParseError(PyXSDError):
    """Malformed, ambiguous, or non-native JSON input or output.

    ``line``, ``column``, and ``position`` carry the decoder's one-based text
    position and zero-based character offset when the failure came from JSON
    text; value-model failures (duplicate keys, non-finite numbers, unsupported
    host objects) leave them ``None``.
    """

    def __init__(
        self,
        message: str,
        *,
        line: int | None = None,
        column: int | None = None,
        position: int | None = None,
    ) -> None:
        super().__init__(message)
        self.line = line
        self.column = column
        self.position = position


class JsonLimitError(ResourcePolicyError):
    """Native JSON input exceeded one of its structural or byte budgets."""


class TomlParseError(PyXSDError):
    """Malformed or non-native TOML input or output.

    ``source`` is the recorded input name: a stream's string ``name``, or
    ``"<memory>"`` for anonymous text, bytes, streams without a name, and host
    data. ``line`` and ``column`` carry the parser's one-based text position
    for malformed TOML text when the running interpreter's ``tomllib`` exposes
    it, and are ``None`` otherwise, including for value-model failures. A
    parser failure keeps the original ``tomllib.TOMLDecodeError`` as its
    cause.
    """

    def __init__(
        self,
        message: str,
        *,
        source: str = "<memory>",
        line: int | None = None,
        column: int | None = None,
    ) -> None:
        super().__init__(message)
        self.source = source
        self.line = line
        self.column = column


class TomlLimitError(ResourcePolicyError):
    """Native TOML input exceeded one of its structural or byte budgets."""


class TomlProjectionError(PyXSDError):
    """A native TOML value has no encoding under the selected JSON projection.

    ``report`` contains one ``toml-json-projection`` error at the exact data
    location of the first rejected value in document order.
    """

    def __init__(self, message: str, *, location: DataLocation) -> None:
        self.report = ValidationReport(diagnostics_complete=True)
        self.report.add_error(
            message,
            code="toml-json-projection",
            location=location,
            location_precision="exact",
        )
        super().__init__(self.report.issues[0].format())


class YamlParseError(PyXSDError):
    """Malformed, ambiguous, or unsupported YAML input.

    ``source`` is the recorded input name: a stream's string ``name``, or
    ``"<memory>"`` for anonymous text, bytes, streams without a string name,
    and host data. ``line`` and ``column`` are one-based source positions
    when the parser or a node mark supplies them, and ``None`` otherwise.
    """

    def __init__(
        self,
        message: str,
        *,
        source: str = "<memory>",
        line: int | None = None,
        column: int | None = None,
    ) -> None:
        super().__init__(message)
        self.source = source
        self.line = line
        self.column = column


class YamlLimitError(ResourcePolicyError):
    """Native YAML input exceeded one of its byte, document, or structure budgets."""


class YamlProjectionError(PyXSDError):
    """A native YAML value has no encoding under the selected JSON projection.

    ``report`` contains one ``yaml-json-projection`` error at the exact data
    location of the first rejected value in document order.
    """

    def __init__(self, message: str, *, location: DataLocation) -> None:
        self.report = ValidationReport(diagnostics_complete=True)
        self.report.add_error(
            message,
            code="yaml-json-projection",
            location=location,
            location_precision="exact",
        )
        super().__init__(self.report.issues[0].format())


class JsonSchemaError(PyXSDError):
    """JSON Schema could not be compiled or evaluated for this document."""


class ScalarTypeError(PyXSDError):
    """The lexical value at an explicitly pinned location was rejected."""

    def __init__(self, message: str, *, location: IssueLocation) -> None:
        super().__init__(message)
        self.location = location


class XmlMappingError(PyXSDError):
    """A native JSON or TOML value cannot be projected with the supplied XML mapping.

    ``report`` carries the structured diagnostics, including RFC 6901 data
    pointers and projected XML paths where available. Projection stops at the
    first fatal issue, so a failed projection never returns a partial document.
    """

    def __init__(self, report: ValidationReport) -> None:
        self.report = report
        message = (
            report.issues[0].format()
            if report.issues
            else "the JSON value cannot be projected into XML"
        )
        super().__init__(message)


class SchemalessParseError(PyXSDError):
    """Malformed XML with a report, exact location, and open expanded names."""

    def __init__(
        self,
        message: str,
        *,
        location: IssueLocation,
        open_elements: tuple[str, ...],
    ) -> None:
        self.location = location
        self.open_elements = open_elements
        self.report = ValidationReport(diagnostics_complete=True)
        self.report.add_error(
            message, code="xml-malformed", location=location, location_precision="exact"
        )
        super().__init__(self.report.issues[0].format())
