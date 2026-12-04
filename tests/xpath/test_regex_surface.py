"""The XPath 2.0 regular-expression surface and its name-character escapes.

XPath 2.0 defines the pattern syntax of ``fn:matches``/``fn:replace``/
``fn:tokenize`` by reference to XML Schema 1.0, whose ``\\i``/``\\c`` escapes
are the XML 1.0 Fourth Edition name productions.  The substrate translator
builds those escapes from the XML 1.1 name characters instead, which add
``#x0300-#x036F`` as name characters.  ``[\\c]`` therefore accepted
``U+0346 COMBINING BRIDGE ABOVE`` and the reduced equivalent of
``regex-syntax-xslt20-0987`` produced ``/true`` where ``/false`` is required.

These tests drive the public evaluator.  They pin the corrected XPath 2.0
vocabulary, the adjacent negative-class escape, the declared XML Schema 1.1
boundary, and that consecutive evaluations with different inputs get their own
verdict rather than a reused one.
"""

from __future__ import annotations

import pytest

from pyxsd.xpath.engine import XPathEngine
from pyxsd.xpath.environment import ExpressionEnvironment, XPathStaticContext

#: ``U+0346 COMBINING BRIDGE ABOVE``: a combining mark that XML 1.1 added to
#: ``NameChar`` but XML 1.0 Fourth Edition does not admit.  It is the
#: nonmatching input of ``regex-syntax-xslt20-0987``.
UNADMITTED_MARK = "\u0346"


def _verdict(
    subject: str,
    pattern: str,
    *,
    version: str = "2.0",
    xsd_version: str | None = None,
) -> bool:
    """Evaluate ``matches($subject, $pattern)`` with the public evaluator."""
    engine = XPathEngine(version)
    static_context = XPathStaticContext(
        variable_types={"subject": "xs:string"},
        xsd_version=xsd_version,
    )
    compiled = engine.compile('matches($subject, "' + pattern + '")', static_context)
    environment = ExpressionEnvironment(variables={"subject": subject})
    result = engine.evaluate(compiled, environment)
    return bool(result[0].value)


@pytest.mark.parametrize(
    "character",
    [
        "A",
        "z",
        "0",
        "-",
        ".",
        ":",
        "_",
        "\u00c0",  # LATIN CAPITAL LETTER A WITH GRAVE
        "\u00b7",  # MIDDLE DOT, an Extender
        "\u0300",  # COMBINING GRAVE ACCENT, a Fourth Edition CombiningChar
        "\u4e00",  # CJK ideograph
    ],
)
def test_name_character_escape_accepts_name_characters(character: str) -> None:
    """``[\\c]`` matches the Fourth Edition name characters."""
    assert _verdict(character, "^(\\c)$") is True


@pytest.mark.parametrize(
    "character",
    [
        UNADMITTED_MARK,
        "\u0362",  # combining mark just above the Fourth Edition gap
        " ",
        "/",
        "\u200b",  # ZERO WIDTH SPACE
    ],
)
def test_name_character_escape_rejects_other_characters(character: str) -> None:
    """``[\\c]`` rejects characters outside the Fourth Edition name set."""
    assert _verdict(character, "^(\\c)$") is False


def test_non_name_character_escape_is_the_complement() -> None:
    """``[\\C]`` is the adjacent negative-class escape."""
    assert _verdict(UNADMITTED_MARK, "^(\\C)$") is True
    assert _verdict(" ", "^(\\C)$") is True
    assert _verdict("/", "^(\\C)$") is True
    assert _verdict("A", "^(\\C)$") is False
    assert _verdict("\u4e00", "^(\\C)$") is False
    # The Fourth Edition productions stop in the BMP, so astral characters
    # are name characters of neither class and belong to the complement.
    assert _verdict("\U0001f600", "^(\\C)$") is True
    assert _verdict("\U0001f600", "^(\\c)$") is False


def test_name_character_escape_composes_inside_a_class() -> None:
    """A class keeps its surrounding members and its negation."""
    assert _verdict("A", "^([A\\c])$") is True
    assert _verdict(UNADMITTED_MARK, "^([A\\c])$") is False
    assert _verdict("b", "^([^\\c])$") is False
    assert _verdict(UNADMITTED_MARK, "^([^\\c])$") is True
    # ``[a\C]`` is ``{a}`` union the non-name characters.
    assert _verdict("a", "^([a\\C])$") is True
    assert _verdict("b", "^([a\\C])$") is False
    assert _verdict(UNADMITTED_MARK, "^([a\\C])$") is True


