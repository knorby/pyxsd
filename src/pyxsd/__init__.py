"""XML schema processing in Python.

XSD and RELAX NG bindings, Schematron validation, and schema-aware XSLT.
"""

from typing import TYPE_CHECKING

__version__ = "1.6.0"

__all__ = [
    "XSD_NS",
    "AddressResolver",
    "Base64Binary",
    "BindingPolicy",
    "Document",
    "ExtensionInventory",
    "ExtensionMember",
    "ExtensionPolicy",
    "ExtensionRegistration",
    "ExtensionRule",
    "ExtensionSelector",
    "ExtensionSnapshot",
    "ExtensionValidation",
    "ExtensionValidationIncompleteError",
    "Extensions",
    "HttpClientTransport",
    "LexicalValue",
    "NamespaceError",
    "OperationParameter",
    "OperationSpec",
    "OperationType",
    "ParseModes",
    "PyXSDError",
    "PyXSDWarning",
    "RemoteLimits",
    "RemoteResourcePolicy",
    "RemoteResponse",
    "RemoteTransport",
    "RemoteTransportError",
    "ResourcePolicy",
    "ResourcePolicyError",
    "Schema",
    "ValidationError",
    "XMLNode",
    "XPathError",
    "XmlLimits",
    "XmlParserPolicy",
    "XmlView",
    "__version__",
    "compile",
    "lexical_attribute",
    "operation",
    "parse",
    "validation_rule",
]

if TYPE_CHECKING:
    from pyxsd.binding import BindingPolicy, ParseModes
    from pyxsd.document import Document
    from pyxsd.exceptions import (
        NamespaceError,
        PyXSDError,
        PyXSDWarning,
        ValidationError,
        XPathError,
    )
    from pyxsd.extension_policy import ExtensionPolicy
    from pyxsd.extension_validation import (
        ExtensionRule,
        ExtensionValidation,
        ExtensionValidationIncompleteError,
        validation_rule,
    )
    from pyxsd.extension_views import XmlView, lexical_attribute
    from pyxsd.extensions import (
        ExtensionRegistration,
        Extensions,
        ExtensionSelector,
        ExtensionSnapshot,
    )
    from pyxsd.namespaces import XSD_NS
    from pyxsd.nodes import XMLNode
    from pyxsd.operations import (
        ExtensionInventory,
        ExtensionMember,
        LexicalValue,
        OperationParameter,
        OperationSpec,
        OperationType,
        operation,
    )
    from pyxsd.remote import (
        AddressResolver,
        HttpClientTransport,
        RemoteLimits,
        RemoteResourcePolicy,
        RemoteResponse,
        RemoteTransport,
        RemoteTransportError,
    )
    from pyxsd.resource_policy import ResourcePolicy, ResourcePolicyError
    from pyxsd.schema import Schema, compile, parse
    from pyxsd.xml_policy import XmlLimits, XmlParserPolicy
    from pyxsd.xsd_data_types import Base64Binary


def __getattr__(name: str):
    # Lazy imports so that ``import pyxsd`` does not pull the parser
    # stack (and the ER tag registry) unless the API is actually used.
    if name == "Base64Binary":
        from pyxsd.xsd_data_types import Base64Binary

        return Base64Binary
    if name in ("BindingPolicy", "ParseModes"):
        from pyxsd import binding

        return getattr(binding, name)
    if name == "Document":
        from pyxsd.document import Document

        return Document
    if name in (
        "NamespaceError",
        "PyXSDError",
        "PyXSDWarning",
        "ValidationError",
        "XPathError",
    ):
        from pyxsd import exceptions

        return getattr(exceptions, name)
    if name in ("ExtensionRegistration", "ExtensionSelector", "ExtensionSnapshot", "Extensions"):
        from pyxsd import extensions

        return getattr(extensions, name)
    if name == "ExtensionPolicy":
        from pyxsd.extension_policy import ExtensionPolicy

        return ExtensionPolicy
    if name in (
        "ExtensionRule",
        "ExtensionValidation",
        "ExtensionValidationIncompleteError",
        "validation_rule",
    ):
        from pyxsd import extension_validation

        return getattr(extension_validation, name)
    if name in ("XmlView", "lexical_attribute"):
        from pyxsd import extension_views

        return getattr(extension_views, name)
    if name in (
        "ExtensionInventory",
        "ExtensionMember",
        "LexicalValue",
        "OperationParameter",
        "OperationSpec",
        "OperationType",
        "operation",
    ):
        from pyxsd import operations

        return getattr(operations, name)
    if name in (
        "AddressResolver",
        "HttpClientTransport",
        "RemoteLimits",
        "RemoteResourcePolicy",
        "RemoteResponse",
        "RemoteTransport",
        "RemoteTransportError",
    ):
        from pyxsd import remote

        return getattr(remote, name)
    if name in ("ResourcePolicy", "ResourcePolicyError"):
        from pyxsd import resource_policy

        return getattr(resource_policy, name)
    if name == "Schema":
        from pyxsd.schema import Schema

        return Schema
    if name == "XMLNode":
        from pyxsd.nodes import XMLNode

        return XMLNode
    if name == "XSD_NS":
        from pyxsd.namespaces import XSD_NS

        return XSD_NS
    if name in ("XmlLimits", "XmlParserPolicy"):
        from pyxsd import xml_policy

        return getattr(xml_policy, name)
    if name == "compile":
        from pyxsd.schema import compile

        return compile
    if name == "parse":
        from pyxsd.schema import parse

        return parse
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
