"""Dedicated ``pyxsd schematron`` validation command.

The adapter compiles once with the native facade, validates through the native
runtime, and emits only the native SVRL or deterministic JSON projection.  A
completed valid instance exits 0 and a completed invalid instance exits 1 with
its report; usage is 2 and every operational failure is 3 with diagnostics on
stderr and no report bytes.  Local schema includes, imported XSLT modules, and
subordinate documents are read through the native local-only policies, so a
network reference is a denial instead of a fallback read.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from io import StringIO, TextIOWrapper
from pathlib import Path
from tempfile import TemporaryFile

import pytest

import pyxsd.schematron.cli as schematron_cli
from pyxsd.__main__ import main as command_main
from pyxsd.schematron import SchematronLimitError

NS = "http://purl.oclc.org/dsdl/schematron"
XSLT = "http://www.w3.org/1999/XSL/Transform"
SVRL = "http://purl.oclc.org/dsdl/svrl"
_COMMAND = (sys.executable, "-m", "pyxsd")

SIMPLE_SCHEMA = f"""<schema xmlns="{NS}">
  <pattern id="p">
    <rule context="/root"><assert id="root" test="@ok = 'yes'">root not ok</assert></rule>
    <rule context="/root/item"><assert id="item" test="@code = 'x'">item not x</assert></rule>
  </pattern>
</schema>"""
VALID_INSTANCE = '<root ok="yes"><item code="x"/></root>'
INVALID_INSTANCE = '<root ok="no"><item code="y"/></root>'

PHASE_SCHEMA = f"""<schema xmlns="{NS}" defaultPhase="one">
  <phase id="one"><active pattern="p1"/></phase>
  <phase id="two"><active pattern="p2"/></phase>
  <pattern id="p1"><rule context="/root"><assert id="a1" test="false()"/></rule></pattern>
  <pattern id="p2"><rule context="/root"><assert id="a2" test="false()"/></rule></pattern>
</schema>"""

ANY_SCHEMA = f"""<schema xmlns="{NS}" defaultPhase="fallback">
  <phase id="fallback" when="false()"><active pattern="p1"/></phase>
  <phase id="dynamic" when="/*/@mode = 'on'" from="/root/a"><active pattern="p2"/></phase>
  <pattern id="p1"><rule context="/root"><assert id="a1" test="false()"/></rule></pattern>
  <pattern id="p2"><rule context="b"><report id="a2" test="true()"/></rule></pattern>
</schema>"""

PARAMETER_SCHEMA = f"""<schema xmlns="{NS}" queryBinding="xslt2">
  <param name="left" value="'default-left'"/>
  <param name="right" value="'default-right'"/>
  <pattern id="p">
    <rule context="/root">
      <assert id="both" test="@a = $left and @b = $right">parameters did not bind</assert>
    </rule>
  </pattern>
