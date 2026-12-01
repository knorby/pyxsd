"""Exercise captured XSLT previews through the execution tool and clean worker."""

import base64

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
    principal = result["principal"]
    assert principal["text"] == "static-runtime-\u00e9"
    assert base64.b64decode(principal["data"]) == b"\xff\xfe" + principal["text"].encode(
        "utf-16-le"
    )
    assert principal["serialization"]["method"] == "text"
    assert principal["serialization"]["encoding"] == "UTF-16"
    assert result["messages"] == [{"text": "ran", "terminate": False}]


@pytest.mark.parametrize("format", [None, "xsd", "relax-ng"])
def test_source_transform_and_native_validation(preview, format):
    files = {"main.xsl": sheet(MATCH), "in.xml": "<root>17</root>"}
    options = {"document": {"path": "in.xml"}}
    if format is not None:
        files["schema.xml"] = XSD if format == "xsd" else RNG
        options["source_schema"] = {"format": format, "source": {"path": "schema.xml"}}
    err, result = preview(files, **options)
    assert not err, result
    assert "<out>17</out>" in result["principal"]["text"]
    assert result["principal"]["serialization"]["method"] == "xml"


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
    assert result["principal"]["text"] == "captured"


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


def test_worker_reply_keeps_native_secondary_serialization(preview):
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
    assert result["principal"]["serialization"]["method"] == "html"
    secondary = result["secondary"]["https://results.invalid/sub.txt"]
    assert secondary["serialization"]["method"] == "text"
    assert secondary["text"] == "secondary"
    assert base64.b64decode(secondary["data"]) == b"secondary"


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
    assert result["principal"]["serialization"]["method"] == "json"
    assert result["principal"]["text"] == '{"key":"value"}'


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
    assert result["principal"]["text"] == "plain\ntext"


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
        assert base64.b64decode(result["principal"]["data"]) == b'"' * count
        assert result["principal"]["text"] == '"' * count
        secondary = result["secondary"]["https://results.invalid/part.txt"]
        assert base64.b64decode(secondary["data"]) == b"s"
        assert secondary["text"] == "s"
        assert result["messages"] == [{"text": "message alongside the results", "terminate": False}]
    else:
        assert err
        assert result["fault"]["code"] == "limit_exceeded"
        assert result["fault"]["details"] == {"phase": "dynamic", "code": "PYXSD-XSLT-001"}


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
    assert result["principal"]["text"] == "false"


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
