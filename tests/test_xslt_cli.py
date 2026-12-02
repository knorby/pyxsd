"""Entry-point and terminal tests for the schema-less XSLT command."""

import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO, StringIO, TextIOWrapper
from pathlib import Path
from tempfile import TemporaryFile
from types import SimpleNamespace
from typing import Any
from unittest import mock
from xml.sax.saxutils import quoteattr

import pytest
from tests.xslt.scheduler_support import NON_TAIL

import pyxsd.xslt.cli as xslt_cli
from conftest import assert_xml_canonically_equal, fixture_dir
from pyxsd import __version__
from pyxsd.__main__ import main as command_main
from pyxsd.remote import HttpClientTransport, RemoteLimits, RemoteResponse
from pyxsd.resource_policy import ResourcePolicyError
from pyxsd.xslt.cli import _check_collisions, _path_key, _SourceInput
from pyxsd.xslt.cli import main as xslt_main
from pyxsd.xslt.runtime.frames import ExecutionBudget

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
    """Invoke the command in process while preserving raw bytes on stdout."""
    argv = [os.fspath(arg) for arg in args]
    with (
        pytest.MonkeyPatch.context() as patch,
        TemporaryFile(mode="w+b") as output,
        TextIOWrapper(output, encoding="utf-8") as stdout,
    ):
        stderr = StringIO()
        patch.chdir(cwd)
        patch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO(input_bytes)))
        patch.setattr(sys, "stdout", stdout)
        patch.setattr(sys, "stderr", stderr)
        try:
            status = command_main(argv)
        except SystemExit as error:
            assert isinstance(error.code, int)
            status = error.code
        stdout.flush()
        output.seek(0)
        return subprocess.CompletedProcess(
            argv, status or 0, output.read(), stderr.getvalue().encode("utf-8")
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


def test_import_schema_loads_a_declared_local_schema(tmp_path: Path) -> None:
    (tmp_path / "types.xsd").write_text(
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" targetNamespace="urn:types">'
        '<xs:simpleType name="Amount"><xs:restriction base="xs:decimal"/></xs:simpleType>'
        "</xs:schema>",
        encoding="utf-8",
    )
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:import-schema namespace="urn:types" schema-location="types.xsd"/>'
        '<xsl:template name="start"><xsl:sequence select="t:Amount(\'3.25\')"/></xsl:template>',
        attrs=' xmlns:t="urn:types"',
    )

    result = _run("xslt", stylesheet, "--initial-template", "start", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"3.25"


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


def test_omitted_source_runs_initial_template_without_reading_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:global-context-item use="absent"/>'
        '<xsl:template name="xsl:initial-template" visibility="public">ready</xsl:template>',
    )
    monkeypatch.setattr(sys, "stdin", None)

    assert xslt_main([str(stylesheet)]) == 0
    assert capfdbinary.readouterr() == (b"ready", b"")


def test_explicit_dash_reads_stdin_xml_bytes(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    document = '<?xml version="1.0" encoding="UTF-16"?><doc>piped</doc>'

    result = _run("xslt", stylesheet, "-", cwd=tmp_path, input_bytes=document.encode("utf-16"))

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"piped"
    assert result.stderr == b""


@pytest.mark.parametrize("base", [(), ("--base-uri", "urn:source")])
def test_explicit_dash_reads_xml_from_terminal(tmp_path: Path, base: tuple[str, ...]) -> None:
    pty = pytest.importorskip("pty")
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    master_fd, slave_fd = pty.openpty()
    with os.fdopen(master_fd, "rb"), os.fdopen(slave_fd, "rb") as stdin:
        assert stdin.isatty()
        # Submit one line of XML, then send Ctrl-D on the empty line.
        os.write(master_fd, b"<doc>typed</doc>\n\x04")
        result = subprocess.run(
            [*_COMMAND, "xslt", stylesheet, "-", *base],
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

    _assert_error(
        _run("xslt", stylesheet, "--overwrite", "-o", output, cwd=tmp_path), 3, b"FOER0000"
    )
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


def test_source_less_initial_template_ignores_stdin_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:param name="build" static="yes" select="\'debug\'"/>'
        '<xsl:param name="mode" select="\'default\'"/>'
        '<xsl:template name="main" visibility="public">'
        "<xsl:value-of select=\"concat($build, ':', $mode)\"/></xsl:template>",
    )
    stdin = BytesIO(b"<<<not xml>>>")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=stdin))

    assert (
        xslt_main(
            [
                str(stylesheet),
                "--initial-template",
                "main",
                "--static-param",
                "build=release",
                "--param",
                "mode=full",
            ]
        )
        == 0
    )
    assert capfdbinary.readouterr() == (b"release:full", b"")
    assert stdin.tell() == 0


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
        output='method="xml" omit-xml-declaration="yes"',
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
    assert result.stdout == b""
    assert (
        result.stderr == b"pyxsd xslt: secondary result retained: https://example.test/out/x.xml\n"
    )
    assert not (tmp_path / "x.xml").exists()


