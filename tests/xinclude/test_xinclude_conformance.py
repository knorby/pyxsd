"""Offline controls for the supported XInclude profiles."""

import gzip
import posixpath
import tarfile
import xml.etree.ElementTree as ET
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

import pytest

from pyxsd.relaxng import RelaxNGSchema
from pyxsd.xdm.nodes import NodeKind, XdmDocument
from pyxsd.xinclude import Source, XIncludeAbort, XIncludeError, compose

FIXTURES = Path(__file__).with_name("fixtures")
BASE = "https://fixtures.example/"
XML = "{http://www.w3.org/XML/1998/namespace}"
BOOK = "http://docbook.org/ns/docbook"
CASES = {
    "1.0": (
        "Nist-include-17",
        "Nist-include-26",
        *(
            f"harold-{number}"
            for number in ("09", "34", "37", "38", "54", "55", "60", "66", "95", "96", "97")
        ),
    ),
    "1.1": (
        "imaq-pex6-04",
        *(f"ndw-0{number}" for number in (1, 2, 3, 4, 5, 6, 8, 9)),
        "spec11-bad-parse",
        "spec11-multi-id",
        "spec11-no-id-on-text",
        "spec11-not-copy-xml",
    ),
}
ARCHIVE_DIGESTS = {
    "1.0": "9ac26dff910706a3a770502febc27c34fc9a966713ea94c42975ab2cc848170d",
    "1.1": "804392b2d11c972d31b85529ed00a1ad5aa7b65ad3fb4e3f3554c107413440b4",
}


@pytest.fixture(scope="module")
def standards():
    suites = {}
    for edition, digest in ARCHIVE_DIGESTS.items():
        payload = (FIXTURES / f"xinclude-{edition}.tar.gz").read_bytes()
        assert sha256(payload).hexdigest() == digest
        with tarfile.open(fileobj=BytesIO(payload), mode="r:gz") as archive:
            descriptor = next(
                member for member in archive.getmembers() if member.name.endswith("/testdescr.xml")
            )
            directory = posixpath.dirname(descriptor.name) + "/"
            resources = {}
            for member in archive.getmembers():
                if member.isfile() and member.name.startswith(directory):
                    with archive.extractfile(member) as resource:
                        resources[member.name.removeprefix(directory)] = resource.read()
        suites[edition] = ET.fromstring(resources["testdescr.xml"]), resources
    return suites


def _infoset(node, inherited_language="", *, compare_base=True):
    language = node.attribute(XML + "lang") if node.kind == NodeKind.ELEMENT else None
    effective_language = inherited_language if language is None else language.string_value
    attributes = sorted(
        (item.name, item.string_value)
        for item in node.attributes
        if item.name not in (XML + "lang", XML + "base")
    )
    children = tuple(
        _infoset(child, effective_language, compare_base=compare_base) for child in node.children
    )
    return (
        node.kind,
        node.name,
        node.target,
        attributes,
        effective_language if node.kind == NodeKind.ELEMENT else None,
        node.base_uri if compare_base and node.kind == NodeKind.ELEMENT else None,
        children,
        node.string_value if node.kind not in (NodeKind.DOCUMENT, NodeKind.ELEMENT) else None,
    )


def _elements(node):
    return tuple(child for child in node.children if child.kind == NodeKind.ELEMENT)


