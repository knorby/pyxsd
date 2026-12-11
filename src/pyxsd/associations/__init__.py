"""Policy-gated document association discovery.

:func:`discover` inspects a document's prolog associations and XSD
instance hints without resolving, fetching, compiling, or executing
anything.  :class:`AssociationCompiler` turns that immutable report
into an immutable :class:`AssociationProgram` under an explicit
:class:`HintMode`: ``OFF`` and the default ``INSPECT`` mode perform no
reads, while ``ADDITIVE``/``DOCUMENT`` resolve selected associations
through the caller's resource policy and append them as ordered
validations on top of an optional authoritative profile.  See the
associations guide for the complete discovery, resolution,
deduplication, and limits matrix.
"""

from pyxsd.associations.compiler import AssociationCompiler
from pyxsd.associations.discovery import discover
from pyxsd.associations.errors import (
    AssociationError,
    AssociationLimitError,
    AssociationResolutionError,
)
from pyxsd.associations.model import (
    AssociationIssue,
    AssociationLimits,
    AssociationProgram,
    AssociationReport,
    AssociationSettings,
    AssociationValidation,
    CatalogAssociation,
    GroupDecision,
    HintMode,
    PseudoAttribute,
    PseudoAttributeSet,
    SchemaLanguage,
    StylesheetAssociation,
    StylesheetCandidate,
    XmlModelAssociation,
    XsdAssociation,
    XsdHintSource,
)
from pyxsd.associations.resolution import (
    AssociationProvenance,
    AssociationResolutionProvenance,
    ResolvedCatalogAssociation,
    StylesheetProvenance,
)

__all__ = [
    "AssociationCompiler",
    "AssociationError",
    "AssociationIssue",
    "AssociationLimitError",
    "AssociationLimits",
    "AssociationProgram",
    "AssociationProvenance",
    "AssociationReport",
    "AssociationResolutionError",
    "AssociationResolutionProvenance",
    "AssociationSettings",
    "AssociationValidation",
    "CatalogAssociation",
    "GroupDecision",
    "HintMode",
    "PseudoAttribute",
    "PseudoAttributeSet",
    "ResolvedCatalogAssociation",
    "SchemaLanguage",
    "StylesheetAssociation",
    "StylesheetCandidate",
    "StylesheetProvenance",
    "XmlModelAssociation",
    "XsdAssociation",
    "XsdHintSource",
    "discover",
]
