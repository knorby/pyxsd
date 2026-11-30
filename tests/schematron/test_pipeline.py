"""Whole-pipeline contracts that the per-stage suites cannot observe.

Each test here drives the public :func:`pyxsd.schematron.compile` and
``SchematronSchema.validate`` facade across stage boundaries: the built-in
:class:`~pyxsd.remote.RemoteResourcePolicy` state machine over the complete
schema closure, the root XML parser controls carried into dependencies, one
compile budget shared by resource closure and abstract expansion, anonymous
pattern serialization, and the public failure taxonomy at the XSLT host and
expression boundaries.

Every remote test injects an in-memory transport and resolver; the autouse
fixture turns any real socket use into a failure, so nothing reaches the
network.
"""

from __future__ import annotations

import io
import json
import socket
import xml.etree.ElementTree as ET
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest
from tests.xslt.support import run_workers

from pyxsd.namespaces import NamespaceContext
from pyxsd.remote import (
    AddressResolver,
    RemoteLimits,
    RemoteResourcePolicy,
    RemoteResponse,
    RemoteTransportError,
)
from pyxsd.resource_policy import ResourceData, ResourcePolicyError
from pyxsd.schematron import (
    SchematronCompileError,
    SchematronCompileLimits,
    SchematronEvaluationError,
    SchematronLimitError,
    SchematronSchema,
)
from pyxsd.schematron import compile as compile_schematron
from pyxsd.schematron.resources import load_schema_source, resolve_resources
from pyxsd.xml_policy import XmlLimits, XmlParserPolicy

NS = "http://purl.oclc.org/dsdl/schematron"
SVRL = "http://purl.oclc.org/dsdl/svrl"
XSLT = "http://www.w3.org/1999/XSL/Transform"
GLOBAL_ADDRESS = "93.184.216.34"

ROOT = "https://a.example/schemas/root.sch"
CHILD = "https://a.example/schemas/child.sch"
MID = "https://a.example/schemas/mid.sch"
TYPES = "https://a.example/schemas/types.sch"
OTHER = "https://b.example/other.sch"
LIB = "https://b.example/lib.xsl"


def _schema(body: str, *, attrs: str = "") -> str:
    return f'<schema xmlns="{NS}" xmlns:xsl="{XSLT}"{attrs}>{body}</schema>'


def _pattern(identifier: str, body: str = "") -> str:
    return f'<pattern xmlns="{NS}" id="{identifier}">{body}</pattern>'


def _rule(check_id: str = "a") -> str:
    """One rule that always fails, in whichever element shape a test splices."""
    return f'<rule xmlns="{NS}" context="/root"><assert id="{check_id}" test="false()">x</assert></rule>'


class _NamedStream(io.BytesIO):
    """A binary stream that carries a source name, like an open file."""

    def __init__(self, data: bytes, name: str) -> None:
        super().__init__(data)
        self.name = name


def _response(
    url: str, content: str, *, status: int = 200, headers: dict[str, str] | None = None
) -> RemoteResponse:
    return RemoteResponse(url, status, headers or {}, content.encode("utf-8"))


class _Transport:
    """An in-memory transport that records every request it serves."""

    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = dict(responses)
        self.requests: list[str] = []

    def fetch(self, url: str, *, limits: RemoteLimits) -> RemoteResponse:
        self.requests.append(url)
        response = self.responses[url]
        if isinstance(response, Exception):
            raise response
        return response


class _Resolver:
    """Resolve every host to one public address."""

    def __call__(self, host: str, port: int) -> list[str]:
        return [GLOBAL_ADDRESS]


RESOLVER: AddressResolver = _Resolver()


def _remote(transport: _Transport, **kwargs: Any) -> RemoteResourcePolicy:
    kwargs.setdefault("resolver", RESOLVER)
    return RemoteResourcePolicy(transport=transport, **kwargs)


