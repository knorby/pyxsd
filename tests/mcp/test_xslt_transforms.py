"""Exercise captured XSLT previews through the execution tool and clean worker."""

import base64
import hashlib
import json
from pathlib import Path
from unittest import mock

import pytest

pytest.importorskip("mcp")
pytest.importorskip("defusedxml")

import anyio
from tests.mcp.test_server import connected, create_workspace, structured

from pyxsd.mcp.config import Limits

XSL = "http://www.w3.org/1999/XSL/Transform"
XSD = '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"><xs:element name="root" type="xs:int"/></xs:schema>'
RNG = '<element xmlns="http://relaxng.org/ns/structure/1.0" name="root"><text/></element>'
MATCH = '<xsl:template match="/"><out><xsl:value-of select="root"/></out></xsl:template>'


def sheet(body):
    return f'<xsl:stylesheet xmlns:xsl="{XSL}" version="3.0">{body}</xsl:stylesheet>'


async def invoke(client, workspace, **options):
    recipe = {"kind": "xslt", "stylesheet": {"path": "main.xsl"}}
    recipe.update(options.pop("recipe", {}))
    result = await client.call_tool(
        "pyxsd_preview_transform", {"workspace_id": workspace, "transform": recipe, **options}
    )
    return result.is_error, structured(result)["data"]


@pytest.fixture
def preview(tmp_path):
    def run(files, *, from_root=False, limits=None, **options):
        async def scenario():
            settings = {}
            if from_root:
                root = tmp_path / "source"
                root.mkdir()
                for name, text in files.items():
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(text, encoding="utf-8")
                settings.update(source_root=root)
            if limits is not None:
                settings.update(limits=limits)
            async with connected(
                tmp_path, enabled_groups={"workspaces", "execution"}, **settings
            ) as (client, _services):
                workspace = await create_workspace(client)
                if not from_root:
                    result = await client.call_tool(
                        "pyxsd_put_files",
                        {
                            "workspace_id": workspace,
                            "files": [{"path": k, "text": v} for k, v in files.items()],
                        },
                    )
                    assert not result.is_error, result
                return await invoke(client, workspace, **options)

        return anyio.run(scenario)

    return run


def test_disabled_backend_invokes_source_less_static_and_runtime_parameters(preview):
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:output byte-order-mark="yes"/>'
                '<xsl:param name="s" static="yes" select="\'default\'"/>'
                '<xsl:param name="p"/>'
                '<xsl:template name="start">'
                "<xsl:message>ran</xsl:message>"
                '<xsl:sequence select="concat($s, $p, codepoints-to-string(233))"/>'
                "</xsl:template>"
            )
        },
        recipe={
            "initial_template": "start",
            "static_parameters": {"s": "static"},
            "parameters": {"p": "-runtime-"},
            "method": "text",
            "encoding": "UTF-16",
            "indent": False,
            "omit_xml_declaration": True,
        },
    )
    assert not err, result
    details = result["xslt"]
    assert candidate_bytes(result) == b"\xff\xfe" + "static-runtime-\u00e9".encode("utf-16-le")
    assert details["serialization"]["method"] == "text"
    assert details["serialization"]["encoding"] == "UTF-16"
    assert details["messages"] == [{"text": "ran", "terminate": False}]


@pytest.mark.parametrize("format", [None, "xsd", "relax-ng"])
def test_source_transform_and_native_validation(preview, format):
    files = {"main.xsl": sheet(MATCH), "in.xml": "<root>17</root>"}
    options = {"document": {"path": "in.xml"}}
    if format is not None:
        files["schema.xml"] = XSD if format == "xsd" else RNG
        options["source_schema"] = {"format": format, "source": {"path": "schema.xml"}}
    err, result = preview(files, **options)
    assert not err, result
    assert b"<out>17</out>" in candidate_bytes(result)
    assert result["xslt"]["serialization"]["method"] == "xml"
    assert result["valid"] is None


@pytest.mark.parametrize("format,schema", [("xsd", XSD), ("relax-ng", RNG)])
def test_invalid_source_prevents_stylesheet_execution(preview, format, schema):
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:template match="/"><xsl:message terminate="yes">secret</xsl:message></xsl:template>'
            ),
            "in.xml": "<wrong>secret</wrong>",
            "schema.xml": schema,
        },
        document={"path": "in.xml"},
        source_schema={"format": format, "source": {"path": "schema.xml"}},
    )
    assert err
    assert result["fault"]["code"] == "invalid_source"
    assert "secret" not in str(result)


@pytest.mark.parametrize("from_root", [False, True])
def test_declared_transitive_import_include_and_document(preview, from_root):
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:import href="lib/import.xsl"/>'
                '<xsl:template name="start"><xsl:call-template name="render"/></xsl:template>'
            ),
            "lib/import.xsl": sheet('<xsl:include href="include.xsl"/>'),
            "lib/include.xsl": sheet(
                '<xsl:template name="render"><xsl:sequence select="document(\'data%20file.xml\')/data/text()"/></xsl:template>'
            ),
            "lib/data file.xml": "<data>captured</data>",
        },
        recipe={
            "initial_template": "start",
            "resources": [
                {"path": "lib/import.xsl"},
                {"path": "lib/include.xsl"},
                {"path": "lib/data file.xml"},
            ],
            "method": "text",
        },
        from_root=from_root,
    )
    assert not err, result
    assert candidate_bytes(result) == b"captured"


@pytest.mark.parametrize(
    "body",
    [
        '<xsl:include href="secret.xml"/>',
        '<xsl:include href="https://example.invalid/secret.xml"/>',
        '<xsl:template name="start"><xsl:sequence select="document(\'secret.xml\')"/></xsl:template>',
        '<xsl:template name="start"><xsl:sequence select="document(\'file:///etc/secret.xml\')"/></xsl:template>',
        '<xsl:template name="start"><xsl:sequence select="document(\'https://example.invalid/secret.xml\')"/></xsl:template>',
    ],
)
def test_undeclared_workspace_host_and_network_reads_are_denied(preview, body):
    err, result = preview(
        {"main.xsl": sheet(body), "secret.xml": "<private/>"},
        recipe={"initial_template": "start"},
    )
    assert err
    assert result["fault"]["code"] == "resource_denied"
    assert "secret.xml" not in str(result)
    assert "example.invalid" not in str(result)


def test_schema_location_denies_host_paths_regardless_of_existence(tmp_path):
    host = tmp_path / "private.xsd"
    stylesheet = sheet(f'<xsl:import-schema schema-location="{host.as_uri()}"/>{MATCH}')

    async def scenario():
        async with connected(tmp_path, enabled_groups={"workspaces", "execution"}) as (
            client,
            services,
        ):
            workspace = await create_workspace(client)
            put = await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {"path": "main.xsl", "text": stylesheet},
                        {"path": "in.xml", "text": "<root>17</root>"},
                    ],
                },
            )
            assert not put.is_error

            missing_result = await invoke(client, workspace, document={"path": "in.xml"})
            host.write_text(XSD, encoding="utf-8")
            existing_result = await invoke(client, workspace, document={"path": "in.xml"})
            assert existing_result == missing_result
            err, data = existing_result
            assert err, data
            assert data["fault"]["code"] == "resource_denied"
            assert host.name not in str(data)
            assert await services.outputs.list() == ([], None)

    anyio.run(scenario)


