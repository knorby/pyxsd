"""Shared fixtures for NVDL parser tests."""

from __future__ import annotations

import io

import pytest

from pyxsd.namespaces import NamespaceContext, parse_with_namespaces
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy


@pytest.fixture
def nvdl_xml():
    """Return a factory turning NVDL text into a binary memory stream."""

    def make(text: str) -> io.BytesIO:
        return io.BytesIO(text.encode("utf-8"))

    return make


class RecordingPolicy:
    """A resource policy that records reads and parses with strict limits."""

    def __init__(
        self,
        resources: dict[str, bytes] | None = None,
        *,
        deny_read: bool = False,
        deny_parse: bool = False,
        source_id: str | None = None,
    ) -> None:
        self.resources = dict(resources or {})
        self.deny_read = deny_read
        self.deny_parse = deny_parse
        self.source_id = source_id
        self.reads: list[tuple[str, str | None, str]] = []
        self.parses: list[tuple[ResourceData, NamespaceContext]] = []

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        """Record the read and return the mapped bytes under a canonical id."""
        self.reads.append((source, base, purpose))
        if self.deny_read:
            raise ResourcePolicyError("read denied by test policy")
        try:
            content = self.resources[source]
        except KeyError as exc:
            raise ResourcePolicyError(f"unknown test resource {source!r}") from exc
        return ResourceData(self.source_id or source, content)

    def parse(self, data: ResourceData, context: NamespaceContext):
        """Record the parse and parse strictly with policy-configured limits."""
        self.parses.append((data, context))
        if self.deny_parse:
            raise ResourcePolicyError("parse denied by test policy")
        return parse_with_namespaces(
            io.BytesIO(data.content),
            context,
            policy=XmlParserPolicy.strict(),
            limits=XmlLimits(max_bytes=1_000_000, max_depth=64, max_elements=100_000),
        )


@pytest.fixture
def policy_factory():
    """Return a factory building :class:`RecordingPolicy` instances."""

    def make(resources: dict[str, bytes] | None = None, **kwargs) -> RecordingPolicy:
        return RecordingPolicy(resources, **kwargs)

    return make