class _RecordingRemotePolicy(RemoteResourcePolicy):
    """The built-in policy, recording the ``(source, base, purpose)`` of each read."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.reads: list[tuple[str, str | None, str]] = []

    def read(self, source: str, *, base: str | None, purpose: Any) -> Any:
        self.reads.append((source, base, purpose))
        return super().read(source, base=base, purpose=purpose)


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a remote resource test attempted real network access")

    monkeypatch.setattr(socket, "socket", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)


# -- the built-in remote policy over the complete schema closure --------------


def _local_root(tmp_path: Path, href: str, *, attrs: str = "") -> Path:
    path = tmp_path / "root.sch"
    path.write_text(_schema(f'<include href="{href}"/>', attrs=attrs), encoding="utf-8")
    return path


def test_a_local_schema_cannot_fetch_a_remote_dependency_by_default(tmp_path: Path) -> None:
    root = _local_root(tmp_path, CHILD)
    transport = _Transport({CHILD: _response(CHILD, _pattern("remote", _rule("a")))})

    with pytest.raises(ResourcePolicyError, match="allow_local_remote"):
        compile_schematron(root, resource_policy=_remote(transport))

    assert transport.requests == []


def test_a_local_schema_remote_dependency_needs_the_flag(tmp_path: Path) -> None:
    root = _local_root(tmp_path, CHILD)
    transport = _Transport({CHILD: _response(CHILD, _pattern("remote", _rule("a")))})

    schema = compile_schematron(root, resource_policy=_remote(transport, allow_local_remote=True))

    assert isinstance(schema, SchematronSchema)
    assert transport.requests == [CHILD]
    assert [outcome.check_id for outcome in schema.validate(b"<root/>").outcomes] == ["a"]


@pytest.mark.parametrize("named", [False, True], ids=["bytes", "named-stream"])
def test_a_stream_schema_dependency_is_never_a_remote_root(named: bool, tmp_path: Path) -> None:
    document = _schema(f'<include href="{ROOT}"/>').encode()
    name = str(tmp_path / "stream.sch")
    responses = {
        ROOT: _response(ROOT, _pattern("remote", '<include href="child.sch"/>')),
        CHILD: _response(CHILD, _rule("a")),
    }

    def source() -> Any:
        return _NamedStream(document, name) if named else document

    def compile_stream(**limits: Any) -> SchematronSchema:
        policy = _remote(
            _Transport(responses), allow_local_remote=True, limits=RemoteLimits(**limits)
        )
        return compile_schematron(source(), resource_policy=policy)

    # Without the flag the stream's reference is a local-to-remote dependency.
    transport = _Transport(responses)
    with pytest.raises(ResourcePolicyError, match="allow_local_remote"):
        compile_schematron(source(), resource_policy=_remote(transport))
    assert transport.requests == []

    # With the flag both reads are dependencies inside the stream's own
    # closure: no root read was ever available to claim, so one resource
    # budget admits exactly one of them and the second is refused.
    with pytest.raises(ResourcePolicyError, match="resources=1") as refused:
        compile_stream(resources=1)
    assert not isinstance(refused.value, SchematronCompileError)

    schema = compile_stream(resources=2)
    assert schema.validate(b"<root/>").is_valid is False


def test_a_stream_dependency_is_a_dependency_even_outside_a_policy_scope() -> None:
    """The base alone keeps the read a dependency when no compilation scope is open."""
    source = _schema(f'<include href="{ROOT}"/>').encode()
    transport = _Transport({ROOT: _response(ROOT, _pattern("remote"))})

    # Driving the stages by hand enters no policy_compilation scope. The
    # anonymous stream's <memory> base still makes the read a local-to-remote
    # dependency instead of the root read a baseless dependency would be.
    with pytest.raises(ResourcePolicyError, match="allow_local_remote"):
        resolve_resources(
            load_schema_source(io.BytesIO(source), resource_policy=_remote(transport)),
            resource_policy=_remote(transport),
        )

    assert transport.requests == []


def test_a_remote_root_admits_its_same_origin_dependencies() -> None:
    transport = _Transport(
        {
            ROOT: _response(ROOT, _schema('<include href="child.sch"/>')),
            CHILD: _response(CHILD, _pattern("child", _rule("a"))),
        }
    )

    schema = compile_schematron(ROOT, resource_policy=_remote(transport))

    assert transport.requests == [ROOT, CHILD]
    assert [outcome.check_id for outcome in schema.validate(b"<root/>").outcomes] == ["a"]


def test_a_remote_root_cross_origin_dependency_is_denied_before_the_fetch() -> None:
    transport = _Transport(
        {
            ROOT: _response(ROOT, _schema(f'<include href="{OTHER}"/>')),
            OTHER: _response(OTHER, _pattern("other", _rule("a"))),
        }
    )

    with pytest.raises(ResourcePolicyError, match="cross-origin"):
        compile_schematron(ROOT, resource_policy=_remote(transport))

    assert transport.requests == [ROOT]


def test_a_remote_root_cross_origin_dependency_needs_an_allowed_origin() -> None:
    transport = _Transport(
        {
            ROOT: _response(ROOT, _schema(f'<include href="{OTHER}"/>')),
            OTHER: _response(OTHER, _pattern("other", _rule("a"))),
        }
    )

    schema = compile_schematron(
        ROOT, resource_policy=_remote(transport, allowed_origins=("https://b.example",))
    )

    assert transport.requests == [ROOT, OTHER]
    assert schema.validate(b"<root/>").is_valid is False


def _chain() -> dict[str, RemoteResponse]:
    """A root that includes a pattern that includes one more resource."""
    return {
        ROOT: _response(ROOT, _schema('<include href="mid.sch"/>')),
        MID: _response(MID, _pattern("mid", '<include href="types.sch"/>')),
        TYPES: _response(TYPES, _rule("a")),
    }


def test_dependency_depth_is_bounded_across_the_whole_closure() -> None:
    tight = _Transport(_chain())

    with pytest.raises(ResourcePolicyError, match="depth=1"):
        compile_schematron(ROOT, resource_policy=_remote(tight, limits=RemoteLimits(depth=1)))
    assert tight.requests == [ROOT, MID]

    exact = _Transport(_chain())
    schema = compile_schematron(ROOT, resource_policy=_remote(exact, limits=RemoteLimits(depth=2)))
    assert exact.requests == [ROOT, MID, TYPES]
    assert schema.validate(b"<root/>").is_valid is False


def test_the_remote_resource_budget_covers_every_dependency() -> None:
    transport = _Transport(_chain())

    with pytest.raises(ResourcePolicyError, match="resources=1"):
        compile_schematron(
            ROOT, resource_policy=_remote(transport, limits=RemoteLimits(resources=1))
        )

    # The second unique URL is refused before its request: no read is a root.
    assert transport.requests == [ROOT]


def test_the_closure_byte_budget_spans_the_root_and_its_dependencies() -> None:
    root_doc = _schema('<include href="child.sch"/>')
    child_doc = _pattern("child", _rule("a"))
    budget = len(root_doc) + len(child_doc)

    def transport() -> _Transport:
        return _Transport({ROOT: _response(ROOT, root_doc), CHILD: _response(CHILD, child_doc)})

    response = max(len(root_doc), len(child_doc))
    exact = RemoteLimits(response_bytes=response, closure_bytes=budget)
    assert compile_schematron(ROOT, resource_policy=_remote(transport(), limits=exact))

    over = RemoteLimits(response_bytes=response, closure_bytes=budget - 1)
    with pytest.raises(ResourcePolicyError, match="closure_bytes"):
        compile_schematron(ROOT, resource_policy=_remote(transport(), limits=over))


def test_the_redirect_budget_is_shared_by_the_root_and_its_dependencies() -> None:
    final_root = "https://a.example/schemas/real/root.sch"
    redirecting_types = "https://a.example/schemas/real/types.sch"
    final_types = "https://a.example/schemas/real/deep/types.sch"
    responses = {
        ROOT: _response(ROOT, "", status=302, headers={"Location": "real/root.sch"}),
        final_root: _response(final_root, _schema('<include href="types.sch"/>')),
        redirecting_types: _response(
            redirecting_types, "", status=302, headers={"Location": "deep/types.sch"}
        ),
        final_types: _response(final_types, _pattern("types", _rule("a"))),
    }

    shared = _Transport(responses)
    with pytest.raises(ResourcePolicyError, match="redirects=1"):
        compile_schematron(ROOT, resource_policy=_remote(shared, limits=RemoteLimits(redirects=1)))
    assert shared.requests == [ROOT, final_root, redirecting_types]

    exact = _Transport(responses)
    schema = compile_schematron(
        ROOT, resource_policy=_remote(exact, limits=RemoteLimits(redirects=2))
    )
    assert exact.requests == [ROOT, final_root, redirecting_types, final_types]
    assert schema.validate(b"<root/>").is_valid is False


def test_a_remote_schema_cannot_pivot_to_a_local_include() -> None:
    transport = _Transport({ROOT: _response(ROOT, _schema(r'<include href="C:\secrets\x.sch"/>'))})

    with pytest.raises(ResourcePolicyError, match="pivot"):
        compile_schematron(ROOT, resource_policy=_remote(transport, allow_local_remote=True))

    assert transport.requests == [ROOT]


def test_the_policy_sees_the_canonical_containing_resource_as_the_base(
    tmp_path: Path,
) -> None:
    # An xml:base changes the XDM base URI of the referencing element; the
    # policy base stays the canonical identity of the containing document.
    local = tmp_path / "sub" / "local.sch"
    local.parent.mkdir(parents=True)
    local.write_text(_pattern("local", _rule("local-check")), encoding="utf-8")
    root = tmp_path / "root.sch"
    root.write_text(
        _schema(f'<include href="local.sch"/><include href="{CHILD}"/>', attrs=' xml:base="sub/"'),
        encoding="utf-8",
    )
    transport = _Transport({CHILD: _response(CHILD, _pattern("remote", _rule("remote-check")))})
    policy = _RecordingRemotePolicy(transport=transport, resolver=RESOLVER, allow_local_remote=True)

    compile_schematron(root, resource_policy=policy)

    assert policy.reads == [
        (str(root), None, "schema"),
        (str(local.resolve()), str(root.resolve()), "schema"),
        (CHILD, str(root.resolve()), "schema"),
    ]
    assert transport.requests == [CHILD]


def test_a_redirected_root_passes_its_canonical_url_as_the_dependency_base() -> None:
    final_root = "https://a.example/schemas/real/root.sch"
    final_child = "https://a.example/schemas/real/child.sch"
    transport = _Transport(
        {
            ROOT: _response(ROOT, "", status=302, headers={"Location": "real/root.sch"}),
            final_root: _response(final_root, _schema('<include href="child.sch"/>')),
            final_child: _response(final_child, _pattern("child", _rule("a"))),
        }
    )
    policy = _RecordingRemotePolicy(transport=transport, resolver=RESOLVER)

    compile_schematron(ROOT, resource_policy=policy)

    assert policy.reads == [
        (ROOT, None, "schema"),
        (final_child, final_root, "schema"),
    ]
    assert transport.requests == [ROOT, final_root, final_child]


def test_one_policy_gives_sequential_compiles_separate_closures() -> None:
    first = "https://a.example/one.sch"
    second = "https://a.example/two.sch"
    child = "https://a.example/child.sch"
    transport = _Transport(
        {
            first: _response(first, _schema('<include href="child.sch"/>')),
            second: _response(second, _schema('<include href="child.sch"/>')),
            child: _response(child, _pattern("child", _rule("a"))),
        }
    )
    policy = _remote(transport, limits=RemoteLimits(resources=2))

    for url in (first, second):
        assert compile_schematron(url, resource_policy=policy)

    assert transport.requests == [first, child, second, child]


class _GatedTransport(_Transport):
    """Hold every worker at its root fetch until all of them have arrived.

    Without the gate a shared closure could pass by luck: each root read of
    the built-in policy's fallback closure resets it, so a compile that
    finishes before the next root read never sees another compile's reads.
    Releasing every root fetch together puts all eight children after all
    eight roots, which one shared closure cannot admit under a two-resource
    budget.
    """

    def __init__(self, responses: dict[str, Any], gate: Barrier, roots: frozenset[str]) -> None:
        super().__init__(responses)
        self._gate = gate
        self._roots = roots

    def fetch(self, url: str, *, limits: RemoteLimits) -> RemoteResponse:
        if url in self._roots:
            self._gate.wait()
        return super().fetch(url, limits=limits)


def test_concurrent_compiles_share_one_policy_without_sharing_a_closure() -> None:
    workers = 8
    roots = [f"https://a.example/one-{index}/root.sch" for index in range(workers)]
    children = [f"https://a.example/one-{index}/child.sch" for index in range(workers)]
    root_docs = {
        root: _schema('<include href="child.sch"/>', attrs=f' id="s{index}"')
        for index, root in enumerate(roots)
    }
    responses: dict[str, Any] = {root: _response(root, doc) for root, doc in root_docs.items()}
    responses.update(
        {child: _response(child, _pattern("remote", _rule("a"))) for child in children}
    )
    # Each closure is exactly two resources and exactly its own two bodies.
    body = len(root_docs[roots[0]]) + len(_pattern("remote", _rule("a")))
    gate = Barrier(workers, timeout=60)
    transport = _GatedTransport(responses, gate, frozenset(roots))
    policy = _remote(
        transport, limits=RemoteLimits(resources=2, response_bytes=body, closure_bytes=body)
    )
    barrier = Barrier(workers, timeout=60)

    def work(index: int, _barrier: Barrier = barrier) -> tuple[str, list[str]]:
        try:
            _barrier.wait()
            schema = compile_schematron(roots[index], resource_policy=policy)
            report = schema.validate(b"<root/>")
            return roots[index], [outcome.check_id for outcome in report.outcomes]
        except BaseException:
            # A peer must not wait at the gate for a worker that never arrives.
            gate.abort()
            raise

    results = run_workers(barrier, work)

    assert [root for root, _ in results] == roots
    assert all(outcomes == ["a"] for _, outcomes in results)
    # Each closure fetched exactly its own root and dependency.
    assert sorted(transport.requests) == sorted([*roots, *children])


def test_a_transport_failure_for_a_dependency_keeps_its_own_identity() -> None:
    transport = _Transport(
        {
            ROOT: _response(ROOT, _schema('<include href="child.sch"/>')),
            CHILD: RemoteTransportError("offline"),
        }
    )

    with pytest.raises(RemoteTransportError, match="offline"):
        compile_schematron(ROOT, resource_policy=_remote(transport))

    assert transport.requests == [ROOT, CHILD]


# -- root XML parser controls reach every dependency --------------------------


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


#: Depth five: pattern, rule, assert, and two foreign elements.
_DEEP_DEPENDENCY = _pattern(
    "deep",
    '<rule context="/root/a/b/c"><assert test="false()"><x xmlns="urn:x"><y/></x></assert></rule>',
)


def test_the_root_depth_limit_bounds_an_included_dependency(tmp_path: Path) -> None:
    _write(tmp_path / "deep.sch", _DEEP_DEPENDENCY)
    root = _write(tmp_path / "root.sch", _schema('<include href="deep.sch"/>'))
    # The two-level root passes a bound its five-level dependency exceeds.
    assert compile_schematron(root, xml_limits=XmlLimits(max_depth=5))

    with pytest.raises(ResourcePolicyError, match="max_depth=4"):
        compile_schematron(root, xml_limits=XmlLimits(max_depth=4))


def test_the_root_depth_limit_bounds_an_extends_dependency(tmp_path: Path) -> None:
    _write(
        tmp_path / "shared.sch",
        f'<rule xmlns="{NS}" id="shared"><assert test="false()"><emph>'
        '<x xmlns="urn:x"><y/></x></emph></assert></rule>',
    )
    root = _write(
        tmp_path / "root.sch",
        _schema(
            '<pattern id="p"><rule context="/root"><extends href="shared.sch#shared"/></rule></pattern>'
        ),
    )
    # The four-level root passes a bound its five-level dependency exceeds.
    assert compile_schematron(root, xml_limits=XmlLimits(max_depth=5))

    with pytest.raises(ResourcePolicyError, match="max_depth=4"):
        compile_schematron(root, xml_limits=XmlLimits(max_depth=4))


def test_the_root_element_limit_bounds_an_included_dependency(tmp_path: Path) -> None:
    _write(tmp_path / "deep.sch", _DEEP_DEPENDENCY)
    root = _write(tmp_path / "root.sch", _schema('<include href="deep.sch"/>'))
    # The root has two start tags; the dependency has five.
    assert compile_schematron(root, xml_limits=XmlLimits(max_elements=5))

    with pytest.raises(ResourcePolicyError, match="max_elements=4"):
        compile_schematron(root, xml_limits=XmlLimits(max_elements=4))


def test_the_root_byte_limit_bounds_an_included_dependency(tmp_path: Path) -> None:
    dependency = _write(tmp_path / "deep.sch", _DEEP_DEPENDENCY)
    root = _write(tmp_path / "root.sch", _schema('<include href="deep.sch"/>'))
    assert len(root.read_bytes()) < len(dependency.read_bytes())
    assert compile_schematron(root, xml_limits=XmlLimits(max_bytes=len(dependency.read_bytes())))

    with pytest.raises(ResourcePolicyError, match="max_bytes"):
        compile_schematron(root, xml_limits=XmlLimits(max_bytes=len(dependency.read_bytes()) - 1))


def test_the_root_parser_policy_governs_an_included_dependency(tmp_path: Path) -> None:
    _write(
        tmp_path / "dtd.sch",
        '<!DOCTYPE pattern [<!ENTITY e "x">]>'
        f'<pattern xmlns="{NS}" id="d"><rule context="/root"><assert test="false()">&e;</assert></rule></pattern>',
    )
    root = _write(tmp_path / "root.sch", _schema('<include href="dtd.sch"/>'))
    assert compile_schematron(root)

    with pytest.raises(ResourcePolicyError, match="DOCTYPE"):
        compile_schematron(root, xml_policy=XmlParserPolicy.strict())


# -- one compile budget across closure and expansion --------------------------


def _budget_schema(tmp_path: Path) -> Path:
    """Three included elements followed by three abstract-expansion elements."""
    _write(
        tmp_path / "inc.sch",
        _pattern("inc", '<rule context="/root/i"><assert id="i" test="false()">i</assert></rule>'),
    )
    return _write(
        tmp_path / "root.sch",
        _schema(
            '<pattern abstract="true" id="abs">'
            '<rule context="$ctx"><assert id="a" test="false()">a</assert></rule>'
            "</pattern>"
            '<pattern is-a="abs"><param name="ctx" value="/root/a"/></pattern>'
            '<include href="inc.sch"/>'
        ),
    )


def test_max_expanded_elements_bounds_closure_and_expansion_together(tmp_path: Path) -> None:
    root = _budget_schema(tmp_path)

    # Neither stage exceeds five alone; together they produce six.
    exact = compile_schematron(root, limits=SchematronCompileLimits(max_expanded_elements=6))
    report = exact.validate(b"<root><a/><i/></root>")
    assert sorted(outcome.check_id for outcome in report.outcomes) == ["a", "i"]
    with pytest.raises(SchematronLimitError) as caught:
        compile_schematron(root, limits=SchematronCompileLimits(max_expanded_elements=5))
    assert (caught.value.stage, caught.value.budget, caught.value.configured) == (
        "compile",
        "max_expanded_elements",
        5,
    )
    assert caught.value.observed == 6


def test_the_shared_budget_is_charged_in_production_order(tmp_path: Path) -> None:
    root = _budget_schema(tmp_path)

    # The three include elements fit; the first abstract-expansion element is
    # the fourth unit and crosses the bound.
    with pytest.raises(SchematronLimitError) as caught:
        compile_schematron(root, limits=SchematronCompileLimits(max_expanded_elements=3))
    assert caught.value.observed == 4


def test_a_zero_shared_budget_admits_no_spliced_element(tmp_path: Path) -> None:
    root = _budget_schema(tmp_path)

    with pytest.raises(SchematronLimitError) as caught:
        compile_schematron(root, limits=SchematronCompileLimits(max_expanded_elements=0))
    assert (caught.value.configured, caught.value.observed) == (0, 1)


def test_the_shared_budget_never_counts_the_original_root_tree(tmp_path: Path) -> None:
    root = _write(
        tmp_path / "root.sch",
        _schema(
            '<pattern id="p"><rule context="/root"><assert test="true()">x</assert></rule></pattern>'
        ),
    )

    assert compile_schematron(root, limits=SchematronCompileLimits(max_expanded_elements=0))


# -- anonymous patterns keep their native identity in SVRL -------------------


_ANONYMOUS_SCHEMA = f"""<schema xmlns="{NS}">
  <pattern>
    <rule id="r1" context="/root/a"><assert id="a1" test="false()">one</assert></rule>
    <rule id="r1b" context="/root/b"><report id="rep1" test="true()">one-report</report></rule>
  </pattern>
  <pattern>
    <rule id="r2" context="/root/a"><assert id="a2" test="false()">two</assert></rule>
  </pattern>
