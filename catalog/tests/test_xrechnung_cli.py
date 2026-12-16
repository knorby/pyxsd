"""Installed-CLI acceptance proof for the real XRechnung catalog formula.

Every command runs the installed ``pyxsd`` console script as a subprocess
with captured stdout, stderr, and exit status over the installed catalog,
the verified upstream archives, and the real KoSIT sample invoice. Every
command raises the source-byte budget explicitly because the pinned UBL
archive exceeds the generic ``ResourceLimits`` default. The child
environment prepends a ``sitecustomize`` that refuses IP socket connections
and points the standard proxy variables at a closed port, so a successful
offline run demonstrates that the verified cache supplied every resource.
Nothing here skips: a missing executable, renderer, or pinned asset fails
the run.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import pdf_text

NS = "catalog:pyxsd.official"
FORMULA = f"{NS}/formula/xrechnung-invoice-pdf@1"
DIRECT_IMPLEMENTATION = f"{NS}/implementation/xrechnung-reportlab@1"
CHAINED_IMPLEMENTATION = f"{NS}/implementation/xrechnung-xhtml-weasyprint@1"
PROFILE = f"{NS}/profile/xrechnung-invoice@1"
UBL_FORMAT = f"{NS}/format/ubl-invoice@1"
PDF_FORMAT = f"{NS}/format/pdf@1"
DIRECT_TRANSFORM = f"{NS}/transform/xrechnung-reportlab-pdf@1"
XHTML_TRANSFORM = f"{NS}/transform/ubl-invoice-xhtml@1"
RESOURCES_TRANSFORM = f"{NS}/transform/xhtml-resources@1"
WEASYPRINT_TRANSFORM = f"{NS}/transform/xhtml-pdf@1"
XHTML_FORMAT = f"{NS}/format/xhtml@1"
XHTML_PACKAGE_FORMAT = f"{NS}/format/xhtml-package@1"
XSLT_PROVIDER = f"{NS}/provider/xslt@builtin-1"
XHTML_RESOURCES_PROVIDER = f"{NS}/provider/xhtml-resources@formula-1"
WEASYPRINT_PROVIDER = f"{NS}/provider/weasyprint@adapter-1"
GATE_IDS = ["invoice-valid", "invoice-valid.2", "invoice-valid.3"]

CLI_TIMEOUT = 1500
_CLOSED_PROXY = "http://127.0.0.1:1"
# The pinned UBL 2.3 archive is 69,739,001 bytes; 70,000,000 covers it
# without widening the default member or other resource budgets.
MAX_SOURCE_BYTES = 70_000_000

# A child-only guard: importing this module fails the run on any attempt
# to resolve a host or connect an IP socket. Unix sockets stay available
# for ordinary local process machinery.
_NETWORK_GUARD = '''\
"""Refuse network access from the installed-CLI proof subprocess."""

import socket

_real_connect = socket.socket.connect
_real_connect_ex = socket.socket.connect_ex
_real_getaddrinfo = socket.getaddrinfo


def _deny(*_args, **_kwargs):
    raise OSError("network access is disabled for the installed-CLI proof")


def _guarded_connect(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        _deny()
    return _real_connect(self, address)


def _guarded_connect_ex(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6):
        _deny()
    return _real_connect_ex(self, address)


def _guarded_getaddrinfo(*args, **kwargs):
    _deny()


socket.socket.connect = _guarded_connect
socket.socket.connect_ex = _guarded_connect_ex
socket.getaddrinfo = _guarded_getaddrinfo
'''


def _installed_executable() -> Path:
    """Return the console script installed beside the test interpreter."""
    candidate = Path(sys.executable).with_name("pyxsd")
    if candidate.is_file():
        return candidate
    found = shutil.which("pyxsd")
    assert found is not None, "the pyxsd console script is not installed in this environment"
    return Path(found)


@pytest.fixture(scope="session")
def installed_cli(assets, sample_path, tmp_path_factory):
    """Run the installed ``pyxsd`` script under a proven no-network guard."""
    executable = _installed_executable()
    assert executable.is_file(), f"missing installed pyxsd console script: {executable}"
    guard = tmp_path_factory.mktemp("pyxsd-cli-network-guard")
    (guard / "sitecustomize.py").write_text(_NETWORK_GUARD, encoding="utf-8")

    environment = os.environ.copy()
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = os.pathsep.join(part for part in (str(guard), existing) if part)
    environment["PYTHONUTF8"] = "1"
    for variable in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        environment[variable] = _CLOSED_PROXY
    environment["NO_PROXY"] = ""

    probe = subprocess.run(
        [sys.executable, "-c", "import sitecustomize; print(sitecustomize.__file__)"],
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert probe.returncode == 0, probe.stderr
    assert Path(probe.stdout.strip()).resolve() == (guard / "sitecustomize.py").resolve()

    return SimpleNamespace(
        executable=executable,
        environment=environment,
        cwd=tmp_path_factory.mktemp("pyxsd-cli-work"),
        cache_root=assets.root,
        sample=sample_path,
    )


def _invoke(installed_cli, *args) -> subprocess.CompletedProcess[str]:
    """Run one installed-CLI command with captured streams and exit status."""
    return subprocess.run(
        [str(installed_cli.executable), *(str(arg) for arg in args)],
        cwd=installed_cli.cwd,
        env=installed_cli.environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=CLI_TIMEOUT,
    )


def _failure(completed: subprocess.CompletedProcess[str]) -> str:
    return (
        f"command failed with exit {completed.returncode}\n"
        f"stdout:\n{completed.stdout}\n"
        f"stderr:\n{completed.stderr}"
    )


def _succeeds(installed_cli, *args) -> subprocess.CompletedProcess[str]:
    completed = _invoke(installed_cli, *args)
    assert completed.returncode == 0, _failure(completed)
    return completed


def _json(completed: subprocess.CompletedProcess[str], text: str) -> dict:
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise AssertionError(
            f"expected JSON, got:\n{text}\nfull command output:\n{_failure(completed)}"
        ) from error


def _offline(installed_cli, cache_root=None) -> tuple[str, ...]:
    """Explicit offline cache and source-budget selection shared by every command."""
    root = installed_cli.cache_root if cache_root is None else cache_root
    return (
        "--cache-root",
        str(root),
        "--offline",
        "--max-source-bytes",
        str(MAX_SOURCE_BYTES),
        "--json",
    )


def _listed_route(
    installed_cli, input_path, implementation, *, cache_root=None, available=True
) -> dict:
    """List the single formula route for one implementation through the CLI."""
    completed = _succeeds(
        installed_cli,
        "pipeline",
        "routes",
        input_path,
        "--to",
        PDF_FORMAT,
        "--format",
        UBL_FORMAT,
        "--profile",
        PROFILE,
        "--formula",
        FORMULA,
        "--implementation",
        implementation,
        *_offline(installed_cli, cache_root),
    )
    payload = _json(completed, completed.stdout)
    routes = [*payload["available"], *payload["blocked"]]
    assert len(routes) == 1, (payload["available"], payload["blocked"])
    (route,) = routes
    if available:
        assert route["status"] == "available", route["remediation"]
        assert payload["available"] == [route]
    else:
        assert route["status"] == "blocked", route
        assert payload["blocked"] == [route]
        assert any("not in the verified cache" in item["summary"] for item in route["remediation"])
    assert route["formula_id"] == FORMULA
    assert route["implementation_id"] == implementation
    return route


def _assert_directory(directory: Path, expected: dict[str, bytes]) -> None:
    """Assert a destination directory still holds exactly the named bytes."""
    observed = {path.name: path.read_bytes() for path in sorted(directory.iterdir())}
    assert observed == expected


def _run_direct(
    installed_cli, input_path, route_id, destination, *, cache_root=None, overwrite=False
):
    """Execute the direct ReportLab route through the installed executable."""
    args = [
        "pipeline",
        "run",
        input_path,
        "--to",
        PDF_FORMAT,
        "--format",
        UBL_FORMAT,
        "--profile",
        PROFILE,
        "--formula",
        FORMULA,
        "--implementation",
        DIRECT_IMPLEMENTATION,
        "--route",
        route_id,
        *_offline(installed_cli, cache_root),
        "--output",
        f"invoice={destination}",
    ]
    if overwrite:
        args.append("--overwrite")
    return _invoke(installed_cli, *args)


def _run_chain(
    installed_cli, input_path, transforms, destination, *, cache_root=None, overwrite=False
):
    """Execute the ordered transform chain through the installed executable."""
    args = ["pipeline", "run", input_path, "--to", PDF_FORMAT, "--format", UBL_FORMAT]
    for transform in transforms:
        args += ["--transform", transform]
    args += [
        "--profile",
        PROFILE,
        *_offline(installed_cli, cache_root),
        "--output",
        f"invoice={destination}",
    ]
    if overwrite:
        args.append("--overwrite")
    return _invoke(installed_cli, *args)


def _invalid_invoice(sample_xml: bytes) -> bytes:
    """The pinned sample with both payable amounts changed (XSD-valid, Schematron-invalid)."""
    mutated = sample_xml.replace(b">336.9<", b">999.9<")
    assert mutated != sample_xml and mutated.count(b"999.9") == 2
    return mutated


def test_cli_direct_and_chained_routes_write_real_pdfs_offline(installed_cli, tmp_path):
    """Both real PDF implementations run offline and rerun from the verified cache."""
    direct = _listed_route(installed_cli, installed_cli.sample, DIRECT_IMPLEMENTATION)
    assert [step["transform_id"] for step in direct["steps"]] == [DIRECT_TRANSFORM]
    assert direct["transport"] == "in-process"
    assert direct["gates"] == GATE_IDS

    direct_out = tmp_path / "direct.pdf"
    completed = _run_direct(installed_cli, installed_cli.sample, direct["id"], direct_out)
    assert completed.returncode == 0, _failure(completed)
    payload = _json(completed, completed.stdout)
    assert payload["result"]["validity"] == "valid"
    assert payload["outputs"][0]["name"] == "invoice"
    assert payload["outputs"][0]["path"] == str(direct_out)
    assert payload["outputs"][0]["bytes"] == direct_out.stat().st_size

    direct_pdf = direct_out.read_bytes()
    assert direct_pdf.startswith(b"%PDF") and len(direct_pdf) > 1000
    direct_text = pdf_text(direct_pdf)
    assert "336.90" in direct_text
    assert "[Seller trading name]" in direct_text
    assert "[Buyer name]" in direct_text

    provenance = payload["result"]["provenance"]
    assert provenance["route_id"] == direct["id"]
    assert provenance["formula_id"] == FORMULA
    assert provenance["implementation_id"] == DIRECT_IMPLEMENTATION
    assert provenance["transform_ids"] == [DIRECT_TRANSFORM]
    assert provenance["transport"] == "in-process"
    assert provenance["step_transports"] == ["in-process"]
    assert DIRECT_TRANSFORM in provenance["adapter_ids"]

    chained = _listed_route(installed_cli, installed_cli.sample, CHAINED_IMPLEMENTATION)
    transforms = [step["transform_id"] for step in chained["steps"]]
    assert transforms == [XHTML_TRANSFORM, RESOURCES_TRANSFORM, WEASYPRINT_TRANSFORM]
    assert chained["implementation_id"] == CHAINED_IMPLEMENTATION
    assert chained["transport"] == "in-process"
    assert chained["gates"] == GATE_IDS

    chained_out = tmp_path / "chained.pdf"
    completed = _run_chain(installed_cli, installed_cli.sample, transforms, chained_out)
    assert completed.returncode == 0, _failure(completed)
    payload = _json(completed, completed.stdout)
    assert payload["result"]["validity"] == "valid"
    assert payload["outputs"][0]["name"] == "invoice"
    assert payload["outputs"][0]["path"] == str(chained_out)

    chained_pdf = chained_out.read_bytes()
    assert chained_pdf.startswith(b"%PDF") and len(chained_pdf) > 1000
    chained_text = pdf_text(chained_pdf)
    assert "336.9" in chained_text
    assert "[Seller trading name]" in chained_text
    assert "[Buyer name]" in chained_text
    assert "123456XX" in chained_text

    provenance = payload["result"]["provenance"]
    assert provenance["route_id"]
    assert set(transforms) <= set(provenance["adapter_ids"])
    assert [item["catalog_id"] for item in provenance["intermediate_formats"]] == [
        UBL_FORMAT,
        XHTML_FORMAT,
        XHTML_PACKAGE_FORMAT,
        PDF_FORMAT,
    ]
    probes = {probe["provider_id"]: probe for probe in provenance["provider_probes"]}
    for provider_id, capability in (
        (XSLT_PROVIDER, "transform.xslt"),
        (XHTML_RESOURCES_PROVIDER, "compose.xhtml.resources"),
        (WEASYPRINT_PROVIDER, "render.xhtml.pdf"),
    ):
        assert probes[provider_id]["available"] is True, provider_id
        assert capability in probes[provider_id]["capabilities"], provider_id

    # Both implementations rerun successfully against the same verified
    # cache while the child environment still refuses every network call.
    direct_rerun = tmp_path / "direct-rerun.pdf"
    completed = _run_direct(installed_cli, installed_cli.sample, direct["id"], direct_rerun)
    assert completed.returncode == 0, _failure(completed)
    assert pdf_text(direct_rerun.read_bytes()) == direct_text

    chained_rerun = tmp_path / "chained-rerun.pdf"
    completed = _run_chain(installed_cli, installed_cli.sample, transforms, chained_rerun)
    assert completed.returncode == 0, _failure(completed)
    assert pdf_text(chained_rerun.read_bytes()) == chained_text


def test_cli_generic_target_requires_explicit_route_choice(installed_cli, tmp_path):
    """A target with no route or transform choice is a usage error, not a run."""
    destinations = tmp_path / "destinations"
    destinations.mkdir()
    output = destinations / "invoice.pdf"
    completed = _invoke(
        installed_cli,
        "pipeline",
        "run",
        installed_cli.sample,
        "--to",
        PDF_FORMAT,
        "--format",
        UBL_FORMAT,
        "--profile",
        PROFILE,
        "--formula",
        FORMULA,
        *_offline(installed_cli),
        "--output",
        f"invoice={output}",
    )
    assert completed.returncode == 2, _failure(completed)
    payload = _json(completed, completed.stderr)
    assert payload["error"]["code"] == "ambiguous-route"
    assert payload["error"]["exit_code"] == 2
    assert payload["routes"]["available"]
    assert all(route["status"] == "available" for route in payload["routes"]["available"])
    assert "pipeline routes" in payload["error"]["remediation"]["summary"]
    _assert_directory(destinations, {})


def test_cli_invalid_and_operational_failures_create_no_output(installed_cli, assets, tmp_path):
    """Invalid invoices exit 1 and denied offline resources exit 3 without output."""
    invalid_path = tmp_path / "01.01a-INVOICE_ubl-invalid.xml"
    invalid_path.write_bytes(_invalid_invoice(assets.sample_xml))

    direct = _listed_route(installed_cli, invalid_path, DIRECT_IMPLEMENTATION)
    chained = _listed_route(installed_cli, invalid_path, CHAINED_IMPLEMENTATION)
    assert direct["gates"] == chained["gates"] == GATE_IDS
    transforms = [step["transform_id"] for step in chained["steps"]]

    destinations = tmp_path / "invalid-destinations"
    destinations.mkdir()
    invalid_output = destinations / "invoice.pdf"
    completed = _run_direct(installed_cli, invalid_path, direct["id"], invalid_output)
    assert completed.returncode == 1, _failure(completed)
    payload = _json(completed, completed.stdout)
    assert payload["result"]["validity"] == "invalid"
    assert payload["outputs"] == []
    actions = {action["node_id"]: action for action in payload["result"]["actions"]}
    for action in ("ubl-xsd", "en16931", "xrechnung-rules"):
        assert actions[action]["status"] == "executed", action
    assert actions["ubl-xsd"]["validity"] == "valid"
    assert actions["en16931"]["validity"] == "invalid"
    assert actions["route.transform.0"]["status"] == "blocked"
    _assert_directory(destinations, {})

    invalid_chain_output = destinations / "invoice-chain.pdf"
    completed = _run_chain(installed_cli, invalid_path, transforms, invalid_chain_output)
    assert completed.returncode == 1, _failure(completed)
    payload = _json(completed, completed.stdout)
    assert payload["result"]["validity"] == "invalid"
    assert payload["outputs"] == []
    chained_actions = {action["node_id"]: action for action in payload["result"]["actions"]}
    for action in ("ubl-xsd", "en16931", "xrechnung-rules"):
        assert chained_actions[action]["status"] == "executed", action
        assert chained_actions[action]["validity"] == actions[action]["validity"], action
    assert chained_actions["route.transform.0"]["status"] == "blocked"
    assert "blocked by gate 'invoice-valid.2'" in chained_actions["route.transform.0"]["reason"]
    _assert_directory(destinations, {})

    # An existing destination named with --overwrite stays byte-identical
    # when the run fails before any sink executes.
    existing = destinations / "existing.pdf"
    existing.write_bytes(b"pre-existing destination\n")
    completed = _run_direct(installed_cli, invalid_path, direct["id"], existing, overwrite=True)
    assert completed.returncode == 1, _failure(completed)
    _assert_directory(destinations, {"existing.pdf": b"pre-existing destination\n"})

    # An empty verified cache under the explicit offline policy denies every
    # pinned resource, so both execution styles fail operationally.
    empty_cache = tmp_path / "empty-cache"
    empty_cache.mkdir()
    operational = tmp_path / "operational-destinations"
    operational.mkdir()
    denied_route = _listed_route(
        installed_cli,
        installed_cli.sample,
        DIRECT_IMPLEMENTATION,
        cache_root=empty_cache,
        available=False,
    )
    route_output = operational / "invoice.pdf"
    completed = _run_direct(
        installed_cli,
        installed_cli.sample,
        denied_route["id"],
        route_output,
        cache_root=empty_cache,
    )
    assert completed.returncode == 3, _failure(completed)
    payload = _json(completed, completed.stderr)
    assert payload["error"]["exit_code"] == 3
    assert payload["error"]["code"] in {"route-blocked", "resource-denied"}
    _assert_directory(operational, {})

    chain_output = operational / "invoice-chain.pdf"
    completed = _run_chain(
        installed_cli, installed_cli.sample, transforms, chain_output, cache_root=empty_cache
    )
    assert completed.returncode == 3, _failure(completed)
    payload = _json(completed, completed.stderr)
    assert payload["error"]["exit_code"] == 3
    assert payload["error"]["code"] in {"route-blocked", "resource-denied"}
    _assert_directory(operational, {})

    untouched = operational / "existing.pdf"
    untouched.write_bytes(b"pre-existing operational destination\n")
    completed = _run_chain(
        installed_cli,
        installed_cli.sample,
        transforms,
        untouched,
        cache_root=empty_cache,
        overwrite=True,
    )
    assert completed.returncode == 3, _failure(completed)
    _assert_directory(operational, {"existing.pdf": b"pre-existing operational destination\n"})
