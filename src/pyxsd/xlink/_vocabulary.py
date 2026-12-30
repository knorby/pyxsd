"""XLink names and XLink 1.0 URI-reference escaping."""

from pyxsd.namespaces import XLINK_NS as XLINK_NS
from pyxsd.namespaces import XML_NS, clark

XLINK_HREF = clark(XLINK_NS, "href")
XML_ID = clark(XML_NS, "id")
SIMPLE_NAMES = ("href", "type", "role", "arcrole", "title", "show", "actuate")
BUILTIN_NAMES = ("type", SIMPLE_NAMES[0], *SIMPLE_NAMES[2:], "label", "from", "to")

#: Characters XLink 1.0 section 5.4 converts to UTF-8 percent escapes.
ESCAPED_ASCII = frozenset(
    [chr(code) for code in range(0x20)]
    + [" ", "<", ">", '"', "{", "}", "|", "\\", "^", "`", "\x7f"]
)


def _is_xml_char(code: int) -> bool:
    """Whether *code* is an XML 1.0 Char (XSD 1.0 lexical space)."""
    return (
        code in (0x9, 0xA, 0xD)
        or 0x20 <= code <= 0xD7FF
        or 0xE000 <= code <= 0xFFFD
        or 0x10000 <= code <= 0x10FFFF
    )


def xlink_escape(text: str) -> str:
    """Apply the XLink 1.0 section 5.4 escaping procedure to *text*."""
    escaped: list[str] = []
    for char in text:
        code = ord(char)
        if code > 0x7F or char in ESCAPED_ASCII:
            if not _is_xml_char(code):
                raise TypeError(f"anyURI contains a non-XML character U+{code:04X}")
            escaped.extend(f"%{byte:02X}" for byte in char.encode("utf-8"))
        else:
            escaped.append(char)
    return "".join(escaped)
