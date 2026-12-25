"""Real ``uvx`` MCP launch matrix for the shipped ``pyxsd-catalog`` interface.

Both wheels are built locally and launched through ``uvx`` with explicit
wheel paths, so the released packages can never shadow the artifacts under
test. Each scenario runs the documented console script
(``pyxsd-mcp --no-persist``) over framed stdio against the official
``formula/xhtml-pdf@1`` route with a small XHTML package whose stylesheet
lives at ``styles/invoice.css``. The scenarios differ only in the catalog
extra installed into the isolated executor environment and in the executor
configuration keys; the catalog wheel is installed beside pyxsd, so every
scenario exercises the discovered installed catalog with only the document
package files in the workspace.

The matrix fails (never skips) when ``uvx`` is missing or when the test
interpreter lacks the prepared-runner prerequisites: this is the
provisioned-integration proof, not an optional smoke test. Nothing may be
installed as a side effect of an MCP tool call; each scenario snapshots its
working directory (and, after startup, the uv cache) and asserts both are
unchanged apart from the declared artifact store.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zlib
from pathlib import Path

import pytest

pytest.importorskip("mcp")
pytest.importorskip("pydantic")
pytest.importorskip("anyio")
pytest.importorskip("defusedxml")

import anyio
from mcp.client.stdio import stdio_client

from mcp import ClientSession, StdioServerParameters

ROOT = Path(__file__).resolve().parents[2]
NS = "catalog:pyxsd.official"


def _require_bwrap() -> None:
    """Require a bwrap that can create namespaces, or skip only on that host limit."""
    bwrap = shutil.which("bwrap")
    assert bwrap is not None, (
        "real CLI confinement proof needs bwrap on PATH; "
        "install bubblewrap in the provisioned integration environment"
    )
    probe = subprocess.run(
        [
            bwrap,
            "--unshare-all",
            "--ro-bind",
            "/",
            "/",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--",
            "/bin/true",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if probe.returncode == 0:
        return
    detail = (probe.stderr or probe.stdout).strip()
    lowered = detail.lower()
    if "namespace" in lowered or "apparmor" in lowered or "permission denied" in lowered:
        pytest.skip(f"bwrap cannot create namespaces on this host: {detail}")
    pytest.fail(f"bwrap capability probe failed: {detail}")


FORMULA = f"{NS}/formula/xhtml-pdf@1"
WEASY_PROVIDER = f"{NS}/provider/weasyprint@adapter-1"
REPORTLAB_PROVIDER = f"{NS}/provider/xrechnung-reportlab@adapter-1"
UBL_FORMAT = f"{NS}/format/ubl-invoice@1"
IMPLEMENTATION = f"{NS}/implementation/xhtml-pdf-weasyprint@adapter-1"
TRANSFORM = f"{NS}/transform/xhtml-pdf@1"
SOURCE_FORMAT = f"{NS}/format/xhtml-package@1"
PDF_FORMAT = f"{NS}/format/pdf@1"
STREAM_MARKER = b"283.464"  # 10cm page size rendered into the content stream.
ADAPTER_SUMMARY = "Use a Python environment with WeasyPrint and its native libraries available."

XHTML = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Invoice</title>'
    '<link rel="stylesheet" type="text/css" href="styles/invoice.css"/></head>'
    "<body><h1>Invoice INV-42</h1><p>Amount due 336.9</p></body></html>"
)
XHTML_REMOTE_CSS = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Invoice</title>'
    '<link rel="stylesheet" type="text/css" href="styles/invoice.css"/>'
    '<link rel="stylesheet" type="text/css" href="https://pyxsd.invalid/remote.css"/></head>'
    "<body><h1>Invoice INV-42</h1><p>Amount due 336.9</p></body></html>"
)
XHTML_MISSING_CSS = (
    '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Invoice</title>'
    '<link rel="stylesheet" type="text/css" href="styles/missing.css"/></head>'
    "<body><h1>Invoice INV-42</h1><p>Amount due 336.9</p></body></html>"
)
CSS = "@page { size: 10cm 10cm; margin: 0; }\nbody { color: #1f4e79; }\n"


def _require_uvx() -> str:
    found = shutil.which("uvx")
    assert found is not None, (
        "uvx is required for the real MCP launch matrix; install uv "
        "(https://docs.astral.sh/uv/getting-started/installation/) and rerun"
    )
    return found


def _require_uv() -> str:
    found = shutil.which("uv")
    assert found is not None, (
        "uv is required to build the local wheels for the MCP launch matrix; "
        "install uv (https://docs.astral.sh/uv/getting-started/installation/) and rerun"
    )
    return found


@pytest.fixture(scope="session")
def uvx_path() -> str:
    return _require_uvx()


@pytest.fixture(scope="session")
def wheels(tmp_path_factory):
    directory = tmp_path_factory.mktemp("pyxsd-uvx-wheels")
    uv = _require_uv()
    for project in (ROOT, ROOT / "catalog"):
        completed = subprocess.run(
            [uv, "build", "--wheel", "--out-dir", str(directory), str(project)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert completed.returncode == 0, completed.stderr
    from pyxsd import __version__

    (pyxsd_wheel,) = directory.glob(f"pyxsd-{__version__}-*.whl")
    (catalog_wheel,) = directory.glob("pyxsd_catalog-*.whl")
    assert pyxsd_wheel.is_file() and catalog_wheel.is_file()
    return pyxsd_wheel, catalog_wheel


@pytest.fixture(scope="session")
def uv_cache_dir(tmp_path_factory):
    directory = tmp_path_factory.mktemp("pyxsd-uvx-cache")
    return directory


@pytest.fixture(scope="session")
def cli_wrapper(tmp_path_factory):
    """A confinement-ready ``weasyprint`` wrapper exec'ing the test interpreter."""
    directory = tmp_path_factory.mktemp("pyxsd-weasyprint-cli")
    wrapper = directory / "weasyprint"
    wrapper.write_text(
        "#!/bin/sh\n"
        "export DYLD_FALLBACK_LIBRARY_PATH=/opt/homebrew/lib:/usr/local/lib\n"
        f'exec "{sys.executable}" -m weasyprint "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


def _filtered_path(prefix: str = "") -> str:
    """PATH without any directory providing a ``weasyprint`` executable."""
    entries = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        candidate = Path(entry) / "weasyprint"
        if entry and candidate.is_file() and os.access(candidate, os.X_OK):
            continue
        entries.append(entry)
    joined = os.pathsep.join(entries)
    return f"{prefix}{os.pathsep}{joined}" if prefix else joined


def _snapshot(root: Path, *, exclude_pycache: bool = False) -> dict[str, str]:
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            relative = str(path.relative_to(root))
            # Lazy bytecode compilation inside the uv archive is not an
            # install; package/metadata files are what must not change.
            if exclude_pycache and "__pycache__" in path.parts:
                continue
            result[relative] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def _pdf_css_applied(pdf: bytes) -> bool:
    for match in re.finditer(rb"stream\r?\n", pdf):
        end = pdf.find(b"endstream", match.end())
        try:
            decoded = zlib.decompress(pdf[match.end() : end].rstrip(b"\r\n"))
        except zlib.error:
            continue
        if STREAM_MARKER in decoded:
            return True
    return False


def _parameters(uvx_path, wheels, uv_cache_dir, *, extra, backend, env_extra, cwd, provider_env=()):
    pyxsd_wheel, catalog_wheel = wheels
    catalog_spec = f"{catalog_wheel}[{extra}]" if extra else str(catalog_wheel)
    args = [
        "--refresh",
        "--from",
        f"{pyxsd_wheel}[mcp]",
        "--with",
        catalog_spec,
        "pyxsd-mcp",
        "--no-persist",
    ]
    if backend is not None:
        args += ["--execution-backend", backend]
    for provider_id, env_name in provider_env:
        args += ["--provider-env", f"{provider_id}={env_name}"]
    env = {
        "UV_ISOLATED": "1",
        "UV_CACHE_DIR": str(uv_cache_dir),
        "PATH": _filtered_path(),
    }
    if sys.platform == "darwin":
        env["DYLD_FALLBACK_LIBRARY_PATH"] = "/opt/homebrew/lib:/usr/local/lib"
    env.update(env_extra)
    return StdioServerParameters(command=uvx_path, args=args, env=env, cwd=str(cwd))


async def _workspace(client, *, xhtml=XHTML, with_css=True, files=None):
    if files is None:
        files = {"invoice.xhtml": xhtml}
        if with_css:
            files["styles/invoice.css"] = CSS
    created = await client.call_tool("pyxsd_manage_workspace", {"action": "create"})
    workspace = created.structured_content["data"]["id"]
    saved = await client.call_tool(
        "pyxsd_put_files",
        {"workspace_id": workspace, "files": [{"path": p, "text": t} for p, t in files.items()]},
    )
    assert saved.is_error is False, saved
    return workspace


def _common(workspace):
    return {
        "workspace_id": workspace,
        "document": {"path": "invoice.xhtml"},
        "source_format": SOURCE_FORMAT,
        "target_format": PDF_FORMAT,
        "formula": FORMULA,
        "implementation": IMPLEMENTATION,
    }


async def _routes(client, common):
    result = await client.call_tool("pyxsd_pipeline_routes", common)
    assert result.is_error is False, result.structured_content
    return result.structured_content["data"]["routes"]


async def _run(client, common, route_id):
    return await client.call_tool(
        "pyxsd_pipeline_run",
        {**common, "route_id": route_id, "outputs": ["invoice.pdf"]},
    )


def _blocked(routes, implementation=IMPLEMENTATION):
    (candidate,) = [
        item for item in routes["blocked"] if item.get("implementation_id") == implementation
    ]
    return candidate


async def _read_pdf(client, run_result):
    (artifact,) = run_result.structured_content["artifacts"]
    assert artifact["media_type"] == "application/pdf"
    (output,) = run_result.structured_content["data"]["outputs"]
    assert output["name"] == "invoice.pdf"
    assert output["id"] == artifact["id"]
    assert output["digest"] == artifact["digest"]
    read = await client.call_tool("pyxsd_read_artifact", {"artifact_id": artifact["id"]})
    assert read.is_error is False, read.structured_content
    content = base64.b64decode(read.structured_content["data"]["data"])
    assert content.startswith(b"%PDF"), content[:16]
    assert artifact["digest"] == hashlib.sha256(content).hexdigest()
    assert artifact["size"] == len(content)
    return artifact, content


def _fault_summary(result) -> str:
    fault = result.structured_content["data"]["fault"]
    return fault["details"]["error"]["remediation"]["summary"]


def test_uvx_base_catalog_backend_disabled_blocks_without_install(
    tmp_path, uvx_path, wheels, uv_cache_dir
):
    async def scenario():
        cwd = tmp_path / "work"
        cwd.mkdir()
        before_cwd = _snapshot(cwd)
        parameters = _parameters(
            uvx_path, wheels, uv_cache_dir, extra=None, backend=None, env_extra={}, cwd=cwd
        )
        async with (
            stdio_client(parameters) as (read, write),
            ClientSession(read, write) as client,
        ):
            with anyio.fail_after(300):
                await client.initialize()
                before_cache = _snapshot(uv_cache_dir, exclude_pycache=True)
                workspace = await _workspace(client)
                routes = await _routes(client, _common(workspace))
                candidate = _blocked(routes)
                assert routes["available"] == []
                assert [s["transform_id"] for s in candidate["steps"]] == [TRANSFORM]
                (remediation,) = candidate["remediation"]
                assert "pyxsd-catalog" in remediation["summary"]
                run = await _run(client, _common(workspace), candidate["id"])
                assert run.is_error
                assert run.structured_content["artifacts"] == []
                fault = run.structured_content["data"]["fault"]
                assert fault["code"] == "route-blocked"
                assert candidate["id"] in fault["message"]
                assert _fault_summary(run) == remediation["summary"]
                assert _snapshot(uv_cache_dir, exclude_pycache=True) == before_cache
        assert _snapshot(cwd) == before_cwd

    anyio.run(scenario)


def test_uvx_base_catalog_trusted_local_refuses_external_route(
    tmp_path, uvx_path, wheels, uv_cache_dir
):
    async def scenario():
        cwd = tmp_path / "work"
        cwd.mkdir()
        before_cwd = _snapshot(cwd)
        parameters = _parameters(
            uvx_path,
            wheels,
            uv_cache_dir,
            extra=None,
            backend="trusted-local",
            env_extra={},
            cwd=cwd,
        )
        async with (
            stdio_client(parameters) as (read, write),
            ClientSession(read, write) as client,
        ):
            with anyio.fail_after(300):
                await client.initialize()
                before_cache = _snapshot(uv_cache_dir, exclude_pycache=True)
                workspace = await _workspace(client)
                routes = await _routes(client, _common(workspace))
                candidate = _blocked(routes)
                assert routes["available"] == []
                run = await _run(client, _common(workspace), candidate["id"])
                assert run.is_error
                assert run.structured_content["artifacts"] == []
                fault = run.structured_content["data"]["fault"]
                assert fault["code"] == "route-blocked"
                # The trusted executor loaded the adapter but no transport is
                # available: the fault carries the adapter remediation.
                assert _fault_summary(run) == ADAPTER_SUMMARY
                assert _snapshot(uv_cache_dir, exclude_pycache=True) == before_cache
        assert _snapshot(cwd) == before_cwd

    anyio.run(scenario)
    # CLI parity: the same base executor reports the same remediation.
    pyxsd_wheel, catalog_wheel = wheels
    env = {
        "UV_ISOLATED": "1",
        "UV_CACHE_DIR": str(uv_cache_dir),
        "PATH": _filtered_path(),
    }
    completed = subprocess.run(
        [
            uvx_path,
            "--refresh",
            "--from",
            f"{pyxsd_wheel}[mcp]",
            "--with",
            str(catalog_wheel),
            "pyxsd",
            "catalog",
            "check",
            FORMULA,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=300,
    )
    report = completed.stdout.decode("utf-8", "replace")
    assert completed.returncode in (0, 1), completed.stderr.decode("utf-8", "replace")
    assert ADAPTER_SUMMARY in report
    assert "uvx --with 'pyxsd[mcp]' --with 'pyxsd-catalog[weasyprint]' pyxsd-mcp" in report


def test_uvx_weasyprint_extra_trusted_local_in_process_pdf(
    tmp_path, uvx_path, wheels, uv_cache_dir
):
    async def scenario():
        cwd = tmp_path / "work"
        cwd.mkdir()
        before_cwd = _snapshot(cwd)
        parameters = _parameters(
            uvx_path,
            wheels,
            uv_cache_dir,
            extra="weasyprint",
            backend="trusted-local",
            env_extra={},
            cwd=cwd,
            provider_env=[(WEASY_PROVIDER, "PATH")],
        )
        async with (
            stdio_client(parameters) as (read, write),
            ClientSession(read, write) as client,
        ):
            with anyio.fail_after(300):
                await client.initialize()
                before_cache = _snapshot(uv_cache_dir, exclude_pycache=True)
                workspace = await _workspace(client)
                routes = await _routes(client, _common(workspace))
                candidate = _blocked(routes)
                run = await _run(client, _common(workspace), candidate["id"])
                assert run.is_error is False, run.structured_content
                provenance = run.structured_content["data"]["result"]["provenance"]
                assert provenance["transport"] == "in-process"
                assert provenance["step_transports"] == ["in-process"]
                assert provenance["formula_id"] == FORMULA
                assert provenance["implementation_id"] == IMPLEMENTATION
                assert provenance["transform_ids"] == [TRANSFORM]
                assert provenance["route_id"] == candidate["id"]
                _artifact, content = await _read_pdf(client, run)
                assert _pdf_css_applied(content)
                # A package whose declared CSS member is absent fails closed
                # with no partial artifact.
                bare = await _workspace(client, with_css=False)
                bare_routes = await _routes(client, _common(bare))
                bare_run = await _run(client, _common(bare), _blocked(bare_routes)["id"])
                assert bare_run.is_error
                assert bare_run.structured_content["artifacts"] == []
                assert _snapshot(uv_cache_dir, exclude_pycache=True) == before_cache
        assert _snapshot(cwd) == before_cwd

    anyio.run(scenario)


def test_uvx_separate_cli_transport_pdf(tmp_path, uvx_path, wheels, uv_cache_dir, cli_wrapper):
    if sys.platform == "darwin":
        assert Path("/usr/bin/sandbox-exec").is_file(), (
            "real CLI confinement proof needs darwin sandbox-exec at /usr/bin/sandbox-exec"
        )
    elif sys.platform == "linux":
        _require_bwrap()
    else:  # pragma: no cover - supported CI hosts are darwin and linux
        pytest.fail(f"no confinement profile is supported on platform {sys.platform!r}")
    env_extra = {
        "PYXSD_WEASYPRINT_CLI": str(cli_wrapper),
        "PATH": _filtered_path(prefix=str(cli_wrapper.parent)),
    }

    async def scenario():
        cwd = tmp_path / "work"
        cwd.mkdir()
        before_cwd = _snapshot(cwd)
        parameters = _parameters(
            uvx_path,
            wheels,
            uv_cache_dir,
            extra=None,
            backend="trusted-local",
            env_extra=env_extra,
            cwd=cwd,
            provider_env=[(WEASY_PROVIDER, "PYXSD_WEASYPRINT_CLI")],
        )
        async with (
            stdio_client(parameters) as (read, write),
            ClientSession(read, write) as client,
        ):
            with anyio.fail_after(300):
                await client.initialize()
                before_cache = _snapshot(uv_cache_dir, exclude_pycache=True)
                workspace = await _workspace(client)
                routes = await _routes(client, _common(workspace))
                candidate = _blocked(routes)
                run = await _run(client, _common(workspace), candidate["id"])
                assert run.is_error is False, run.structured_content
                provenance = run.structured_content["data"]["result"]["provenance"]
                assert provenance["transport"] == "cli"
                assert provenance["step_transports"] == ["cli"]
                assert provenance["formula_id"] == FORMULA
                assert provenance["implementation_id"] == IMPLEMENTATION
                assert provenance["transform_ids"] == [TRANSFORM]
                assert provenance["route_id"] == candidate["id"]
                _artifact, content = await _read_pdf(client, run)
                # The staged workspace CSS (10cm page) was applied under
                # confinement; the A4 default would render at 595pt.
                assert _pdf_css_applied(content)
                # A stylesheet outside the package is never fetched: package
                # inspection rejects it before the CLI runs, and the
                # conversion fails with no partial artifact.
                remote = await _workspace(client, xhtml=XHTML_REMOTE_CSS)
                remote_routes = await _routes(client, _common(remote))
                remote_run = await _run(client, _common(remote), _blocked(remote_routes)["id"])
                assert remote_run.is_error
                assert remote_run.structured_content["artifacts"] == []
                assert _snapshot(uv_cache_dir, exclude_pycache=True) == before_cache
        assert _snapshot(cwd) == before_cwd

    anyio.run(scenario)


def test_uvx_prepared_runner_transport_pdf(tmp_path, uvx_path, wheels, uv_cache_dir):
    probe_env = dict(os.environ)
    if sys.platform == "darwin":
        probe_env.setdefault("DYLD_FALLBACK_LIBRARY_PATH", "/opt/homebrew/lib:/usr/local/lib")
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import weasyprint, pyxsd_catalog.runners.weasyprint",
        ],
        capture_output=True,
        timeout=60,
        env=probe_env,
    )
    assert probe.returncode == 0, (
        "the prepared-runner scenario needs the test interpreter provisioned with "
        "pyxsd-catalog[weasyprint] (for example `uv pip install 'pyxsd-catalog[weasyprint]'` "
        "in the integration environment); "
        f"stderr: {probe.stderr.decode('utf-8', 'replace')[-500:]}"
    )
    assert Path(sys.executable).is_absolute()
    env_extra = {"PYXSD_RUNNER_PYTHON": sys.executable}

    async def scenario():
        cwd = tmp_path / "work"
        cwd.mkdir()
        before_cwd = _snapshot(cwd)
        parameters = _parameters(
            uvx_path,
            wheels,
            uv_cache_dir,
            extra=None,
            backend="trusted-local",
            env_extra=env_extra,
            cwd=cwd,
            provider_env=[(WEASY_PROVIDER, "PYXSD_RUNNER_PYTHON")],
        )
        async with (
            stdio_client(parameters) as (read, write),
            ClientSession(read, write) as client,
        ):
            with anyio.fail_after(300):
                await client.initialize()
                before_cache = _snapshot(uv_cache_dir, exclude_pycache=True)
                workspace = await _workspace(client)
                routes = await _routes(client, _common(workspace))
                candidate = _blocked(routes)
                run = await _run(client, _common(workspace), candidate["id"])
                assert run.is_error is False, run.structured_content
                provenance = run.structured_content["data"]["result"]["provenance"]
                assert provenance["transport"] == "runner"
                assert provenance["step_transports"] == ["runner"]
                assert provenance["formula_id"] == FORMULA
                assert provenance["implementation_id"] == IMPLEMENTATION
                assert provenance["transform_ids"] == [TRANSFORM]
                assert provenance["route_id"] == candidate["id"]
                _artifact, content = await _read_pdf(client, run)
                assert _pdf_css_applied(content)
                # A runner conversion failure publishes no partial artifact.
                missing = await _workspace(client, xhtml=XHTML_MISSING_CSS, with_css=False)
                missing_routes = await _routes(client, _common(missing))
                missing_run = await _run(client, _common(missing), _blocked(missing_routes)["id"])
                assert missing_run.is_error
                assert missing_run.structured_content["artifacts"] == []
                assert _snapshot(uv_cache_dir, exclude_pycache=True) == before_cache
        assert _snapshot(cwd) == before_cwd

    anyio.run(scenario)


