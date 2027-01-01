from hashlib import sha256

import pytest

from pyxsd.dtd.errors import DTDLimitError
from pyxsd.dtd.limits import DTDLimits
from pyxsd.dtd.reader import DTDReader
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.resource_refs import resolve_reference


class ClosurePolicy:
    def __init__(self, sources):
        self.sources = sources
        self.reads = []

    def read(self, source, *, base, purpose):
        assert purpose == "schema"
        target = resolve_reference(source, base=base, resolve_symlinks=False)
        self.reads.append(target)
        if target not in self.sources:
            raise ResourcePolicyError(f"not authorized: {target}")
        return self.sources[target]


class Resolver:
    def resolve_system(self, system, *, public_id=None):
        if system == "https://publisher.test/part.dtd":
            return "https://offline.test/part.dtd"
        return None

    def resolve_public(self, public_id):
        return "https://offline.test/part.dtd" if public_id == "-//Example//DTD Part//EN" else None


def test_authored_resolution_does_not_grant_read_authority():
    root = "https://publisher.test/main.dtd"
    mapped = "https://offline.test/part.dtd"
    policy = ClosurePolicy({root: ResourceData(root, b'<!ENTITY % part SYSTEM "part.dtd">%part;')})
    reader = DTDReader(policy, uri_resolver=Resolver())
    assert reader.resolve_authored(None, "part.dtd", base_uri=root) == mapped
    assert reader.resolve_authored("-//Example//DTD Part//EN", None, base_uri=root) == mapped
    assert reader.resolve_authored(None, None, base_uri=root) is None
    assert policy.reads == []
    with pytest.raises(ResourcePolicyError, match=mapped):
        reader.read_external(root)
    assert policy.reads == [root, mapped]


def test_repeated_verified_reads_are_reauthorized_and_counted():
    root = "https://example.test/root.dtd"
    part = "https://example.test/part.dtd"
    content = b"<!ELEMENT doc EMPTY>"
    policy = ClosurePolicy(
        {
            root: ResourceData(root, b'<!ENTITY % part SYSTEM "part.dtd">%part;%part;'),
            part: ResourceData(part, content),
        }
    )
    result = DTDReader(policy).read_external(root)
    assert policy.reads == [root, part, part]
    assert [edge.sha256 for edge in result.dependencies[1:]] == [sha256(content).hexdigest()] * 2
    assert len(result.declarations.events) == 3
    limited = DTDReader(policy, limits=DTDLimits(max_entity_expansions=1))
    with pytest.raises(DTDLimitError) as raised:
        limited.read_external(root)
    assert raised.value.budget == "max_entity_expansions"
    assert raised.value.observed == 2