def test_relative_output_uri_is_usage_error(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    _assert_error(
        _run("xslt", stylesheet, source, "--output-uri", "relative/out.xml", cwd=tmp_path),
        2,
        b"absolute",
    )


def test_malformed_output_uri_is_usage_error(tmp_path: Path) -> None:
    result = _run("xslt", "missing.xsl", "--output-uri", "https://[broken", cwd=tmp_path)

    _assert_error(result, 2, b"--output-uri must be an absolute URI")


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


def _result_stylesheet(tmp_path: Path, *hrefs: str, principal: str = "principal") -> Path:
    instructions = "".join(
        f"<xsl:result-document href={quoteattr(href)}>secondary</xsl:result-document>"
        for href in hrefs
    )
    return _stylesheet(
        tmp_path,
        f'<xsl:template name="xsl:initial-template">{instructions}{principal}</xsl:template>',
    )


def test_result_dir_writes_nested_secondary_and_keeps_stdout_principal(tmp_path: Path) -> None:
    sheet = _result_stylesheet(tmp_path, "nested/report%20one.txt", "https://example.test/two.txt")
    dest = tmp_path / "results"

    result = _run("xslt", sheet, "--result-dir", dest, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"principal"
    assert result.stderr == b""
    assert (dest / "nested" / "report one.txt").read_bytes() == b"secondary"
    assert (dest / "two.txt").read_bytes() == b"secondary"


def test_explicit_file_output_base_is_an_identity_not_a_destination(tmp_path: Path) -> None:
    sheet = _result_stylesheet(tmp_path, "one.txt")
    uri = (tmp_path / "elsewhere" / "main.txt").as_uri()
    dest = tmp_path / "results"
    result = _run("xslt", sheet, "--output-uri", uri, "--result-dir", dest, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert (dest / "one.txt").read_bytes() == b"secondary"
    assert not (tmp_path / "elsewhere").exists()


def test_opaque_output_base_does_not_make_a_nonhierarchical_uri_writable(tmp_path: Path) -> None:
    sheet = _stylesheet(
        tmp_path,
        '<xsl:template name="xsl:initial-template"><xsl:message>executed</xsl:message>'
        '<xsl:result-document href="one.txt">secondary</xsl:result-document></xsl:template>',
    )
    result = _run(
        "xslt", sheet, "--output-uri", "http:foo/bar", "--result-dir", "results", cwd=tmp_path
    )

    _assert_error(result, 3, b"unsafe secondary result")
    assert b"executed" not in result.stderr
    assert list(tmp_path.iterdir()) == [sheet]


def test_opaque_output_uri_is_retained_without_result_mapping(tmp_path: Path) -> None:
    sheet = _result_stylesheet(
        tmp_path, "urn:output:secondary", principal='<xsl:value-of select="current-output-uri()"/>'
    )
    result = _run("xslt", sheet, "--output-uri", "urn:output:principal", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"urn:output:principal"
    assert result.stderr.endswith(b"secondary result retained: urn:output:secondary\n")
    assert list(tmp_path.iterdir()) == [sheet]


def test_secondary_mapper_refuses_an_unmappable_resolved_identity() -> None:
    with pytest.raises(ResourcePolicyError, match=r"unsafe secondary result.*urn:output:secondary"):
        xslt_cli._relative_destination("urn:output:secondary", "https://example.test/output.xml")


def test_unparseable_retained_result_uri_is_operational(tmp_path: Path) -> None:
    sheet = _result_stylesheet(tmp_path, "https://[broken")
    result = _run("xslt", sheet, cwd=tmp_path)

    _assert_error(result, 3, b"invalid xsl:result-document URI")
    assert list(tmp_path.iterdir()) == [sheet]


@pytest.mark.parametrize(
    "href",
    [
        "../escape.txt",
        "child/../escape.txt",
        "%2e%2e/escape.txt",
        "./one.txt",
        "a%2fb",
        "a%5cb",
        "a%00b",
        "%252e%252e/escape.txt",
        "x%25name",
        "/escape.txt",
        "//example.test/escape.txt",
        "file:///escape.txt",
        "C:/escape.txt",
        "",
        "folder/",
        "folder//name.txt",
        "folder/%20",
        "name.",
        "CON.txt",
        "name?query",
        "name#",
        "bad%xy",
        "%FF",
        "https://example.test",
        "https://[broken",
        "https://example.test/%2e%2e/escape.txt",
        "xx%09.txt",
    ],
)
def test_unsafe_secondary_reference_leaves_no_partial_or_outside_output(
    tmp_path: Path, href: str
) -> None:
    sheet = _result_stylesheet(tmp_path, "allowed.txt", href)
    dest = tmp_path / "results"
    output = tmp_path / "principal.txt"
    result = _run("xslt", sheet, "--result-dir", dest, "-o", output, cwd=tmp_path)

    _assert_error(result, 3, b"unsafe secondary result")
    assert list(tmp_path.iterdir()) == [sheet]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("one.txt", "ONE.txt"),
        ("https://one.test/same.txt", "https://two.test/same.txt"),
        ("one.txt", "one.txt/child"),
        ("one.txt/child", "one.txt"),
        ("Folder/one.txt", "folder/two.txt"),
    ],
)
def test_secondary_path_collisions_leave_no_outputs(
    tmp_path: Path, first: str, second: str
) -> None:
    sheet = _result_stylesheet(tmp_path, first, second)
    result = _run("xslt", sheet, "--result-dir", "results", cwd=tmp_path)

    _assert_error(result, 3, b"output destination collision")
    assert list(tmp_path.iterdir()) == [sheet]


@pytest.mark.parametrize(
    ("first", "second"),
    [("report.txt", "REPORT.txt"), ("caf\u00e9.txt", "cafe\u0301.txt")],
)
def test_destination_collision_keys_do_not_depend_on_filesystem_encoding(
    first: str, second: str
) -> None:
    first_path, second_path = Path(first), Path(second)
    assert _path_key(first_path) == _path_key(second_path)
    with pytest.raises(ResourcePolicyError, match="output destination collision"):
        _check_collisions([first_path, second_path])


def test_unencodable_secondary_is_refused_before_filesystem_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sheet = _result_stylesheet(tmp_path, "allowed.txt", "caf%C3%A9.txt")
    real_fsencode = os.fsencode
    real_lstat = Path.lstat

    def ascii_fsencode(path: str | os.PathLike[str]) -> bytes:
        text = os.fspath(path)
        if text == "caf\u00e9.txt":
            return text.encode("ascii")
        return real_fsencode(path)

    def guard_lstat(path: Path) -> os.stat_result:
        assert path.name != "caf\u00e9.txt", "unencodable path reached lstat"
        return real_lstat(path)

    monkeypatch.setattr(os, "fsencode", ascii_fsencode)
    monkeypatch.setattr(Path, "lstat", guard_lstat)
    result = _run("xslt", sheet, "--result-dir", "results", "-o", "out.txt", cwd=tmp_path)

    _assert_error(result, 3, b"unsafe secondary result")
    assert b"caf%C3%A9.txt" in result.stderr
    assert b"codec" not in result.stderr
    assert list(tmp_path.iterdir()) == [sheet]


def test_collision_with_empty_principal_still_refuses_the_output_set(tmp_path: Path) -> None:
    sheet = _result_stylesheet(tmp_path, "same.txt", principal="")
    result = _run("xslt", sheet, "--result-dir", ".", "-o", "SAME.txt", cwd=tmp_path)

    _assert_error(result, 3, b"output destination collision")
    assert list(tmp_path.iterdir()) == [sheet]


@pytest.mark.parametrize("existing", ["principal.txt", "second.txt"])
def test_overwrite_is_opt_in_for_complete_output_set(tmp_path: Path, existing: str) -> None:
    sheet = _result_stylesheet(tmp_path, "first.txt", "second.txt")
    prior = tmp_path / existing
    prior.write_bytes(b"previous")
    args = ("xslt", sheet, "--result-dir", ".", "-o", "principal.txt")

    refused = _run(*args, cwd=tmp_path)
    _assert_error(refused, 3, b"--overwrite")
    assert prior.read_bytes() == b"previous"
    assert set(tmp_path.iterdir()) == {sheet, prior}

    written = _run(*args, "--overwrite", cwd=tmp_path)
    assert written.returncode == 0, written.stderr
    assert written.stdout == written.stderr == b""
    assert (tmp_path / "principal.txt").read_bytes() == b"principal"
    assert (tmp_path / "first.txt").read_bytes() == b"secondary"
    assert (tmp_path / "second.txt").read_bytes() == b"secondary"


@pytest.mark.parametrize("link", ["results", "results/nested", "results/nested/value.txt"])
def test_secondary_symlinks_cannot_write_outside_even_with_overwrite(
    tmp_path: Path, link: str
) -> None:
    sheet = _result_stylesheet(tmp_path, "first.txt", "nested/value.txt")
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "value.txt"
    sentinel.write_bytes(b"previous")
    symlink = tmp_path / link
    symlink.parent.mkdir(parents=True, exist_ok=True)
    symlink.symlink_to(sentinel if symlink.suffix else outside)

    result = _run("xslt", sheet, "--result-dir", "results", "--overwrite", cwd=tmp_path)

    _assert_error(result, 3, b"symlink")
    assert list(outside.iterdir()) == [sentinel]
    assert sentinel.read_bytes() == b"previous"
    assert not (tmp_path / "results" / "first.txt").exists()


def test_principal_destination_does_not_enable_secondary_writes(tmp_path: Path) -> None:
    secondary = tmp_path / "unwritten.txt"
    sheet = _result_stylesheet(tmp_path, secondary.as_uri())
    result = _run("xslt", sheet, "-o", "principal.txt", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == b""
    assert secondary.as_uri().encode("ascii") in result.stderr
    assert (tmp_path / "principal.txt").read_bytes() == b"principal"
    assert not secondary.exists()


_LIMITS = (
    ("--max-frames", "max_frames"),
    ("--max-steps", "max_steps"),
    ("--max-documents", "max_documents"),
    ("--max-output-nodes", "max_output_nodes"),
    ("--max-output-bytes", "max_output_bytes"),
    ("--max-resource-bytes", "max_resource_bytes"),
    ("--max-annotations", "max_annotations"),
    ("--wall-time", "wall time"),
)


@pytest.mark.parametrize(("option", "_diagnostic"), _LIMITS)
@pytest.mark.parametrize("value", ["0", "-1", "invalid"])
def test_invalid_limits_are_usage_errors_before_stylesheet_read(
    tmp_path: Path, option: str, _diagnostic: str, value: str
) -> None:
    result = _run("xslt", "missing.xsl", f"{option}={value}", cwd=tmp_path)

    _assert_error(result, 2, f"argument {option}:".encode("ascii"))


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_wall_time_requires_finite_seconds(tmp_path: Path, value: str) -> None:
    _assert_error(
        _run("xslt", "missing.xsl", f"--wall-time={value}", cwd=tmp_path),
        2,
        b"argument --wall-time:",
    )


def test_wall_time_outside_platform_range_is_usage_error(tmp_path: Path) -> None:
    result = _run("xslt", "missing.xsl", "--wall-time", "1e300", cwd=tmp_path)

    _assert_error(result, 2, b"platform timer range")


def test_wall_time_without_interval_timers_fails_closed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delattr(signal, "setitimer")
    assert xslt_main(["missing.xsl", "--wall-time", "1"]) == 3
    assert "requires a platform with interval timers" in capsys.readouterr().err


def test_wall_time_requires_the_main_thread(capsys: pytest.CaptureFixture[str]) -> None:
    with ThreadPoolExecutor(max_workers=1) as workers:
        assert workers.submit(xslt_main, ["missing.xsl", "--wall-time", "1"]).result() == 3
    assert "requires the main thread" in capsys.readouterr().err


def test_wall_time_success_restores_the_previous_timer_and_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = (0.25, 0.5)
    calls: list[tuple[Any, ...]] = []

    def record_timer(timer: int, *settings: float) -> tuple[float, float]:
        calls.append((timer, *settings))
        return previous_timer

    monkeypatch.setattr(signal, "setitimer", record_timer)
    sheet = _stylesheet(
        tmp_path, '<xsl:template name="xsl:initial-template">completed</xsl:template>'
    )

    result = _run("xslt", sheet, "--wall-time", "1", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"completed"
    assert calls == [
        (signal.ITIMER_REAL, 1.0),
        (signal.ITIMER_REAL, *previous_timer),
    ]
    assert signal.getsignal(signal.SIGALRM) == previous_handler


def test_wall_time_signal_is_reported_and_the_handler_is_restored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = signal.getsignal(signal.SIGALRM)

    def expire_when_armed(timer: int, seconds: float) -> tuple[float, float]:
        assert timer == signal.ITIMER_REAL
        assert seconds == 1
        signal.raise_signal(signal.SIGALRM)
        pytest.fail("the wall-clock signal did not interrupt execution")

    monkeypatch.setattr(signal, "setitimer", expire_when_armed)
    result = _run("xslt", "missing.xsl", "--wall-time", "1", cwd=tmp_path)

    _assert_error(result, 3, b"wall time limit exceeded")
    assert signal.getsignal(signal.SIGALRM) == previous

    monkeypatch.setattr(signal, "raise_signal", lambda _signal: None)
    with pytest.raises(pytest.fail.Exception, match="did not interrupt execution"):
        expire_when_armed(signal.ITIMER_REAL, 1)


@pytest.mark.parametrize(
    ("option", "bound", "diagnostic", "body"),
    [
        ("--max-steps", "1", "max_steps", "<one/><two/>"),
        (
            "--max-documents",
            "1",
            "max_documents",
            "<xsl:copy-of select=\"doc('one.xml'), doc('two.xml')\"/>",
        ),
        ("--max-output-nodes", "1", "max_output_nodes", "<one/><two/>"),
        ("--max-output-bytes", "1", "max_output_bytes", "long text"),
        (
            "--max-resource-bytes",
            "768",
            "max_resource_bytes",
            "<xsl:value-of select=\"unparsed-text('big.txt')\"/>",
        ),
        (
            "--max-annotations",
            "1",
            "max_annotations",
            '<xsl:variable name="values" select="1000 to 1002"/>'
            '<xsl:sequence select="reverse($values)"/>',
        ),
        ("--wall-time", "0.000000001", "wall time", "<one/>"),
    ],
)
def test_limit_exhaustion_is_operational(
    tmp_path: Path, option: str, bound: str, diagnostic: str, body: str
) -> None:
    sheet = _stylesheet(
        tmp_path,
        f'<xsl:template name="xsl:initial-template">{body}</xsl:template>',
        attrs=' xmlns:xs="http://www.w3.org/2001/XMLSchema"',
    )
    (tmp_path / "one.xml").write_bytes(b"<one/>")
    (tmp_path / "two.xml").write_bytes(b"<two/>")
    (tmp_path / "big.txt").write_bytes(b"z" * 1024)
    result = _run("xslt", sheet, option, bound, "-o", "out.txt", cwd=tmp_path)

    _assert_error(result, 3, diagnostic.encode("ascii"))
    assert not (tmp_path / "out.txt").exists()


def test_frame_limit_stops_non_tail_recursion(tmp_path: Path) -> None:
    sheet = tmp_path / "recursive.xsl"
    sheet.write_bytes(NON_TAIL)
    result = _run("xslt", sheet, "--max-frames", "10", "-o", "out.txt", cwd=tmp_path)

    _assert_error(result, 3, b"max_frames=10")
    assert not (tmp_path / "out.txt").exists()


@pytest.mark.parametrize("stdin", [False, True])
def test_source_base_override_charges_source_before_parse_and_shares_runtime_budget(
    tmp_path: Path, stdin: bool
) -> None:
    sheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:value-of select="unparsed-text(\'data.txt\')"/></xsl:template>',
    )
    payload = b"<doc>" + b"x" * 410 + b"</doc>"
    (tmp_path / "input.xml").write_bytes(payload)
    (tmp_path / "data.txt").write_bytes(b"x" * 100)
    for amount, source_bytes in [(500, payload), (400, payload)]:
        result = _run(
            "xslt",
            sheet,
            "-" if stdin else "input.xml",
            "--base-uri",
            (tmp_path / "input.xml").as_uri(),
            "--max-resource-bytes",
            str(amount),
            cwd=tmp_path,
            input_bytes=source_bytes if stdin else b"",
        )
        _assert_error(result, 3, f"max_resource_bytes={amount}".encode("ascii"))


def test_parameter_namespace_pre_read_checks_byte_cap_before_parsing(tmp_path: Path) -> None:
    sheet = tmp_path / "broken.xsl"
    sheet.write_bytes(b"<unclosed " + b"x" * 1024)
    result = _run(
        "xslt", sheet, "--param", "p:name=one", "--max-resource-bytes", "512", cwd=tmp_path
    )
    _assert_error(result, 3, b"max_bytes=512")


@pytest.mark.parametrize("kind", ["module", "document", "text"])
def test_network_denied_by_default(tmp_path: Path, kind: str) -> None:
    uri = "https://example.invalid/resource.xml"
    body = {
        "module": f'<xsl:include href="{uri}"/>',
        "document": f"<xsl:sequence select=\"doc('{uri}')\"/>",
        "text": f"<xsl:value-of select=\"unparsed-text('{uri}')\"/>",
    }[kind]
    if kind != "module":
        body = f'<xsl:template name="xsl:initial-template">{body}</xsl:template>'
    sheet = _stylesheet(tmp_path, body)
    result = _run("xslt", sheet, "-o", "out.txt", cwd=tmp_path)

    _assert_error(result, 3, b"remote")
    assert not (tmp_path / "out.txt").exists()


def test_local_include_uses_the_stylesheet_location(tmp_path: Path) -> None:
    include = _result_stylesheet(tmp_path, principal="included")
    include.rename(tmp_path / "module.xsl")
    sheet = _stylesheet(tmp_path, '<xsl:include href="module.xsl"/>')

    result = _run("xslt", sheet, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"included"
    assert result.stderr == b""


def test_unauthorized_document_scheme_cannot_publish_any_output(tmp_path: Path) -> None:
    sheet = _result_stylesheet(
        tmp_path, "first.txt", principal="<xsl:copy-of select=\"doc('urn:unconfigured')\"/>"
    )
    result = _run("xslt", sheet, "--result-dir", "results", cwd=tmp_path)

    _assert_error(result, 3, b"urn:unconfigured")
    assert list(tmp_path.iterdir()) == [sheet]


@pytest.mark.parametrize(
    "uri", ["file://foreign/path.xml", "file:/path.xml?query", "file:path.xml"]
)
def test_noncanonical_local_document_uri_is_refused(tmp_path: Path, uri: str) -> None:
    sheet = _result_stylesheet(tmp_path, principal=f"<xsl:copy-of select=\"doc('{uri}')\"/>")
    result = _run("xslt", sheet, cwd=tmp_path)

    _assert_error(result, 3, b"not a canonical local resource URI")


def test_malformed_document_uri_is_operational(tmp_path: Path) -> None:
    sheet = _result_stylesheet(
        tmp_path, principal="<xsl:copy-of select=\"doc('https://[broken')\"/>"
    )
    result = _run("xslt", sheet, cwd=tmp_path)

    _assert_error(result, 3, b"Invalid IPv6 URL")


def test_secondary_write_budget_exhaustion_leaves_no_delivered_files(tmp_path: Path) -> None:
    sheet = _result_stylesheet(tmp_path, "one.txt")
    result = _run(
        "xslt",
        sheet,
        "--result-dir",
        "results",
        "-o",
        "principal.txt",
        "--max-output-bytes",
        "20",
        cwd=tmp_path,
    )
    _assert_error(result, 3, b"max_output_bytes=20")
    assert list(tmp_path.iterdir()) == [sheet]


def test_network_opt_in_uses_the_existing_bounded_https_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    uri = "https://example.test/document.xml"
    module = "https://example.test/module.xsl"
    include = _stylesheet(
        tmp_path,
        f'<xsl:template name="xsl:initial-template"><xsl:value-of select="doc(\'{uri}\')"/>'
        "</xsl:template>",
    ).read_bytes()
    sheet = _stylesheet(tmp_path, f'<xsl:include href="{module}"/>')

    def resolve(_host: str, _port: int) -> Sequence[str]:
        return ("93.184.216.34",)

    def fetch(_transport: HttpClientTransport, url: str, *, limits: RemoteLimits) -> RemoteResponse:
        assert limits.response_bytes > 0
        return RemoteResponse(url, 200, {}, {uri: b"<doc>remote</doc>", module: include}[url])

    monkeypatch.setattr("pyxsd.remote._system_addresses", resolve)
    monkeypatch.setattr(HttpClientTransport, "fetch", fetch)

    assert xslt_main([str(sheet), "--allow-network"]) == 0
    assert capfd.readouterr() == ("remote", "")


def test_overwrite_replaces_a_hardlink_without_modifying_its_other_name(tmp_path: Path) -> None:
    sheet = _result_stylesheet(tmp_path, "link.txt")
    prior = tmp_path / "prior"
    prior.write_bytes(b"previous")
    root = tmp_path / "results"
    root.mkdir()
    target = root / "link.txt"
    os.link(prior, target)

    result = _run("xslt", sheet, "--result-dir", root, "--overwrite", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert target.read_bytes() == b"secondary"
    assert prior.read_bytes() == b"previous"


@pytest.mark.parametrize("obstruction", ["results/first.txt", "results/nested", "results"])
def test_output_preflight_refuses_non_file_targets_or_non_directory_ancestors(
    tmp_path: Path, obstruction: str
) -> None:
    sheet = _result_stylesheet(tmp_path, "first.txt", "nested/two.txt")
    path = tmp_path / obstruction
    path.parent.mkdir(parents=True, exist_ok=True)
    if obstruction.endswith(".txt"):
        path.mkdir()
    else:
        path.write_bytes(b"previous")
    result = _run(
        "xslt",
        sheet,
        "--result-dir",
        "results",
        "--overwrite",
        "-o",
        "out.txt",
        cwd=tmp_path,
    )

    _assert_error(result, 3, b"output destination")
    assert not (tmp_path / "out.txt").exists()


def test_unwritable_secondary_parent_is_refused_before_any_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sheet = _result_stylesheet(tmp_path, "one.txt", "blocked/nested/two.txt")
    root = tmp_path / "results"
    blocked = root / "blocked"
    blocked.mkdir(parents=True)
    original_access = os.access

    def access(path: Path, mode: int) -> bool:
        return path != blocked and original_access(path, mode)

    monkeypatch.setattr(os, "access", access)

    assert xslt_main([str(sheet), "--result-dir", str(root), "-o", str(tmp_path / "out")]) == 3
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "not writable" in captured.err
    assert set(tmp_path.iterdir()) == {sheet, root}
    assert list(root.iterdir()) == [blocked]
    assert list(blocked.iterdir()) == []


def test_output_policy_failure_preserves_earlier_messages(tmp_path: Path) -> None:
    sheet = _stylesheet(
        tmp_path,
        '<xsl:template name="xsl:initial-template"><xsl:message>before refusal</xsl:message>'
        '<xsl:result-document href="../outside.txt">refused</xsl:result-document>'
        "</xsl:template>",
    )
    result = _run("xslt", sheet, "--result-dir", "results", cwd=tmp_path)

    _assert_error(result, 3, b"unsafe secondary result")
    assert b"before refusal\n" in result.stderr
    assert list(tmp_path.iterdir()) == [sheet]


@pytest.mark.parametrize("secondary", [False, True])
def test_systems_without_nofollow_can_only_publish_an_explicit_principal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    secondary: bool,
) -> None:
    sheet = _result_stylesheet(tmp_path, *(("file.txt",) if secondary else ()))
    output = tmp_path / "out.txt"
    options = ["--result-dir", str(tmp_path / "results")] if secondary else []
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)

    status = xslt_main([str(sheet), "-o", str(output), *options])

    if secondary:
        assert status == 3
        assert "requires safe directory operations" in capsys.readouterr().err
        assert list(tmp_path.iterdir()) == [sheet]
    else:
        assert status == 0
        assert output.read_bytes() == b"principal"


_SOURCE_XSD = """\
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="doc">
    <xs:complexType>
      <xs:sequence><xs:element name="n" type="xs:integer"/></xs:sequence>
    </xs:complexType>
  </xs:element>
</xs:schema>"""

_SOURCE_RNG = """\
<element xmlns="http://relaxng.org/ns/structure/1.0" name="doc">
  <element name="n"><text/></element>
</element>"""

_SOURCE_NS_XSD = """\
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
           targetNamespace="urn:source" xmlns:s="urn:source"
           elementFormDefault="qualified">
  <xs:element name="doc">
    <xs:complexType>
      <xs:sequence><xs:element name="n" type="xs:integer"/></xs:sequence>
    </xs:complexType>
  </xs:element>
</xs:schema>"""

_SOURCE_NS_RNG = """\
<element xmlns="http://relaxng.org/ns/structure/1.0" name="doc" ns="urn:source">
  <element name="n"><text/></element>
</element>"""

_SOURCE_COMPACT_RNG = "element doc { element n { text } }"

_SOURCE_MANY_XSD = """\
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="doc">
    <xs:complexType>
      <xs:sequence>
        <xs:any minOccurs="0" maxOccurs="unbounded" processContents="skip"/>
      </xs:sequence>
    </xs:complexType>
  </xs:element>
</xs:schema>"""

_TARGET_XSD = """\
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">
  <xs:element name="out">
    <xs:complexType>
      <xs:sequence><xs:element name="a" type="xs:integer"/></xs:sequence>
    </xs:complexType>
  </xs:element>
</xs:schema>"""

_TARGET_RNG = """\
<element xmlns="http://relaxng.org/ns/structure/1.0" name="out">
  <element name="a"><text/></element>
</element>"""

_SOURCE_SCHEMAS = {"xsd": _SOURCE_XSD, "relax-ng": _SOURCE_RNG}
_SOURCE_NS_SCHEMAS = {"xsd": _SOURCE_NS_XSD, "relax-ng": _SOURCE_NS_RNG}
_TARGET_SCHEMAS = {"xsd": _TARGET_XSD, "relax-ng": _TARGET_RNG}
_FORMATS = tuple(_SOURCE_SCHEMAS)


def _schema_path(tmp_path: Path, name: str, content: str) -> Path:
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


def test_schema_option_help_documents_the_xsd_default(tmp_path: Path) -> None:
    result = _run("xslt", "--help", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert b"--source-schema-format" in result.stdout
    assert b"--target-schema-format" in result.stdout
    assert result.stdout.count(b"default: xsd") == 2
    assert result.stderr == b""


@pytest.mark.parametrize("kind", _FORMATS)
def test_source_schema_validation_keeps_namespaced_output(tmp_path: Path, kind: str) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:value-of select="s:doc/s:n"/></xsl:template>',
        attrs=' xmlns:s="urn:source"',
    )
    source = tmp_path / "input.xml"
    source.write_text('<doc xmlns="urn:source"><n>42</n></doc>', encoding="utf-8")
    schema = _schema_path(tmp_path, "source", _SOURCE_NS_SCHEMAS[kind])

    result = _run(
        "xslt",
        stylesheet,
        source,
        "--source-schema",
        schema,
        "--source-schema-format",
        kind,
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"42"
    assert result.stderr == b""


def test_source_schema_validates_explicit_stdin_source(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    schema = _schema_path(tmp_path, "source.xsd", _SOURCE_XSD)

    result = _run(
        "xslt",
        stylesheet,
        "-",
        "--source-schema",
        schema,
        cwd=tmp_path,
        input_bytes=b"<doc><n>7</n></doc>",
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"7"
    assert result.stderr == b""


def test_source_schema_validates_explicit_base_uri_source(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:value-of select="/doc/n"/></xsl:template>',
    )
    source = tmp_path / "input.xml"
    source.write_text("<doc><n>9</n></doc>", encoding="utf-8")
    schema = _schema_path(tmp_path, "source.xsd", _SOURCE_XSD)

    result = _run(
        "xslt",
        stylesheet,
        source,
        "--base-uri",
        "https://example.test/input.xml",
        "--source-schema",
        schema,
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"9"
    assert result.stderr == b""


def test_relaxng_compact_source_schema_reuses_the_syntax_helper(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_text("<doc><n>5</n></doc>", encoding="utf-8")
    schema = _schema_path(tmp_path, "source.rnc", _SOURCE_COMPACT_RNG)

    result = _run(
        "xslt",
        stylesheet,
        source,
        "--source-schema",
        schema,
        "--source-schema-format",
        "relax-ng",
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"5"
    assert result.stderr == b""


def test_source_schema_accepts_internal_doctype_and_entity(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:value-of select="/doc/n"/></xsl:template>',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b'<!DOCTYPE doc [<!ENTITY e "42">]><doc><n>&e;</n></doc>')
    schema = _schema_path(tmp_path, "source.xsd", _SOURCE_XSD)

    baseline = _run("xslt", stylesheet, source, cwd=tmp_path)
    validated = _run("xslt", stylesheet, source, "--source-schema", schema, cwd=tmp_path)

    assert baseline.returncode == 0, baseline.stderr
    assert validated.returncode == 0, validated.stderr
    assert validated.stdout == baseline.stdout == b"42"
    assert baseline.stderr == validated.stderr == b""


def test_source_schema_accepts_source_above_remote_response_bytes(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:value-of select="/doc/n"/></xsl:template>',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc>" + b" " * (16 * 1024 * 1024 + 1) + b"<n>7</n></doc>")
    schema = _schema_path(tmp_path, "source.xsd", _SOURCE_XSD)

    baseline = _run("xslt", stylesheet, source, cwd=tmp_path)
    validated = _run("xslt", stylesheet, source, "--source-schema", schema, cwd=tmp_path)

    assert baseline.returncode == 0, baseline.stderr
    assert validated.returncode == 0, validated.stderr
    assert validated.stdout == baseline.stdout == b"7"
    assert baseline.stderr == validated.stderr == b""


def test_source_schema_accepts_source_above_remote_element_limit(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:value-of select="count(/doc/a)"/></xsl:template>',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc>" + b"<a/>" * 250_001 + b"</doc>")
    schema = _schema_path(tmp_path, "source.xsd", _SOURCE_MANY_XSD)

    validated = _run("xslt", stylesheet, source, "--source-schema", schema, cwd=tmp_path)

    assert validated.returncode == 0, validated.stderr
    assert validated.stdout == b"250001"
    assert validated.stderr == b""


def test_source_schema_executes_the_admitted_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:value-of select="/doc/n"/></xsl:template>',
    )
    source = tmp_path / "input.xml"
    source.write_text("<doc><n>7</n></doc>", encoding="utf-8")
    schema = _schema_path(tmp_path, "source.xsd", _SOURCE_XSD)
    original_validate = xslt_cli._validate_source

    def validate_then_replace(schema: Any, source_input: Any) -> None:
        original_validate(schema, source_input)
        source.write_text("<doc><n>8</n></doc>", encoding="utf-8")

    monkeypatch.setattr(xslt_cli, "_validate_source", validate_then_replace)
    result = _run("xslt", stylesheet, source, "--source-schema", schema, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"7"
    assert result.stderr == b""


def test_source_schema_reads_and_charges_a_plain_path_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:value-of select="/doc/n"/></xsl:template>',
    )
    payload = b"<doc><n>7</n></doc>"
    source = tmp_path / "input.xml"
    source.write_bytes(payload)
    schema = _schema_path(tmp_path, "source.xsd", _SOURCE_XSD)
    reads: list[tuple[str, str]] = []
    charges: list[int] = []
    original_read = xslt_cli._CliResources.read
    original_charge = ExecutionBudget.charge_resource_bytes

    def read(self: Any, reference: str, *, base: str | None, purpose: Any) -> Any:
        reads.append((purpose, reference))
        return original_read(self, reference, base=base, purpose=purpose)

    def charge(self: Any, count: int) -> None:
        charges.append(count)
        original_charge(self, count)

    monkeypatch.setattr(xslt_cli._CliResources, "read", read)
    monkeypatch.setattr(ExecutionBudget, "charge_resource_bytes", charge)
    result = _run("xslt", stylesheet, source, "--source-schema", schema, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"7"
    assert [purpose for purpose, _ in reads if purpose == "instance"] == ["instance"]
    assert charges == [len(payload)]


def test_source_schema_preserves_source_identity(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:value-of select="concat(document-uri(/), \'|\', '
        'base-uri(/))"/></xsl:template>',
    )
    source = tmp_path / "input.xml"
    source.write_text("<doc><n>7</n></doc>", encoding="utf-8")
    schema = _schema_path(tmp_path, "source.xsd", _SOURCE_XSD)

    baseline = _run("xslt", stylesheet, source, cwd=tmp_path)
    validated = _run("xslt", stylesheet, source, "--source-schema", schema, cwd=tmp_path)

    assert baseline.returncode == 0, baseline.stderr
    assert validated.returncode == 0, validated.stderr
    assert validated.stdout == baseline.stdout
    assert source.as_uri().encode("ascii") in validated.stdout


def test_source_schema_preserves_a_base_uri_override(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:value-of select="concat(base-uri(/), \'|\', '
        'document-uri(/))"/></xsl:template>',
    )
    source = tmp_path / "input.xml"
    source.write_text("<doc><n>7</n></doc>", encoding="utf-8")
    schema = _schema_path(tmp_path, "source.xsd", _SOURCE_XSD)
    base = "https://example.test/input.xml"

    result = _run(
        "xslt",
        stylesheet,
        source,
        "--base-uri",
        base,
        "--source-schema",
        schema,
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{base}|{source.as_uri()}".encode("ascii")


@pytest.mark.parametrize("validate", [False, True], ids=["base-override", "source-schema"])
def test_symlinked_source_keeps_the_resolved_document_uri(
    tmp_path: Path, validate: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:value-of select="concat(document-uri(/), \'|\', '
        'base-uri(/))"/></xsl:template>',
    )
    target = tmp_path / "input.xml"
    target.write_bytes(b"<doc><n>7</n></doc>")
    source = tmp_path / "input-link.xml"
    source.symlink_to(target)
    resolved_uri = target.resolve().as_uri()
    base_uri = "urn:explicit:input"
    options = (
        ("--source-schema", _schema_path(tmp_path, "source.xsd", _SOURCE_XSD))
        if validate
        else ("--base-uri", base_uri)
    )
    reads: list[str] = []
    read_resource = xslt_cli._CliResources.read

    def record_read(self: Any, source: str, *, base: str | None, purpose: Any) -> Any:
        if purpose == "instance":
            reads.append(source)
        return read_resource(self, source, base=base, purpose=purpose)

    monkeypatch.setattr(xslt_cli._CliResources, "read", record_read)

    baseline = _run("xslt", stylesheet, source, cwd=tmp_path)
    captured = _run("xslt", stylesheet, source, *options, cwd=tmp_path)

    assert baseline.returncode == captured.returncode == 0, (baseline.stderr, captured.stderr)
    assert baseline.stdout == f"{resolved_uri}|{resolved_uri}".encode("ascii")
    assert captured.stdout == f"{resolved_uri}|{resolved_uri if validate else base_uri}".encode(
        "ascii"
    )
    assert reads == [resolved_uri]


def test_source_schema_requires_an_admitted_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc><n>7</n></doc>")
    schema = _schema_path(tmp_path, "source.xsd", _SOURCE_XSD)

    monkeypatch.setattr(
        xslt_cli, "_source_input", lambda *args, **kwargs: _SourceInput(source, path=source)
    )
    result = _run("xslt", stylesheet, source, "--source-schema", schema, cwd=tmp_path)

    _assert_error(result, 3, b"source validation requires the admitted XDM capture")


def test_schema_formats_default_to_xsd(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><out><a>1</a></out></xsl:template>',
        output='method="xml"',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc><n>1</n></doc>")
    source_schema = _schema_path(tmp_path, "source.xsd", _SOURCE_XSD)
    target_schema = _schema_path(tmp_path, "target.xsd", _TARGET_XSD)

    result = _run(
        "xslt",
        stylesheet,
        source,
        "--source-schema",
        source_schema,
        "--target-schema",
        target_schema,
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == b'<?xml version="1.0" encoding="UTF-8"?><out><a>1</a></out>'
    assert result.stderr == b""


@pytest.mark.parametrize("kind", _FORMATS)
def test_invalid_source_exits_one_without_execution_or_output(tmp_path: Path, kind: str) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:message>executed</xsl:message>'
        '<xsl:result-document href="secondary.txt">secondary</xsl:result-document>'
        "<out/></xsl:template>",
        output='method="xml"',
    )
    source = tmp_path / "input.xml"
    source.write_text("<doc><extra>1</extra></doc>", encoding="utf-8")
    schema = _schema_path(tmp_path, "source", _SOURCE_SCHEMAS[kind])
    output = tmp_path / "principal.xml"

    result = _run(
        "xslt",
        stylesheet,
        source,
        "--source-schema",
        schema,
        "--source-schema-format",
        kind,
        "--result-dir",
        "results",
        "-o",
        output,
        cwd=tmp_path,
    )

    assert result.returncode == 1, result.stderr
    assert result.stdout == b""
    assert b"executed" not in result.stderr
    assert b"source document is not valid against the source schema" in result.stderr
    assert b"Traceback" not in result.stderr
    assert not output.exists()
    assert not (tmp_path / "results").exists()


def test_invalid_stdin_source_exits_one_without_output(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    schema = _schema_path(tmp_path, "source.xsd", _SOURCE_XSD)

    result = _run(
        "xslt",
        stylesheet,
        "-",
        "--source-schema",
        schema,
        cwd=tmp_path,
        input_bytes=b"<doc><extra/></doc>",
    )

    assert result.returncode == 1, result.stderr
    assert result.stdout == b""
    assert b"source document is not valid against the source schema" in result.stderr


@pytest.mark.parametrize("kind", _FORMATS)
def test_invalid_target_exits_one_and_publishes_no_principal_or_secondary(
    tmp_path: Path, kind: str
) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template name="xsl:initial-template">'
        "<xsl:message>after execution</xsl:message>"
        '<xsl:result-document href="report.txt">secondary</xsl:result-document>'
        "<wrong/></xsl:template>",
        output='method="xml"',
    )
    target = _schema_path(tmp_path, "target", _TARGET_SCHEMAS[kind])
    principal = tmp_path / "principal.xml"
    results = tmp_path / "results"

    result = _run(
        "xslt",
        stylesheet,
        "--target-schema",
        target,
        "--target-schema-format",
        kind,
        "--result-dir",
        results,
        "-o",
        principal,
        cwd=tmp_path,
    )

    assert result.returncode == 1, result.stderr
    assert result.stdout == b""
    assert b"after execution" in result.stderr
    assert b"target document is not valid against the target schema" in result.stderr
    assert b"secondary result retained" not in result.stderr
    assert b"Traceback" not in result.stderr
    assert not principal.exists()
    assert not results.exists()


def test_target_schema_keeps_other_dynamic_errors_operational(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template name="xsl:initial-template"><xsl:sequence select="error()"/></xsl:template>',
    )
    target = _schema_path(tmp_path, "target.xsd", _TARGET_XSD)
    output = tmp_path / "out.xml"

    result = _run("xslt", stylesheet, "--target-schema", target, "-o", output, cwd=tmp_path)

    _assert_error(result, 3, b"FOER0000")
    assert not output.exists()


@pytest.mark.parametrize("kind", _FORMATS)
@pytest.mark.parametrize("method", ["xml", "xhtml", "html", "text", "json"])
def test_valid_target_validation_preserves_serialized_bytes(
    tmp_path: Path, kind: str, method: str
) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><out><a>1</a></out></xsl:template>',
        output=f'method="{method}"',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")
    target = _schema_path(tmp_path, "target", _TARGET_SCHEMAS[kind])

    baseline = _run("xslt", stylesheet, source, "--method", method, cwd=tmp_path)
    validated = _run(
        "xslt",
        stylesheet,
        source,
        "--method",
        method,
        "--target-schema",
        target,
        "--target-schema-format",
        kind,
        cwd=tmp_path,
    )

    assert baseline.returncode == 0, baseline.stderr
    assert validated.returncode == 0, validated.stderr
    assert validated.stdout == baseline.stdout
    assert baseline.stderr == validated.stderr == b""


def test_source_validation_does_not_change_json_output_bytes(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:sequence select="map{\'a\': 1}"/></xsl:template>',
        output='method="json"',
    )
    source = tmp_path / "input.xml"
    source.write_text("<doc><n>1</n></doc>", encoding="utf-8")
    schema = _schema_path(tmp_path, "source.xsd", _SOURCE_XSD)

    baseline = _run("xslt", stylesheet, source, cwd=tmp_path)
    validated = _run("xslt", stylesheet, source, "--source-schema", schema, cwd=tmp_path)

    assert baseline.returncode == 0, baseline.stderr
    assert validated.returncode == 0, validated.stderr
    assert validated.stdout == baseline.stdout == b'{"a":1}'
    assert baseline.stderr == validated.stderr == b""


def test_atomic_result_content_has_valid_and_invalid_target_exits(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><out><xsl:value-of select="17"/></out></xsl:template>',
        output='method="xml" omit-xml-declaration="yes"',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")
    valid_target = _schema_path(
        tmp_path,
        "valid-target.xsd",
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:element name="out" type="xs:integer"/></xs:schema>',
    )
    invalid_target = _schema_path(tmp_path, "invalid-target.xsd", _TARGET_XSD)

    valid = _run("xslt", stylesheet, source, "--target-schema", valid_target, cwd=tmp_path)
    assert valid.returncode == 0, valid.stderr
    assert valid.stdout == b"<out>17</out>"
    assert valid.stderr == b""

    invalid = _run("xslt", stylesheet, source, "--target-schema", invalid_target, cwd=tmp_path)
    assert invalid.returncode == 1, invalid.stderr
    assert invalid.stdout == b""
    assert b"target document is not valid against the target schema" in invalid.stderr
    assert b"Traceback" not in invalid.stderr


def test_bare_atomic_target_without_document_element_is_a_shape_failure(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:sequence select="17"/></xsl:template>',
        output='method="xml"',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")
    target = _schema_path(
        tmp_path,
        "target.xsd",
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:element name="out" type="xs:integer"/></xs:schema>',
    )

    result = _run("xslt", stylesheet, source, "--target-schema", target, cwd=tmp_path)

    _assert_error(result, 3, b"no document element")
    assert b"Traceback" not in result.stderr


def test_json_result_with_a_target_schema_is_a_shape_failure(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template match="/"><xsl:sequence select="map{\'a\': 1}"/></xsl:template>',
        output='method="json"',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")
    target = _schema_path(tmp_path, "target.xsd", _TARGET_XSD)
    output = tmp_path / "out.json"

    result = _run("xslt", stylesheet, source, "--target-schema", target, "-o", output, cwd=tmp_path)

    assert result.returncode == 3, result.stderr
    assert result.stdout == b""
    assert b"not a document tree" in result.stderr
    assert b"Traceback" not in result.stderr
    assert not output.exists()


def test_json_array_of_elements_is_rejected_before_publication(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template name="xsl:initial-template">'
        '<xsl:result-document href="secondary.txt" method="text">secondary</xsl:result-document>'
        '<xsl:variable name="node" as="element()"><out><a>1</a></out></xsl:variable>'
        '<xsl:sequence select="[$node]"/></xsl:template>',
        output='method="json"',
    )
    target = _schema_path(tmp_path, "target.xsd", _TARGET_XSD)
    principal = tmp_path / "principal.json"
    secondary = tmp_path / "results"

    result = _run(
        "xslt",
        stylesheet,
        "--target-schema",
        target,
        "-o",
        principal,
        "--result-dir",
        secondary,
        cwd=tmp_path,
    )

    _assert_error(result, 3, b"not a document tree")
    assert not principal.exists()
    assert not secondary.exists()


def test_cli_target_validation_does_not_capture_a_second_xdm_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template name="xsl:initial-template"><out><a>1</a></out></xsl:template>',
        output='method="xml" omit-xml-declaration="yes"',
    )
    target = _schema_path(tmp_path, "target.xsd", _TARGET_XSD)

    reject_capture = mock.Mock(
        side_effect=AssertionError("target verdict captured another XDM tree")
    )

    monkeypatch.setattr("pyxsd.xdm.document._capture_element", reject_capture)
    result = _run("xslt", stylesheet, "--target-schema", target, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == b"<out><a>1</a></out>"
    assert result.stderr == b""
    reject_capture.assert_not_called()


@pytest.mark.parametrize(
    ("option", "value", "diagnostic"),
    [
        ("--source-schema", "missing.xsd", b"missing.xsd"),
        ("--target-schema", "missing.xsd", b"missing.xsd"),
    ],
)
def test_missing_schema_is_operational_error(
    tmp_path: Path, option: str, value: str, diagnostic: bytes
) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template name="xsl:initial-template"><out/></xsl:template>',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    result = _run("xslt", stylesheet, source, option, value, cwd=tmp_path)

    _assert_error(result, 3, diagnostic)


def test_malformed_schema_is_operational_error(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template name="xsl:initial-template"><out/></xsl:template>',
    )
    schema = tmp_path / "broken.xsd"
    schema.write_bytes(b"<unclosed")

    result = _run("xslt", stylesheet, "--target-schema", schema, cwd=tmp_path)

    _assert_error(result, 3, b"not well-formed XML")


def test_invalid_schema_report_is_operational_error(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template name="xsl:initial-template"><out/></xsl:template>',
    )
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")
    schema = _schema_path(
        tmp_path,
        "invalid.xsd",
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:element name="doc" type="xs:missing"/></xs:schema>',
    )

    result = _run("xslt", stylesheet, source, "--source-schema", schema, cwd=tmp_path)

    _assert_error(result, 3, b"schema is not valid")


@pytest.mark.parametrize(
    ("content", "format", "diagnostic"),
    [
        (_SOURCE_RNG, "xsd", b"not xs:schema"),
        (_SOURCE_XSD, "relax-ng", b"not a RELAX NG element"),
    ],
)
def test_schema_format_mismatch_is_an_operational_error(
    tmp_path: Path, content: str, format: str, diagnostic: bytes
) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc><n>1</n></doc>")
    schema = _schema_path(tmp_path, "source.schema", content)

    result = _run(
        "xslt",
        stylesheet,
        source,
        "--source-schema",
        schema,
        "--source-schema-format",
        format,
        cwd=tmp_path,
    )

    _assert_error(result, 3, diagnostic)


def test_schema_format_is_not_inferred_from_the_extension(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc><n>1</n></doc>")
    schema = _schema_path(tmp_path, "source.rng", _SOURCE_RNG)

    result = _run("xslt", stylesheet, source, "--source-schema", schema, cwd=tmp_path)

    _assert_error(result, 3, b"not xs:schema")


def test_invalid_target_schema_stops_before_execution(tmp_path: Path) -> None:
    stylesheet = _stylesheet(
        tmp_path,
        '<xsl:template name="xsl:initial-template">'
        "<xsl:message>executed</xsl:message><out/></xsl:template>",
    )
    schema = _schema_path(
        tmp_path,
        "invalid.xsd",
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema">'
        '<xs:element name="doc" type="xs:missing"/></xs:schema>',
    )
    output = tmp_path / "out.xml"

    result = _run("xslt", stylesheet, "--target-schema", schema, "-o", output, cwd=tmp_path)

    _assert_error(result, 3, b"schema is not valid")
    assert b"executed" not in result.stderr
    assert not output.exists()


@pytest.mark.parametrize(
    ("options", "diagnostic"),
    [
        (("--source-schema-format", "relax-ng"), b"requires --source-schema"),
        (("--target-schema-format", "relax-ng"), b"requires --target-schema"),
    ],
)
def test_schema_format_options_require_their_schema(
    tmp_path: Path, options: tuple[str, str], diagnostic: bytes
) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    result = _run("xslt", stylesheet, source, *options, cwd=tmp_path)

    _assert_error(result, 2, diagnostic)


def test_source_schema_requires_input(tmp_path: Path) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    schema = _schema_path(tmp_path, "source.xsd", _SOURCE_XSD)

    result = _run("xslt", stylesheet, "--source-schema", schema, cwd=tmp_path)

    _assert_error(result, 2, b"requires INPUT")


@pytest.mark.parametrize("option", ["--source-schema-format", "--target-schema-format"])
def test_invalid_schema_format_choice_is_a_usage_error(tmp_path: Path, option: str) -> None:
    stylesheet = _stylesheet(tmp_path, _MATCH_TEMPLATE)
    source = tmp_path / "input.xml"
    source.write_bytes(b"<doc/>")

    result = _run("xslt", stylesheet, source, option, "yaml", cwd=tmp_path)

    _assert_error(result, 2, b"invalid choice")
