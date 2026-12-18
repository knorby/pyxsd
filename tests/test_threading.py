"""Contract tests for the documented concurrency guarantees.

One ``Schema`` must not be parsed concurrently or reentrantly; concurrent
compiles and concurrent parses on separate ``Schema`` objects are supported.
These tests pin the supported half of that contract and are meaningful on
both GIL and free-threaded builds.
"""

import contextlib
import io
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from elementpath import XPathContext
from elementpath.xpath_tokens.base import XPathToken
from tests.xslt.support import run_workers, stylesheet

from conftest import fixture_dir
from pyxsd.schema import Schema
from pyxsd.xdm.nodes import XdmDocument
from pyxsd.xpath.engine import _build_parser
from pyxsd.xpath.environment import XPathStaticContext
from pyxsd.xslt import XsltProcessor


def run_threaded(func, *, num_threads=8, outer_iterations=5, pass_count=False):
    """Run *func* in many threads released together by a barrier.

    A worker that raises aborts the barrier, so its peers fail fast with
    ``BrokenBarrierError`` instead of blocking until an outer timeout --
    the suite fails rather than hangs.
    """
    for _ in range(outer_iterations):
        barrier = threading.Barrier(num_threads)

        def guarded(i, _barrier=barrier):
            try:
                return func(i, _barrier) if pass_count else func(_barrier)
            except BaseException:
                _barrier.abort()
                raise

        with ThreadPoolExecutor(max_workers=num_threads) as pool:
            futures = [pool.submit(guarded, i) for i in range(num_threads)]
            for future in futures:
                future.result()


def test_run_threaded_surfaces_a_failing_worker():
    """A worker exception surfaces promptly instead of deadlocking peers."""

    def worker(i, barrier):
        if i == 0:
            raise AssertionError("worker failed")
        barrier.wait()

    with pytest.raises(AssertionError, match="worker failed"):
        run_threaded(worker, pass_count=True)


def test_parallel_compiles_of_different_schemas():
    paths = [
        str(fixture_dir("inventory") / "schema.xsd"),
        str(fixture_dir("groups") / "schema.xsd"),
    ]

    def compile_one(i, barrier):
        barrier.wait()
        assert Schema.compile(paths[i % 2]) is not None

    run_threaded(compile_one, pass_count=True)


def test_parallel_parses_on_separate_schemas():
    directory = fixture_dir("inventory")
    # ``to_dict`` is timestamp-free; ``to_string`` embeds a generation time
    # in its leading comment and would flake across a second boundary.
    expected = (
        Schema.compile(str(directory / "schema.xsd"))
        .parse(str(directory / "instance.xml"))
        .to_dict()
    )

    def compile_and_parse(i, barrier):
        schema = Schema.compile(str(directory / "schema.xsd"))
        barrier.wait()
        assert schema.parse(str(directory / "instance.xml")).to_dict() == expected

    run_threaded(compile_and_parse, pass_count=True)


def test_concurrent_evaluations_of_one_compiled_token_are_independent():
    """A compiled token is frozen: each evaluation supplies its own operand."""
    parser = _build_parser("3.1", XPathStaticContext(), key=True)
    token = parser.parse("format-integer($n, 'A')")
    gate = threading.Barrier(2)
    results: list[tuple[int, str]] = []
    original = XPathToken.get_argument

    def synchronized(
        self: XPathToken,
        context: object = None,
        index: int = 0,
        required: bool = False,
        cls: object = None,
    ) -> object:
        if getattr(self, "symbol", "") == "format-integer" and index == 0:
            with contextlib.suppress(threading.BrokenBarrierError):
                gate.wait(timeout=5)
        return original(self, context, index=index, required=required, cls=cls)

    XPathToken.get_argument = synchronized
    try:

        def worker(i, barrier):
            barrier.wait()
            try:
                results.append((i, token.evaluate(XPathContext(item="", variables={"n": i + 1}))))
            except BaseException:
                gate.abort()
                raise

        run_threaded(worker, num_threads=2, outer_iterations=5, pass_count=True)
    finally:
        XPathToken.get_argument = original

    assert len(results) == 10
    assert all(value == ("A" if i == 0 else "B") for i, value in results)


