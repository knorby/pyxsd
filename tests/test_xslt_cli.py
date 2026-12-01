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


def _stylesheet(tmp_path: Path, body: str, *, output: str = 'method="text"') -> Path:
    path = tmp_path / "transform.xsl"
    path.write_text(
        '<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform" version="3.0">'
        f"<xsl:output {output}/>{body}</xsl:stylesheet>",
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