def test_declared_schema_location_is_available_to_clean_worker(preview):
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:import-schema schema-location="types.xsd"/>'
                '<xsl:template match="/"><xsl:copy-of select="root" validation="strict"/>'
                "</xsl:template>"
            ),
            "types.xsd": XSD,
            "in.xml": "<root>17</root>",
        },
        document={"path": "in.xml"},
        recipe={"resources": [{"path": "types.xsd"}]},
    )
    assert not err, result
    assert b"<root>17</root>" in candidate_bytes(result)


def test_duplicate_resources_fail_on_wire(preview):
    err, result = preview(
        {"main.xsl": sheet(MATCH)},
        recipe={"resources": [{"path": "data.xml"}, {"path": "data.xml"}]},
    )
    assert err
    assert result["fault"]["code"] == "invalid_transform"


def test_resource_paths_obey_configured_limits_before_capture(preview):
    err, result = preview(
        {"main.xsl": sheet(MATCH)},
        limits=Limits(enforced=True, path_segments=1),
        recipe={"resources": [{"path": "lib/data.xml"}]},
    )
    assert err
    assert result["fault"]["code"] == "invalid_path"


def test_unused_declared_resource_must_exist(preview):
    err, result = preview(
        {"main.xsl": sheet(MATCH)},
        recipe={"resources": [{"path": "missing.xml"}]},
    )
    assert err
    assert result["fault"]["code"] == "not_found"
    assert "missing.xml" not in str(result)


def test_source_schema_without_source_is_rejected(preview):
    err, result = preview(
        {"main.xsl": sheet(MATCH)}, source_schema={"source": {"path": "schema.xsd"}}
    )
    assert err
    assert result["fault"]["code"] == "invalid_argument"
    assert "requires a document" in result["fault"]["message"]


def test_preview_keeps_native_secondary_serialization(preview):
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:template name="start">'
                '<xsl:result-document href="sub.txt" method="text">secondary</xsl:result-document>'
                "<html><body>principal</body></html>"
                "</xsl:template>"
            )
        },
        recipe={"initial_template": "start", "output_uri": "https://results.invalid/base.xml"},
    )
    assert not err, result
    assert result["xslt"]["serialization"]["method"] == "html"
    assert result["well_formed"] is None
    assert b"<body>principal</body>" in artifact(
        result, "candidate", "candidate.html", "text/html", "preview-candidate"
    )
    (secondary,) = result["xslt"]["secondary"]
    assert secondary["serialization"]["method"] == "text"
    assert result["xslt"]["principal_uri"] == "https://results.invalid/base.xml"
    assert secondary["uri"] == "https://results.invalid/sub.txt"
    assert (
        artifact(secondary, "artifact", "secondary-1.txt", "text/plain", "preview-secondary")
        == b"secondary"
    )
    assert "results.invalid" not in secondary["artifact"]["path"]


def test_principal_override_is_applied_before_native_serialization(preview):
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:output method="xml"/>'
                '<xsl:template name="start">'
                "<xsl:sequence select=\"map {'key': 'value'}\"/>"
                "</xsl:template>"
            )
        },
        recipe={"initial_template": "start", "method": "json"},
    )
    assert not err, result
    assert result["xslt"]["serialization"]["method"] == "json"
    assert candidate_bytes(result) == b'{"key":"value"}'


def test_declared_unparsed_text_is_read_without_xml_parsing(preview):
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:template name="start">'
                "<xsl:value-of select=\"unparsed-text('readme.txt')\"/>"
                "</xsl:template>"
            ),
            "readme.txt": "plain\ntext",
        },
        recipe={
            "initial_template": "start",
            "resources": [{"path": "readme.txt"}],
            "method": "text",
        },
    )
    assert not err, result
    assert candidate_bytes(result) == b"plain\ntext"


def test_multiple_secondary_artifacts_are_ordered_and_uri_is_logical_data(preview, tmp_path):
    host_target = tmp_path / "host" / "escaped.txt"
    style = sheet(
        '<xsl:output omit-xml-declaration="yes"/>'
        '<xsl:template name="start">'
        f'<xsl:result-document href="file://{host_target}" method="text">host</xsl:result-document>'
        '<xsl:result-document href="https://results.invalid/b.txt" method="text">beta</xsl:result-document>'
        '<xsl:result-document href="https://results.invalid/a.xml">'
        "<a/>"
        "</xsl:result-document>"
        "<out/>"
        "</xsl:template>"
    )
    err, result = preview(
        {"main.xsl": style},
        recipe={
            "initial_template": "start",
            "output_uri": "https://results.invalid/main.xml",
        },
    )
    assert not err, result
    assert result["xslt"]["principal_uri"] == "https://results.invalid/main.xml"
    secondary = result["xslt"]["secondary"]
    uris = [entry["uri"] for entry in secondary]
    assert uris == sorted(uris)
    assert uris == [
        f"file://{host_target}",
        "https://results.invalid/a.xml",
        "https://results.invalid/b.txt",
    ]
    expected = [
        (b"host", "txt", "text/plain"),
        (b"<a/>", "xml", "application/xml"),
        (b"beta", "txt", "text/plain"),
    ]
    for index, (entry, (content, extension, media)) in enumerate(
        zip(secondary, expected, strict=True), start=1
    ):
        path = Path(entry["artifact"]["path"])
        assert (
            artifact(
                entry,
                "artifact",
                f"secondary-{index}.{extension}",
                media,
                "preview-secondary",
            )
            == content
        )
        assert host_target.name not in path.parts
    assert not host_target.exists()


@pytest.mark.parametrize(
    "limits,uri,expected",
    [
        ({"page_items": 2}, "https://results.invalid/part.txt", {"budget": "page_items"}),
        ({"path_bytes": 64}, "https://results.invalid/" + "x" * 80, {"budget": "path_bytes"}),
    ],
)
def test_secondary_result_count_and_uri_metadata_limits(preview, limits, uri, expected):
    style = sheet(
        '<xsl:template name="start">'
        '<xsl:result-document href="https://results.invalid/a.txt" method="text">a</xsl:result-document>'
        '<xsl:result-document href="https://results.invalid/b.txt" method="text">b</xsl:result-document>'
        f'<xsl:result-document href="{uri}" method="text">c</xsl:result-document>'
        "</xsl:template>"
    )
    err, result = preview(
        {"main.xsl": style},
        limits=Limits(enforced=True, **limits),
        recipe={"initial_template": "start", "method": "text"},
    )
    assert err
    assert result["fault"]["code"] == "limit_exceeded"
    assert result["fault"]["details"]["budget"] == expected["budget"]
    assert "results.invalid" not in str(result)
    assert "x" * 80 not in str(result)


@pytest.mark.parametrize("extra", [-1, 1], ids=["below-native-limit", "above-native-limit"])
def test_native_output_boundary_is_independent_of_ipc(preview, extra):
    budget = 1024
    count = budget + extra - 1  # The secondary result contributes one byte.
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:template name="start">'
                "<xsl:message>message alongside the results</xsl:message>"
                '<xsl:result-document href="part.txt" method="text">s</xsl:result-document>'
                f"<xsl:value-of select=\"string-join((1 to {count}) ! '&quot;', '')\"/>"
                "</xsl:template>"
            )
        },
        limits=Limits(enforced=True, output_bytes=budget),
        recipe={
            "initial_template": "start",
            "method": "text",
            "output_uri": "https://results.invalid/main.txt",
        },
    )
    if extra < 0:
        assert not err, result
        assert candidate_bytes(result) == b'"' * count
        (secondary,) = result["xslt"]["secondary"]
        assert Path(secondary["artifact"]["path"]).read_bytes() == b"s"
        assert result["xslt"]["messages"] == [
            {"text": "message alongside the results", "terminate": False}
        ]
    else:
        assert err
        assert result["fault"]["code"] == "limit_exceeded"
        assert result["fault"]["details"] == {"phase": "dynamic", "code": "PYXSD-XSLT-001"}


