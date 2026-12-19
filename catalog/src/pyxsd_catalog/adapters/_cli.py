"""Confined raw WeasyPrint CLI transport for the catalog WeasyPrint adapter.

This module resolves the ``weasyprint`` executable and its confinement
profile from trusted provider configuration, stages one XHTML package in a
temporary workspace, and runs the CLI once through
:func:`pyxsd.providers.local.run_local` under ``confine_local``. The CLI is
never run unconstrained: when no supported confinement profile resolves
(darwin ``sandbox-exec`` or linux ``bwrap``), the transport is unavailable.
No ``os.environ`` value is merged into the child environment, and the
parent ``PATH`` is never consulted for resolution.

The staged workspace also carries a small runtime hook
(``_cli_hook``/``sitecustomize``) put first on the child's ``PYTHONPATH``.
Inside the WeasyPrint CLI process it resolves packaged member URLs that the
CLI's file-base URL resolution cannot express (root-relative paths and URLs
at the logical package origin) to their staged files, refuses other file
reads, and removes the renderer's ``/Producer`` marker from the PDF. Each PDF
the patched renderer produces is recorded with a per-run activation token and
its digest; the parent refuses any CLI result whose returned PDF does not
match a recorded digest, so an isolated Python or wrapper that skips the
hook—or renders a preview while an unpatched child writes the output—cannot
return an unpatched PDF.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from collections.abc import Iterable, Mapping
from hashlib import sha256
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast

from pyxsd.pipeline.errors import AdapterExecutionError, CapabilityUnavailable, Remediation
from pyxsd.providers.local import (
    ConfinementProfile,
    LocalInvocation,
    LocalProcessError,
    ProcessLimits,
    confine_local,
    run_local,
)

from ._cli_hook import _member_key

if TYPE_CHECKING:
    from pyxsd.pipeline.resources import PipelineResource

__all__ = [
    "build_profile",
    "check_confinement",
    "check_supplied_profile",
    "cli_identity",
    "cli_remediation",
    "confinement_remediation",
    "darwin_profile_text",
    "environment_path",
    "platform_name",
    "probe_cli",
    "profile_digest",
    "profile_remediation",
    "resolve_cli",
    "resolve_profile_file",
    "run_cli_conversion",
]

_ADAPTER_ID = "pyxsd-catalog-weasyprint"
_CAPABILITY = "render.xhtml.pdf"
_DOCS = "https://doc.courtbouillon.org/weasyprint/stable/first_steps.html"
_SANDBOX_EXEC_PATH = "/usr/bin/sandbox-exec"
_WRAPPER_NAME = ".pyxsd-weasyprint-cli"
_OUTPUT_NAME = "output.pdf"
_HOOK_DIR = ".pyxsd-cli-hook"
_HOOK_MODULE = "_cli_hook"
_SITECUSTOMIZE = "sitecustomize.py"
_ACTIVE_NAME = "active"
_RESERVED_NAMES = frozenset({_WRAPPER_NAME, _OUTPUT_NAME, _HOOK_DIR})
_CONVERSION_TIMEOUT_SECONDS = 60.0
_PROBE_TIMEOUT_SECONDS = 5.0
_MAX_STREAM_BYTES = 1 << 20
_MAX_PDF_BYTES = 64 * 1024 * 1024
_DYLD_FALLBACK = "/opt/homebrew/lib:/usr/local/lib"
_UNSET = object()
# A supplied profile is only accepted when it explicitly denies network
# and never allows it (directly, through a sub-operation, or by default).
# Matching is whitespace-insensitive so line-split rules cannot hide.
_NETWORK_ALLOW_RE = re.compile(
    r"\(\s*allow\s+(?:default|network(?:\*|-inbound|-outbound|-bind)?)(?=[\s)])"
)
_NETWORK_DENY_RE = re.compile(r"\(\s*deny\s+network\*(?=[\s)])")


def cli_remediation() -> Remediation:
    """Remediation for a missing WeasyPrint CLI executable."""
    return Remediation(
        "Supply the WeasyPrint CLI executable through provider "
        "paths['weasyprint-cli'], environment['PYXSD_WEASYPRINT_CLI'], or a "
        "'weasyprint' executable on the configured PATH "
        "(environment['PATH']); the worker PATH is never consulted.",
        adapter_id=_ADAPTER_ID,
        capabilities=(_CAPABILITY,),
        configuration_keys=("provider_paths", "environment"),
        documentation_links=(_DOCS,),
    )


def profile_remediation() -> Remediation:
    """Remediation for a missing or unreadable confinement profile file."""
    return Remediation(
        "Supply a confinement profile file through provider "
        "paths['weasyprint-sandbox-profile'] or "
        "environment['PYXSD_WEASYPRINT_SANDBOX_PROFILE'], or use the "
        "default profile on a supported host.",
        adapter_id=_ADAPTER_ID,
        capabilities=(_CAPABILITY,),
        configuration_keys=("provider_paths", "environment"),
        documentation_links=(_DOCS,),
    )


def confinement_remediation() -> Remediation:
    """Remediation when the host has no supported confinement mechanism."""
    return Remediation(
        "The WeasyPrint CLI requires a confinement profile: darwin needs "
        "/usr/bin/sandbox-exec and linux needs bwrap on the configured "
        "PATH. Supply a profile file or use another transport.",
        adapter_id=_ADAPTER_ID,
        capabilities=(_CAPABILITY,),
        configuration_keys=("provider_paths", "environment"),
        documentation_links=(_DOCS,),
    )


def _unavailable(summary: str, remediation: Remediation) -> CapabilityUnavailable:
    return CapabilityUnavailable(
        "capability-unavailable",
        summary,
        adapter_id=_ADAPTER_ID,
        capabilities=(_CAPABILITY,),
        remediation=remediation,
    )


def platform_name() -> str:
    """Return the host platform token used for confinement selection."""
    return sys.platform


def environment_path(environment: Mapping[str, object]) -> str | None:
    """Return the configured ``PATH`` string, or ``None`` when unset."""
    value = environment.get("PATH")
    return value if isinstance(value, str) else None


def _configured_value(
    paths: Mapping[str, object],
    environment: Mapping[str, object],
    path_key: str,
    env_key: str,
) -> object:
    """Return the first configured value for a paths/environment key pair.

    Presence (not truthiness) decides: an explicitly configured empty or
    falsy value still wins over the next source and is then rejected by
    the caller, never silently replaced by a fallback.
    """
    if path_key in paths:
        return paths[path_key]
    if env_key in environment:
        return environment[env_key]
    # The trusted-local executor runs in the configured process environment;
    # a provider context that carries no slice still sees that environment.
    if env_key in os.environ:
        return os.environ[env_key]
    return _UNSET


def cli_identity(path: str) -> tuple[int, int, int, int] | None:
    """Return the stat identity ``(dev, ino, size, mtime_ns)`` of *path*."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def profile_digest(profile_file: str | None) -> str | None:
    """Return the SHA-256 hex digest of a profile file's bytes, if readable."""
    if profile_file is None:
        return None
    try:
        data = Path(profile_file).read_bytes()
    except OSError:
        return None
    return sha256(data).hexdigest()


