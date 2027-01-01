"""DOCTYPE-driven XML 1.0 assessment."""

from __future__ import annotations

from ..resource_policy import ResourcePolicy
from ..xml_policy import XmlLimits, XmlParserPolicy
from .document import DTDDocument
from .instance import parse_instance
from .limits import DTDLimits
from .resources import DTDInput, DTDResolver

__all__ = ["validate"]


def validate(
    source: DTDInput,
    *,
    resource_policy: ResourcePolicy | None = None,
    uri_resolver: DTDResolver | None = None,
    limits: DTDLimits | None = None,
    xml_policy: XmlParserPolicy | None = None,
    xml_limits: XmlLimits | None = None,
) -> DTDDocument:
    """Assess XML against its authored DOCTYPE and effective declarations.

    Each call composes the internal and external subsets independently.
    The returned document carries validity findings and profile exclusions.
    External parsed general entities require an explicit resource policy.

    :raises pyxsd.dtd.errors.DTDInputError: No DOCTYPE was supplied.
    :raises pyxsd.dtd.errors.DTDSyntaxError: The XML or DTD is malformed.
    :raises pyxsd.dtd.errors.DTDIncompleteError: Required evidence is unavailable.
    """
    return parse_instance(
        None,
        source,
        root=None,
        allow_external_subset_override=False,
        resource_policy=resource_policy,
        uri_resolver=uri_resolver,
        limits=limits,
        xml_policy=xml_policy,
        xml_limits=xml_limits,
    )