@pytest.mark.parametrize("secondaries,limit_exceeded", [(2, False), (3, True)])
def test_native_output_budget_is_cumulative_across_principal_and_secondaries(
    preview, secondaries, limit_exceeded
):
    style = sheet(
        '<xsl:template name="start">'
        + "".join(
            f'<xsl:result-document href="part-{index}.txt" method="text">{"s" * 64}</xsl:result-document>'
            for index in range(secondaries)
        )
        + "r" * 128
        + "</xsl:template>"
    )
    err, result = preview(
        {"main.xsl": style},
        limits=Limits(enforced=True, output_bytes=256),
        recipe={
            "initial_template": "start",
            "method": "text",
            "output_uri": "https://results.invalid/base.txt",
        },
    )
    if limit_exceeded:
        assert err
        assert result["fault"]["code"] == "limit_exceeded"
        assert result["fault"]["details"] == {"phase": "dynamic", "code": "PYXSD-XSLT-001"}
    else:
        assert not err, result
        assert candidate_bytes(result) == b"r" * 128
        assert [
            Path(entry["artifact"]["path"]).read_bytes() for entry in result["xslt"]["secondary"]
        ] == [b"s" * 64, b"s" * 64]
        assert (
            result["candidate"]["size"]
            + sum(entry["artifact"]["size"] for entry in result["xslt"]["secondary"])
            == 256
        )


def test_report_and_structural_sidecars_fit_small_native_output_budget(preview):
    schema = (
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:element name="root"><xs:complexType><xs:sequence>'
        '<xs:element name="i" type="xs:int" maxOccurs="unbounded"/>'
        "</xs:sequence></xs:complexType></xs:element></xs:schema>"
    )
    source = "<root>" + "<i>1</i>" * 40 + "</root>"
    markup = "<root>" + "<i>x</i>" * 40 + "</root>"
    style = sheet(
        '<xsl:output method="xml" omit-xml-declaration="yes" indent="no"/>'
        f'<xsl:template match="/">{markup}</xsl:template>'
    )
    err, result = preview(
        {"main.xsl": style, "in.xml": source, "schema.xsd": schema},
        document={"path": "in.xml"},
        source_schema={"source": {"path": "schema.xsd"}},
        target_schema={"source": {"path": "schema.xsd"}},
        limits=Limits(enforced=True, output_bytes=512, message_bytes=64),
    )
    assert not err, result
    assert candidate_bytes(result) == markup.encode()
    assert result["well_formed"] is True and result["valid"] is False
    assert result["candidate"]["size"] <= 512
    report = json.loads(Path(result["report"]["path"]).read_bytes())
    assert report["source"]["counts"]["error"] == 0
    assert report["target"]["counts"]["error"] == 40
    assert len(report["target"]["issues"]) == 40
    assert result["report"]["size"] <= 24 * 2**10
    structural = json.loads(Path(result["structural_diff"]["path"]).read_bytes())
    assert structural["available"] is True
    assert structural["total"] == 40
    assert len(structural["changes"]) == 40
    assert Path(result["diff"]["path"]).read_bytes()


def test_many_stylesheet_messages_fit_the_bounded_reply(preview):
    message = "m" * 64
    style = sheet(
        '<xsl:template name="start">'
        f'<xsl:for-each select="1 to 200"><xsl:message>{message}</xsl:message></xsl:for-each>'
        "<xsl:text>ok</xsl:text>"
        "</xsl:template>"
    )
    err, result = preview(
        {"main.xsl": style},
        limits=Limits(enforced=True, output_bytes=512, message_bytes=64, result_bytes=64 * 2**10),
        recipe={"initial_template": "start", "method": "text"},
    )
    assert not err, result
    assert candidate_bytes(result) == b"ok"
    messages = result["xslt"]["messages"]
    assert len(messages) == 200
    assert {item["text"] for item in messages} == {message}


def test_successful_message_redacts_source_host_uri_and_keeps_principal_bytes(preview):
    host_uri = "file:///Users/alice/private/data.xml"
    style = sheet(
        '<xsl:template match="/">'
        '<xsl:message>diagnostic <xsl:value-of select="/root"/></xsl:message>'
        "<xsl:text>exact-bytes</xsl:text>"
        "</xsl:template>"
    )
    err, result = preview(
        {"main.xsl": style, "in.xml": f"<root>{host_uri}</root>"},
        document={"path": "in.xml"},
        recipe={"method": "text"},
    )
    assert not err, result
    assert candidate_bytes(result) == b"exact-bytes"
    (message,) = result["xslt"]["messages"]
    assert message["text"] == "diagnostic [redacted]"
    assert host_uri not in str(result)
    assert "/Users/alice" not in str(result)
    assert "file://" not in str(result)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("file:/Users/alice/private.xml", "diagnostic [redacted]"),
        ("../Users/alice/private.txt", "diagnostic ..[redacted]"),
        ("./Users/alice/private.txt", "diagnostic .[redacted]"),
        ("docs-/Users/alice/private.txt", "diagnostic docs-[redacted]"),
        ("C:/Users/alice/data.xml", "diagnostic [redacted]"),
        ("path:/Users/alice/x", "diagnostic path:[redacted]"),
        ("/Volumes/private/data.xml", "diagnostic [redacted]"),
        ("/Applications/Secret.app", "diagnostic [redacted]"),
        ("/usr/local/private", "diagnostic [redacted]"),
        ("client_secret=client-value", "diagnostic client_secret=[redacted]"),
        ("refresh_token=refresh-value", "diagnostic refresh_token=[redacted]"),
        (
            'Authorization: Digest username="u", realm="r", nonce="n", '
            'uri="/Users/alice/x", response="abc"',
            "diagnostic Authorization: [redacted]",
        ),
        ("Authorization: Negotiate negotiated-token", "diagnostic Authorization: [redacted]"),
        ("Authorization: Bearer abc123", "diagnostic Authorization: [redacted]"),
        (
            "AUTHORIZATION: bearer MixedCase123",
            "diagnostic AUTHORIZATION: [redacted]",
        ),
    ],
)
def test_successful_message_redacts_common_diagnostic_bypass_spellings(preview, value, expected):
    style = sheet(
        '<xsl:template match="/">'
        '<xsl:message>diagnostic <xsl:value-of select="/root"/></xsl:message>'
        "<xsl:text>exact-bytes</xsl:text>"
        "</xsl:template>"
    )
    err, result = preview(
        {"main.xsl": style, "in.xml": f"<root>{value}</root>"},
        document={"path": "in.xml"},
        recipe={"method": "text"},
    )
    assert not err, result
    assert candidate_bytes(result) == b"exact-bytes"
    (message,) = result["xslt"]["messages"]
    assert message["text"] == expected
    assert value not in str(result)
    assert "abc123" not in str(result)
    assert "MixedCase123" not in str(result)