# ---------------------------------------------------------------------------
# Prepared ReportLab route with a verified cached schema-backed input.
# ---------------------------------------------------------------------------

_REPORTLAB_SCHEMA = """<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
    targetNamespace="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
    xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
    elementFormDefault="qualified">
  <xs:element name="Invoice">
    <xs:complexType>
      <xs:sequence>
        <xs:any namespace="##any" processContents="lax" minOccurs="0" maxOccurs="unbounded"/>
      </xs:sequence>
    </xs:complexType>
  </xs:element>
</xs:schema>
"""
_REPORTLAB_INVOICE = """<Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"
 xmlns:cbc="urn:oasis:names:specification:ubl:schema:xsd:CommonBasicComponents-2"
 xmlns:cac="urn:oasis:names:specification:ubl:schema:xsd:CommonAggregateComponents-2">
 <cbc:ID>INV-42</cbc:ID>
 <cbc:IssueDate>2026-01-01</cbc:IssueDate>
 <cbc:DocumentCurrencyCode>EUR</cbc:DocumentCurrencyCode>
 <cac:AccountingSupplierParty><cac:Party><cac:PartyLegalEntity><cbc:RegistrationName>Seller</cbc:RegistrationName></cac:PartyLegalEntity></cac:Party></cac:AccountingSupplierParty>
 <cac:AccountingCustomerParty><cac:Party><cac:PartyLegalEntity><cbc:RegistrationName>Buyer</cbc:RegistrationName></cac:PartyLegalEntity></cac:Party></cac:AccountingCustomerParty>
 <cac:LegalMonetaryTotal><cbc:PayableAmount currencyID="EUR">336.9</cbc:PayableAmount></cac:LegalMonetaryTotal>
</Invoice>
"""
_REPORTLAB_SCHEMA_URL = "https://example.test/reportlab-invoice.xsd"


