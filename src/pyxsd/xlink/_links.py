"""Lexical XLink observations and local reference spelling."""

from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal

from pyxsd.namespaces import clark
from pyxsd.xlink._vocabulary import SIMPLE_NAMES, XLINK_HREF, XLINK_NS

_SIMPLE_ATTRIBUTES = tuple(clark(XLINK_NS, name) for name in SIMPLE_NAMES)
_ReferenceKind = Literal["absent", "local", "malformed", "external"]


@dataclass(frozen=True, slots=True)
class LinkAttributes:
    """The seven Simple XLink attributes as stored, with ``None`` for absence."""

    href: str | None
    link_type: str | None
    role: str | None
    arcrole: str | None
    title: str | None
    show: str | None
    actuate: str | None

    def is_simple(self, version: Literal["1.0", "1.1"] = "1.1") -> bool:
        """Recognize explicit simple links and the XLink 1.1 implied type.

        The presence of an XLink ``href`` implies ``simple`` in 1.1 only.
        This is a lexical test, not validation.

        :raises ValueError: The XLink version is unsupported.
        """
        if version not in ("1.0", "1.1"):
            raise ValueError(f"unsupported XLink version: {version!r}")
        if self.link_type is not None:
            return self.link_type == "simple"
        return version == "1.1" and self.href is not None


def attributes(node_or_view: object) -> LinkAttributes | None:
    """Read Simple XLink attributes on an XML element or occurrence view.

    Use expanded names and preserve empty values and whitespace. Return
    ``None`` if all seven attributes are absent. Schema defaults are excluded.

    :raises TypeError: The receiver is not a supported XML element or view.
    :raises ~pyxsd.PyXSDError: The view is stale or lexical evidence is unavailable.
    """
    from pyxsd.extension_views import lexical_attribute

    values = tuple(lexical_attribute(node_or_view, name) for name in _SIMPLE_ATTRIBUTES)
    return LinkAttributes(*values) if any(value is not None for value in values) else None


def _validate_names(names: Collection[str], option: str) -> None:
    if isinstance(names, str) or not isinstance(names, Collection):
        raise TypeError(f"{option} must be a collection of names")
    if not names:
        raise ValueError(f"{option} must not be empty")
    for name in names:
        if not isinstance(name, str):
            raise TypeError(f"{option} names must be strings")
        if not name.strip():
            raise ValueError(f"{option} names must not be blank")


def _select_href(node_or_view: object, names: tuple[str, ...]) -> tuple[str, str] | None:
    from pyxsd.extension_views import lexical_attribute

    for name in names:
        value = lexical_attribute(node_or_view, name)
        if value is not None:
            return name, value
    return None


def _validate_href_attributes(names: tuple[str, ...]) -> None:
    if not isinstance(names, tuple):
        raise TypeError("href_attributes must be a tuple of names")
    _validate_names(names, "href_attributes")


def select_href(
    node_or_view: object, *, href_attributes: tuple[str, ...] = (XLINK_HREF,)
) -> tuple[str, str] | None:
    """Return the first present expanded attribute name and its raw value.

    Search in the supplied order, treating an empty value as present.
    This selects a host vocabulary's reference independently of XLink type.

    :raises TypeError: A name is not a string, the names are not a tuple,
        or the receiver is unsupported.
    :raises ValueError: The tuple is empty or contains a blank name.
    :raises ~pyxsd.PyXSDError: The view is stale or lexical evidence is unavailable.
    """
    _validate_href_attributes(href_attributes)
    return _select_href(node_or_view, href_attributes)


def _reference(href: str | None) -> tuple[_ReferenceKind, str]:
    if href is None:
        return "absent", ""
    spelling = href.strip()
    if not spelling:
        return "malformed", ""
    if not spelling.startswith("#"):
        return "external", ""
    fragment = spelling[1:]
    if not fragment or "#" in fragment or any(char.isspace() for char in fragment):
        return "malformed", ""
    return "local", fragment


def classify_reference(href: str | None) -> _ReferenceKind:
    """Classify literal lookup spelling as absent, local, malformed or external.

    Trim outer whitespace for classification. A local value is ``#``
    followed by a nonempty suffix without whitespace or another ``#``.
    Blank text and malformed fragment spellings are malformed. Other text
    is external. This is not URI validation or base URI resolution.
    """
    return _reference(href)[0]


def local_fragment(href: str | None) -> str | None:
    """Return the literal local ID, if any, without percent-decoding."""
    kind, fragment = _reference(href)
    return fragment if kind == "local" else None