@pytest.mark.parametrize(
    "safe",
    [
        "https://example.invalid/Users/alice",
        "https://example.com/home/index.html",
        "https://example.com/docs/var/1.2",
        "https://host//Users/alice",
        "https://xn--r8jz45g.example/Users/alice",
        "https://example.test/a/b?token=visible",
    ],
)
def test_safe_http_message_is_not_redacted_as_a_host_path(preview, safe):
    style = sheet(
        '<xsl:template match="/">'
        '<xsl:message>diagnostic <xsl:value-of select="/root"/></xsl:message>'
        "<xsl:text>exact-bytes</xsl:text>"
        "</xsl:template>"
    )
    err, result = preview(
        {"main.xsl": style, "in.xml": f"<root>{safe}</root>"},
        document={"path": "in.xml"},
        recipe={"method": "text"},
    )
    assert not err, result
    (message,) = result["xslt"]["messages"]
    assert message["text"] == f"diagnostic {safe}"
    assert candidate_bytes(result) == b"exact-bytes"


def test_xslt_report_and_diff_artifacts_redact_sensitive_diagnostics(preview):
    host_uri = "file:///Users/alice/private/data.xml"
    credential = "client_secret=topsecret"
    schema = (
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:element name="root"><xs:complexType><xs:sequence>'
        '<xs:element name="i" type="xs:int" maxOccurs="unbounded"/>'
        "</xs:sequence></xs:complexType></xs:element></xs:schema>"
    )
    source = f"<root><i>{host_uri}</i><i>{credential}</i></root>"
    style = sheet(
        '<xsl:output omit-xml-declaration="yes"/>'
        '<xsl:template match="/"><root>'
        '<i>candidate <xsl:value-of select="/root/i[1]"/></i>'
        '<i>candidate <xsl:value-of select="/root/i[2]"/></i>'
        "</root></xsl:template>"
    )
    err, result = preview(
        {"main.xsl": style, "in.xml": source, "schema.xsd": schema},
        document={"path": "in.xml"},
        target_schema={"source": {"path": "schema.xsd"}},
    )
    assert not err, result
    candidate = artifact(
        result, "candidate", "candidate.xml", "application/xml", "preview-candidate"
    )
    assert host_uri.encode() in candidate and credential.encode() in candidate
    assert result["report"]["size"] <= 24 * 2**10
    report_bytes = Path(result["report"]["path"]).read_bytes()
    diff_bytes = Path(result["diff"]["path"]).read_bytes()
    for retained in (report_bytes, diff_bytes):
        assert host_uri.encode() not in retained
        assert credential.encode() not in retained
        assert b"topsecret" not in retained
        assert b"[redacted]" in retained
    report = json.loads(report_bytes)
    assert report["target"]["counts"]["error"] == 2


def test_message_redaction_precedes_truncation_at_the_boundary(preview):
    host_uri = "file:///Users/alice/private/data.xml"
    prefix = "a" * 70
    style = sheet(
        '<xsl:template match="/">'
        '<xsl:message><xsl:value-of select="/root"/></xsl:message>'
        "<xsl:text>exact-bytes</xsl:text>"
        "</xsl:template>"
    )
    err, result = preview(
        {"main.xsl": style, "in.xml": f"<root>{prefix}{host_uri}</root>"},
        document={"path": "in.xml"},
        limits=Limits(enforced=True, output_bytes=2048, message_bytes=75),
        recipe={"method": "text"},
    )
    assert not err, result
    assert candidate_bytes(result) == b"exact-bytes"
    (message,) = result["xslt"]["messages"]
    expected = (prefix + "[redacted]")[:75]
    assert message["text"] == expected
    assert len(message["text"]) == 75
    assert message["text"].startswith(prefix)
    assert message["text"].endswith("[reda")
    assert "file:" not in message["text"]
    assert "/Users" not in str(result)


def test_message_redaction_precedes_aggregate_budget(tmp_path):
    host_uri = "file:/Users/alice/private/data.xml"
    repeated = " ".join([host_uri] * 100)
    style = sheet(
        '<xsl:template name="start">'
        f"<xsl:message>first {repeated}</xsl:message>"
        f"<xsl:message>second {repeated}</xsl:message>"
        "<xsl:text>ok</xsl:text>"
        "</xsl:template>"
    )
    limits = Limits(
        enforced=True,
        output_bytes=8192,
        message_bytes=8192,
        result_bytes=4096,
    )

    async def scenario():
        async with connected(
            tmp_path,
            enabled_groups={"workspaces", "execution"},
            limits=limits,
        ) as (client, _services):
            workspace = await create_workspace(client)
            put = await client.call_tool(
                "pyxsd_put_files",
                {"workspace_id": workspace, "files": [{"path": "main.xsl", "text": style}]},
            )
            assert not put.is_error
            result = await client.call_tool(
                "pyxsd_preview_transform",
                {
                    "workspace_id": workspace,
                    "transform": {
                        "kind": "xslt",
                        "stylesheet": {"path": "main.xsl"},
                        "initial_template": "start",
                        "method": "text",
                    },
                },
            )
            payload = structured(result)
            assert not result.is_error, payload
            (spilled,) = payload["artifacts"]
            assert spilled["kind"] == "result"
            retained = bytearray()
            for offset in range(0, spilled["size"], 800):
                read = await client.call_tool(
                    "pyxsd_read_artifact",
                    {"artifact_id": spilled["id"], "offset": offset, "length": 800},
                )
                assert not read.is_error, structured(read)
                retained.extend(base64.b64decode(structured(read)["data"]["data"]))
            envelope = json.loads(retained)
            messages = envelope["data"]["xslt"]["messages"]
            assert len(messages) == 2
            assert all(message["text"].count("[redacted]") == 100 for message in messages)
            assert "file://" not in retained.decode("utf-8")
            assert "/Users/alice" not in retained.decode("utf-8")

    anyio.run(scenario)


def test_xslt_tool_spill_keeps_one_result_artifact(tmp_path):
    style = sheet(
        '<xsl:template name="start">'
        '<xsl:result-document href="first.txt" method="text">first</xsl:result-document>'
        '<xsl:result-document href="second.txt" method="text">second</xsl:result-document>'
        '<xsl:result-document href="third.txt" method="text">third</xsl:result-document>'
        '<xsl:result-document href="fourth.txt" method="text">fourth</xsl:result-document>'
        "<out/>"
        "</xsl:template>"
    )
    limits = Limits(enforced=True, output_bytes=8192, result_bytes=2048)

    async def scenario():
        async with connected(
            tmp_path,
            enabled_groups={"workspaces", "execution"},
            limits=limits,
        ) as (client, services):
            workspace = await create_workspace(client)
            put = await client.call_tool(
                "pyxsd_put_files",
                {"workspace_id": workspace, "files": [{"path": "main.xsl", "text": style}]},
            )
            assert not put.is_error
            err, data = await invoke(
                client,
                workspace,
                recipe={
                    "initial_template": "start",
                    "output_uri": "https://results.invalid/base.xml",
                },
            )
            assert not err, data
            assert "summary" in data
            entries, cursor = await services.outputs.list()
            assert cursor is None
            assert [entry.kind for entry in entries].count("result") == 1
            result = next(entry for entry in entries if entry.kind == "result")
            assert data["bytes"] == result.size

    anyio.run(scenario)