def _reportlab_manifest() -> str:
    digest = hashlib.sha256(_REPORTLAB_SCHEMA.encode()).hexdigest()
    return f"""catalog_version = 1
manifest_id = "mcp/test_pipeline_uvx_catalog/1"
namespace = "demo"
manifest_revision = "1"

[resources.invoice-schema]
revision = "1"
url = "{_REPORTLAB_SCHEMA_URL}"
media_type = "application/xml"
sha256 = "{digest}"

[schemas.invoice]
revision = "1"
language = "xsd"
resource = "resource/invoice-schema@1"

[profiles.invoice]
revision = "1"
source_format = "catalog:pyxsd.official/format/ubl-invoice@1"
actions = [
  {{ id = "ubl-xsd", kind = "validate", schema = "schema/invoice@1" }},
  {{ id = "ubl", kind = "bind", from = "ubl-xsd", name = "ubl" }},
]
bindings = ["ubl"]

[formulas.invoice-pdf]
revision = "1"
input = "catalog:pyxsd.official/format/ubl-invoice@1"
output = "catalog:pyxsd.official/format/pdf@1"
profile = "profile/invoice@1"
required_bindings = ["ubl"]

[implementations.invoice-pdf-reportlab]
revision = "1"
formula = "formula/invoice-pdf@1"
steps = ["catalog:pyxsd.official/transform/xrechnung-reportlab-pdf@1"]
modes = [
  {{ transport = "in-process", requirements = ["catalog:pyxsd.official/requirement/reportlab-python@1"] }},
  {{ transport = "runner", requirements = ["catalog:pyxsd.official/requirement/reportlab-runner@1"] }},
]
"""