def test_other_escapes_keep_their_own_meaning() -> None:
    """``\\d`` and a pattern without escapes pass through untouched."""
    assert _verdict("7", "^(\\d)$") is True
    assert _verdict("A", "^(\\d)$") is False
    assert _verdict("abc", "^(abc)$") is True
    assert _verdict("abd", "^(abc)$") is False


def test_name_start_escape_uses_the_fourth_edition_starts() -> None:
    """``\\i``/``\\I`` follow the initial name characters, not ``NameChar``."""
    assert _verdict("A", "^(\\i)$") is True
    assert _verdict("0", "^(\\i)$") is False
    assert _verdict("\u0300", "^(\\i)$") is False
    # U+2074 is an XML 1.1 NameStartChar but not a Fourth Edition ``Letter``.
    assert _verdict("\u2074", "^(\\i)$") is False
    assert _verdict("\u2074", "^(\\I)$") is True
    assert _verdict("A", "^(\\I)$") is False


def test_trailing_backslash_keeps_the_substrate_pattern_error() -> None:
    """A lone trailing backslash is still an invalid pattern."""
    from elementpath.exceptions import ElementPathError

    engine = XPathEngine("2.0")
    compiled = engine.compile('matches("a", "a\\")', XPathStaticContext())

    with pytest.raises(ElementPathError) as caught:
        engine.evaluate(compiled, ExpressionEnvironment())
    assert caught.value.code == "err:FORX0002"


def test_runtime_computed_pattern_is_rewritten() -> None:
    """A pattern computed at run time is restated like a literal one.

    ``regex-syntax-xslt20-0987`` passes ``concat('^(', $regex, ')$')``, so the
    rewrite must happen on the evaluated pattern argument, not on the source.
    """
    engine = XPathEngine("2.0")
    compiled = engine.compile(
        "matches($subject, $pattern)",
        XPathStaticContext(
            variable_types={"subject": "xs:string", "pattern": "xs:string"},
        ),
    )

    def verdict(subject: str, pattern: str) -> bool:
        environment = ExpressionEnvironment(
            variables={"subject": subject, "pattern": pattern},
        )
        return bool(engine.evaluate(compiled, environment)[0].value)

    anchored = "^(\\c)$"
    assert verdict("A", anchored) is True
    assert verdict(UNADMITTED_MARK, anchored) is False


def test_replace_and_tokenize_share_the_vocabulary() -> None:
    """The rewritten pattern reaches ``replace`` and ``tokenize`` too."""
    engine = XPathEngine("2.0")

    def evaluate(source: str) -> list[str]:
        compiled = engine.compile(source, XPathStaticContext())
        return [item.value for item in engine.evaluate(compiled, ExpressionEnvironment())]

    assert evaluate('replace("A' + UNADMITTED_MARK + '", "\\c", "_")') == [
        "_" + UNADMITTED_MARK,
    ]
    assert evaluate('tokenize("A,' + UNADMITTED_MARK + '", "\\c")') == [
        "",
        "," + UNADMITTED_MARK,
    ]


def test_second_evaluation_with_a_different_input_recomputes_the_verdict() -> None:
    """One compiled expression gives each input its own verdict."""
    engine = XPathEngine("2.0")
    compiled = engine.compile(
        'matches($subject, "^(\\c)$")',
        XPathStaticContext(variable_types={"subject": "xs:string"}),
    )

    def verdict(subject: str) -> bool:
        environment = ExpressionEnvironment(variables={"subject": subject})
        return bool(engine.evaluate(compiled, environment)[0].value)

    assert verdict("A") is True
    assert verdict(UNADMITTED_MARK) is False
    assert verdict("\u00c0") is True
    assert verdict(UNADMITTED_MARK) is False


def test_declared_xsd_11_keeps_the_xpath_20_name_characters() -> None:
    """XPath 2.0 fixes its dialect to XML Schema 1.0, whatever XSD is declared."""
    assert _verdict(UNADMITTED_MARK, "^(\\c)$", xsd_version="1.1") is False
    assert _verdict("A", "^(\\c)$", xsd_version="1.1") is True
    assert _verdict(" ", "^(\\C)$", xsd_version="1.1") is True


@pytest.mark.parametrize("version", ["3.0", "3.1"])
def test_xpath3_keeps_the_substrate_name_characters(version: str) -> None:
    """XPath 3.x keeps the substrate's XML 1.1 name characters."""
    assert _verdict(UNADMITTED_MARK, "^(\\c)$", version=version) is True
    assert _verdict("\u0300", "^(\\c)$", version=version) is True
    assert _verdict("A", "^(\\c)$", version=version) is True
    assert _verdict("/", "^(\\c)$", version=version) is False
    assert _verdict("A", "^(\\C)$", version=version) is False
    assert _verdict(UNADMITTED_MARK, "^(\\C)$", version=version) is False