def test_reply_with_excessive_message_envelope_still_hits_ipc_limit(preview):
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:template name="start">'
                '<xsl:for-each select="1 to 1024"><xsl:message>message</xsl:message></xsl:for-each>'
                "<xsl:text>within the native output limit</xsl:text>"
                "</xsl:template>"
            )
        },
        limits=Limits(enforced=True, output_bytes=512, message_bytes=64),
        recipe={"initial_template": "start", "method": "text"},
    )
    assert err
    assert result["fault"]["code"] == "ipc_limit"


def test_configured_ipc_request_budget_includes_invocation_options(preview):
    err, result = preview(
        {"main.xsl": sheet(MATCH)},
        limits=Limits(enforced=True, request_bytes=4096),
        recipe={"parameters": {"large": "x" * 4096}},
    )
    assert err
    assert result["fault"]["code"] == "ipc_limit"


def test_capture_byte_budget_applies_when_loading_stylesheet(preview):
    err, result = preview(
        {"main.xsl": sheet(MATCH)},
        limits=Limits(enforced=True, schema_file_bytes=32),
    )
    assert err
    assert result["fault"]["code"] == "limit_exceeded"
    assert result["fault"]["details"] == {"code": "schema_limit"}


def test_malformed_source_returns_redacted_xml_fault(preview):
    err, result = preview(
        {"main.xsl": sheet(MATCH), "in.xml": "<sensitive>"},
        document={"path": "in.xml"},
    )
    assert err
    assert result["fault"]["code"] == "invalid_xml"
    assert "sensitive" not in str(result)


@pytest.mark.parametrize(
    "schema",
    [
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:include schemaLocation="secret.xsd"/></xs:schema>',
        "<not-closed>",
    ],
)
def test_source_schema_acquisition_fault_is_redacted(preview, schema):
    err, result = preview(
        {"main.xsl": sheet(MATCH), "in.xml": "<root/>", "schema.xsd": schema},
        document={"path": "in.xml"},
        source_schema={"source": {"path": "schema.xsd"}},
    )
    assert err
    assert result["fault"]["code"] in {"invalid_schema", "schema_incomplete"}
    assert "secret.xsd" not in str(result)


def test_source_xml_policy_rejects_dtd_before_execution(preview):
    err, result = preview(
        {"main.xsl": sheet(MATCH), "in.xml": "<!DOCTYPE sensitive><sensitive/>"},
        document={"path": "in.xml"},
    )
    assert err
    assert result["fault"]["code"] == "resource_denied"
    assert result["fault"]["details"] == {"code": "dangerous_xml"}


def test_invalid_invocation_does_not_return_authored_uri(preview):
    err, result = preview({"main.xsl": sheet(MATCH)}, recipe={"output_uri": "relative/sensitive"})
    assert err
    assert result["fault"]["code"] == "invalid_argument"
    assert "sensitive" not in str(result)


def test_malformed_uri_is_a_redacted_xslt_fault(preview):
    err, result = preview({"main.xsl": sheet(MATCH)}, recipe={"output_uri": "https://[sensitive"})
    assert err
    assert result["fault"]["code"] == "xslt_dynamic_error"
    assert "sensitive" not in str(result)


def test_omitted_output_uri_is_absent_in_the_invocation(preview):
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:template name="start">'
                '<xsl:value-of select="exists(current-output-uri())"/>'
                "</xsl:template>"
            )
        },
        recipe={"initial_template": "start", "method": "text"},
    )
    assert not err, result
    assert candidate_bytes(result) == b"false"


def test_stylesheet_cannot_expose_custom_error_code_or_description(preview):
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:template name="start">'
                "<xsl:sequence select=\"error(QName('urn:secret', 'payload'), 'sensitive')\"/>"
                "</xsl:template>"
            ),
        },
        recipe={"initial_template": "start"},
    )
    assert err
    assert result["fault"]["code"] == "xslt_dynamic_error"
    assert result["fault"]["details"] == {"phase": "dynamic"}
    assert "secret" not in str(result)
    assert "sensitive" not in str(result)


def test_malformed_stylesheet_fault_does_not_return_path(preview):
    err, result = preview({"main.xsl": "<sensitive>"})
    assert err
    assert result["fault"]["code"] == "xslt_static_error"
    assert "sensitive" not in str(result)


@pytest.mark.parametrize(
    "body,code,phase",
    [
        ('<xsl:template name="start"><xsl:bogus/></xsl:template>', "XTSE0010", "static"),
        (
            '<xsl:template name="start"><xsl:message terminate="yes">private-input</xsl:message></xsl:template>',
            "XTMM9000",
            "dynamic",
        ),
    ],
)
def test_static_and_dynamic_faults_preserve_native_code_without_input(preview, body, code, phase):
    err, result = preview({"main.xsl": sheet(body)}, recipe={"initial_template": "start"})
    assert err
    assert result["fault"]["code"] == f"xslt_{phase}_error"
    assert result["fault"]["details"] == {"phase": phase, "code": code}
    assert "main.xsl" not in str(result)
    assert "private-input" not in str(result)
    assert "Traceback" not in str(result)


def test_stylesheet_terminate_message_never_exposes_source_or_host_uri(preview):
    secret = "sensitive-input-marker"
    host_uri = "file:///Users/alice/private/data.xml"
    style = sheet(
        '<xsl:template match="/"><xsl:message terminate="yes">'
        '<xsl:value-of select="root"/>'
        f"<xsl:text>{host_uri}</xsl:text>"
        "</xsl:message></xsl:template>"
    )
    err, result = preview(
        {"main.xsl": style, "in.xml": f"<root>{secret}</root>"},
        document={"path": "in.xml"},
    )
    assert err
    assert result["fault"]["code"] == "xslt_dynamic_error"
    assert result["fault"]["details"] == {"phase": "dynamic", "code": "XTMM9000"}
    assert secret not in str(result)
    assert host_uri not in str(result)
    assert "Traceback" not in str(result)


def test_undeclared_absolute_host_resource_is_redacted(preview):
    host_uri = "file:///Users/alice/private/data.xml"
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:template name="start">'
                f"<xsl:sequence select=\"document('{host_uri}')\"/>"
                "</xsl:template>"
            )
        },
        recipe={"initial_template": "start"},
    )
    assert err
    assert result["fault"]["code"] == "resource_denied"
    assert host_uri not in str(result)
    assert "/Users/alice" not in str(result)


def test_xslt_transform_deadline_is_bounded(preview):
    style = sheet(
        '<xsl:template name="start">'
        '<xsl:for-each select="1 to 100000000"><xsl:if test=". = 0">'
        "<xsl:text>x</xsl:text>"
        "</xsl:if></xsl:for-each>"
        "</xsl:template>"
    )
    err, result = preview(
        {"main.xsl": style},
        limits=Limits(enforced=True, transform_seconds=1),
        recipe={"initial_template": "start", "method": "text"},
    )
    assert err
    assert result["fault"]["code"] == "deadline_exceeded"


def test_bare_atomic_target_is_a_shape_fault(preview):
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:template name="start"><xsl:sequence select="17"/></xsl:template>'
            ),
            "schema.xsd": XSD,
        },
        recipe={"initial_template": "start"},
        target_schema={"source": {"path": "schema.xsd"}},
    )

    assert err, result
    assert result["fault"]["code"] == "xslt_validation_error"
    assert result["fault"]["details"] == {"phase": "validation", "code": "result_shape"}