</schema>"""


def _svrl_plan(serialized: str) -> list[list[tuple[str, str | None, str | None]]]:
    """Group SVRL root children under the active pattern that precedes them."""
    plan: list[list[tuple[str, str | None, str | None]]] = []
    for element in ET.fromstring(serialized):
        tag = element.tag.rsplit("}", 1)[-1]
        if tag == "active-pattern":
            plan.append([])
        elif tag.startswith("ns-prefix"):
            continue
        else:
            where = element.get("context") or element.get("location")
            plan[-1].append((tag, element.get("id"), where))
    return plan


def test_anonymous_patterns_pair_their_own_rules_and_outcomes_in_svrl() -> None:
    report = compile_schematron(_ANONYMOUS_SCHEMA.encode()).validate(b"<root><a/><b/></root>")

    assert [(outcome.check_id, outcome.rule_id) for outcome in report.outcomes] == [
        ("a1", "r1"),
        ("a2", "r2"),
        ("rep1", "r1b"),
    ]
    assert [active.pattern_id for active in report.active_patterns] == [None, None]
    assert [active.pattern_ordinal for active in report.active_patterns] == [0, 1]
    assert [rule.pattern_ordinal for rule in report.fired_rules] == [0, 1, 0]
    assert [outcome.pattern_ordinal for outcome in report.outcomes] == [0, 1, 0]

    assert _svrl_plan(report.to_svrl()) == [
        [
            ("fired-rule", "r1", "/root[1]/a[1]"),
            ("failed-assert", "a1", "/root[1]/a[1]"),
            ("fired-rule", "r1b", "/root[1]/b[1]"),
            ("successful-report", "rep1", "/root[1]/b[1]"),
        ],
        [("fired-rule", "r2", "/root[1]/a[1]"), ("failed-assert", "a2", "/root[1]/a[1]")],
    ]
    # Serialization groups a copy of the plan; the native production order
    # and every native outcome are unchanged.
    assert [outcome.check_id for outcome in report.outcomes] == ["a1", "a2", "rep1"]


def test_an_anonymous_pattern_keeps_its_documents_apart_in_svrl(tmp_path: Path) -> None:
    _write(tmp_path / "sub.xml", "<root><a/><b/></root>")
    main = _write(tmp_path / "main.xml", "<root><a/><b/></root>")
    schema = compile_schematron(
        _schema(
            "<pattern documents=\"('sub.xml')\">"
            '<rule id="r" context="/root/a"><assert id="a" test="false()">x</assert></rule>'
            "</pattern>",
            attrs=' queryBinding="xslt2"',
        ).encode()
    )

    report = schema.validate(main)

    assert [active.pattern_ordinal for active in report.active_patterns] == [0, 0]
    assert [active.document_uri for active in report.active_patterns] == [
        main.resolve().as_uri(),
        (tmp_path / "sub.xml").resolve().as_uri(),
    ]
    assert _svrl_plan(report.to_svrl()) == [
        [("fired-rule", "r", "/root[1]/a[1]"), ("failed-assert", "a", "/root[1]/a[1]")],
        [("fired-rule", "r", "/root[1]/a[1]"), ("failed-assert", "a", "/root[1]/a[1]")],
    ]
    assert [outcome.document_uri for outcome in report.outcomes] == [
        main.resolve().as_uri(),
        (tmp_path / "sub.xml").resolve().as_uri(),
    ]


def test_json_and_generic_issues_carry_the_pattern_ordinal() -> None:
    report = compile_schematron(_ANONYMOUS_SCHEMA.encode()).validate(b"<root><a/><b/></root>")

    payload = json.loads(report.to_json())
    assert [active["pattern_ordinal"] for active in payload["active_patterns"]] == [0, 1]
    assert [rule["pattern_ordinal"] for rule in payload["fired_rules"]] == [0, 1, 0]
    assert [outcome["pattern_ordinal"] for outcome in payload["outcomes"]] == [0, 1, 0]
    assert [
        (issue.details or {}).get("pattern_ordinal")
        for issue in report.to_validation_report().issues
    ] == [0, 1, 0]


# -- public failure taxonomy at the XSLT host boundary ------------------------


class _FilePolicy:
    """Serve local files, refusing any whose name contains *denied*."""

    def __init__(self, *denied: str) -> None:
        self.denied = denied
        self.reads: list[tuple[str, str | None, str]] = []

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        self.reads.append((source, base, purpose))
        if any(token in source for token in self.denied):
            raise ResourcePolicyError(f"{source} is not an authorized module")
        return ResourceData(source, Path(source).read_bytes())

    def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
        return ET.fromstring(data.content)


def _xsl_root(tmp_path: Path, declaration: str) -> Path:
    return _write(
        tmp_path / "root.sch",
        _schema(
            f"{declaration}"
            '<pattern id="p"><rule context="/root"><assert test="true()">x</assert></rule></pattern>'
        ),
    )


def test_an_imported_xslt_module_is_a_dependency_never_a_root() -> None:
    module = (
        f'<xsl:stylesheet xmlns:xsl="{XSLT}" version="1.0">'
        '<xsl:key name="k" match="item" use="@id"/></xsl:stylesheet>'
    )
    root_doc = _schema(
        f'<xsl:include href="{LIB}"/>'
        '<pattern id="p"><rule context="/root"><assert test="true()">x</assert></rule></pattern>'
    )
    responses = {ROOT: _response(ROOT, root_doc), LIB: _response(LIB, module)}

    # A cross-origin module of a remote schema is not admitted by default.
    transport = _Transport(responses)
    with pytest.raises(ResourcePolicyError, match="allow_local_remote"):
        compile_schematron(ROOT, resource_policy=_remote(transport))
    assert transport.requests == [ROOT]

    # Whatever admits it, it is charged to the schema's own closure: as the
    # second unique resource it exhausts a one-resource budget instead of
    # resetting it the way a root read would.
    transport = _Transport(responses)
    with pytest.raises(ResourcePolicyError, match="resources=1"):
        compile_schematron(
            ROOT,
            resource_policy=_remote(
                transport, allow_local_remote=True, limits=RemoteLimits(resources=1)
            ),
        )
    assert transport.requests == [ROOT]


def test_a_denied_imported_module_is_a_resource_denial(tmp_path: Path) -> None:
    _write(tmp_path / "lib.xsl", f'<xsl:stylesheet xmlns:xsl="{XSLT}" version="1.0"/>')
    root = _xsl_root(tmp_path, '<xsl:include href="lib.xsl"/>')
    policy = _FilePolicy("lib.xsl")

    with pytest.raises(ResourcePolicyError, match="not an authorized module"):
        compile_schematron(root, resource_policy=policy)

    assert policy.reads == [
        (str(root), None, "schema"),
        (str((tmp_path / "lib.xsl").resolve()), None, "schema"),
    ]


def test_a_denied_nested_module_is_a_resource_denial(tmp_path: Path) -> None:
    """A denial inside a module the library includes keeps its category."""
    _write(
        tmp_path / "lib.xsl",
        f'<xsl:stylesheet xmlns:xsl="{XSLT}" version="1.0">'
        '<xsl:include href="denied.xsl"/></xsl:stylesheet>',
    )
    _write(tmp_path / "denied.xsl", f'<xsl:stylesheet xmlns:xsl="{XSLT}" version="1.0"/>')
    root = _xsl_root(tmp_path, '<xsl:include href="lib.xsl"/>')
    policy = _FilePolicy("denied.xsl")

    with pytest.raises(ResourcePolicyError, match="not an authorized module"):
        compile_schematron(root, resource_policy=policy)

    assert [read[0].rsplit("/", 1)[-1] for read in policy.reads] == [
        "root.sch",
        "lib.xsl",
        "denied.xsl",
    ]


@pytest.mark.parametrize(
    "declaration",
    [
        '<xsl:include href="missing.xsl"/>',
        '<xsl:key name="k"/>',
        '<xsl:attribute-set name="a"/>',
        "<xsl:include/>",
    ],
    ids=["missing-module", "invalid-key", "unsupported-declaration", "include-without-href"],
)
def test_genuine_xslt_static_failures_stay_compile_errors(tmp_path: Path, declaration: str) -> None:
    root = _xsl_root(tmp_path, declaration)

    with pytest.raises(SchematronCompileError) as caught:
        compile_schematron(root, resource_policy=_FilePolicy())

    assert not isinstance(caught.value, ResourcePolicyError)
    assert not isinstance(caught.value.__cause__, ResourcePolicyError)


# -- expression-time denials carry Schematron provenance ----------------------


DENIED = "https://example.test/denied.xml"


class _DenyPolicy:
    """Refuse every read except, optionally, one named raw instance."""

    def __init__(self, admit: str | None = None) -> None:
        self.admit = admit
        self.reads: list[tuple[str, str | None, str]] = []

    def read(self, source: str, *, base: str | None, purpose: str) -> ResourceData:
        self.reads.append((source, base, purpose))
        if source == self.admit:
            return ResourceData(source, b"<root/>")
        raise ResourcePolicyError(f"the resource {source!r} is denied")

    def parse(self, data: ResourceData, context: NamespaceContext) -> ET.Element:
        return ET.fromstring(data.content)


@pytest.mark.parametrize(
    ("label", "body", "stage", "pattern_id", "rule_id", "check_id"),
    [
        (
            "schema-let",
            f'<let name="x" value="doc(\'{DENIED}\')"/>'
            '<pattern id="p"><rule id="r" context="/root"><assert id="a" test="true()">t</assert></rule></pattern>',
            "let",
            None,
            None,
            None,
        ),
        (
            "pattern-let",
            f'<pattern id="p"><let name="x" value="doc(\'{DENIED}\')"/>'
            '<rule id="r" context="/root"><assert id="a" test="true()">t</assert></rule></pattern>',
            "let",
            "p",
            None,
            None,
        ),
        (
            "rule-let",
            f'<pattern id="p"><rule id="r" context="/root">'
            f'<let name="x" value="doc(\'{DENIED}\')"/>'
            '<assert id="a" test="true()">t</assert></rule></pattern>',
            "let",
            "p",
            "r",
            None,
        ),
        (
            "context",
            f'<pattern id="p"><rule id="r" context="/root[doc(\'{DENIED}\')]">'
            '<assert id="a" test="false()">t</assert></rule></pattern>',
            "context",
            "p",
            "r",
            None,
        ),
        (
            "check",
            f'<pattern id="p"><rule id="r" context="/root">'
            f'<assert id="a" test="doc(\'{DENIED}\')/x = 1">t</assert></rule></pattern>',
            "check",
            "p",
            "r",
            "a",
        ),
        (
            "subject",
            f'<pattern id="p"><rule id="r" context="/root">'
            f'<assert id="a" test="false()" subject="doc(\'{DENIED}\')/x">t</assert></rule></pattern>',
            "subject",
            "p",
            "r",
            "a",
        ),
        (
            "message",
            f'<pattern id="p"><rule id="r" context="/root">'
            f'<assert id="a" test="false()"><value-of select="doc(\'{DENIED}\')/@v"/>t</assert></rule></pattern>',
            "message",
            "p",
            "r",
            "a",
        ),
        (
            "name-path",
            f'<pattern id="p"><rule id="r" context="/root">'
            f'<assert id="a" test="false()"><name path="doc(\'{DENIED}\')/@v"/>t</assert></rule></pattern>',
            "message",
            "p",
            "r",
            "a",
        ),
    ],
)
def test_expression_time_denials_are_operational_errors_with_provenance(
    label: str,
    body: str,
    stage: str,
    pattern_id: str | None,
    rule_id: str | None,
    check_id: str | None,
) -> None:
    schema = compile_schematron(_schema(body, attrs=' queryBinding="xslt2"').encode())
    policy = _DenyPolicy()

    with pytest.raises(SchematronEvaluationError) as caught:
        schema.validate(b"<root/>", resource_policy=policy)

    error = caught.value
    assert error.stage == stage
    assert error.pattern_id == pattern_id
    assert (error.rule_id, error.check_id) == (rule_id, check_id)
    assert error.code is None
    assert isinstance(error.cause, ResourcePolicyError)
    assert error.schema_location is not None
    assert [(source, purpose) for source, _, purpose in policy.reads] == [(DENIED, "instance")]


def test_a_denied_documents_expression_is_an_operational_error() -> None:
    schema = compile_schematron(
        _schema(
            f'<pattern id="p" documents="doc(\'{DENIED}\')//@href">'
            '<rule id="r" context="/root"><report id="rep" test="true()">t</report></rule>'
            "</pattern>",
            attrs=' queryBinding="xslt2"',
        ).encode()
    )

    with pytest.raises(SchematronEvaluationError) as caught:
        schema.validate(b"<root/>", resource_policy=_DenyPolicy())

    error = caught.value
    assert error.stage == "documents"
    assert (error.pattern_id, error.rule_id, error.check_id) == ("p", None, None)
    assert error.code is None
    assert isinstance(error.cause, ResourcePolicyError)


def test_operational_error_messages_name_only_the_identifiers_that_exist() -> None:
    """A provenance slot with no object is omitted, never printed as ``None``."""

    def scope(body: str, instance: bytes = b"<root/>", *, denied: bool = False) -> str:
        """The wording of the error up to its instance location."""
        schema = compile_schematron(_schema(body, attrs=' queryBinding="xslt2"').encode())
        options: dict[str, Any] = {"resource_policy": _DenyPolicy()} if denied else {}
        with pytest.raises(SchematronEvaluationError) as caught:
            schema.validate(instance, **options)
        return str(caught.value).split(" at ", 1)[0]

    # The ``documents`` query runs before any rule exists.
    assert (
        scope(
            '<pattern id="p" documents="1 div 0">'
            '<rule id="r" context="/root"><report id="rep" test="true()">t</report></rule></pattern>'
        )
        == "operational error during documents for pattern 'p'"
    )
    # A rule context is evaluated for a candidate node, before any check.
    assert (
        scope(
            f'<pattern id="p"><rule id="r" context="/root/b[doc(\'{DENIED}\')]">'
            '<assert id="a" test="false()">t</assert></rule></pattern>',
            b"<root><b/></root>",
            denied=True,
        )
        == "operational error during context for pattern 'p', rule 'r'"
    )
    assert (
        scope(
            '<pattern id="p"><rule id="r" context="/root">'
            '<assert id="a" test="1 div 0">t</assert></rule></pattern>'
        )
        == "operational error during check for pattern 'p', rule 'r', check 'a'"
    )
    # A schema parameter's default value fails before any pattern runs.
    assert (
        scope('<param name="p" value="1 div 0"/><pattern id="p"/>')
        == "operational error during parameters"
    )


@pytest.mark.parametrize(
    ("stage", "declarations", "references"),
    [
        (
            "diagnostic",
            "<diagnostics>"
            f'<diagnostic id="d"><value-of select="doc(\'{DENIED}\')/@v"/></diagnostic>'
            "</diagnostics>",
            'diagnostics="d"',
        ),
        (
            "property",
            "<properties>"
            f'<property id="prop"><value-of select="doc(\'{DENIED}\')/@v"/></property>'
            "</properties>",
            'properties="prop"',
        ),
    ],
)
def test_a_denied_diagnostic_or_property_message_is_an_operational_error(
    stage: str, declarations: str, references: str
) -> None:
    schema = compile_schematron(
        _schema(
            f"{declarations}"
            '<pattern id="p"><rule id="r" context="/root">'
            f'<assert id="a" test="false()" {references}>t</assert>'
            "</rule></pattern>",
            attrs=' queryBinding="xslt2"',
        ).encode()
    )
    policy = _DenyPolicy()

    with pytest.raises(SchematronEvaluationError) as caught:
        schema.validate(b"<root/>", resource_policy=policy)

    error = caught.value
    assert error.stage == stage
    assert (error.pattern_id, error.rule_id, error.check_id) == ("p", "r", "a")
    assert error.code is None
    assert isinstance(error.cause, ResourcePolicyError)
    assert [(source, purpose) for source, _, purpose in policy.reads] == [(DENIED, "instance")]


def test_a_context_denial_never_leaves_an_earlier_outcome_as_a_verdict() -> None:
    schema = compile_schematron(
        _schema(
            '<pattern id="first"><rule id="r1" context="/root">'
            '<assert id="early" test="false()">t</assert></rule></pattern>'
            f'<pattern id="second"><rule id="r2" context="/root/b[doc(\'{DENIED}\')]">'
            '<assert id="late" test="false()">t</assert></rule></pattern>',
            attrs=' queryBinding="xslt2"',
        ).encode()
    )

    # The root element fires the first pattern before the ``b`` candidate
    # reaches the second pattern's denied predicate.
    with pytest.raises(SchematronEvaluationError) as caught:
        schema.validate(b"<root><b/></root>", resource_policy=_DenyPolicy())

    assert (caught.value.stage, caught.value.pattern_id, caught.value.rule_id) == (
        "context",
        "second",
        "r2",
    )
    # Nothing of the first pattern's outcome is returned with the denial.
    assert caught.value.code is None
    assert isinstance(caught.value.cause, ResourcePolicyError)


def test_compile_authority_never_admits_a_subordinate_document(tmp_path: Path) -> None:
    subordinate = "https://a.example/instance.xml"
    rule = (
        f'<rule xmlns="{NS}" context="/root">'
        f'<assert id="a" test="count(doc(\'{subordinate}\')//item) = 0">x</assert></rule>'
    )
    root = _local_root(tmp_path, CHILD, attrs=' queryBinding="xslt2"')
    transport = _Transport({CHILD: _response(CHILD, _pattern("remote", rule))})
    schema = compile_schematron(root, resource_policy=_remote(transport, allow_local_remote=True))

    # The built-in policy refuses remote instances; the compile closure is not
    # consulted again and the denial reaches the caller with its provenance.
    with pytest.raises(SchematronEvaluationError) as caught:
        schema.validate(b"<root/>", resource_policy=_remote(transport))

    assert caught.value.stage == "check"
    assert isinstance(caught.value.cause, ResourcePolicyError)
    assert transport.requests == [CHILD]


def test_a_raw_instance_denial_keeps_the_resource_policy_error(tmp_path: Path) -> None:
    schema = compile_schematron(_schema('<pattern id="p"/>').encode())
    instance = tmp_path / "instance.xml"

    with pytest.raises(ResourcePolicyError, match="denied") as caught:
        schema.validate(instance, resource_policy=_DenyPolicy())

    assert type(caught.value) is ResourcePolicyError
    assert not isinstance(caught.value, SchematronEvaluationError)


def test_an_xslt_dynamic_error_in_a_context_is_still_a_non_match() -> None:
    schema = compile_schematron(
        _schema(
            '<pattern id="p"><rule id="r" context="/root[1 div 0]">'
            '<assert id="a" test="false()">t</assert></rule></pattern>',
            attrs=' queryBinding="xslt2"',
        ).encode()
    )

    # Masking is unchanged for an ordinary dynamic error inside a predicate.
    assert schema.validate(b"<root/>").is_valid is True


# -- imported prose, identity, and section composition -----------------------


def _write_schema(path: Path, body: str, *, attrs: str = "") -> Path:
    path.write_text(f'<schema xmlns="{NS}"{attrs}>{body}</schema>', encoding="utf-8")
    return path


def _write_library(path: Path, body: str) -> Path:
    path.write_text(f'<library xmlns="{NS}">{body}</library>', encoding="utf-8")
    return path


@pytest.mark.parametrize("kind", ["include", "extends"])
@pytest.mark.parametrize("order", ["before", "after"])
def test_an_imported_library_title_never_replaces_the_schema_title(
    tmp_path: Path, kind: str, order: str
) -> None:
    _write_library(
        tmp_path / "lib.sch",
        "<title>LIB TITLE</title><p>library prose</p>"
        '<pattern id="p"><rule context="/root">'
        '<assert id="a" test="@ok = &quot;yes&quot;">ok</assert>'
        "</rule></pattern>",
    )
    reference = f'<{kind} href="lib.sch"/>'
    title = "<title>SCHEMA TITLE</title>"
    body = title + reference if order == "before" else reference + title
    root = _write_schema(tmp_path / "root.sch", body)

    report = compile_schematron(root).validate(b'<root ok="yes"/>')

    assert report.schema.title == "SCHEMA TITLE"
    assert report.is_valid is True
    assert 'title="SCHEMA TITLE"' in report.to_svrl()
    assert '"title": "SCHEMA TITLE"' in report.to_json()


@pytest.mark.parametrize("kind", ["include", "extends"])
def test_a_titled_library_does_not_title_an_untitled_schema(tmp_path: Path, kind: str) -> None:
    _write_library(
        tmp_path / "lib.sch",
        "<title>LIB TITLE</title>"
        '<pattern id="p"><rule context="/root">'
        '<assert id="a" test="@ok = &quot;yes&quot;">ok</assert>'
        "</rule></pattern>",
    )
    root = _write_schema(tmp_path / "root.sch", f'<{kind} href="lib.sch"/>')

    report = compile_schematron(root).validate(b'<root ok="yes"/>')

    assert report.schema.title is None
    assert 'title="' not in report.to_svrl()
    assert '"title": null' in report.to_json()


def test_a_library_diagnostics_and_properties_section_composes_when_unopposed(
    tmp_path: Path,
) -> None:
    _write_library(
        tmp_path / "lib.sch",
        '<diagnostics><diagnostic id="d">library diagnostic</diagnostic></diagnostics>'
        '<properties><property id="pr">library property</property></properties>'
        '<pattern id="p"><rule context="/root">'
        '<assert id="a" test="@ok = &quot;yes&quot;" diagnostics="d" properties="pr">'
        "bad</assert></rule></pattern>",
    )
    root = _write_schema(tmp_path / "root.sch", '<include href="lib.sch"/>')

    report = compile_schematron(root).validate(b"<root/>")

    [outcome] = report.outcomes
    assert outcome.diagnostics[0].id == "d"
    assert outcome.diagnostics[0].message.text == "library diagnostic"
    assert outcome.properties[0].id == "pr"
    assert outcome.properties[0].message.text == "library property"


def test_a_schema_section_plus_a_library_section_is_a_specific_compile_error(
    tmp_path: Path,
) -> None:
    _write_library(
        tmp_path / "lib.sch",
        '<diagnostics><diagnostic id="d">library</diagnostic></diagnostics>'
        '<pattern id="p"><rule context="/root"><assert id="a" test="true()"/></rule></pattern>',
    )
    root = _write_schema(
        tmp_path / "root.sch",
        '<diagnostics><diagnostic id="own">schema</diagnostic></diagnostics>'
        '<include href="lib.sch"/>',
    )

    with pytest.raises(SchematronCompileError, match="only one sch:diagnostics section"):
        compile_schematron(root)


def test_two_library_diagnostics_sections_are_a_specific_compile_error(
    tmp_path: Path,
) -> None:
    for name in ("one.sch", "two.sch"):
        _write_library(
            tmp_path / name,
            f'<diagnostics><diagnostic id="diag-{name[0]}">library</diagnostic></diagnostics>'
            f'<pattern id="pat-{name[0]}"><rule context="/root">'
            f'<assert id="check-{name[0]}" test="true()"/></rule></pattern>',
        )
    root = _write_schema(
        tmp_path / "root.sch",
        '<include href="one.sch"/><include href="two.sch"/>',
    )

    with pytest.raises(SchematronCompileError, match="only one sch:diagnostics section"):
        compile_schematron(root)


def test_a_schema_properties_section_plus_a_library_section_is_rejected(
    tmp_path: Path,
) -> None:
    _write_library(
        tmp_path / "lib.sch",
        '<properties><property id="lp">library</property></properties>'
        '<pattern id="p"><rule context="/root"><assert id="a" test="true()"/></rule></pattern>',
    )
    root = _write_schema(
        tmp_path / "root.sch",
        '<properties><property id="own">schema</property></properties><include href="lib.sch"/>',
    )

    with pytest.raises(SchematronCompileError, match="only one sch:properties section"):
        compile_schematron(root)


# -- cross-stage XML IDs and unused abstract definitions ---------------------


@pytest.mark.parametrize(
    ("collision", "body"),
    [
        (
            "phase/abstract-pattern",
            '<pattern abstract="true" id="x"/>'
            '<phase id="x"><active pattern="p"/></phase>'
            '<pattern id="p"><rule context="/root"><assert test="true()"/></rule></pattern>',
        ),
        (
            "phase/rules-container",
            '<rules id="x"><rule abstract="true" id="base"><assert test="true()"/></rule></rules>'
            '<phase id="x"><active pattern="p"/></phase>'
            '<pattern id="p"><rule context="/root"><assert test="true()"/></rule></pattern>',
        ),
        (
            "diagnostic/container-abstract-rule",
            '<rules><rule abstract="true" id="x"><assert test="true()"/></rule></rules>'
            '<diagnostics><diagnostic id="x">d</diagnostic></diagnostics>'
            '<pattern id="p"><rule context="/root"><assert test="true()"/></rule></pattern>',
        ),
        (
            "property/abstract-pattern",
            '<pattern abstract="true" id="x"/>'
            '<properties><property id="x">p</property></properties>'
            '<pattern id="p"><rule context="/root"><assert test="true()"/></rule></pattern>',
        ),
        (
            "check/abstract-pattern",
            '<pattern abstract="true" id="x"/>'
            '<pattern id="p"><rule context="/root">'
            '<assert id="x" test="true()"/></rule></pattern>',
        ),
    ],
)
def test_an_id_in_removed_abstract_content_still_collides(collision: str, body: str) -> None:
    with pytest.raises(SchematronCompileError, match="duplicate id 'x'"):
        compile_schematron(f'<schema xmlns="{NS}" queryBinding="xslt2">{body}</schema>'.encode())


def test_pattern_local_abstract_rule_ids_may_repeat_across_patterns() -> None:
    schema = compile_schematron(
        f"""<schema xmlns="{NS}">
  <pattern id="one">
    <rule abstract="true" id="local"><assert test="true()"/></rule>
    <rule context="/root"><extends rule="local"/></rule>
  </pattern>
  <pattern id="two">
    <rule abstract="true" id="local"><assert test="@ok = 'yes'"/></rule>
    <rule context="/root"><extends rule="local"/></rule>
  </pattern>