@pytest.mark.parametrize(
    ("edition", "case_id"),
    [(edition, case) for edition, cases in CASES.items() for case in cases],
)
def test_w3c_xinclude_case(standards, edition, case_id):
    descriptor, files = standards[edition]
    group, case = next(
        (group, case)
        for group in descriptor.findall("testcases")
        for case in group.findall("testcase")
        if case.get("id") == case_id
    )
    basedir = group.attrib["basedir"]
    name = posixpath.normpath(posixpath.join(basedir, case.attrib["href"]))
    uri = BASE + quote(name)
    source = Source(files[name], uri)
    resources = {BASE + quote(path): data for path, data in files.items() if path != name}
    if case_id == "harold-55":
        # The transitive test2.xml has an external DOCTYPE. The host floor
        # rejects it before the case can be evaluated as a standards test.
        with pytest.raises(XIncludeAbort) as caught:
            compose(source, version=edition, resources=resources)
        assert caught.value.code == "xml-policy"
        return
    if case.attrib["type"] == "error":
        with pytest.raises(XIncludeError):
            compose(source, version=edition, resources=resources)
        return
    result = compose(source, version=edition, resources=resources)
    expected_name = posixpath.normpath(posixpath.join(basedir, case.findtext("output")))
    expected = XdmDocument.parse(files[expected_name], base_uri=uri)
    actual = XdmDocument.parse(result.to_bytes(), base_uri=uri)
    if case_id in ("ndw-08", "ndw-09"):
        # The upstream input points to a short XML chapter rather than the
        # bundled poem. Verify the original input and a separate corrected
        # resource reference using RFC 5147's zero-based half-open offsets.
        assert _elements(actual.root_element)[0].string_value == ""
        poem = files["ndw-11/test/data.txt"].decode()
        selected = poem[570:696] if case_id == "ndw-08" else poem.splitlines(keepends=True)[19]
        corrected = Source(source.content.replace(b"chap1.xml", b"data.txt"), uri)
        corrected_result = compose(corrected, version=edition, resources=resources)
        assert _elements(corrected_result.document.root_element)[0].string_value == selected
        return
    missing_expected_base = case_id in {f"ndw-0{number}" for number in range(1, 7)}
    assert _infoset(actual, compare_base=not missing_expected_base) == _infoset(
        expected,
        compare_base=not missing_expected_base,
    )
    if missing_expected_base:
        actual_chapters = _elements(actual.root_element)
        assert actual_chapters[1].base_uri == result.trace[0].resource_uri


@pytest.fixture(scope="module")
def docbook():
    grammars = {}
    for name, digest in (
        ("docbook", "e44da3bfa9db2a4b58b21c33f2ec441913f40b99dc04430ab30ddc745c729421"),
        ("docbookxi", "594f2bc9b544ffb3815e7a33c8b967f42b65fc8b3e6dfc0f61f4bdbec266ea84"),
    ):
        data = gzip.decompress((FIXTURES / f"{name}.rng.gz").read_bytes())
        assert sha256(data).hexdigest() == digest
        grammars[name] = RelaxNGSchema.compile(BytesIO(data))
    return grammars


@pytest.mark.parametrize("bogus", [False, True])
def test_docbook_52_authored_and_composed(docbook, bogus):
    extra = ' local:bogus="oops"' if bogus else ""
    xml = f"""<book xmlns="{BOOK}" version="5.2" xmlns:xi="http://www.w3.org/2001/XInclude"
       xmlns:local="http://www.w3.org/2001/XInclude/local-attributes">
      <title>Manual</title>
      <xi:include href="chap.xml" fragid="original" set-xml-id="a"/>
      <xi:include href="chap.xml" fragid="original" set-xml-id="b"{extra}/>
    </book>""".encode()
    assert docbook["docbookxi"].parse(BytesIO(xml)).is_valid
    chapter = (
        f'<chapter xmlns="{BOOK}" xml:id="original"><title>Start</title><para>Text</para></chapter>'
    )
    result = compose(
        Source(xml, BASE + "book.xml"),
        version="1.1",
        resources={BASE + "chap.xml": chapter.encode()},
    )
    bound = result.bind(docbook["docbook"])
    assert bound.document.is_valid is not bogus
    if bogus:
        (issue,) = tuple(bound.document.report)
        assert issue.code == "unexpected-attribute"
        assert [step.name for step in issue.location.path] == [
            f"{{{BOOK}}}book",
            f"{{{BOOK}}}chapter",
        ]
        assert issue.location.path[-1].index == 2
        assert issue.location.attribute == "bogus"
        origin = bound.explain(issue).origin
        assert origin.chain[-1].path[-1].index == 2
        assert (
            origin.source_location.attribute
            == "{http://www.w3.org/2001/XInclude/local-attributes}bogus"
        )