def test_typed_xslt_faults_publish_no_artifacts(tmp_path):
    cases = [
        (
            {"main.xsl": "<sensitive>"},
            {},
            None,
            "xslt_static_error",
        ),
        (
            {
                "main.xsl": sheet(
                    '<xsl:template name="start">'
                    "<xsl:sequence select=\"error(QName('urn:secret', 'payload'), 'sensitive')\"/>"
                    "</xsl:template>"
                )
            },
            {},
            None,
            "xslt_dynamic_error",
        ),
        (
            {
                "main.xsl": sheet(
                    '<xsl:template name="start">'
                    "<xsl:sequence select=\"document('secret.xml')\"/>"
                    "</xsl:template>"
                )
            },
            {},
            None,
            "resource_denied",
        ),
        (
            {
                "main.xsl": sheet(
                    '<xsl:template name="start">'
                    "<xsl:sequence select=\"map {'secret': 'sensitive'}\"/>"
                    "</xsl:template>"
                ),
                "schema.xsd": XSD,
            },
            {},
            {"source": {"path": "schema.xsd"}},
            "xslt_validation_error",
        ),
    ]

    async def scenario():
        async with connected(tmp_path, enabled_groups={"workspaces", "execution"}) as (
            client,
            services,
        ):
            for files, recipe, target_schema, code in cases:
                workspace = await create_workspace(client)
                put = await client.call_tool(
                    "pyxsd_put_files",
                    {
                        "workspace_id": workspace,
                        "files": [{"path": path, "text": text} for path, text in files.items()],
                    },
                )
                assert not put.is_error
                options = {"recipe": {"initial_template": "start", **recipe}}
                if target_schema is not None:
                    options["target_schema"] = target_schema
                err, data = await invoke(client, workspace, **options)
                assert err, data
                assert data["fault"]["code"] == code
                assert "sensitive" not in str(data)
                assert "secret" not in str(data)
                assert await services.outputs.list() == ([], None)

    anyio.run(scenario)


def candidate_bytes(result):
    return Path(result["candidate"]["path"]).read_bytes()


def artifact(result, key, name, media, kind):
    reference = result[key]
    path = Path(reference["path"])
    data = path.read_bytes()
    assert path.name == name
    assert reference["media_type"] == media
    assert reference["kind"] == kind
    assert reference["size"] == len(data)
    assert reference["digest"] == hashlib.sha256(data).hexdigest()
    return data


@pytest.mark.parametrize(
    "method,expected,well_formed,extension,media",
    [
        ("xml", b"<root>17</root>", True, "xml", "application/xml"),
        ("text", b"17", None, "txt", "text/plain"),
        ("json", b'"<root>17<\\/root>"', None, "json", "application/json"),
    ],
)
def test_xslt_candidate_bytes_with_and_without_target(
    preview, method, expected, well_formed, extension, media
):
    files = {
        "main.xsl": sheet(
            f'<xsl:output method="{method}" omit-xml-declaration="yes"/>'
            '<xsl:template name="start"><root>17</root></xsl:template>'
        ),
        "schema.xsd": XSD,
    }
    options = {"recipe": {"initial_template": "start"}}
    err, without_target = preview(files, **options)
    assert not err, without_target
    err, with_target = preview(files, **options, target_schema={"source": {"path": "schema.xsd"}})
    assert not err, with_target
    assert without_target.get("valid", "missing") is None
    assert with_target["valid"] is True
    for result in (without_target, with_target):
        assert result["well_formed"] is well_formed
        assert result.get("diff") is None and result.get("structural_diff") is None
        assert "checkpoints" not in result
        assert "principal" not in result
        assert result["xslt"]["initial_template"] == "start"
        assert result["xslt"]["serialization"]["method"] == method
        assert (
            artifact(result, "candidate", f"candidate.{extension}", media, "preview-candidate")
            == expected
        )
    assert without_target["candidate"]["digest"] == with_target["candidate"]["digest"]
    first, second = (
        json.loads(artifact(result, "report", "report.json", "application/json", "preview-report"))
        for result in (without_target, with_target)
    )
    assert first == {"source": None, "target": None}
    assert second["target"]["counts"]["error"] == 0


@pytest.mark.parametrize("format,schema,page_size", [("xsd", XSD, None), ("relax-ng", RNG, 1)])
def test_xslt_invalid_target_keeps_candidate_and_native_report(preview, format, schema, page_size):
    files = {
        "main.xsl": sheet(
            '<xsl:output omit-xml-declaration="yes"/><xsl:template match="/"><wrong/></xsl:template>'
        ),
        "in.xml": "<root>17</root>",
        "schema.xml": schema,
    }
    schema_ref = {"format": format, "source": {"path": "schema.xml"}}
    options = {
        "document": {"path": "in.xml"},
        "source_schema": schema_ref,
        "limits": None if page_size is None else Limits(enforced=True, page_items=page_size),
    }
    err, without_target = preview(files, **options)
    assert not err, without_target
    assert without_target.get("valid", "missing") is None
    err, result = preview(files, **options, target_schema=schema_ref)
    assert not err, result
    assert result["valid"] is False and result["well_formed"] is True
    expected = artifact(
        result, "candidate", "candidate.xml", "application/xml", "preview-candidate"
    )
    assert expected == b"<wrong/>"
    assert result["candidate"]["digest"] == without_target["candidate"]["digest"]
    assert result["report"]["id"] != without_target["report"]["id"]
    report = json.loads(
        artifact(result, "report", "report.json", "application/json", "preview-report")
    )
    assert report["source"]["counts"]["error"] == 0
    assert report["target"]["counts"]["error"] == 1
    assert report["target"]["issues"][0]["phase"] == "instance"
    assert ("diagnostics_complete" in report["target"]) is (format == "relax-ng")
    diff = artifact(result, "diff", "candidate.diff", "text/x-diff", "preview-diff")
    assert b"-<root>17</root>" in diff and b"+<wrong/>" in diff
    structural = json.loads(
        artifact(
            result, "structural_diff", "structural.json", "application/json", "preview-structural"
        )
    )
    assert structural["available"] is True
    assert structural["total"] == 2
    assert structural["truncated"] is (page_size is not None)
    changes = [(change["path"][0]["name"], change["kind"]) for change in structural["changes"]]
    assert changes == [("root", "removed"), ("wrong", "added")][:page_size]


def test_xslt_target_report_marks_incomplete_after_page_truncation(preview):
    xsd = (
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:element name="root"><xs:complexType><xs:sequence>'
        '<xs:element name="i" type="xs:int" maxOccurs="unbounded"/>'
        "</xs:sequence></xs:complexType></xs:element></xs:schema>"
    )
    rng = (
        '<element xmlns="http://relaxng.org/ns/structure/1.0" name="root">'
        '<oneOrMore><element name="i">'
        '<data type="integer" '
        'datatypeLibrary="http://www.w3.org/2001/XMLSchema-datatypes"/>'
        "</element></oneOrMore></element>"
    )
    style = sheet(
        '<xsl:output omit-xml-declaration="yes" indent="no"/>'
        '<xsl:template name="start"><root>'
        "<i>bad</i><i>worse</i><i>still-bad</i>"
        "</root></xsl:template>"
    )
    for format, schema, marked in (
        ("xsd", xsd, False),
        ("relax-ng", rng, True),
    ):
        err, result = preview(
            {"main.xsl": style, "schema.xml": schema},
            target_schema={"format": format, "source": {"path": "schema.xml"}},
            limits=Limits(enforced=True, page_items=1),
            recipe={"initial_template": "start"},
        )
        assert not err, result
        report = json.loads(
            artifact(result, "report", "report.json", "application/json", "preview-report")
        )
        target = report["target"]
        assert target["counts"]["error"] == 3
        assert len(target["issues"]) == 1
        assert target["suppressed_count"] >= 2
        assert ("diagnostics_complete" in target) is marked
        if marked:
            assert target["diagnostics_complete"] is False


