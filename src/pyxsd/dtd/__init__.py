"""Inspect XML 1.0 DTDs and validate lexical XML or XDM candidates."""

from .api import validate
from .candidate import validate_candidate
from .document import DTDDocument
from .errors import DTDError, DTDIncompleteError, DTDInputError, DTDLimitError, DTDSyntaxError
from .limits import DTDLimits
from .model import (
    AttributeDeclaration,
    ContentModel,
    DeclarationSet,
    DoctypeInfo,
    DTDAttributeValue,
    DTDDeclaration,
    DTDDependency,
    DTDReference,
    DTDSource,
    ElementDeclaration,
    EntityDeclaration,
    NotationDeclaration,
)
from .schema import DTDSchema

__all__ = [
    "AttributeDeclaration",
    "ContentModel",
    "DTDAttributeValue",
    "DTDDeclaration",
    "DTDDependency",
    "DTDDocument",
    "DTDError",
    "DTDIncompleteError",
    "DTDInputError",
    "DTDLimitError",
    "DTDLimits",
    "DTDReference",
    "DTDSchema",
    "DTDSource",
    "DTDSyntaxError",
    "DeclarationSet",
    "DoctypeInfo",
    "ElementDeclaration",
    "EntityDeclaration",
    "NotationDeclaration",
    "validate",
    "validate_candidate",
]
