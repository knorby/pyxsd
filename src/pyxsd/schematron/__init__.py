"""Standalone ISO Schematron compilation, validation, and reporting.

Compile a schema once with :func:`compile` or
:meth:`~pyxsd.schematron.SchematronSchema.compile`, then validate any number
of instances with :meth:`~pyxsd.schematron.SchematronSchema.validate`. The
resulting :class:`~pyxsd.schematron.SchematronReport` is the native contract:
ordered outcomes with XDM node identity, rich messages, diagnostics,
properties, and document provenance. It serializes to ISO SVRL, deterministic
JSON, or a generic :class:`~pyxsd.validation.ValidationReport`. Validation never
converts an operational failure into a report; a caught native error is
serialized explicitly with :func:`schematron_error_to_svrl`.

Resource access is explicit. Compilation and validation each accept their own
:class:`~pyxsd.resource_policy.ResourcePolicy`, and validation without one
reaches only local files. Compilation and validation budget types,
:class:`~pyxsd.schematron.SchematronCompileLimits` and
:class:`~pyxsd.schematron.SchematronValidationLimits`, stay separate.
"""

from pyxsd.schematron.errors import (
    SchematronCompileError,
    SchematronError,
    SchematronEvaluationError,
    SchematronLimitError,
)
from pyxsd.schematron.limits import SchematronCompileLimits, SchematronValidationLimits
from pyxsd.schematron.model import (
    ActivePattern,
    DiagnosticMessage,
    FiredRule,
    MessagePart,
    OutcomeKind,
    PropertyMessage,
    SchematronMessage,
    SchematronOutcome,
    SchematronReport,
)
from pyxsd.schematron.schema import SchematronSchema, compile
from pyxsd.schematron.svrl import SchematronSerializationError, schematron_error_to_svrl

__all__ = [
    "ActivePattern",
    "DiagnosticMessage",
    "FiredRule",
    "MessagePart",
    "OutcomeKind",
    "PropertyMessage",
    "SchematronCompileError",
    "SchematronCompileLimits",
    "SchematronError",
    "SchematronEvaluationError",
    "SchematronLimitError",
    "SchematronMessage",
    "SchematronOutcome",
    "SchematronReport",
    "SchematronSchema",
    "SchematronSerializationError",
    "SchematronValidationLimits",
    "compile",
    "schematron_error_to_svrl",
]