def test_xslt_malformed_serialization_retains_exact_candidate_and_text_diff(preview):
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:output omit-xml-declaration="yes"/>'
                '<xsl:template match="/"><root><xsl:text disable-output-escaping="yes">'
                "&lt;broken&gt;</xsl:text></root></xsl:template>"
            ),
            "in.xml": "<root/>",
            "schema.xsd": XSD.replace('type="xs:int"', 'type="xs:string"'),
        },
        document={"path": "in.xml"},
        target_schema={"source": {"path": "schema.xsd"}},
    )
    assert not err, result
    assert result.get("well_formed") is False
    assert result["valid"] is True  # The raw tree has text, not an unclosed element.
    assert (
        artifact(result, "candidate", "candidate.xml", "application/xml", "preview-candidate")
        == b"<root><broken></root>"
    )
    report = json.loads(
        artifact(result, "report", "report.json", "application/json", "preview-report")
    )
    assert report["fault"]["code"] == "invalid_xml"
    assert report["target"]["counts"]["error"] == 0
    assert b"+<root><broken></root>" in artifact(
        result, "diff", "candidate.diff", "text/x-diff", "preview-diff"
    )
    assert (
        json.loads(
            artifact(
                result,
                "structural_diff",
                "structural.json",
                "application/json",
                "preview-structural",
            )
        )["available"]
        is False
    )


def test_xslt_non_xml_comparison_has_text_diff_only(preview):
    err, result = preview(
        {"main.xsl": sheet(MATCH), "in.xml": "<root>17</root>"},
        document={"path": "in.xml"},
        recipe={"method": "text"},
    )
    assert not err, result
    assert result["well_formed"] is None
    assert result["valid"] is None
    assert candidate_bytes(result) == b"17"
    diff = artifact(result, "diff", "candidate.diff", "text/x-diff", "preview-diff")
    assert b"-<root>17</root>" in diff and b"+17" in diff
    structural = json.loads(
        artifact(
            result, "structural_diff", "structural.json", "application/json", "preview-structural"
        )
    )
    assert structural == {"available": False, "reason": "Candidate serialization is not XML"}


def test_xslt_utf32_serialized_xml_remains_well_formed(preview):
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:output encoding="UTF-32" byte-order-mark="yes"/>'
                '<xsl:template name="start"><root>17</root></xsl:template>'
            )
        },
        recipe={"initial_template": "start"},
    )
    assert not err, result
    assert result["well_formed"] is True
    assert candidate_bytes(result) == b"\xff\xfe\x00\x00" + (
        '<?xml version="1.0" encoding="UTF-32"?><root>17</root>'
    ).encode("utf-32-le")


@pytest.mark.parametrize(
    "schema,code",
    [
        (
            '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
            '<xs:include schemaLocation="secret.xsd"/></xs:schema>',
            "schema_incomplete",
        ),
        ("<not-closed>", "invalid_schema"),
    ],
)
def test_xslt_target_acquisition_failure_is_a_redacted_fault(preview, schema, code):
    err, result = preview(
        {"main.xsl": sheet(MATCH), "in.xml": "<root/>", "schema.xsd": schema},
        document={"path": "in.xml"},
        target_schema={"source": {"path": "schema.xsd"}},
    )
    assert err
    assert result["fault"]["code"] == code
    assert result["fault"]["message"] == "XSLT target schema rejected"
    assert "secret.xsd" not in str(result) and "not-closed" not in str(result)


@pytest.mark.parametrize(
    "method,source,markup,schema,format,root,media",
    [
        ("xml", "<root>3</root>", "<root>17</root>", XSD, "xsd", "root", "application/xml"),
        (
            "xhtml",
            '<html xmlns="http://www.w3.org/1999/xhtml">before</html>',
            '<html xmlns="http://www.w3.org/1999/xhtml">after</html>',
            '<element xmlns="http://relaxng.org/ns/structure/1.0"'
            ' name="html" ns="http://www.w3.org/1999/xhtml"><text/></element>',
            "relax-ng",
            "html",
            "application/xhtml+xml",
        ),
    ],
)
def test_xslt_doctype_system_candidates_are_retained(
    preview, method, source, markup, schema, format, root, media
):
    files = {
        "main.xsl": sheet(
            f'<xsl:output method="{method}" omit-xml-declaration="yes" indent="no"'
            ' doctype-system="about:legacy-compat"/>'
            f'<xsl:template match="/">{markup}</xsl:template>'
        ),
        "in.xml": source,
        "schema.xml": schema,
    }
    err, result = preview(
        files,
        document={"path": "in.xml"},
        target_schema={"format": format, "source": {"path": "schema.xml"}},
    )
    assert not err, result
    assert result["well_formed"] is True and result["valid"] is True
    expected = f'<!DOCTYPE {root} SYSTEM "about:legacy-compat">{markup}'.encode()
    assert (
        artifact(result, "candidate", f"candidate.{method}", media, "preview-candidate") == expected
    )
    report = json.loads(
        artifact(result, "report", "report.json", "application/json", "preview-report")
    )
    assert "fault" not in report
    assert report["target"]["counts"]["error"] == 0
    assert b"+" + expected in artifact(
        result, "diff", "candidate.diff", "text/x-diff", "preview-diff"
    )
    diff = json.loads(Path(result["structural_diff"]["path"]).read_bytes())
    assert diff["available"] and [change["kind"] for change in diff["changes"]] == ["changed"]


@pytest.mark.parametrize(
    "input_budget",
    [{"xml_file_bytes": 1024}, {"xml_depth": 8}, {"xml_elements": 20}],
    ids=["bytes", "depth", "elements"],
)
def test_xslt_candidate_is_not_subject_to_input_xml_budgets(preview, input_budget):
    style = sheet(
        '<xsl:output omit-xml-declaration="yes"/>'
        '<xsl:template match="/"><root><xsl:for-each select="1 to 16">'
        '<xsl:call-template name="nest"><xsl:with-param name="n" select="12"/></xsl:call-template>'
        "</xsl:for-each></root></xsl:template>"
        '<xsl:template name="nest"><xsl:param name="n"/><child><xsl:choose>'
        '<xsl:when test="$n gt 1"><xsl:call-template name="nest">'
        '<xsl:with-param name="n" select="$n - 1"/></xsl:call-template></xsl:when>'
        "<xsl:otherwise><xsl:value-of select=\"string-join((1 to 100) ! 'a', '')\"/>"
        "</xsl:otherwise></xsl:choose></child></xsl:template>"
    )
    expected = b"<root>" + (b"<child>" * 12 + b"a" * 100 + b"</child>" * 12) * 16 + b"</root>"
    limits = Limits(enforced=True, output_bytes=128 * 1024, **input_budget)
    err, result = preview(
        {"main.xsl": style, "in.xml": "<root/>"},
        document={"path": "in.xml"},
        limits=limits,
    )
    assert not err, result
    assert result["well_formed"] is True and result["valid"] is None
    assert (
        artifact(result, "candidate", "candidate.xml", "application/xml", "preview-candidate")
        == expected
    )
    report = json.loads(
        artifact(result, "report", "report.json", "application/json", "preview-report")
    )
    assert report == {"source": None, "target": None}
    diff = artifact(result, "diff", "candidate.diff", "text/x-diff", "preview-diff")
    assert b"-<root/>" in diff and b"+" + expected in diff
    structural = json.loads(Path(result["structural_diff"]["path"]).read_bytes())
    assert structural["available"] and structural["total"] == 16 * 12