def _executable_candidate(value: object) -> str | None:
    """Return *value* when it names an executable regular file."""
    if not isinstance(value, str) or not Path(value).is_absolute():
        return None
    candidate = Path(value)
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        return None
    return value


def resolve_cli(paths: Mapping[str, object], environment: Mapping[str, object]) -> str | None:
    """Resolve the WeasyPrint CLI from trusted provider configuration.

    Precedence: ``paths["weasyprint-cli"]``, then
    ``environment["PYXSD_WEASYPRINT_CLI"]``, then a ``weasyprint``
    executable on the configured ``PATH``. A configured but unusable value
    blocks fallback (an explicit override never silently becomes a
    different tool), and the parent process ``PATH`` is never consulted.
    Only an absolute path to an executable regular file resolves.
    """
    configured = _configured_value(paths, environment, "weasyprint-cli", "PYXSD_WEASYPRINT_CLI")
    if configured is not _UNSET:
        return _executable_candidate(configured)
    path_env = environment.get("PATH")
    if not isinstance(path_env, str) or not path_env:
        return None
    return _executable_candidate(shutil.which("weasyprint", path=path_env))


def resolve_profile_file(
    paths: Mapping[str, object], environment: Mapping[str, object]
) -> str | None:
    """Resolve the configured confinement profile file, if any.

    Precedence: ``paths["weasyprint-sandbox-profile"]``, then
    ``environment["PYXSD_WEASYPRINT_SANDBOX_PROFILE"]``. Returns ``None``
    when neither is configured (the platform default profile applies).

    :raises CapabilityUnavailable: A configured profile is not a file.
    """
    configured = _configured_value(
        paths,
        environment,
        "weasyprint-sandbox-profile",
        "PYXSD_WEASYPRINT_SANDBOX_PROFILE",
    )
    if configured is _UNSET:
        return None
    if not isinstance(configured, str) or not Path(configured).is_file():
        raise _unavailable(
            "configured WeasyPrint sandbox profile is not a readable file",
            profile_remediation(),
        )
    return configured