def _seed_verified_cache(server_tmp: Path, *, source_id: str, url: str, content: bytes) -> None:
    """Seed the coordinator's verified cache as an explicit MCP fetch would."""
    (root,) = [path for path in server_tmp.glob("pyxsd-mcp-*") if path.is_dir()]
    cache = root / "pipeline-staging" / "catalog-cache"
    for directory in ("objects/sha256", "members", "metadata", "locks"):
        (cache / directory).mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(content).hexdigest()
    (cache / "objects" / "sha256" / digest).write_bytes(content)
    metadata = {
        "format": 1,
        "origins": [{"chain": [url], "source_id": source_id}],
        "entries": {},
    }
    (cache / "metadata" / f"{digest}.json").write_text(
        json.dumps(metadata, sort_keys=True), encoding="utf-8"
    )


def test_uvx_prepared_reportlab_transport_pdf_with_cached_schema(
    tmp_path, uvx_path, wheels, uv_cache_dir
):
    probe = subprocess.run(
        [sys.executable, "-c", "import reportlab, pyxsd_catalog.runners.reportlab"],
        capture_output=True,
        timeout=60,
    )
    assert probe.returncode == 0, (
        "the prepared ReportLab scenario needs the test interpreter provisioned with "
        "pyxsd-catalog[reportlab]; "
        f"stderr: {probe.stderr.decode('utf-8', 'replace')[-500:]}"
    )
    assert Path(sys.executable).is_absolute()
    server_tmp = tmp_path / "server-tmp"
    server_tmp.mkdir()
    env_extra = {"PYXSD_RUNNER_PYTHON": sys.executable, "TMPDIR": str(server_tmp)}
    transform_id = f"{NS}/transform/xrechnung-reportlab-pdf@1"

    async def scenario():
        cwd = tmp_path / "work"
        cwd.mkdir()
        before_cwd = _snapshot(cwd)
        parameters = _parameters(
            uvx_path,
            wheels,
            uv_cache_dir,
            extra=None,
            backend="trusted-local",
            env_extra=env_extra,
            cwd=cwd,
            provider_env=[(REPORTLAB_PROVIDER, "PYXSD_RUNNER_PYTHON")],
        )
        async with (
            stdio_client(parameters) as (read, write),
            ClientSession(read, write) as client,
        ):
            with anyio.fail_after(300):
                await client.initialize()
                _seed_verified_cache(
                    server_tmp,
                    source_id="catalog.toml",
                    url=_REPORTLAB_SCHEMA_URL,
                    content=_REPORTLAB_SCHEMA.encode(),
                )
                before_cache = _snapshot(uv_cache_dir, exclude_pycache=True)
                workspace = await _workspace(
                    client,
                    files={
                        "catalog.toml": _reportlab_manifest(),
                        "invoice.xml": _REPORTLAB_INVOICE,
                    },
                )
                common = {
                    "workspace_id": workspace,
                    "document": {"path": "invoice.xml"},
                    "catalog_manifests": [{"path": "catalog.toml"}],
                    "source_format": UBL_FORMAT,
                    "target_format": PDF_FORMAT,
                    "formula": "catalog:demo/formula/invoice-pdf@1",
                    "implementation": "catalog:demo/implementation/invoice-pdf-reportlab@1",
                }
                # The installed ReportLab adapter is blocked by the clean
                # worker and trusted-local runs its prepared runner from the
                # verified cached schema bytes carried by the operation grant.
                routes = await _routes(client, common)
                candidate = _blocked(routes, "catalog:demo/implementation/invoice-pdf-reportlab@1")
                run = await _run(client, common, candidate["id"])
                assert run.is_error is False, run.structured_content
                provenance = run.structured_content["data"]["result"]["provenance"]
                assert provenance["transport"] == "runner"
                assert provenance["step_transports"] == ["runner"]
                assert provenance["route_id"] == candidate["id"]
                assert provenance["implementation_id"] == (
                    "catalog:demo/implementation/invoice-pdf-reportlab@1"
                )
                assert transform_id in provenance["adapter_ids"]
                _artifact, content = await _read_pdf(client, run)
                assert len(content) > 1000
                assert _snapshot(uv_cache_dir, exclude_pycache=True) == before_cache
        assert _snapshot(cwd) == before_cwd

    anyio.run(scenario)