</schema>"""


def _stage(
    tmp_path: Path, *, schema: str = SIMPLE_SCHEMA, instance: str = INVALID_INSTANCE
) -> tuple[Path, Path]:
    schema_path = tmp_path / "rules.sch"
    schema_path.write_text(schema, encoding="utf-8")
    instance_path = tmp_path / "instance.xml"
    instance_path.write_text(instance, encoding="utf-8")
    return schema_path, instance_path


def _run(*args: str | Path, cwd: Path) -> subprocess.CompletedProcess[bytes]:
    """Invoke the command in process while preserving raw bytes on stdout."""
    argv = [os.fspath(arg) for arg in args]
    with (
        pytest.MonkeyPatch.context() as patch,
        TemporaryFile(mode="w+b") as output,
        TextIOWrapper(output, encoding="utf-8") as stdout,
    ):
        stderr = StringIO()
        patch.chdir(cwd)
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


def _assert_operational(
    result: subprocess.CompletedProcess[bytes], diagnostic: bytes = b"pyxsd schematron:"
) -> None:
    assert result.returncode == 3, result.stderr
    assert result.stdout == b""
    assert diagnostic in result.stderr
    assert b"Traceback" not in result.stderr


# -- dispatch, verdicts, and projections --------------------------------------


def test_in_process_dispatch_writes_clean_svrl_for_a_valid_instance(tmp_path: Path) -> None:
    schema, instance = _stage(tmp_path, instance=VALID_INSTANCE)

    result = _run("schematron", "--schema", schema, instance, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stderr == b""
    root = ET.fromstring(result.stdout)
    assert root.tag == f"{{{SVRL}}}schematron-output"
    assert root.findall(f"{{{SVRL}}}failed-assert") == []


def test_invalid_instance_exits_one_with_its_svrl_report(tmp_path: Path) -> None:
    schema, instance = _stage(tmp_path)

    result = _run("schematron", "--schema", schema, instance, cwd=tmp_path)

    assert result.returncode == 1, result.stderr
    assert result.stderr == b""
    root = ET.fromstring(result.stdout)
    assert root.tag == f"{{{SVRL}}}schematron-output"
    assert [check.get("id") for check in root.findall(f"{{{SVRL}}}failed-assert")] == [
        "root",
        "item",
    ]


def test_json_projection_is_the_native_deterministic_shape(tmp_path: Path) -> None:
    schema, instance = _stage(tmp_path)

    result = _run("schematron", "--schema", schema, instance, "--report", "json", cwd=tmp_path)

    assert result.returncode == 1, result.stderr
    assert result.stderr == b""
    payload = json.loads(result.stdout)
    assert payload["valid"] is False
    assert payload["phase"] is None
    assert payload["resolved_phase"] is None
    assert [outcome["check_id"] for outcome in payload["outcomes"]] == ["root", "item"]
    assert [outcome["kind"] for outcome in payload["outcomes"]] == [
        "failed_assert",
        "failed_assert",
    ]
    assert b"XdmNode" not in result.stdout


@pytest.mark.parametrize("report", ["svrl", "json"])
def test_repeated_reports_are_byte_identical(tmp_path: Path, report: str) -> None:
    schema, instance = _stage(tmp_path)
    argv = ("schematron", "--schema", schema, instance, "--report", report)

    first = _run(*argv, cwd=tmp_path)
    second = _run(*argv, cwd=tmp_path)

    assert first.returncode == second.returncode == 1
    assert first.stdout == second.stdout
    assert first.stderr == second.stderr == b""


# -- phases and schema parameters ---------------------------------------------


def test_default_and_named_phases_select_their_patterns(tmp_path: Path) -> None:
    schema, instance = _stage(tmp_path, schema=PHASE_SCHEMA, instance="<root/>")

    default = _run("schematron", "--schema", schema, instance, "--report", "json", cwd=tmp_path)
    named = _run(
        "schematron",
        "--schema",
        schema,
        instance,
        "--phase",
        "two",
        "--report",
        "json",
        cwd=tmp_path,
    )

    assert default.returncode == named.returncode == 1
    default_report = json.loads(default.stdout)
    named_report = json.loads(named.stdout)
    assert (default_report["phase"], default_report["resolved_phase"]) == (None, "one")
    assert [outcome["check_id"] for outcome in default_report["outcomes"]] == ["a1"]
    assert (named_report["phase"], named_report["resolved_phase"]) == ("two", "two")
    assert [outcome["check_id"] for outcome in named_report["outcomes"]] == ["a2"]


def test_any_phase_is_passed_through_and_resolved_natively(tmp_path: Path) -> None:
    schema, instance = _stage(
        tmp_path, schema=ANY_SCHEMA, instance='<root mode="on"><a><b/></a></root>'
    )

    result = _run(
        "schematron",
        "--schema",
        schema,
        instance,
        "--phase",
        "#ANY",
        "--report",
        "json",
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["valid"] is True
    assert (payload["phase"], payload["resolved_phase"]) == ("#ANY", "dynamic")
    assert [outcome["check_id"] for outcome in payload["outcomes"]] == ["a2"]


def test_repeatable_parameters_bind_literal_strings(tmp_path: Path) -> None:
    schema, instance = _stage(
        tmp_path,
        schema=PARAMETER_SCHEMA,
        instance='<root a="1 + 1" b="two"/>',
    )
    argv = (
        "schematron",
        "--schema",
        schema,
        instance,
        "--param",
        "left=1 + 1",
        "--param",
        "right=two",
        "--report",
        "json",
    )

    defaults = _run("schematron", "--schema", schema, instance, cwd=tmp_path)
    overridden = _run(*argv, cwd=tmp_path)

    assert defaults.returncode == 1
    assert ET.fromstring(defaults.stdout).findall(f"{{{SVRL}}}failed-assert") != []
    assert overridden.returncode == 0, overridden.stderr
    assert json.loads(overridden.stdout)["valid"] is True


# -- local resource closure and network denial --------------------------------


def test_local_include_and_subordinate_document_are_read_from_disk(tmp_path: Path) -> None:
    (tmp_path / "library.sch").write_text(
        f"""<library xmlns="{NS}">
  <pattern id="sub" documents="'sub.xml'">
    <rule context="//item"><assert id="sub-item" test="false()">missing item</assert></rule>
  </pattern>