def _sandbox_exec() -> str | None:
    """Return the darwin sandbox executable path when usable."""
    candidate = Path(_SANDBOX_EXEC_PATH)
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return _SANDBOX_EXEC_PATH
    return None


def _bwrap(path_env: str | None) -> str | None:
    """Find ``bwrap`` on the configured PATH string only."""
    if not isinstance(path_env, str) or not path_env:
        return None
    return shutil.which("bwrap", path=path_env)


def check_confinement(profile_file: str | None, path_env: str | None) -> tuple[str, str]:
    """Return the ``(kind, executable)`` confinement pair for this host.

    :raises CapabilityUnavailable: No supported confinement mechanism is
        available (missing ``sandbox-exec`` or ``bwrap``, a supplied
        profile file on linux, or an unsupported platform).
    """
    platform = platform_name()
    if platform == "darwin":
        sandbox = _sandbox_exec()
        if sandbox is None:
            raise _unavailable(
                "darwin sandbox-exec is unavailable for the WeasyPrint CLI",
                confinement_remediation(),
            )
        return ("sandbox-exec", sandbox)
    if platform == "linux":
        if profile_file is not None:
            raise _unavailable(
                "a supplied sandbox profile file requires darwin sandbox-exec; "
                "on linux the default bwrap profile is used",
                profile_remediation(),
            )
        bwrap = _executable_candidate(_bwrap(path_env))
        if bwrap is None:
            raise _unavailable(
                "bwrap is unavailable on the configured PATH for the WeasyPrint CLI",
                confinement_remediation(),
            )
        return ("bwrap", bwrap)
    raise _unavailable(
        f"no confinement profile is supported on platform {platform!r} for the WeasyPrint CLI",
        confinement_remediation(),
    )


def _strip_sbpl_comments(text: str) -> str:
    """Replace SBPL ``;`` comments (outside quoted strings) with whitespace.

    SBPL treats a semicolon comment as a token separator, so
    ``(allow ; note`` + newline + ``network*)`` is one allow rule.
    Normalizing comments to whitespace before matching closes that
    split-token bypass. Semicolons and quotes inside quoted strings, and
    anything inside a comment, keep their SBPL meaning.
    """
    stripped: list[str] = []
    in_string = False
    escaped = False
    commenting = False
    for char in text:
        if commenting:
            if char == "\n":
                commenting = False
                stripped.append(char)
            continue
        if in_string:
            stripped.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
            stripped.append(char)
        elif char == ";":
            commenting = True
            stripped.append(" ")
        else:
            stripped.append(char)
    return "".join(stripped)


def _supplied_profile_network_denied(text: str) -> bool:
    """Report whether *text* explicitly denies network and never allows it.

    Fail closed: after SBPL comments are normalized to whitespace, the
    text must contain a ``(deny network*)`` rule and no allow rule for
    ``default``, ``network*``, or a network sub-operation, regardless of
    whitespace, comments, or rule order. Patterns inside quoted strings
    also match, which can only reject (never accept) a profile.
    """
    normalized = _strip_sbpl_comments(text)
    if _NETWORK_ALLOW_RE.search(normalized):
        return False
    return _NETWORK_DENY_RE.search(normalized) is not None


def check_supplied_profile(profile_file: str) -> None:
    """Reject a supplied profile that cannot be read or does not deny network.

    :raises CapabilityUnavailable: The profile does not explicitly deny
        network access (or allows it), or cannot be read as UTF-8 text.
    """
    try:
        text = Path(profile_file).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _unavailable(
            f"configured WeasyPrint sandbox profile could not be read: {exc}",
            profile_remediation(),
        ) from exc
    if not _supplied_profile_network_denied(text):
        raise _unavailable(
            "configured WeasyPrint sandbox profile does not explicitly deny "
            "network access (or allows network access)",
            confinement_remediation(),
        )


