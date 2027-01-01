from contextlib import contextmanager
from hashlib import sha256
from io import BytesIO

import pytest


def test_missing_target_with_no_reader_never_opens_file(tmp_path):
    from pyxsd.xinclude._model import _Budget
    from pyxsd.xinclude._resources import ResourceRequest, ResourceUnavailable, _acquire

    exists = tmp_path / "chapter.xml"
    exists.write_bytes(b"<chapter/>")
    request = ResourceRequest("chapter.xml", exists.as_uri(), tmp_path.as_uri() + "/")
    with pytest.raises(ResourceUnavailable, match="supplied"):
        _acquire(request, resources={}, reader=None, budget=_Budget(None))


def test_remap_preserves_logical_base_but_does_not_grant_access():
    from pyxsd.xinclude._model import _Budget
    from pyxsd.xinclude._resources import (
        AuthorizedResource,
        ResourceRequest,
        ResourceStream,
        ResourceUnavailable,
        _acquire,
    )

    class Reader:
        def __init__(self):
            self.authorizations = 0
            self.opens = 0

        def authorize(self, request):
            self.authorizations += 1
            if self.authorizations == 2:
                raise ResourceUnavailable("not authorized")
            return AuthorizedResource(
                request.uri,
                "mirror/chapter.xml",
                expected_sha256=sha256(b"<chapter/>").hexdigest(),
            )

        @contextmanager
        def open(self, grant):
            self.opens += 1
            yield ResourceStream(BytesIO(b"<chapter/>"), media_type="application/xml")

    request = ResourceRequest("chapter.xml", "https://books.example/chapter.xml", None)
    reader = Reader()
    budget = _Budget(None)
    acquired = _acquire(request, resources={}, reader=reader, budget=budget)
    assert acquired.uri == request.uri
    assert acquired.identity == "mirror/chapter.xml"
    assert acquired.media_type == "application/xml"
    with pytest.raises(ResourceUnavailable, match="not authorized"):
        _acquire(request, resources={}, reader=reader, budget=budget)
    assert reader.authorizations == 2
    assert reader.opens == 1


def test_limits_and_integrity_are_abort_not_unavailable():
    from pyxsd.xinclude import XIncludeAbort, XIncludeLimits
    from pyxsd.xinclude._model import _Budget
    from pyxsd.xinclude._resources import (
        AuthorizedResource,
        ResourceRequest,
        ResourceStream,
        _acquire,
    )

    class Reader:
        def authorize(self, request):
            return AuthorizedResource(request.uri, request.uri, expected_sha256="0" * 64)

        @contextmanager
        def open(self, grant):
            yield ResourceStream(BytesIO(b"test"))

    request = ResourceRequest("chapter.xml", "https://books.example/chapter.xml", None)
    with pytest.raises(XIncludeAbort, match="verification"):
        _acquire(request, resources={}, reader=Reader(), budget=_Budget(None))
    with pytest.raises(XIncludeAbort, match="max_input_bytes"):
        _acquire(
            request,
            resources={},
            reader=Reader(),
            budget=_Budget(XIncludeLimits(max_input_bytes=3)),
        )


@pytest.mark.parametrize("href", ["a.xml#", "a%G0", "https://[bad", "a\n.xml"])
def test_bad_href_is_fatal(href):
    from pyxsd.xinclude import XIncludeError
    from pyxsd.xinclude._resources import _request

    with pytest.raises(XIncludeError):
        _request(href, "https://books.example/book.xml", "1.1")


@pytest.mark.parametrize("base", [None, "https://books.example/book.xml"])
def test_absolute_http_reference_requires_host(base):
    from pyxsd.xinclude import XIncludeError
    from pyxsd.xinclude._resources import _request

    with pytest.raises(XIncludeError, match="Invalid XInclude resource URI"):
        _request("https:/absent", base, "1.1")


def test_supplied_resource_content_requires_bytes():
    from pyxsd.xinclude import Source, compose

    source = Source(
        b'<r xmlns:xi="http://www.w3.org/2001/XInclude"><xi:include href="part"/></r>',
        uri="https://book.example/root",
    )
    with pytest.raises(TypeError, match="contain bytes"):
        compose(source, version="1.1", resources={"https://book.example/part": "<p/>"})


def test_acquisition_io_failure_activates_fallback():
    from pyxsd.xinclude import AuthorizedResource, Source, compose

    class Reader:
        def authorize(self, request):
            return AuthorizedResource(request.uri, request.uri)

        def open(self, grant):
            raise FileNotFoundError("Resource vanished after authorization")

    source = Source(
        b'<r xmlns:xi="http://www.w3.org/2001/XInclude"><xi:include href="part">'
        b"<xi:fallback><safe/></xi:fallback></xi:include></r>",
        uri="https://book.example/root",
    )
    result = compose(source, version="1.1", reader=Reader())
    assert result.document.root_element.children[0].name == "safe"
    assert result.trace[0].reason == "resource-unavailable"


def test_iri_and_escaped_fragment_data():
    from pyxsd.xinclude._resources import _request

    result = _request("caf\u00e9%23.xml", "https://books.example/book.xml", "1.1")
    assert result.href == "caf\u00e9%23.xml"
    assert result.uri == "https://books.example/caf%C3%A9%23.xml"


def test_bad_negotiation_header_is_fatal():
    from pyxsd.xinclude import XIncludeError
    from pyxsd.xinclude._resources import _request

    with pytest.raises(XIncludeError, match="Accept"):
        _request("chapter.xml", "https://books.example/book.xml", "1.1", accept="text/xml\n")
