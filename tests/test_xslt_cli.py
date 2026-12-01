"""Subprocess tests for the schema-less XSLT command."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import assert_xml_canonically_equal, fixture_dir
from pyxsd import __version__

_COMMAND = (sys.executable, "-m", "pyxsd")
_MATCH_TEMPLATE = '<xsl:template match="/"><xsl:value-of select="/doc"/></xsl:template>'


def _stylesheet(
    tmp_path: Path, body: str, *, output: str = 'method="text"', attrs: str = ""
) -> Path:
    path = tmp_path / "transform.xsl"
    path.write_text(
        '<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="3.0"'
        f"{attrs}><xsl:output {output}/>{body}</xsl:stylesheet>",
        encoding="utf-8",
    )
    return path


def _run(
    *args: str | Path, cwd: Path, input_bytes: bytes = b""
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [*_COMMAND, *args], cwd=cwd, input=input_bytes, capture_output=True, timeout=30
    )


def _assert_error(
    result: subprocess.CompletedProcess[bytes], status: int, diagnostic: bytes
) -> None:
    assert result.returncode == status, result.stderr
    assert result.stdout == b""
    assert diagnostic in result.stderr
    assert b"Traceback" not in result.stderr


def test_file_input_writes_only_principal_bytes_to_stdout(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:message>progress</xsl:message>'
        '<xsl:value-of select="/doc"/></xsl:template>',
        output='method="text" encoding="UTF-16BE" byte-order-mark="yes"',
    )
    source = tmp_path / "input.xml"
    source.write_text("<doc>caf\u00e9</doc>", encoding="utf-8")

    result = _run("xslt", stylesheet, source, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"\xfe\xff\x00c\x00a\x00f\x00\xe9"
    assert result.stderr == b"progress\n"


def test_stylesheet_warning_goes_to_stderr(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, '<xsl:mode warning-on-no-match="yes"/>')
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc>ready</doc>")

    result = _run("xslt", stylesheet, source, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"ready"
    assert b"no template rule matches" in result.stderr


def test_output_path_receives_principal_bytes_instead_of_stdout(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc>file result</doc>")
    output = tmp_path / "out.txt"

    result = _run("xslt", stylesheet, source, "-o", output, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == b""
    assert output.read_bytes() == b"file result"


def test_omitted_source_runs_initial_template_without_reading_stdin(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:global-context-item use="absent"/>'
        '<xsl:template name="xsl:initial-template" visibility="public">ready</xsl:template>',
    )
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as stdin, os.fdopen(write_fd, "wb"):
        # An open, empty pipe blocks any attempt to consume stdin.
        result = subprocess.run(
            [*_COMMAND, "xslt", stylesheet],
            stdin=stdin,
            cwd=tmp_path,
            capture_output=True,
            timeout=30,
        )

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"ready"
    assert result.stderr == b""


def test_explicit_dash_reads_piped_xml_bytes(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    document = '<?xml version="1.0" encoding="UTF-16"?><doc>piped</doc>'

    result = _run("xslt", stylesheet, "-", cwd=tmp_path, input_bytes=document.encode("utf-16"))

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"piped"
    assert result.stderr == b""


def test_explicit_dash_reads_xml_from_terminal(tmp_path: Path) -> None:
    pty = pytest.importorskip("pty")
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    master_fd, slave_fd = pty.openpty()
    with os.fdopen(master_fd, "rb"), os.fdopen(slave_fd, "rb") as stdin:
        assert stdin.isatty()
        # Submit one line of XML, then send Ctrl-D on the empty line.
        os.write(master_fd, b"<doc>typed</doc>\n\x04")
        result = subprocess.run(
            [*_COMMAND, "xslt", stylesheet, "-"],
            stdin=stdin,
            cwd=tmp_path,
            capture_output=True,
            timeout=30,
        )

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"typed"
    assert result.stderr == b""


def test_missing_stylesheet_argument_is_usage_error(tmp_path: Path) -> None:
    _assert_error(_run("xslt", cwd=tmp_path), 2, b"usage: pyxsd xslt")


def test_help_is_success(tmp_path: Path) -> None:
    result = _run("xslt", "--help", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert b"STYLESHEET [INPUT]" in result.stdout
    assert result.stderr == b""


@pytest.mark.parametrize("malformed", [False, True], ids=["missing", "malformed"])
def test_unloadable_stylesheet_is_operational_error(tmp_path: Path, malformed: bool) -> None:
    stylesheet = tmp_path / "broken.xsl"
    if malformed:
        stylesheet.write_bytes(b"<unclosed")

    _assert_error(_run("xslt", stylesheet, cwd=tmp_path), 3, b"broken.xsl")


def test_omitting_required_source_is_operational_error(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)

    _assert_error(_run("xslt", stylesheet, cwd=tmp_path), 3, b"XTDE0040")


@pytest.mark.parametrize("malformed", [False, True], ids=["missing", "malformed"])
def test_unreadable_source_is_operational_error(tmp_path: Path, malformed: bool) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "broken.xml"
    if malformed:
        source.write_bytes(b"<unclosed")

    _assert_error(_run("xslt", stylesheet, source, cwd=tmp_path), 3, b"broken.xml")


def test_unknown_xml_encoding_is_operational_error(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b'<?xml version="1.0" encoding="not-an-encoding"?><doc/>')

    _assert_error(_run("xslt", stylesheet, source, cwd=tmp_path), 3, b"not-an-encoding")


def test_dynamic_error_leaves_no_principal_output(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template name="xsl:initial-template" visibility="public">'
        '<xsl:sequence select="error()"/></xsl:template>',
    )
    output = tmp_path / "out.txt"
    output.write_bytes(b"previous")

    _assert_error(_run("xslt", stylesheet, "-o", output, cwd=tmp_path), 3, b"FOER0000")
    assert output.read_bytes() == b"previous"


def test_unwritable_output_is_operational_error(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc>ready</doc>")
    output = tmp_path / "missing" / "out.txt"

    _assert_error(_run("xslt", stylesheet, source, "-o", output, cwd=tmp_path), 3, b"out.txt")


def test_closed_stdout_pipe_is_operational_error(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc>ready</doc>")
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    with os.fdopen(write_fd, "wb") as stdout:
        result = subprocess.run(
            [*_COMMAND, "xslt", stylesheet, source],
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=subprocess.PIPE,
            timeout=30,
        )

    assert result.returncode == 3, result.stderr
    assert b"pyxsd xslt:" in result.stderr
    assert b"Traceback" not in result.stderr


def test_legacy_version_dispatch(tmp_path: Path) -> None:
    result = _run("--version", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"PyXSD {__version__}\n".encode("ascii")
    assert result.stderr == b""


def test_legacy_schema_dispatch_accepts_xslt_as_an_option_value(tmp_path: Path) -> None:
    fixture = fixture_dir("inventory")
    source = tmp_path / "xslt"
    source.write_bytes((fixture / "instance.xml").read_bytes())
    parsed = tmp_path / "parsed.xml"

    result = _run(
        "-i", "xslt", "--schema", fixture / "schema.xsd", "-k", "-p", parsed, cwd=tmp_path
    )

    assert result.returncode == 0, result.stderr
    assert b"Traceback" not in result.stderr
    assert_xml_canonically_equal(parsed, source)


def test_runtime_and_static_parameters_use_separate_channels(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:param name="build" static="yes" select="\'debug\'"/>'
        '<xsl:param name="mode" select="\'default\'"/>'
        '<xsl:template name="main" visibility="public">'
        "<xsl:value-of select=\"concat($build, ':', $mode)\"/></xsl:template>",
    )

    result = _run(
        "xslt",
        stylesheet,
        "--initial-template",
        "main",
        "--static-param",
        "build=release",
        "--param",
        "mode=full",
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"release:full"
    assert result.stderr == b""


def test_source_less_initial_template_ignores_stdin_bytes(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:param name="build" static="yes" select="\'debug\'"/>'
        '<xsl:param name="mode" select="\'default\'"/>'
        '<xsl:template name="main" visibility="public">'
        "<xsl:value-of select=\"concat($build, ':', $mode)\"/></xsl:template>",
    )
    payload = b"<<<not xml>>>"
    read_fd, write_fd = os.pipe()
    os.write(write_fd, payload)
    with os.fdopen(read_fd, "rb") as stdin:
        result = subprocess.run(
            [
                *_COMMAND,
                "xslt",
                stylesheet,
                "--initial-template",
                "main",
                "--static-param",
                "build=release",
                "--param",
                "mode=full",
            ],
            stdin=stdin,
            cwd=tmp_path,
            capture_output=True,
            timeout=30,
        )
        unread = os.read(read_fd, len(payload))
    os.close(write_fd)

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"release:full"
    assert result.stderr == b""
    assert unread == payload


def test_prefixed_parameter_names_resolve_against_the_stylesheet(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:param name="p:build" static="yes" select="\'debug\'"/>'
        '<xsl:param name="p:mode" select="\'default\'"/>'
        '<xsl:template name="main" visibility="public">'
        "<xsl:value-of select=\"concat($p:build, ':', $p:mode)\"/></xsl:template>",
        attrs=' xmlns:p="urn:test"',
    )

    result = _run(
        "xslt",
        stylesheet,
        "--initial-template",
        "main",
        "--static-param",
        "p:build=release",
        "--param",
        "p:mode=full",
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"release:full"
    assert result.stderr == b""


def test_parameter_values_are_strings_including_equals_and_empty(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:param name="left" select="\'x\'"/>'
        '<xsl:param name="right" select="\'x\'"/>'
        '<xsl:template match="/">'
        "<xsl:value-of select=\"concat($left, '|', $right)\"/></xsl:template>",
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    result = _run(
        "xslt",
        stylesheet,
        source,
        "--param",
        "left=a=b",
        "--param",
        "right=",
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"a=b|"
    assert result.stderr == b""


@pytest.mark.parametrize("name", ["Q{urn:test}mode", "{urn:test}mode"])
def test_eqname_parameter_names_do_not_need_the_stylesheet_prefixes(
    tmp_path: Path, name: str
) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:param name="p:mode" select="\'default\'"/>'
        '<xsl:template match="/"><xsl:value-of select="$p:mode"/></xsl:template>',
        attrs=' xmlns:p="urn:test"',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    result = _run("xslt", stylesheet, source, "--param", f"{name}=full", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"full"
    assert result.stderr == b""


@pytest.mark.parametrize(
    ("option", "value"),
    [
        ("--param", "no-equals"),
        ("--param", "=value"),
        ("--static-param", "p:name"),
        ("--param", "p::name=value"),
        ("--param", "a b=value"),
        ("--param", "Q{urn:test=value"),
    ],
)
def test_malformed_parameter_names_are_usage_errors(
    tmp_path: Path, option: str, value: str
) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)

    _assert_error(_run("xslt", stylesheet, option, value, cwd=tmp_path), 2, b"parameter")


def test_unbound_parameter_prefix_is_usage_error(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)

    _assert_error(
        _run("xslt", stylesheet, "--param", "p:name=value", cwd=tmp_path),
        2,
        b"unbound prefix",
    )


@pytest.mark.parametrize(
    ("options", "attrs"),
    [
        (("--param", "x=1", "--param", "x=2"), ""),
        (
            ("--param", "p:name=1", "--param", "Q{urn:test}name=2"),
            ' xmlns:p="urn:test"',
        ),
        (("--param", "x=1", "--static-param", "x=2"), ""),
    ],
)
def test_duplicate_expanded_parameter_names_are_usage_errors(
    tmp_path: Path, options: tuple[str, ...], attrs: str
) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE, attrs=attrs)

    _assert_error(_run("xslt", stylesheet, *options, cwd=tmp_path), 2, b"duplicate parameter")


def test_parameter_errors_precede_stylesheet_compilation(tmp_path: Path) -> None:
    stylesheet = tmp_path / "broken.xsl"
    stylesheet.write_bytes(b"<unclosed")

    _assert_error(
        _run("xslt", stylesheet, "--param", "x=1", "--param", "x=2", cwd=tmp_path),
        2,
        b"duplicate parameter",
    )


def test_initial_mode_selects_mode_with_input(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/" mode="main">MODE</xsl:template>',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc>input</doc>")

    result = _run("xslt", stylesheet, source, "--initial-mode", "main", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"MODE"
    assert result.stderr == b""


def test_initial_invocation_conflicts_are_usage_errors(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    _assert_error(
        _run(
            "xslt",
            stylesheet,
            source,
            "--initial-template",
            "main",
            "--initial-mode",
            "main",
            cwd=tmp_path,
        ),
        2,
        b"mutually exclusive",
    )
    _assert_error(
        _run("xslt", stylesheet, "--initial-mode", "main", cwd=tmp_path),
        2,
        b"requires INPUT",
    )


def test_output_uri_enables_relative_result_documents(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/">'
        '<xsl:result-document href="x.xml"><out/></xsl:result-document>'
        "</xsl:template>",
        output='method="xml"',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    missing_base = _run("xslt", stylesheet, source, cwd=tmp_path)
    assert missing_base.returncode == 3
    assert missing_base.stdout == b""
    assert b"XTDE1480" in missing_base.stderr
    assert b"Traceback" not in missing_base.stderr

    result = _run(
        "xslt",
        stylesheet,
        source,
        "--output-uri",
        "https://example.test/out/",
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert result.stderr == b""


def test_relative_output_uri_is_usage_error(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    _assert_error(
        _run("xslt", stylesheet, source, "--output-uri", "relative/out.xml", cwd=tmp_path),
        2,
        b"absolute",
    )


@pytest.mark.parametrize("from_stdin", [False, True], ids=["file", "stdin"])
def test_base_uri_sets_the_source_document_base(tmp_path: Path, from_stdin: bool) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:value-of select="base-uri(/)"/></xsl:template>',
    )
    base = "https://example.test/base/"
    if from_stdin:
        result = _run(
            "xslt",
            stylesheet,
            "-",
            "--base-uri",
            base,
            cwd=tmp_path,
            input_bytes=b"<doc/>",
        )
    else:
        source = tmp_path / "input.xml"
        source.write_bytes(b"<doc/>")
        result = _run("xslt", stylesheet, source, "--base-uri", base, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == base.encode("ascii")
    assert result.stderr == b""


def test_base_uri_requires_input(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)

    _assert_error(
        _run("xslt", stylesheet, "--base-uri", "urn:base", cwd=tmp_path),
        2,
        b"requires INPUT",
    )


def test_empty_base_uri_is_usage_error(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    _assert_error(
        _run("xslt", stylesheet, source, "--base-uri", "", cwd=tmp_path),
        2,
        b"must not be empty",
    )


@pytest.mark.parametrize(
    ("method", "output", "body", "expected"),
    [
        (
            "xml",
            'method="xml"',
            '<xsl:template match="/"><out><a>1</a></out></xsl:template>',
            b'<?xml version="1.0" encoding="UTF-8"?><out><a>1</a></out>',
        ),
        (
            "xhtml",
            'method="xml"',
            '<xsl:template match="/"><out><a>1</a></out></xsl:template>',
            b'<?xml version="1.0" encoding="UTF-8"?><out><a>1</a></out>',
        ),
        (
            "html",
            'method="xml"',
            '<xsl:template match="/"><out><a>1</a></out></xsl:template>',
            b"<out><a>1</a></out>",
        ),
        (
            "text",
            'method="xml"',
            '<xsl:template match="/"><out><a>1</a></out></xsl:template>',
            b"1",
        ),
        (
            "json",
            'method="json"',
            '<xsl:template match="/"><xsl:sequence select="map{\'a\': 1}"/></xsl:template>',
            b'{"a":1}',
        ),
        (
            "adaptive",
            'method="json"',
            '<xsl:template match="/"><xsl:sequence select="map{\'a\': 1}"/></xsl:template>',
            b'map{"a":1}',
        ),
    ],
)
def test_serialization_method_override(
    tmp_path: Path, method: str, output: str, body: str, expected: bytes
) -> None:
    stylesheet = _stylesheet(tmp_path, body, output=output)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    result = _run("xslt", stylesheet, source, "--method", method, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == expected
    assert result.stderr == b""


def test_encoding_override(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><out>caf\u00e9</out></xsl:template>',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    result = _run("xslt", stylesheet, source, "--encoding", "UTF-16BE", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "caf\u00e9".encode("utf-16-be")
    assert result.stderr == b""


def test_indent_and_xml_declaration_overrides(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><root><a/><b/></root></xsl:template>',
        output='method="xml"',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    indented = _run(
        "xslt",
        stylesheet,
        source,
        "--indent",
        "yes",
        "--omit-xml-declaration",
        "yes",
        cwd=tmp_path,
    )
    compact = _run(
        "xslt",
        stylesheet,
        source,
        "--indent",
        "no",
        "--omit-xml-declaration",
        "no",
        cwd=tmp_path,
    )

    assert indented.returncode == 0, indented.stderr
    assert indented.stdout == b"<root>\n  <a/>\n  <b/>\n</root>"
    assert indented.stderr == b""
    assert compact.returncode == 0, compact.stderr
    assert compact.stdout == (b'<?xml version="1.0" encoding="UTF-8"?><root><a/><b/></root>')
    assert compact.stderr == b""


def test_serialization_override_writes_to_output_path(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><out><a>1</a></out></xsl:template>',
        output='method="xml"',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")
    output = tmp_path / "out.txt"

    result = _run(
        "xslt",
        stylesheet,
        source,
        "--method",
        "text",
        "-o",
        output,
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == b""
    assert output.read_bytes() == b"1"


def test_unknown_encoding_is_usage_error(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    _assert_error(
        _run("xslt", stylesheet, source, "--encoding", "not-an-encoding", cwd=tmp_path),
        2,
        b"encoding",
    )


@pytest.mark.parametrize(
    "options",
    [
        ("--method", "yaml"),
        ("--indent", "maybe"),
        ("--omit-xml-declaration", "maybe"),
    ],
)
def test_invalid_serialization_choices_are_usage_errors(
    tmp_path: Path, options: tuple[str, str]
) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    _assert_error(
        _run("xslt", stylesheet, source, *options, cwd=tmp_path),
        2,
        b"invalid choice",
    )


def test_messages_before_terminating_message_reach_stderr(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:message>before failure</xsl:message>'
        '<xsl:message terminate="yes">stopping</xsl:message></xsl:template>',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    result = _run("xslt", stylesheet, source, cwd=tmp_path)

    assert result.returncode == 3
    assert result.stdout == b""
    assert b"before failure\n" in result.stderr
    assert b"stopping\n" in result.stderr
    assert b"XTMM9000" in result.stderr
    assert b"Traceback" not in result.stderr


def test_messages_before_dynamic_error_reach_stderr(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:message>before failure</xsl:message>'
        '<xsl:sequence select="error()"/></xsl:template>',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    result = _run("xslt", stylesheet, source, cwd=tmp_path)

    assert result.returncode == 3
    assert result.stdout == b""
    assert b"before failure\n" in result.stderr
    assert b"FOER0000" in result.stderr
    assert b"Traceback" not in result.stderr


def test_warning_before_dynamic_error_reaches_stderr(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:mode warning-on-no-match="yes"/>'
        '<xsl:template match="/"><xsl:apply-templates select="/doc/item"/>'
        '<xsl:sequence select="error()"/></xsl:template>',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc><item/></doc>")

    result = _run("xslt", stylesheet, source, cwd=tmp_path)

    assert result.returncode == 3
    assert result.stdout == b""
    assert b"no template rule matches" in result.stderr
    assert b"FOER0000" in result.stderr
    assert b"Traceback" not in result.stderr