def _sbpl_escape(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def darwin_profile_text(workspace: Path, denied_roots: Iterable[str]) -> str:
    """Render the default darwin ``sandbox-exec`` (SBPL) profile.

    Global reads stay available for system libraries, writes are limited
    to *workspace*, network is denied, and every denied root is denied
    for reads. Workspace and denied roots are canonicalized (resolved)
    and SBPL-escaped. The specific denied subpaths win over the general
    read allow on darwin, independent of rule order.
    """
    lines = ["(version 1)", "(deny default)", "(allow process*)", "(allow sysctl-read)"]
    for denied_root in denied_roots:
        canonical = _sbpl_escape(str(Path(denied_root).resolve()))
        lines.append(f'(deny file-read* (subpath "{canonical}"))')
    lines.append("(allow file-read*)")
    lines.append(f'(allow file-write* (subpath "{_sbpl_escape(str(workspace.resolve()))}"))')
    lines.append("(deny network*)")
    return "\n".join(lines) + "\n"


def build_profile(
    *,
    workspace: Path,
    denied_roots: Iterable[str],
    profile_file: str | None,
    path_env: str | None,
) -> ConfinementProfile:
    """Build the confinement profile for one staged workspace.

    A supplied profile file (darwin only) has its ``{workspace}``,
    ``{denied_root}``, and ``{denied_roots}`` placeholders substituted
    with canonicalized, SBPL-escaped values (inside the operator's
    quoted subpaths; ``{denied_roots}`` expands to one complete
    ``(deny file-read* (subpath ...))`` clause per denied root), then
    must explicitly deny network and never allow it (checked after
    substitution, fail closed). Using the singular ``{denied_root}``
    with more than one denied root is rejected rather than silently
    denying only the first root. Without one, the platform default
    applies: the SBPL text from :func:`darwin_profile_text` on darwin,
    or a ``bwrap`` invocation with the host read-only, the workspace
    writable, denied roots masked with ``--tmpfs``, and network
    unshared on linux. Workspace and denied roots are canonicalized
    (resolved) so every consumer sees one path identity.

    :raises CapabilityUnavailable: No supported confinement is available.
    :raises AdapterExecutionError: A supplied profile cannot be read or
        does not explicitly deny network access.
    """
    workspace = workspace.resolve()
    denied_input = tuple(denied_roots)
    for root in denied_input:
        if not Path(root).is_absolute():
            raise ValueError("denied roots must be absolute paths")
    denied = tuple(str(Path(root).resolve()) for root in denied_input)
    kind, executable = check_confinement(profile_file, path_env)
    if kind == "sandbox-exec":
        if profile_file is not None:
            try:
                text = Path(profile_file).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise AdapterExecutionError(
                    f"WeasyPrint CLI sandbox profile could not be read: {exc}",
                    adapter_id=_ADAPTER_ID,
                    reason="conversion",
                ) from exc
            if "{denied_root}" in text and len(denied) > 1:
                raise AdapterExecutionError(
                    "WeasyPrint CLI sandbox profile uses the singular "
                    "{denied_root} placeholder with multiple denied roots; "
                    "use {denied_roots} so every root is denied",
                    adapter_id=_ADAPTER_ID,
                    reason="conversion",
                )
            denied_clauses = "\n".join(
                f'(deny file-read* (subpath "{_sbpl_escape(root)}"))' for root in denied
            )
            text = (
                text.replace("{workspace}", _sbpl_escape(str(workspace)))
                .replace("{denied_roots}", denied_clauses)
                .replace("{denied_root}", _sbpl_escape(denied[0] if denied else ""))
            )
            if not _supplied_profile_network_denied(text):
                raise AdapterExecutionError(
                    "WeasyPrint CLI sandbox profile does not explicitly deny "
                    "network access (or allows network access); "
                    f"{confinement_remediation().summary}",
                    adapter_id=_ADAPTER_ID,
                    reason="conversion",
                )
        else:
            text = darwin_profile_text(workspace, denied)
        return ConfinementProfile(
            kind=kind,
            argv_prefix=(executable, "-p", text, "--"),
            environment={},
            read_roots=("/",),
            write_roots=(str(workspace),),
            denied_roots=denied,
            network=False,
        )
    argv: list[str] = [executable, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
    for denied_root in denied:
        argv += ["--tmpfs", denied_root]
    argv += [
        "--bind",
        str(workspace),
        str(workspace),
        "--unshare-net",
        "--die-with-parent",
        "--chdir",
        str(workspace),
        "--",
    ]
    return ConfinementProfile(
        kind=kind,
        argv_prefix=tuple(argv),
        environment={},
        read_roots=("/",),
        write_roots=(str(workspace),),
        denied_roots=denied,
        network=False,
    )


def _curated_environment(workspace: Path) -> dict[str, str]:
    """The child environment before any profile merge (never ``os.environ``)."""
    return {
        "TMPDIR": str(workspace / "tmp"),
        "HOME": str(workspace / "home"),
        "XDG_CACHE_HOME": str(workspace / "cache"),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONIOENCODING": "utf-8",
    }


def _prepare_workspace_dirs(workspace: Path) -> None:
    for name in ("tmp", "home", "cache"):
        (workspace / name).mkdir(parents=True, exist_ok=True)


def _write_wrapper(workspace: Path, cli: str) -> Path:
    """Write the executable CLI wrapper setting the dyld fallback path."""
    escaped = cli.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    path = workspace / _WRAPPER_NAME
    path.write_text(
        f'#!/bin/sh\nexport DYLD_FALLBACK_LIBRARY_PATH={_DYLD_FALLBACK}\nexec "{escaped}" "$@"\n',
        encoding="utf-8",
    )
    path.chmod(0o700)
    return path


def _member_parts(uri: object) -> list[str]:
    """Return the path segments of a safe relative member URI."""
    parts = uri.split("/") if isinstance(uri, str) else []
    if (
        not isinstance(uri, str)
        or not uri
        or "\\" in uri
        or "\x00" in uri
        or any(part in {"", ".", ".."} for part in parts)
        or _member_key(uri).partition("/")[0] in _RESERVED_NAMES
    ):
        raise AdapterExecutionError(
            f"WeasyPrint CLI refused unsafe resource URI for staging: {uri!r}; "
            f"{cli_remediation().summary}",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        )
    return parts


def _write_member(workspace: Path, parts: list[str], data: bytes) -> Path:
    target = workspace.joinpath(*parts)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def _stage_resources(workspace: Path, resources: Iterable[PipelineResource]) -> None:
    """Write every resource under its safe relative workspace path."""
    for resource in resources:
        _write_member(workspace, _member_parts(resource.uri), resource.read_bytes())


def _stage_primary(workspace: Path, document_uri: object, xhtml: bytes) -> Path:
    """Write the inspected primary at its own member path.

    The file keeps the member path the package gave it, so a nested primary
    such as ``articles/guide/index.xhtml`` is staged below its directories
    and never renamed to a root-level input document.
    """
    return _write_member(workspace, _member_parts(document_uri), xhtml)


_SITECUSTOMIZE_SOURCE = """import sys

try:
    import _cli_hook

    _cli_hook.configure(
        workspace={workspace!r},
        base_uri={base_uri!r},
        members={members!r},
        activation={activation!r},
    )
    _cli_hook.install()
except BaseException as error:
    sys.stderr.write(f"pyxsd-catalog WeasyPrint CLI hook failed: {{error}}\\n")
    raise SystemExit(1)
"""


def _write_cli_hook(
    workspace: Path, *, base_uri: str, members: dict[str, str | None], activation_token: str
) -> Path:
    """Stage the CLI URL-resolution and metadata hook for this package.

    The returned directory goes on the child's ``PYTHONPATH`` so the CLI's
    Python process imports the generated ``sitecustomize`` at startup. Only
    PDFs produced by the patched renderer record *activation_token* and their
    digest in the marker file the parent checks against ``output.pdf`` after
    the CLI exits.
    """
    directory = workspace / _HOOK_DIR
    directory.mkdir()
    source = Path(__file__).with_name(f"{_HOOK_MODULE}.py").read_text(encoding="utf-8")
    (directory / f"{_HOOK_MODULE}.py").write_text(source, encoding="utf-8")
    activation = (str(directory / _ACTIVE_NAME), activation_token)
    (directory / _SITECUSTOMIZE).write_text(
        _SITECUSTOMIZE_SOURCE.format(
            workspace=str(workspace),
            base_uri=base_uri,
            members=members,
            activation=activation,
        ),
        encoding="utf-8",
    )
    return directory


def _output_limit(budgets: Mapping[str, object]) -> int:
    """Return the validated ``max_output_bytes`` budget (checked pre-invocation)."""
    limit = budgets.get("max_output_bytes", _MAX_PDF_BYTES)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise AdapterExecutionError(
            f"invalid max_output_bytes budget for the WeasyPrint CLI: {limit!r}",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        )
    return limit


def _read_output(workspace: Path, limit: int) -> bytes:
    """Validate and return the produced PDF bytes."""
    output = workspace / _OUTPUT_NAME
    if not output.is_file():
        raise AdapterExecutionError(
            f"WeasyPrint CLI produced no output file; {cli_remediation().summary}",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        )
    try:
        if output.stat().st_size > limit:
            raise AdapterExecutionError(
                f"WeasyPrint CLI output exceeds max_output_bytes={limit}",
                adapter_id=_ADAPTER_ID,
                reason="conversion",
            )
        data = output.read_bytes()
    except OSError as exc:
        raise AdapterExecutionError(
            f"WeasyPrint CLI output could not be read: {exc}",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        ) from exc
    if not data.startswith(b"%PDF"):
        raise AdapterExecutionError(
            "WeasyPrint CLI output does not start with %PDF magic",
            adapter_id=_ADAPTER_ID,
            reason="conversion",
        )
    return data


def _stderr_tail(stderr: bytes) -> str:
    return stderr.decode("utf-8", "replace").strip()[-2000:]


def run_cli_conversion(
    *,
    cli: str,
    profile_file: str | None,
    denied_roots: Iterable[str],
    path_env: str | None,
    base_uri: str,
    document_uri: str,
    document_media_type: str | None,
    xhtml: bytes,
    resources: Iterable[PipelineResource],
    budgets: Mapping[str, object],
) -> bytes:
    """Run the confined CLI once for one inspected XHTML package.

    The workspace stages the primary at its member path, every resource
    under its own safe relative path, the wrapper script, the runtime URL
    hook, and writable ``tmp``/``home``/``cache`` directories. The CLI is
    invoked on the staged primary with that file's own URL as its base. The
    runtime hook supplies the logical base before the renderer resolves
    references, serves same-origin members from the staged files, and refuses
    other file reads. The workspace root alone is writable and remains the
    confinement root even for a nested primary. Exactly one invocation runs. Any
    failure raises :class:`AdapterExecutionError` (or propagates
    :class:`CapabilityUnavailable` when no confinement resolves); there
    is no retry and no fallback to another transport. A successful exit is
    accepted only when the patched renderer recorded its activation token and
    the digest of the exact returned PDF. A
    zero exit whose stderr reports ``Failed to load`` also fails: WeasyPrint
    logs denied or missing resource loads but still exits zero, and a
    package asset failure must not silently produce an unstyled PDF.
    """
    resources = tuple(resources)
    activation_token = token_hex(16)
    with TemporaryDirectory() as temporary:
        # One canonical workspace identity for staging, the invocation,
        # the profile text, and the curated environment alike.
        workspace = Path(temporary).resolve()
        try:
            _stage_resources(workspace, resources)
            primary = _stage_primary(workspace, document_uri, xhtml)
            wrapper = _write_wrapper(workspace, cli)
            hook = _write_cli_hook(
                workspace,
                base_uri=base_uri,
                members={
                    document_uri: document_media_type,
                    **{resource.uri: resource.media_type for resource in resources},
                },
                activation_token=activation_token,
            )
            _prepare_workspace_dirs(workspace)
            output_limit = _output_limit(budgets)
            profile = build_profile(
                workspace=workspace,
                denied_roots=denied_roots,
                profile_file=profile_file,
                path_env=path_env,
            )
            limits = ProcessLimits(
                timeout_seconds=cast(
                    "float", budgets.get("cli_timeout_seconds", _CONVERSION_TIMEOUT_SECONDS)
                ),
                max_stdout_bytes=_MAX_STREAM_BYTES,
                max_stderr_bytes=_MAX_STREAM_BYTES,
            )
            invocation = LocalInvocation(
                executable=str(wrapper),
                argv=(
                    "--base-url",
                    primary.as_uri(),
                    str(primary),
                    str(workspace / _OUTPUT_NAME),
                ),
                workspace=workspace,
                environment={**_curated_environment(workspace), "PYTHONPATH": str(hook)},
                enforcement=profile.kind,
            )
            confined = confine_local(invocation, profile, workspace=workspace)
        except (CapabilityUnavailable, AdapterExecutionError):
            raise
        except (OSError, TypeError, ValueError) as exc:
            raise AdapterExecutionError(
                f"WeasyPrint CLI workspace could not be prepared: {exc}; "
                f"{cli_remediation().summary}",
                adapter_id=_ADAPTER_ID,
                reason="conversion",
            ) from exc
        try:
            result = run_local(confined, input=b"", limits=limits)
        except LocalProcessError as exc:
            raise AdapterExecutionError(
                f"WeasyPrint CLI did not complete: {exc}; {confinement_remediation().summary}",
                adapter_id=_ADAPTER_ID,
                reason="conversion",
            ) from exc
        if result.returncode != 0:
            raise AdapterExecutionError(
                f"WeasyPrint CLI exited with status {result.returncode}: "
                f"{_stderr_tail(result.stderr)}; {cli_remediation().summary}",
                adapter_id=_ADAPTER_ID,
                reason="conversion",
            )
        try:
            recorded = (hook / _ACTIVE_NAME).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            recorded = []
        # Every hooked render appends one ``(token, digest)`` pair. Requiring
        # the exact token proves the hook ran; requiring the returned PDF's
        # digest proves that render, not a preview or an unpatched child,
        # produced output.pdf.
        pairs = list(zip(recorded[0::2], recorded[1::2], strict=False))
        if not any(token == activation_token for token, _digest in pairs):
            raise AdapterExecutionError(
                "WeasyPrint CLI exited without activating the package hook; an "
                "isolated Python or wrapper skipped PYTHONPATH/sitecustomize, so "
                "package references and output metadata cannot be verified: "
                f"{_stderr_tail(result.stderr)}; {cli_remediation().summary}",
                adapter_id=_ADAPTER_ID,
                reason="conversion",
            )
        output = _read_output(workspace, output_limit)
        if not any(
            token == activation_token and digest == sha256(output).hexdigest()
            for token, digest in pairs
        ):
            raise AdapterExecutionError(
                "WeasyPrint CLI returned a PDF that was not produced through the "
                "activated package hook; a preview render or an unpatched child "
                f"process wrote output.pdf: {_stderr_tail(result.stderr)}; "
                f"{cli_remediation().summary}",
                adapter_id=_ADAPTER_ID,
                reason="conversion",
            )
        if b"Failed to load" in result.stderr:
            raise AdapterExecutionError(
                "WeasyPrint CLI could not load a required resource: "
                f"{_stderr_tail(result.stderr)}; {cli_remediation().summary}",
                adapter_id=_ADAPTER_ID,
                reason="conversion",
            )
        return output


def probe_cli(*, cli: str, profile_file: str | None, path_env: str | None) -> bool:
    """Report whether the confined CLI answers ``--version`` successfully.

    The probe runs the same confinement profile and curated environment
    as a conversion but never converts a document. Any failure (profile,
    spawn, limit, timeout, nonzero exit) is reported as ``False``.
    """
    try:
        with TemporaryDirectory() as temporary:
            workspace = Path(temporary).resolve()
            wrapper = _write_wrapper(workspace, cli)
            _prepare_workspace_dirs(workspace)
            profile = build_profile(
                workspace=workspace,
                denied_roots=(),
                profile_file=profile_file,
                path_env=path_env,
            )
            invocation = LocalInvocation(
                executable=str(wrapper),
                argv=("--version",),
                workspace=workspace,
                environment=_curated_environment(workspace),
                enforcement=profile.kind,
            )
            confined = confine_local(invocation, profile, workspace=workspace)
            result = run_local(
                confined,
                input=b"",
                limits=ProcessLimits(
                    timeout_seconds=_PROBE_TIMEOUT_SECONDS,
                    max_stdout_bytes=_MAX_STREAM_BYTES,
                    max_stderr_bytes=_MAX_STREAM_BYTES,
                ),
            )
    except Exception:
        return False
    return result.returncode == 0
