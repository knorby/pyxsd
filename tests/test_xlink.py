from __future__ import annotations

import subprocess
import sys
from io import StringIO

import pytest

import pyxsd
from pyxsd.relaxng import uris


def test_vocabulary_and_escape_compatibility():
    import pyxsd.xlink as xlink
    from pyxsd.xlink import _vocabulary

    assert xlink.XLINK_NS == "http://www.w3.org/1999/xlink"
    assert xlink.XLINK_HREF == "{http://www.w3.org/1999/xlink}href"
    assert "XLINK_NS" not in pyxsd.__all__
    assert uris.xlink_escape is _vocabulary.xlink_escape
    assert uris.xlink_escape("a b/é%20\t\x7f") == "a%20b/%C3%A9%20%09%7F"
    assert uris.xlink_escape("\ud7ff\ue000\ufffd\U00010000\U0010ffff") == (
        "%ED%9F%BF%EE%80%80%EF%BF%BD%F0%90%80%80%F4%8F%BF%BF"
    )
    for bad in ("\0", "\ud800", "\ufffe"):
        with pytest.raises(TypeError, match="non-XML character"):
            uris.xlink_escape(bad)


@pytest.mark.parametrize(
    "name", ("type", "href", "role", "arcrole", "title", "show", "actuate", "label", "from", "to")
)
def test_existing_attribute_refs_without_import(name):
    schema = pyxsd.Schema.compile(
        StringIO(
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"'
            ' xmlns:l="http://www.w3.org/1999/xlink">'
            '<xs:element name="root"><xs:complexType>'
            f'<xs:attribute ref="l:{name}"/>'
            "</xs:complexType></xs:element></xs:schema>"
        ),
        mode=pyxsd.ParseModes.NAMESPACED,
    )
    document = schema.parse(
        StringIO(f'<root xmlns:l="http://www.w3.org/1999/xlink" l:{name}="value"/>')
    )
    assert not document.report.has_errors
    assert (
        pyxsd.lexical_attribute(document.root, f"{{http://www.w3.org/1999/xlink}}{name}") == "value"
    )


@pytest.mark.parametrize(
    "script",
    [
        "import pyxsd.xlink; import sys\n"
        "assert not {'pyxsd.schema', 'pyxsd.extension_views', 'pyxsd_catalog'} & sys.modules.keys()",
        "import pyxsd.relaxng.uris; import pyxsd.schema_composition; import pyxsd.xlink",
        "import pyxsd.xlink; import pyxsd.schema_composition; import pyxsd.relaxng.uris",
    ],
)
def test_xlink_import_orders(script):
    subprocess.run([sys.executable, "-c", script], check=True)
