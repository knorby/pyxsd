"""Shared fixtures for NVDL parser tests."""

from __future__ import annotations

import importlib.util
import io
import sys
from pathlib import Path

import pytest

from pyxsd.namespaces import NamespaceContext, parse_with_namespaces
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

# Quarantine for the bare-``conftest`` name collision: when the NVDL tree is
# collected in the same invocation as top-level test modules, pytest loads
# this file as the bare ``conftest`` module, shadowing ``tests/conftest.py``
# for importers such as ``tests/test_threading.py``
# (``from conftest import fixture_dir``).  Load the parent conftest by path
# under a unique module name and re-export its helpers, so bare ``conftest``
# provides them whichever file it resolves to.  The parent module defines
# no fixtures, so loading a second instance registers nothing twice.
_PARENT_CONFTEST = Path(__file__).parent.parent / "conftest.py"
_parent_spec = importlib.util.spec_from_file_location("pyxsd_tests_root_conftest", _PARENT_CONFTEST)
assert _parent_spec is not None and _parent_spec.loader is not None
_parent_conftest = importlib.util.module_from_spec(_parent_spec)
sys.modules["pyxsd_tests_root_conftest"] = _parent_conftest
_parent_spec.loader.exec_module(_parent_conftest)

fixture_dir = _parent_conftest.fixture_dir
run_parser = _parent_conftest.run_parser
canonicalize = _parent_conftest.canonicalize
canonical_parse = _parent_conftest.canonical_parse
assert_xml_canonically_equal = _parent_conftest.assert_xml_canonically_equal
FIXTURES_DIR = _parent_conftest.FIXTURES_DIR
ALL_FIXTURES = _parent_conftest.ALL_FIXTURES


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