# ---------------------------------------------------------------------------
# In-process worker coverage for the package-bag and executor-environment
# seams the uvx matrix exercises end to end. These run inside the test
# interpreter so branch coverage registers in-process.
# ---------------------------------------------------------------------------

_PACKAGE_MANIFEST = """
catalog_version = 1
manifest_id = "mcp/test_pipeline_uvx_catalog/2"
namespace = "demo"
manifest_revision = "1"

[formats.xhtml-package]
revision = "1"
representation = "resource-package"
media_type = "application/vnd.pyxsd.xhtml-package"
package_members = ["invoice.xhtml", "styles/invoice.css"]

[formats.pdf]
revision = "1"
representation = "binary"
media_type = "application/pdf"

[providers.weasyprint]
revision = "1"
kind = "python"
distribution = "not-installed"
entry_point = "demo-weasyprint"
capabilities = ["render.xhtml.pdf"]

[transforms.xhtml-pdf]
revision = "1"
input = "format/xhtml-package@1"
output = "format/pdf@1"
provider = "provider/weasyprint@1"
capability = "render.xhtml.pdf"

[formulas.xhtml-pdf]
revision = "1"
input = "format/xhtml-package@1"
output = "format/pdf@1"

[implementations.xhtml-pdf-demo]
revision = "1"
formula = "formula/xhtml-pdf@1"
steps = ["transform/xhtml-pdf@1"]
modes = [{transport = "in-process"}]
"""
_PACKAGE_SOURCE = "catalog:demo/format/xhtml-package@1"
_PACKAGE_TARGET = "catalog:demo/format/pdf@1"
_PACKAGE_FORMULA = "catalog:demo/formula/xhtml-pdf@1"
_PACKAGE_IMPLEMENTATION = "catalog:demo/implementation/xhtml-pdf-demo@1"


