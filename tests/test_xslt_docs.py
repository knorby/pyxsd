"""Run the XSLT workflows directly from the published Markdown."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import select
import socket
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
PAGES = ("xslt.md", "schematron.md", "cli.md", "mcp.md")
EXAMPLE = re.compile(r"^\[example: ([\w-]+)\]: #\n```(\w+)\n(.*?)\n```", re.M | re.S)
PRINCIPAL = b"<summary>2</summary>"
SOURCE = b"<orders><order/><order/></orders>\n"
FIXTURES = ROOT / "tests/fixtures/xslt/docs"


def examples(family: str) -> dict[str, tuple[str, str]]:
    blocks = [
        (name, (language, body))
        for page in PAGES
        for name, language, body in EXAMPLE.findall((DOCS / page).read_text(encoding="utf-8"))
        if name.startswith(f"{family}-")
    ]
    assert len(dict(blocks)) == len(blocks), "Duplicate executable example ID"
    return dict(blocks)


@contextmanager
def watch_network() -> Iterator[bytes]:
    """Detect a TCP connection if a forbidden read escapes the resource policy."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        yield f"http://127.0.0.1:{listener.getsockname()[1]}/module".encode()
        assert select.select([listener], [], [], 0)[0] == []


def run_python(body: str) -> dict[str, Any]:
    namespace: dict[str, Any] = {}
    exec(compile(body, "documentation example", "exec"), namespace)
    return namespace