def test_xslt_cache_keys_and_artifacts_never_cross_workspaces(tmp_path):
    async def scenario():
        async with connected(tmp_path, enabled_groups={"workspaces", "execution"}) as (
            client,
            _services,
        ):
            recipe = {
                "kind": "xslt",
                "stylesheet": {"path": "main.xsl"},
                "resources": [{"path": "dep.xml"}],
                "initial_template": "start",
                "method": "text",
            }
            records = []
            for value in ("one", "two"):
                workspace = await create_workspace(client)
                saved = await client.call_tool(
                    "pyxsd_put_files",
                    {
                        "workspace_id": workspace,
                        "files": [
                            {
                                "path": "main.xsl",
                                "text": sheet(
                                    '<xsl:template name="start"><xsl:value-of '
                                    "select=\"document('dep.xml')/dep/text()\"/>"
                                    "</xsl:template>"
                                ),
                            },
                            {"path": "dep.xml", "text": f"<dep>{value}</dep>"},
                        ],
                    },
                )
                assert not saved.is_error, saved
                err, result = await invoke(client, workspace, recipe=recipe)
                assert not err, result
                records.append(result)
            assert [candidate_bytes(record) for record in records] == [b"one", b"two"]
            identifiers = [record["candidate"]["id"] for record in records]
            digests = [record["candidate"]["digest"] for record in records]
            assert len(set(identifiers)) == len(identifiers)
            assert len(set(digests)) == len(digests)
            for record in records:
                assert record["report"]["id"] not in identifiers

    anyio.run(scenario)


def test_capability_and_tool_registry_advertise_only_the_clean_xslt_route(tmp_path):
    from pyxsd.mcp.transforms import XsltTransformSpec

    async def scenario():
        async with connected(
            tmp_path, enabled_groups={"execution"}, execution_backend="trusted-local"
        ) as (client, _services):
            caps = structured(await client.call_tool("pyxsd_capabilities", {}))["data"]
            assert set(caps["xslt"]) == {
                "experimental",
                "profiles",
                "execution_role",
                "python_extensions",
            }
            assert caps["xslt"] == {
                "experimental": True,
                "profiles": ["xslt-1.0", "xslt-2.0", "xslt-3.0"],
                "execution_role": "clean",
                "python_extensions": False,
            }
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            xslt_tools = {
                name
                for name, tool in tools.items()
                if "xslt" in json.dumps(tool.input_schema, sort_keys=True).lower()
            }
            assert xslt_tools == {"pyxsd_preview_transform"}
            transform = tools["pyxsd_preview_transform"].input_schema["properties"]["transform"]
            assert set(transform["discriminator"]["mapping"]) == {
                "python",
                "pipeline",
                "xslt",
            }
            assert set(XsltTransformSpec.model_fields) == {
                "kind",
                "stylesheet",
                "resources",
                "parameters",
                "static_parameters",
                "initial_template",
                "initial_mode",
                "output_uri",
                "method",
                "encoding",
                "indent",
                "omit_xml_declaration",
            }

    anyio.run(scenario)


def test_xslt_is_not_reachable_through_trusted_python_execution(tmp_path, monkeypatch):
    from pydantic import ValidationError
    from pyxsd.mcp.errors import ToolError
    from pyxsd.mcp.transforms import TrustedTransformSpec
    from pyxsd.mcp.worker_protocol import (
        CaptureMessage,
        XsltPreviewOperation,
        decode_operation,
    )

    capture = CaptureMessage(root="/capture", files=())
    with pytest.raises(ValidationError):
        XsltPreviewOperation(
            request_id="request",
            role="execution",
            capture=capture,
            transform={"kind": "xslt", "stylesheet": {"path": "main.xsl"}},
        )
    with pytest.raises(ToolError) as fault:
        decode_operation(
            json.dumps(
                {
                    "request_id": "request",
                    "role": "clean",
                    "capture": capture.model_dump(mode="json"),
                    "kind": "xslt-execute",
                }
            ).encode()
            + b"\n",
            max_bytes=None,
            role="clean",
        )
    assert fault.value.fault.code == "ipc_protocol"
    from pydantic import TypeAdapter

    with pytest.raises(ValidationError):
        TypeAdapter(TrustedTransformSpec).validate_python(
            {"kind": "xslt", "stylesheet": {"path": "main.xsl"}}
        )

    async def scenario():
        async with connected(
            tmp_path,
            enabled_groups={"workspaces", "execution"},
            execution_backend="trusted-local",
        ) as (client, services):
            workspace = await create_workspace(client)
            saved = await client.call_tool(
                "pyxsd_put_files",
                {
                    "workspace_id": workspace,
                    "files": [
                        {
                            "path": "main.xsl",
                            "text": sheet('<xsl:template name="start"><out/></xsl:template>'),
                        }
                    ],
                },
            )
            assert not saved.is_error
            forbidden = mock.AsyncMock(
                side_effect=AssertionError("trusted Python execution was reached")
            )
            monkeypatch.setattr(services.previews.execution, "run", forbidden)
            err, result = await invoke(
                client,
                workspace,
                recipe={"initial_template": "start"},
            )
            assert not err, result
            forbidden.assert_not_called()

    anyio.run(scenario)


@pytest.mark.parametrize("declaration", ['"never expand"', 'SYSTEM "file:///no-preview-read"'])
def test_xslt_candidate_with_entities_is_retained_without_inspection(preview, declaration):
    candidate = f"<!DOCTYPE root [<!ENTITY entity {declaration}>]><root>&entity;</root>"
    escaped = candidate.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    err, result = preview(
        {
            "main.xsl": sheet(
                '<xsl:output omit-xml-declaration="yes"/>'
                '<xsl:template match="/"><xsl:text disable-output-escaping="yes">'
                f"{escaped}</xsl:text></xsl:template>"
            ),
            "in.xml": "<root/>",
        },
        document={"path": "in.xml"},
    )
    assert not err, result
    assert result["well_formed"] is None and result["valid"] is None
    assert candidate_bytes(result) == candidate.encode()
    diff = Path(result["diff"]["path"]).read_bytes()
    if "file:" in declaration:
        assert b"file:///no-preview-read" not in diff
        assert b"[redacted]" in diff
    else:
        assert b"+" + candidate.encode() in diff
    report = json.loads(Path(result["report"]["path"]).read_bytes())
    assert report == {"source": None, "target": None}
    structural = json.loads(Path(result["structural_diff"]["path"]).read_bytes())
    assert structural == {"available": False, "reason": "Candidate XML cannot be inspected safely"}