def _package_scene(tmp_path, *, with_css):
    from tests.mcp.test_pipeline_worker import make_scene

    files = {
        "catalog.toml": _PACKAGE_MANIFEST.encode(),
        "invoice.xhtml": XHTML.encode(),
    }
    if with_css:
        files["styles/invoice.css"] = CSS.encode()
    # make_scene seeds demo invoice files; drop them so the capture holds
    # exactly the package under test.
    scene = make_scene(
        tmp_path, files=files, drop=("invoice.xml", "invoice.xsd", "view.xsl", "hint.xsd")
    )
    from tests.mcp.test_pipeline_worker import make_config

    config = make_config(
        scene,
        document="invoice.xhtml",
        source_format=_PACKAGE_SOURCE,
        target_format=_PACKAGE_TARGET,
        formula=_PACKAGE_FORMULA,
        implementation=_PACKAGE_IMPLEMENTATION,
    )
    return scene, config


def test_worker_composes_the_captured_xhtml_package(tmp_path):
    from tests.mcp.test_pipeline_worker import make_operation

    from pyxsd.formats.xhtml import inspect_xhtml_package
    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.pipeline_worker import _build_scene

    scene, config = _package_scene(tmp_path, with_css=True)
    operation = make_operation(scene, config, "routes")
    built = _build_scene(operation, Limits(enforced=True, workers=1))
    # The package every transport consumes is composed at intake: its primary
    # bytes are the fixed serialization of the retained tree, never the raw
    # file a transport would otherwise serialize on its own.
    assert built.intake_error is None
    inspection = inspect_xhtml_package(built.document)
    assert inspection.member_path == "invoice.xhtml"
    assert inspection.base_uri == "https://pyxsd.invalid/invoice.xhtml"
    assert inspection.primary_bytes.startswith(b"\xef\xbb\xbf<!DOCTYPE html>")
    assert inspection.primary_bytes != XHTML.encode()
    assert built.document.resources is not None
    members = {member.uri: member.read_bytes() for member in built.document.resources.resources}
    assert members == {
        "invoice.xhtml": inspection.primary_bytes,
        "styles/invoice.css": CSS.encode(),
    }


