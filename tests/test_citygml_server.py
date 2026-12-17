"""HTTP contracts for the CityGML family server, with verified-resource models."""

from importlib.util import find_spec

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx2" if find_spec("httpx2") else "httpx")
TestClient = pytest.importorskip("fastapi.testclient").TestClient

from examples.citygml.common import sources  # noqa: E402
from examples.citygml.common.sources import SETUP_HINT  # noqa: E402
from examples.citygml.server import create_app  # noqa: E402

from pyxsd import Schema  # noqa: E402

XSD = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
<xs:element name="item" type="xs:integer"/></xs:schema>"""
SVG = '<svg xmlns="http://www.w3.org/2000/svg"><text>one</text></svg>'
LOD1_SAMPLE = "citygml/examples/2.0/building/Building_LOD1-EPSG25832.gml"
LOD2_SAMPLE = "citygml/examples/2.0/building/Building_LOD2-EPSG25832.gml"


@pytest.fixture
def isolated(tmp_path):
    schema_file = tmp_path / "tiny.xsd"
    schema_file.write_text(XSD, encoding="utf-8")
    sample = tmp_path / "one.xml"
    sample.write_text("<item>3</item>", encoding="utf-8")

    def factory(variant):
        assert variant is None
        return Schema.compile(schema_file)

    samples = {
        "one": {
            "path": sample,
            "renderer": lambda document: SVG,
            "media_type": "image/svg+xml",
            "note": "Tiny sample",
        }
    }
    return create_app(samples=samples, schema_factory=factory), factory


def test_landing_and_inventory(isolated):
    application, _ = isolated
    with TestClient(application) as client:
        response = client.get("/")
        inventory = client.get("/api/samples").json()
    assert response.status_code == 200
    assert "/render/one" in response.text
    assert "/validate" in response.text
    assert inventory == [
        {
            "sample": "one",
            "endpoint": "/render/one",
            "media_type": "image/svg+xml",
            "note": "Tiny sample",
        }
    ]


def test_render_and_missing_routes(isolated):
    application, _ = isolated
    with TestClient(application) as client:
        response = client.get("/render/one")
        assert response.status_code == 200
        assert response.text == SVG
        assert client.get("/render/missing").status_code == 404
        assert client.get("/render/one?format=unknown").status_code == 400


def test_optional_png_response_and_temporary_cleanup(isolated):
    application, _ = isolated
    destinations = []

    def write(document, destination):
        destinations.append(destination)
        destination.write_bytes(b"\x89PNG\r\n\x1a\nartifact")
        return destination

    application.state.samples["one"]["formats"] = {
        "png": {
            "renderer": write,
            "media_type": "image/png",
            "suffix": ".png",
        }
    }
    with TestClient(application) as client:
        response = client.get("/render/one", params={"format": "png"})
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.content.startswith(b"\x89PNG")
        assert not destinations[0].exists()
        assert not destinations[0].parent.exists()
        assert client.get("/render/one?format=unknown").status_code == 400


def test_file_renderer_failure_cleans_up(isolated):
    application, _ = isolated
    destinations = []

    def fail(document, destination):
        destinations.append(destination)
        raise ValueError("bad geometry")

    application.state.samples["one"]["formats"] = {
        "png": {"renderer": fail, "media_type": "image/png", "suffix": ".png"}
    }
    with TestClient(application) as client:
        response = client.get("/render/one?format=png")
    assert response.status_code == 422
    assert not destinations[0].parent.exists()


def test_missing_matplotlib_is_503(isolated):
    application, _ = isolated

    def missing(document, destination):
        raise ImportError("matplotlib is not installed")

    application.state.samples["one"]["formats"] = {
        "png": {"renderer": missing, "media_type": "image/png", "suffix": ".png"}
    }
    with TestClient(application) as client:
        response = client.get("/render/one?format=png")
    assert response.status_code == 503
    assert "examples-matplotlib" in response.text


def test_default_sample_inventory_lists_the_pinned_buildings():
    application = create_app()
    with TestClient(application) as client:
        response = client.get("/")
        inventory = client.get("/api/samples").json()
    assert response.status_code == 200
    assert "/validate" in response.text
    assert inventory == [
        {
            "sample": "lod1",
            "endpoint": "/render/lod1",
            "media_type": "image/svg+xml",
            "note": "OGC LOD1 building; known stock schema findings",
        },
        {
            "sample": "lod2",
            "endpoint": "/render/lod2",
            "media_type": "image/svg+xml",
            "note": "OGC LOD2 building; known stock schema findings",
        },
    ]


def test_default_sample_renders_verified_resource(monkeypatch, tmp_path):
    from examples.citygml import server

    schema_file = tmp_path / "tiny.xsd"
    schema_file.write_text(XSD, encoding="utf-8")
    sample = tmp_path / "one.gml"
    sample.write_text("<item>3</item>", encoding="utf-8")

    def factory(variant):
        assert variant is None
        return Schema.compile(schema_file)

    requested = []

    def render(document):
        requested.append(1)
        return SVG

    class Selected:
        def read_bytes(self):
            return sample.read_bytes()

    def resolve(section, relative):
        requested.append((section, relative))
        return Selected()

    monkeypatch.setattr(server, "render_plan", render)
    monkeypatch.setattr(server, "resolve_sample", resolve)
    application = create_app(schema_factory=factory)
    with TestClient(application) as client:
        for lod in (1, 2):
            response = client.get(f"/render/lod{lod}")
            assert response.status_code == 200
            assert response.text == SVG
    assert requested == [
        ("citygml-samples", LOD1_SAMPLE),
        1,
        ("citygml-samples", LOD2_SAMPLE),
        1,
    ]


def test_default_sample_missing_source_has_sanitized_setup_response(monkeypatch, tmp_path):
    from examples.citygml import server

    secret = str(tmp_path / "private" / "missing.gml")

    def missing(section, relative):
        raise FileNotFoundError(secret)

    monkeypatch.setattr(server, "resolve_sample", missing)
    application = create_app()
    with TestClient(application) as client:
        response = client.get("/render/lod1")
    assert response.status_code == 503
    assert "examples/citygml/download_sources.py" in response.text
    assert secret not in response.text


def test_validate_valid_and_invalid(isolated):
    application, _ = isolated
    with TestClient(application) as client:
        response = client.post("/validate", content=b"<item>3</item>")
        assert response.json() == {
            "valid": True,
            "issues": [],
            "facts": {"buildings": 0},
        }
        response = client.post("/validate", content=b"<item>no</item>")
        assert response.status_code == 200
        assert response.json()["valid"] is False
        assert response.json()["issues"]
        assert "facts" not in response.json()


@pytest.mark.parametrize(
    "body",
    [
        b"garbage",
        b"<item>",
        b"\xff",
        b"",
        b"<wrong/>",
        b'<?xml version="1.0" encoding="bogus"?><item>3</item>',
    ],
)
def test_bad_input_is_diagnostics_not_traceback(isolated, body):
    application, _ = isolated
    with TestClient(application) as client:
        response = client.post("/validate", content=body)
        assert client.post("/validate", content=b"<item>3</item>").json()["valid"]
    assert response.status_code == 200
    result = response.json()
    assert result["valid"] is False
    assert result["issues"]
    for issue in result["issues"]:
        assert set(issue) == {"severity", "code", "message", "element", "phase"}
        assert issue["severity"] == "error" and issue["code"] and issue["message"]
        assert issue["phase"] in {"schema", "instance"}


@pytest.mark.parametrize(
    "body",
    [
        b'<!DOCTYPE item [<!ENTITY x "3">]><item>&x;</item>',
        b'<!DOCTYPE item SYSTEM "file:///etc/passwd"><item>3</item>',
        b"<item>" * 130 + b"</item>" * 130,
    ],
)
def test_parser_protections(isolated, body):
    application, _ = isolated
    with TestClient(application) as client:
        response = client.post("/validate", content=body)
    assert response.status_code == 200
    assert not response.json()["valid"]
    assert response.json()["issues"]


def test_stream_limit_without_content_length(isolated, monkeypatch):
    from examples.citygml import server

    monkeypatch.setattr(server, "MAX_XML_BYTES", 16)
    application, _ = isolated
    with TestClient(application) as client:
        response = client.post("/validate", content=iter([b" " * 8, b" " * 9]))
        assert response.status_code == 413
        assert client.post("/validate", content=b"<item>3</item>  ").json()["valid"]


def test_oversized_body_and_curated_sample(isolated):
    application, _ = isolated
    sample = application.state.samples["one"]
    with TestClient(application) as client:
        assert client.post("/validate", content=b" " * (8 * 1024 * 1024 + 1)).status_code == 413
        sample["path"].write_bytes(b" " * (8 * 1024 * 1024 + 1))
        assert client.get("/render/one").status_code == 413
        sample["path"].write_bytes(b"garbage")
        assert client.get("/render/one").status_code == 422
        sample["path"].write_text("<item>3</item>", encoding="utf-8")


def test_apps_do_not_share_schemas(isolated):
    _, factory = isolated
    first, second = create_app(schema_factory=factory), create_app(schema_factory=factory)
    with TestClient(first) as client:
        client.post("/validate", content=b"<item>3</item>")
    with TestClient(second) as client:
        client.post("/validate", content=b"<item>3</item>")
    assert first.state.schemas[None] is not second.state.schemas[None]


def test_concurrent_requests_hold_schema_lock(isolated):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    application, _ = isolated
    barrier = Barrier(2, timeout=10)

    def render(document):
        assert application.state.schema_lock.locked()
        return SVG

    def facts(document):
        assert application.state.schema_lock.locked()
        return {"buildings": 1}

    application.state.samples["one"]["renderer"] = render
    application.state.facts = facts
    with TestClient(application) as client:

        def request(rendering):
            try:
                barrier.wait()
                if rendering:
                    return client.get("/render/one").text
                return client.post("/validate", content=b"<item>3</item>").json()
            except BaseException:
                barrier.abort()
                raise

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(request, [True, False]))
    assert results == [SVG, {"valid": True, "issues": [], "facts": {"buildings": 1}}]


def test_missing_sources_have_sanitized_setup_response(tmp_path):
    secret = str(tmp_path / "private" / "missing.xsd")

    def missing_schema(variant):
        raise FileNotFoundError(secret)

    hidden = tmp_path / "missing.xml"
    samples = {
        "missing": {
            "path": hidden,
            "renderer": lambda document: SVG,
            "media_type": "image/svg+xml",
        }
    }
    application = create_app(samples=samples, schema_factory=missing_schema)
    with TestClient(application) as client:
        render = client.get("/render/missing")
        validate = client.post("/validate", content=b"<item>3</item>")
    for response in (render, validate):
        assert response.status_code == 503
        assert "examples/citygml/download_sources.py" in response.text
        assert secret not in response.text


def test_facts_report_validation_failure_without_traceback(isolated):
    from pyxsd import ValidationError
    from pyxsd.validation import ValidationReport

    application, _ = isolated
    report = ValidationReport()
    report.add_error("Domain constraint failed", code="domain-constraint", element="item")

    def fail(document):
        raise ValidationError("Invalid document", report)

    application.state.facts = fail
    with TestClient(application) as client:
        response = client.post("/validate", content=b"<item>3</item>")
    assert response.status_code == 200
    assert response.json()["valid"] is False
    assert response.json()["issues"][0]["code"] == "domain-constraint"


def _citygml_sources_ready() -> bool:
    try:
        with sources.materialize("citygml-schema"):
            pass
        sources.resolve_sample("citygml-samples", LOD2_SAMPLE)
    except FileNotFoundError:
        return False
    return True


@pytest.mark.skipif(not _citygml_sources_ready(), reason=SETUP_HINT)
def test_real_citygml_render_and_validate():
    with TestClient(create_app()) as client:
        for lod in ("lod1", "lod2"):
            response = client.get(f"/render/{lod}")
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("image/svg+xml")
            assert "<svg" in response.text and "<polygon" in response.text
        result = client.post(
            "/validate",
            content=sources.resolve_sample("citygml-samples", LOD2_SAMPLE).read_bytes(),
        ).json()
    assert result["valid"] is False
    assert result["issues"]


@pytest.mark.skipif(not _citygml_sources_ready(), reason=SETUP_HINT)
def test_real_citygml_png():
    pytest.importorskip("matplotlib")
    with TestClient(create_app()) as client:
        response = client.get("/render/lod2?format=png")
    assert response.status_code == 200
    assert response.content.startswith(b"\x89PNG")


def test_render_failure_does_not_echo_exception_text(isolated):
    from pyxsd import PyXSDError

    application, _ = isolated

    def fail(document):
        raise PyXSDError("secret stack frame at /private/example")

    application.state.samples["one"]["renderer"] = fail
    with TestClient(application) as client:
        response = client.get("/render/one")
    assert response.status_code == 422
    assert "secret stack frame" not in response.text
    assert "/private/example" not in response.text