def _synchronized_arguments(symbol: str, wanted_index: int):
    """Patch one argument read of *symbol* so both threads meet after swapping."""
    original = XPathToken.get_argument
    gate = threading.Barrier(2)

    def synchronized(
        self: XPathToken,
        context: object = None,
        index: int = 0,
        required: bool = False,
        cls: object = None,
    ) -> object:
        if getattr(self, "symbol", "") == symbol and index == wanted_index:
            with contextlib.suppress(threading.BrokenBarrierError):
                gate.wait(timeout=5)
        return original(self, context, index=index, required=required, cls=cls)

    return synchronized, gate


def test_concurrent_datetime_evaluations_keep_their_own_operands():
    """``fn:dateTime`` evaluates a per-call token copy, never the shared one."""
    from elementpath.datatypes import Date, Time

    parser = _build_parser("3.1", XPathStaticContext(), key=False)
    token = parser.parse("dateTime($d, $t)")
    operands = (
        (Date.fromstring("2000-01-01"), Time.fromstring("01:02:03")),
        (Date.fromstring("2010-11-12"), Time.fromstring("23:59:58")),
    )
    results: list[tuple[int, str]] = []
    synchronized, gate = _synchronized_arguments("dateTime", 0)

    def worker(i: int, barrier: threading.Barrier) -> None:
        barrier.wait()
        date, time = operands[i]
        try:
            value = token.evaluate(XPathContext(item="", variables={"d": date, "t": time}))
            results.append((i, str(value)))
        except BaseException:
            gate.abort()
            raise

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(XPathToken, "get_argument", synchronized)
        run_threaded(worker, num_threads=2, outer_iterations=5, pass_count=True)

    assert len(results) == 10
    for i, value in results:
        assert value == f"{operands[i][0]}T{operands[i][1]}"


def test_concurrent_datetime_empty_arms_keep_their_own_operands():
    """An empty ``fn:dateTime`` arm stays empty without emptying its peer."""
    from elementpath.datatypes import Date, Time

    parser = _build_parser("3.1", XPathStaticContext(), key=False)
    token = parser.parse("dateTime($d, $t)")
    filled = (Date.fromstring("2000-01-01"), Time.fromstring("01:02:03"))
    results: list[tuple[int, str]] = []
    synchronized, gate = _synchronized_arguments("dateTime", 0)

    def worker(i: int, barrier: threading.Barrier) -> None:
        barrier.wait()
        date, time = filled if i == 0 else ([], [])
        try:
            value = token.evaluate(XPathContext(item="", variables={"d": date, "t": time}))
            results.append((i, str(value)))
        except BaseException:
            gate.abort()
            raise

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(XPathToken, "get_argument", synchronized)
        run_threaded(worker, num_threads=2, outer_iterations=5, pass_count=True)

    assert len(results) == 10
    for i, value in results:
        assert value == (f"{filled[0]}T{filled[1]}" if i == 0 else "[]")


def test_concurrent_transformations_order_shared_trees_independently() -> None:
    """Separate invocations over shared documents keep their own tree order."""
    source = XdmDocument.parse(b"<doc><b>1</b><b>2</b></doc>")
    other = XdmDocument.parse(b"<doc><b>3</b></doc>")
    compiled = XsltProcessor().compile(
        io.BytesIO(
            stylesheet(
                """
                <xsl:param name="other" as="document-node()"/>
                <xsl:variable name="tree" as="element()">
                  <t><b>4</b></t>
                </xsl:variable>
                <xsl:template match="/">
                  <out><xsl:value-of
                    select="string-join((/doc/b | $other/doc/b | $tree/b) ! string(.), ',')"
                  /></out>
                </xsl:template>
                """
            )
        )
    )
    options = {"source": source, "parameters": {"other": other}, "validation": "preserve"}
    expected = compiled.transform(**options).principal_tree.string_value
    assert sorted(expected.split(",")) == ["1", "2", "3", "4"]

    barrier = threading.Barrier(2)

    def worker(_index: int) -> list[str]:
        barrier.wait()
        return [compiled.transform(**options).principal_tree.string_value for _ in range(2)]

    results = run_workers(barrier, worker)
    assert results == [[expected, expected], [expected, expected]]