def test_worker_defers_a_missing_package_stylesheet_to_the_run(tmp_path):
    from tests.mcp.test_pipeline_worker import make_operation

    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.pipeline_worker import _build_scene

    scene, config = _package_scene(tmp_path, with_css=False)
    operation = make_operation(scene, config, "routes")
    built = _build_scene(operation, Limits(enforced=True, workers=1))
    # An absent stylesheet leaves the raw package inspectable and listable.
    # The located error is raised for the run instead of a renderer guessing.
    assert built.intake_error is not None
    assert built.intake_error.fault.code == "invalid_package"
    assert "links stylesheet 'styles/invoice.css'" in str(built.intake_error)
    assert built.document.resources is not None
    members = {member.uri for member in built.document.resources.resources}
    assert members == {"invoice.xhtml"}


def test_worker_executor_environment_is_only_operator_provider_slices(tmp_path, monkeypatch):
    from tests.mcp.test_pipeline_worker import make_operation

    from pyxsd.mcp.config import Limits
    from pyxsd.mcp.execution import ProviderEnvironmentSlice
    from pyxsd.mcp.pipeline_worker import _build_scene

    monkeypatch.setenv("OPERATOR_PROVIDER_SETTING", "/prepared/value")
    scene, config = _package_scene(tmp_path, with_css=True)
    operation = make_operation(scene, config, "routes")
    official = (
        "catalog:pyxsd.official/provider/weasyprint@adapter-1",
        "pyxsd-catalog",
        "weasyprint",
    )
    other = (
        "catalog:pyxsd.official/provider/xrechnung-reportlab@adapter-1",
        "pyxsd-catalog",
        "xrechnung-reportlab",
    )
    grants = (
        ProviderEnvironmentSlice(
            provider_id=official[0],
            distribution=official[1],
            entry_point=official[2],
            environment={"OPERATOR_PROVIDER_SETTING": "/prepared/value"},
        ),
    )
    built = _build_scene(
        operation,
        Limits(enforced=True, workers=1),
        trusted=True,
        provider_environment=grants,
    )
    slices = built.pipeline._providers._environment
    assert slices[official[0]]["OPERATOR_PROVIDER_SETTING"] == "/prepared/value"
    assert "OPERATOR_PROVIDER_SETTING" not in slices[other[0]]
    assert slices[official[0]]["PATH"]
    assert "OPERATOR_PROVIDER_SETTING" not in slices["catalog:demo/provider/weasyprint@1"]
    # The clean worker never receives executor configuration.
    clean = _build_scene(operation, Limits(enforced=True, workers=1))
    assert dict(clean.pipeline._providers._environment) == {}