</library>""",
        encoding="utf-8",
    )
    schema = f'<schema xmlns="{NS}" queryBinding="xslt2"><include href="library.sch"/></schema>'
    schema_path, instance_path = _stage(tmp_path, schema=schema, instance="<root/>")
    (tmp_path / "sub.xml").write_text("<root><item/></root>", encoding="utf-8")

    result = _run(
        "schematron", "--schema", schema_path, instance_path, "--report", "json", cwd=tmp_path
    )

    assert result.returncode == 1, result.stderr
    assert result.stderr == b""
    payload = json.loads(result.stdout)
    assert [outcome["check_id"] for outcome in payload["outcomes"]] == ["sub-item"]
    assert any(document["document_uri"].endswith("/sub.xml") for document in payload["documents"])


def test_local_xslt_import_is_part_of_the_compiled_schema(tmp_path: Path) -> None:
    (tmp_path / "library.xsl").write_text(
        f'<xsl:stylesheet xmlns:xsl="{XSLT}" version="2.0">'
        '<xsl:key name="k" match="item" use="@id"/></xsl:stylesheet>',
        encoding="utf-8",
    )
    schema = (
        f'<schema xmlns="{NS}" xmlns:xsl="{XSLT}" queryBinding="xslt2">'
        '<xsl:import href="library.xsl"/>'
        '<pattern id="p"><rule context="/root">'
        "<assert id=\"keyed\" test=\"key('k', 'a')\">key was not imported</assert>"
        "</rule></pattern></schema>"
    )
    schema_path, instance_path = _stage(tmp_path, schema=schema, instance="<root/>")

    result = _run("schematron", "--schema", schema_path, instance_path, cwd=tmp_path)

    assert result.returncode == 1, result.stderr
    assert result.stderr == b""
    assert [
        check.get("id")
        for check in ET.fromstring(result.stdout).findall(f"{{{SVRL}}}failed-assert")
    ] == ["keyed"]


def test_remote_include_is_a_compile_policy_denial(tmp_path: Path) -> None:
    schema = f'<schema xmlns="{NS}"><include href="https://example.test/rules.sch"/></schema>'
    schema_path, instance_path = _stage(tmp_path, schema=schema, instance=VALID_INSTANCE)

    result = _run("schematron", "--schema", schema_path, instance_path, cwd=tmp_path)

    _assert_operational(result, b"remote")


def test_remote_subordinate_document_is_a_validation_policy_denial(tmp_path: Path) -> None:
    schema = (
        f'<schema xmlns="{NS}" queryBinding="xslt2">'
        '<pattern id="p" documents="\'https://example.test/sub.xml\'">'
        '<rule context="//item"><assert id="a" test="false()"/></rule>'
        "</pattern></schema>"
    )
    schema_path, instance_path = _stage(tmp_path, schema=schema, instance="<root/>")

    result = _run("schematron", "--schema", schema_path, instance_path, cwd=tmp_path)

    _assert_operational(result)


# -- operational failures and usage -------------------------------------------


def test_missing_schema_is_operational(tmp_path: Path) -> None:
    _, instance = _stage(tmp_path, instance=VALID_INSTANCE)

    result = _run("schematron", "--schema", tmp_path / "missing.sch", instance, cwd=tmp_path)

    _assert_operational(result, b"missing.sch")


def test_malformed_schema_is_operational(tmp_path: Path) -> None:
    schema_path, instance = _stage(tmp_path, instance=VALID_INSTANCE)
    schema_path.write_text(f'<schema xmlns="{NS}">', encoding="utf-8")

    result = _run("schematron", "--schema", schema_path, instance, cwd=tmp_path)

    _assert_operational(result, b"malformed XML")


def test_unknown_phase_is_operational(tmp_path: Path) -> None:
    schema, instance = _stage(tmp_path, schema=PHASE_SCHEMA, instance="<root/>")

    result = _run("schematron", "--schema", schema, instance, "--phase", "TWO", cwd=tmp_path)

    _assert_operational(result, b"unknown Schematron phase")


def test_undeclared_parameter_is_operational(tmp_path: Path) -> None:
    schema, instance = _stage(tmp_path, schema=PARAMETER_SCHEMA, instance="<root/>")

    result = _run(
        "schematron", "--schema", schema, instance, "--param", "unknown=value", cwd=tmp_path
    )

    _assert_operational(result, b"unknown")


def test_resource_limit_failure_is_operational(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    schema, instance = _stage(tmp_path)

    def limit(*args: object, **kwargs: object) -> object:
        raise SchematronLimitError("validate", "max_outcomes", 0, 1)

    monkeypatch.setattr(schematron_cli, "compile_schematron", limit)

    result = _run("schematron", "--schema", schema, instance, cwd=tmp_path)

    assert result.returncode == 3
    assert result.stdout == b""
    assert b"max_outcomes" in result.stderr
    assert b"Traceback" not in result.stderr


def test_schema_is_compiled_exactly_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    schema, instance = _stage(tmp_path, instance=VALID_INSTANCE)
    calls: list[object] = []
    native = schematron_cli.compile_schematron

    def counted(source: object, **kwargs: object) -> object:
        calls.append(source)
        return native(source, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(schematron_cli, "compile_schematron", counted)

    result = _run("schematron", "--schema", schema, instance, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert calls == [schema]


# -- output files and option validation ---------------------------------------


def test_output_path_receives_the_report_instead_of_stdout(tmp_path: Path) -> None:
    schema, instance = _stage(tmp_path)
    output = tmp_path / "report.svrl"
    output.write_text("stale report", encoding="utf-8")
    baseline = _run("schematron", "--schema", schema, instance, cwd=tmp_path)

    result = _run("schematron", "--schema", schema, instance, "-o", output, cwd=tmp_path)

    assert result.returncode == 1, result.stderr
    assert result.stdout == result.stderr == b""
    assert output.read_bytes() == baseline.stdout
    assert ET.fromstring(output.read_bytes()).tag == f"{{{SVRL}}}schematron-output"


def test_unwritable_output_destination_is_operational(tmp_path: Path) -> None:
    schema, instance = _stage(tmp_path)
    directory = tmp_path / "reports"
    directory.mkdir()

    result = _run("schematron", "--schema", schema, instance, "-o", directory, cwd=tmp_path)

    _assert_operational(result)
    assert directory.is_dir()
    assert not list(tmp_path.glob(".pyxsd-schematron-*"))


def test_missing_output_parent_is_operational(tmp_path: Path) -> None:
    schema, instance = _stage(tmp_path)
    output = tmp_path / "absent" / "report.svrl"

    result = _run("schematron", "--schema", schema, instance, "-o", output, cwd=tmp_path)

    _assert_operational(result)
    assert not output.exists()


@pytest.mark.parametrize(
    "extra",
    [
        ("--report", "html"),
        ("--param", "novalue"),
        ("--param", "=value"),
        ("--allow-network",),
        ("--schema-type", "xsd"),
        ("--schema-hint", "hint"),
        ("--result-dir", "out"),
        ("--source-schema", "schema.xsd"),
    ],
)
def test_foreign_or_malformed_options_are_usage_errors(
    tmp_path: Path, extra: tuple[str, ...]
) -> None:
    schema, instance = _stage(tmp_path)

    result = _run("schematron", "--schema", schema, instance, *extra, cwd=tmp_path)

    assert result.returncode == 2, result.stderr
    assert result.stdout == b""
    assert b"usage: pyxsd schematron" in result.stderr
    assert b"Traceback" not in result.stderr


def test_missing_required_arguments_are_usage_errors(tmp_path: Path) -> None:
    schema, instance = _stage(tmp_path)

    for argv in (
        ("schematron",),
        ("schematron", "--schema", schema),
        ("schematron", instance),
    ):
        result = _run(*argv, cwd=tmp_path)
        assert result.returncode == 2, result.stderr
        assert result.stdout == b""
        assert b"usage: pyxsd schematron" in result.stderr
        assert b"Traceback" not in result.stderr


def test_help_is_success(tmp_path: Path) -> None:
    result = _run("schematron", "--help", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert b"usage: pyxsd schematron" in result.stdout
    assert result.stderr == b""


def test_existing_commands_still_reach_the_legacy_router(tmp_path: Path) -> None:
    result = _run("--version", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert b"PyXSD" in result.stdout


# -- real subprocess dispatch -------------------------------------------------


def test_module_entry_point_dispatches_and_writes_report_bytes(tmp_path: Path) -> None:
    schema, instance = _stage(tmp_path, instance=VALID_INSTANCE)

    result = subprocess.run(
        [*_COMMAND, "schematron", "--schema", os.fspath(schema), os.fspath(instance)],
        cwd=tmp_path,
        capture_output=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert result.stderr == b""
    assert ET.fromstring(result.stdout).tag == f"{{{SVRL}}}schematron-output"


def test_module_entry_point_projects_invalid_json_on_stdout(tmp_path: Path) -> None:
    schema, instance = _stage(tmp_path)

    result = subprocess.run(
        [
            *_COMMAND,
            "schematron",
            "--schema",
            os.fspath(schema),
            os.fspath(instance),
            "--report",
            "json",
        ],
        cwd=tmp_path,
        capture_output=True,
        timeout=120,
    )

    assert result.returncode == 1, result.stderr
    assert result.stderr == b""
    payload = json.loads(result.stdout)
    assert payload["valid"] is False
    assert [outcome["check_id"] for outcome in payload["outcomes"]] == ["root", "item"]