def run_cli(body: str, cwd: Path) -> list[subprocess.CompletedProcess[bytes]]:
    commands = body.replace("\\\n", "").splitlines()
    return [
        subprocess.run(
            ["bash", "--noprofile", "--norc", "-c", command],
            cwd=cwd,
            env={
                "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.defpath)),
                "HOME": str(cwd),
                "TMPDIR": str(cwd),
                "LC_ALL": "C",
                "PYTHONUTF8": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            capture_output=True,
            check=False,
            timeout=30,
        )
        for command in commands
    ]


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


async def upload_files(client: Any, workspace: str, files: dict[str, bytes]) -> None:
    response = await client.call_tool(
        "pyxsd_put_files",
        {
            "workspace_id": workspace,
            "files": [{"path": path, "text": content.decode()} for path, content in files.items()],
        },
    )
    assert not response.is_error, response


async def read_artifact(client: Any, ref: dict[str, Any]) -> bytes:
    from tests.mcp.test_server import structured

    response = await client.call_tool("pyxsd_read_artifact", {"artifact_id": ref["id"]})
    assert not response.is_error, response
    content = base64.b64decode(structured(response)["data"]["data"])
    assert ref["size"] == len(content)
    assert ref["digest"] == hashlib.sha256(content).hexdigest()
    assert b"pyxsd" not in content
    return content


async def assert_artifacts(client: Any, refs: list[dict[str, Any]]) -> None:
    from tests.mcp.test_server import structured

    response = await client.call_tool("pyxsd_list_artifacts", {})
    assert not response.is_error, response
    actual = structured(response)["data"]["artifacts"]
    assert len(actual) == len(refs)
    assert {ref["id"]: ref["kind"] for ref in actual} == {ref["id"]: ref["kind"] for ref in refs}


PYTHON_CASES = {
    "xslt-schemaless": "document",
    "xslt-xsd": "summary",
    "xslt-relax-ng": "summary",
}
CLI_CASES = {
    "xslt-cli-validation": (0, 0, 0, 0, 0),
    "xslt-cli-results": (0, 1, 2, 3),
}
MCP_CASES = ("xslt-mcp-results", "xslt-mcp-source-less")


def test_xslt_example_inventory() -> None:
    separately_executed = {
        "xslt-json": "python",  # Executed by xslt/test_json_documentation.py.
        "xslt-serialization": "python",  # Executed by xslt/test_public_serialization.py.
    }
    assert {name: lang for name, (lang, _) in examples("xslt").items()} == {
        **dict.fromkeys(PYTHON_CASES, "python"),
        **separately_executed,
        **dict.fromkeys(CLI_CASES, "bash"),
        **dict.fromkeys(MCP_CASES, "json"),
    }
    guide = (DOCS / "xslt.md").read_text(encoding="utf-8")
    assert len(PYTHON_CASES) + len(separately_executed) == guide.count("\n```python\n")
    total = 0
    for page in PAGES:
        text = (DOCS / page).read_text(encoding="utf-8")
        count = len(EXAMPLE.findall(text))
        assert text.count("\n[example: ") == count
        total += count
    assert total == len(examples("sch")) + len(examples("xslt"))


@pytest.mark.parametrize(("name", "result_name"), PYTHON_CASES.items())
def test_xslt_python(
    name: str, result_name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, body = examples("xslt")[name]
    before = stage(tmp_path)
    monkeypatch.chdir(tmp_path)
    namespace = run_python(body)
    assert namespace[result_name].to_string().strip().encode() == PRINCIPAL
    assert namespace["result"].serialize().encode() == PRINCIPAL
    assert snapshot(tmp_path) == before


def stage(root: Path) -> dict[str, bytes]:
    files = snapshot(FIXTURES)
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return files


@pytest.mark.parametrize(("name", "statuses"), CLI_CASES.items())
def test_xslt_cli(name: str, statuses: tuple[int, ...], tmp_path: Path) -> None:
    _, body = examples("xslt")[name]
    before = stage(tmp_path)
    results = run_cli(body, tmp_path)
    assert [result.returncode for result in results] == list(statuses), results
    if name == "xslt-cli-validation":
        assert [result.stdout for result in results] == [
            b"",
            PRINCIPAL,
            b"<summary>full</summary>",
            PRINCIPAL,
            PRINCIPAL,
        ]
        assert [result.stderr for result in results] == [b""] * 5
        assert snapshot(tmp_path) == {**before, "summary.xml": PRINCIPAL}
    else:
        good, invalid, usage, failure = results
        assert (good.stdout, good.stderr) == (PRINCIPAL, b"")
        assert [result.stdout for result in (invalid, usage, failure)] == [b""] * 3
        assert b"target" in invalid.stderr
        assert b"usage:" in usage.stderr
        assert b"XTDE0040" in failure.stderr
        assert snapshot(tmp_path) == {**before, "results/detail.txt": b"full"}
        assert not (tmp_path / "rejected").exists()

        with watch_network() as uri:
            remote = before["report.xsl"].replace(b"shared/common.xsl", uri)
            (tmp_path / "network.xsl").write_bytes(remote)
            (denied,) = run_cli("pyxsd xslt network.xsl orders.xml --result-dir blocked", tmp_path)
        assert (denied.returncode, denied.stdout) == (3, b"")
        assert b"network" in denied.stderr.lower()
        assert not (tmp_path / "blocked").exists()
        assert snapshot(tmp_path) == {
            **before,
            "results/detail.txt": b"full",
            "network.xsl": remote,
        }


@pytest.mark.parametrize("name", MCP_CASES)
def test_xslt_mcp(name: str, tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    pytest.importorskip("anyio")
    import anyio
    from tests.mcp.test_server import connected, create_workspace, structured

    _, body = examples("xslt")[name]
    request = json.loads(body)
    files = snapshot(FIXTURES)
    working = tmp_path / "client"
    working.mkdir()

    async def scenario() -> None:
        async with connected(tmp_path, enabled_groups={"workspaces", "execution"}) as (
            client,
            services,
        ):
            assert services.settings.execution_backend == "disabled"
            request["workspace_id"] = await create_workspace(client)
            await upload_files(client, request["workspace_id"], files)
            response = await client.call_tool("pyxsd_preview_transform", request)
            assert not response.is_error, structured(response)
            record = structured(response)["data"]
            refs = [record["candidate"], record["report"]]
            report = json.loads(await read_artifact(client, record["report"]))
            if name == "xslt-mcp-results":
                assert record["valid"] is True
                assert record["well_formed"] is True
                assert record["xslt"]["messages"] == [{"text": "Debug output", "terminate": False}]
                assert await read_artifact(client, record["candidate"]) == PRINCIPAL
                empty = {"issues": [], "counts": {"error": 0, "warning": 0}, "suppressed_count": 0}
                assert report == {"source": empty, "target": empty}
                assert await read_artifact(client, record["diff"]) == (
                    b"--- original\n+++ candidate\n@@ -1 +1 @@\n-" + SOURCE + b"+" + PRINCIPAL
                )
                structural = json.loads(await read_artifact(client, record["structural_diff"]))
                changes = structural.pop("changes")
                assert structural == {
                    "available": True,
                    "identity": "positional-expanded-name",
                    "total": 4,
                    "truncated": False,
                }
                assert [
                    (change["before_digest"], change["after_digest"]) for change in changes
                ] == [
                    ("4949f2ab32342d72d313438687157736bd571643461d8950229090c28b4e5f9b", None),
                    ("1914831a37b943b12a4d923b1569a9d89765a4f3e9b4381b66cb63833befa926", None),
                    ("1914831a37b943b12a4d923b1569a9d89765a4f3e9b4381b66cb63833befa926", None),
                    (None, "651584bfbdf3ccc477c6d49cb3c27a9b89282d67df07fc9c8dbe968cf0a47beb"),
                ]
                assert [
                    ([(step["name"], step["index"]) for step in change["path"]], change["kind"])
                    for change in changes
                ] == [
                    ([("orders", 1)], "removed"),
                    ([("orders", 1), ("order", 1)], "removed"),
                    ([("orders", 1), ("order", 2)], "removed"),
                    ([("summary", 1)], "added"),
                ]
                (secondary,) = record["xslt"]["secondary"]
                assert secondary["uri"] == "https://example.test/out/detail.txt"
                assert secondary["serialization"]["method"] == "text"
                assert await read_artifact(client, secondary["artifact"]) == b"full"
                refs.extend([record["diff"], record["structural_diff"], secondary["artifact"]])

                request["transform"]["resources"] = []
                denied = await client.call_tool("pyxsd_preview_transform", request)
                assert denied.is_error
                assert structured(denied)["data"]["fault"]["code"] == "resource_denied"

                with watch_network() as uri:
                    remote = files["report.xsl"].replace(b"shared/common.xsl", uri)
                    await upload_files(client, request["workspace_id"], {"network.xsl": remote})
                    request["transform"]["stylesheet"] = {"path": "network.xsl"}
                    denied = await client.call_tool("pyxsd_preview_transform", request)
                assert denied.is_error
                assert structured(denied)["data"]["fault"]["code"] == "resource_denied"
            else:
                assert record["valid"] is None
                assert record["well_formed"] is None
                assert record["diff"] is None
                assert record["structural_diff"] is None
                assert record["xslt"]["secondary"] == []
                assert report == {"source": None, "target": None}
                assert await read_artifact(client, record["candidate"]) == b"ready"
            await assert_artifacts(client, refs)

    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(working)
        anyio.run(scenario)
    assert list(working.iterdir()) == []