</schema>""".encode()
    )

    report = schema.validate(b'<root ok="yes"/>')

    assert [outcome.check_id for outcome in report.outcomes] == []

    # A pattern-local abstract rule identifier is deliberately outside the
    # global registry, so a diagnostic may reuse it without a collision.
    compile_schematron(
        f"""<schema xmlns="{NS}">
  <diagnostics><diagnostic id="local">d</diagnostic></diagnostics>
  <pattern id="p"><rule abstract="true" id="local"><assert test="true()"/></rule>
  <rule context="/root"><assert test="true()"/></rule></pattern>
</schema>""".encode()
    )


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            '<pattern abstract="true" id="dead">'
            '<rule context="item"><bogus/></rule></pattern>'
            '<pattern id="p"><rule context="/root"><assert test="true()"/></rule></pattern>',
            "unknown Schematron element",
        ),
        (
            '<pattern abstract="true" id="dead">'
            '<rule context="item"><assert test="!!!"/></rule></pattern>'
            '<pattern id="p"><rule context="/root"><assert test="true()"/></rule></pattern>',
            "invalid unused check test",
        ),
        (
            '<rules><rule abstract="true" id="dead">'
            '<assert test="!!!"/></rule></rules>'
            '<pattern id="p"><rule context="/root"><assert test="true()"/></rule></pattern>',
            "invalid unused check test",
        ),
        (
            '<pattern id="p"><rule abstract="true" id="dead">'
            "<bogus/></rule>"
            '<rule context="/root"><assert test="true()"/></rule></pattern>',
            "unknown Schematron element",
        ),
    ],
)
def test_an_unused_abstract_definition_is_structurally_validated(body: str, message: str) -> None:
    with pytest.raises(SchematronCompileError, match=message):
        compile_schematron(f'<schema xmlns="{NS}" queryBinding="xslt2">{body}</schema>'.encode())


def test_a_dead_definition_cannot_duplicate_a_check_id() -> None:
    body = (
        '<pattern abstract="true" id="dead">'
        '<rule context="item"><assert id="same" test="true()"/></rule></pattern>'
        '<pattern id="p"><rule context="/root">'
        '<assert id="same" test="true()"/></rule></pattern>'
    )

    with pytest.raises(SchematronCompileError, match="duplicate id 'same'"):
        compile_schematron(f'<schema xmlns="{NS}">{body}</schema>'.encode())


def test_a_dead_definition_query_scope_is_documented_only_as_over_approximated() -> None:
    # A dead definition has no position, so its real lexical scope is unknown.
    # The syntax/shape pass compiles the query but treats every mentioned name
    # as visible; an undeclared variable there is therefore not diagnosed.
    body = (
        '<pattern abstract="true" id="dead">'
        '<rule context="item">'
        '<assert test="$unbound = evil() + 1"/></rule></pattern>'
        '<pattern id="p"><rule context="/root"><assert test="true()"/></rule></pattern>'
    )

    with pytest.raises(SchematronCompileError, match="unused check test"):
        compile_schematron(f'<schema xmlns="{NS}" queryBinding="xslt2">{body}</schema>'.encode())

    # The same dead test with only an unbound variable is accepted, because the
    # pass does not invent the phase/pattern scope an unused definition lacks.
    accepted = body.replace("$unbound = evil() + 1", "$unbound = 1")
    compile_schematron(f'<schema xmlns="{NS}" queryBinding="xslt2">{accepted}</schema>'.encode())


def test_an_unused_abstract_definition_compiles_every_query_attribute() -> None:
    body = (
        '<pattern abstract="true" id="dead" documents="\'sub.xml\'">'
        '<let name="value" value="1"/>'
        '<let name="content"><foreign xmlns="urn:foreign"><inner/></foreign></let>'
        '<rule context="item" subject="@id" visit-each="item[@id]">'
        '<assert test="true()" subject="@id">'
        '<value-of select="@value"/><name path="@name"/>'
        "</assert></rule></pattern>"
        '<pattern id="p"><rule context="/root"><assert test="true()"/></rule></pattern>'
    )

    compile_schematron(f'<schema xmlns="{NS}" queryBinding="xslt2">{body}</schema>'.encode())


def test_an_unused_rules_container_with_title_and_internal_extends_compiles() -> None:
    body = (
        '<rules><title>Definitions</title><foreign xmlns="urn:foreign"/>'
        '<rule abstract="true" id="base"><assert test="true()"/></rule>'
        '<rule abstract="true" id="derived"><extends rule="base"/></rule></rules>'
        '<pattern id="p"><rule context="/root"><assert test="true()"/></rule></pattern>'
    )

    compile_schematron(f'<schema xmlns="{NS}" queryBinding="xslt2">{body}</schema>'.encode())
