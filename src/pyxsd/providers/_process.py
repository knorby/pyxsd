"""Run one trusted executable with a curated environment and bounded output."""

from __future__ import annotations

import os
import selectors
import signal
import stat
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from io import BufferedIOBase
from math import isfinite
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast

__all__ = [
    "ConfinementProfile",
    "LocalInvocation",
    "LocalProcessError",
    "ProcessCancelledError",
    "ProcessLimitError",
    "ProcessLimits",
    "ProcessResult",
    "ProcessSpawnError",
    "ProcessTimeoutError",
    "confine_local",
    "run_local",
]

_POLL_SECONDS = 0.05
_READ_CHUNK_BYTES = 65_536
_JOIN_GRACE_SECONDS = 1.0


class LocalProcessError(Exception):
    """A local process could not be run or did not stay within its limits."""


class ProcessSpawnError(LocalProcessError):
    """The executable or workspace is missing, invalid, or not runnable."""


class ProcessLimitError(LocalProcessError):
    """A stream exceeded its byte limit."""


class ProcessTimeoutError(LocalProcessError):
    """The process exceeded its time budget."""


class ProcessCancelledError(LocalProcessError):
    """The caller cancelled the process before it finished."""


@dataclass(frozen=True, slots=True)
class ProcessLimits:
    """Bounded budgets for one local process run.

    ``timeout_seconds`` is a finite number greater than zero.
    ``max_stdout_bytes`` and ``max_stderr_bytes`` are positive integers.
    Stdout and stderr are bounded independently.

    :raises TypeError: A timeout is not a number, or a byte limit is not an
        integer.
    :raises ValueError: The timeout is not finite or positive, or a byte
        limit is not positive.
    """

    timeout_seconds: float = 30.0
    max_stdout_bytes: int = 16 * 1024 * 1024
    max_stderr_bytes: int = 1024 * 1024

    def __post_init__(self) -> None:
        timeout = self.timeout_seconds
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise TypeError("timeout_seconds must be a finite number greater than 0")
        try:
            seconds = float(timeout)
        except OverflowError as error:
            raise TypeError("timeout_seconds must be a finite number greater than 0") from error
        if not isfinite(seconds) or seconds <= 0:
            raise ValueError("timeout_seconds must be a finite number greater than 0")
        object.__setattr__(self, "timeout_seconds", seconds)
        for name in ("max_stdout_bytes", "max_stderr_bytes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be a positive integer")
            if value <= 0:
                raise ValueError(f"{name} must be a positive integer")


@dataclass(frozen=True, slots=True)
class LocalInvocation:
    """One already-resolved executable invocation with a curated environment.

    ``executable`` is a nonblank absolute path. ``argv`` holds the arguments
    after the executable; no shell is ever used. ``workspace`` is the child's
    working directory. ``environment`` is snapshotted and is the child's
    entire environment, never merged with the parent environment.
    ``enforcement`` is a nonblank token naming the confinement profile the
    caller has already applied; :func:`run_local` records it in errors but
    does not itself sandbox the child. With ``input_mode="file"``,
    ``input_name`` is a safe basename staged under the workspace and the
    exact argv token ``"{input}"`` is replaced with its absolute path.

    :raises TypeError: A field has the wrong type.
    :raises ValueError: A field is blank, contains a NUL, is not absolute,
        or ``input_name`` is not a safe basename in file mode.
    """

    executable: str
    argv: tuple[str, ...]
    workspace: Path
    environment: Mapping[str, str]
    enforcement: str
    input_mode: Literal["stdin", "file"] = "stdin"
    input_name: str = "input"

    def __post_init__(self) -> None:
        if not isinstance(self.executable, str):
            raise TypeError("executable must be a string path")
        if not self.executable.strip() or "\x00" in self.executable:
            raise ValueError("executable must be a nonblank absolute path without NUL")
        if not Path(self.executable).is_absolute():
            raise ValueError("executable must be a nonblank absolute path without NUL")
        if not isinstance(self.argv, tuple):
            raise TypeError("argv must be a tuple of strings")
        for item in self.argv:
            if not isinstance(item, str):
                raise TypeError("argv must be a tuple of strings")
            if not item.strip() or "\x00" in item:
                raise ValueError("argv items must be nonblank strings without NUL")
        if not isinstance(self.workspace, Path):
            raise TypeError("workspace must be a path")
        if "\x00" in str(self.workspace):
            raise ValueError("workspace must be a path without NUL")
        if not isinstance(self.environment, Mapping):
            raise TypeError("environment must be a mapping of strings")
        for key, value in self.environment.items():
            if not isinstance(key, str):
                raise TypeError("environment keys must be nonblank strings")
            if not key.strip() or "=" in key or "\x00" in key:
                raise ValueError("environment keys must be nonblank and contain no '=' or NUL")
            if not isinstance(value, str):
                raise TypeError("environment values must be strings")
            if "\x00" in value:
                raise ValueError("environment values must not contain NUL")
        object.__setattr__(self, "environment", MappingProxyType(dict(self.environment)))
        if not isinstance(self.enforcement, str):
            raise TypeError("enforcement must be a nonblank string token")
        if not self.enforcement.strip() or "\x00" in self.enforcement:
            raise ValueError("enforcement must be a nonblank string token without NUL")
        if not isinstance(self.input_mode, str):
            raise TypeError("input_mode must be 'stdin' or 'file'")
        if self.input_mode not in ("stdin", "file"):
            raise ValueError("input_mode must be 'stdin' or 'file'")
        if self.input_mode == "file":
            if not isinstance(self.input_name, str):
                raise TypeError("input_name must be a safe basename")
            if (
                not self.input_name.strip()
                or "\x00" in self.input_name
                or "/" in self.input_name
                or "\\" in self.input_name
                or self.input_name in {".", ".."}
            ):
                raise ValueError("input_name must be a safe basename")


@dataclass(frozen=True, slots=True)
class ProcessResult:
    """The captured outcome of one finished local process.

    A nonzero return code is data, not an error. ``timed_out`` and
    ``cancelled`` default to false; :func:`run_local` raises instead of
    returning a timed-out or cancelled outcome.
    """

    returncode: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    cancelled: bool = False


def _suffix(spec: LocalInvocation) -> str:
    return f" (enforcement={spec.enforcement!r})"


def _resolve_executable(spec: LocalInvocation) -> Path:
    candidate = Path(spec.executable)
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        raise ProcessSpawnError(
            f"executable {candidate} cannot be resolved{_suffix(spec)}: {error}"
        ) from error
    if not resolved.is_file():
        raise ProcessSpawnError(f"executable {resolved} is not a regular file{_suffix(spec)}")
    if not os.access(resolved, os.X_OK):
        raise ProcessSpawnError(f"executable {resolved} is not executable{_suffix(spec)}")
    return resolved


def _resolve_workspace(spec: LocalInvocation) -> Path:
    try:
        resolved = spec.workspace.resolve(strict=True)
    except OSError as error:
        raise ProcessSpawnError(
            f"workspace {spec.workspace} cannot be resolved{_suffix(spec)}: {error}"
        ) from error
    if not resolved.is_dir():
        raise ProcessSpawnError(f"workspace {resolved} is not a directory{_suffix(spec)}")
    return resolved


def _stage_input(spec: LocalInvocation, workspace: Path, data: bytes) -> Path:
    path = workspace / spec.input_name
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_TRUNC
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        with os.fdopen(os.open(path, flags, 0o644), "wb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ProcessSpawnError(f"input path {path} is not a regular file{_suffix(spec)}")
            os.fchmod(stream.fileno(), 0o644)
            stream.write(data)
    except ProcessSpawnError:
        raise
    except OSError as error:
        raise ProcessSpawnError(
            f"input cannot be staged at {path}{_suffix(spec)}: {error}"
        ) from error
    return path


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    if hasattr(os, "killpg"):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except OSError:
            pass
    proc.kill()


def _read_stream(
    stream: BufferedIOBase,
    name: str,
    limit: int,
    chunks: list[bytes],
    limit_hit: list[tuple[str, int]],
    stopped: threading.Event,
) -> None:
    selector = selectors.DefaultSelector()
    selector.register(stream.fileno(), selectors.EVENT_READ)
    try:
        total = 0
        while not stopped.is_set():
            if not selector.select(timeout=_POLL_SECONDS):
                continue
            chunk = os.read(stream.fileno(), _READ_CHUNK_BYTES)
            if not chunk:
                return
            total += len(chunk)
            if total > limit:
                limit_hit.append((name, limit))
                chunks.clear()
                return
            chunks.append(chunk)
    finally:
        selector.close()


def _write_stdin(stream: BufferedIOBase, data: bytes, feed: bool, stopped: threading.Event) -> None:
    try:
        if feed:
            remaining = memoryview(data)
            descriptor = stream.fileno()
            while remaining and not stopped.is_set():
                try:
                    written = os.write(descriptor, remaining)
                except BlockingIOError:
                    time.sleep(_POLL_SECONDS)
                    continue
                remaining = remaining[written:]
    except BrokenPipeError:
        pass
    finally:
        stream.close()


def _join_threads(threads: tuple[threading.Thread, ...], stopped: threading.Event) -> bool:
    deadline = time.monotonic() + _JOIN_GRACE_SECONDS
    for thread in threads:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    if any(thread.is_alive() for thread in threads):
        stopped.set()
        deadline = time.monotonic() + _JOIN_GRACE_SECONDS
        for thread in threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        return not any(thread.is_alive() for thread in threads)
    return True


def _finish(
    proc: subprocess.Popen[bytes],
    streams: tuple[BufferedIOBase, BufferedIOBase, BufferedIOBase],
    threads: tuple[threading.Thread, ...],
    stopped: threading.Event,
) -> tuple[int, bool]:
    _kill_process_group(proc)
    returncode = proc.wait()
    released = _join_threads(threads, stopped)
    for stream in streams:
        stream.close()
    return returncode, released


def run_local(
    spec: LocalInvocation,
    *,
    input: bytes,
    limits: ProcessLimits,
    cancel: Callable[[], bool] | None = None,
) -> ProcessResult:
    """Run one trusted executable under bounded time, output, and cleanup.

    The child runs without a shell in the resolved workspace with exactly
    ``spec.environment``. Stdin and both output streams are serviced
    concurrently so a full pipe cannot deadlock. Each stream is bounded
    independently; exceeding a limit, exceeding ``timeout_seconds``, or a
    true return from ``cancel`` kills the child's process group, reaps the
    child, and joins every helper thread before raising. Polling happens
    every 50 ms, and joining is bounded: any process group remaining after
    the leader exits is killed first. A nonzero exit returns normally with
    its captured stderr.

    :param spec: The validated invocation to run.
    :param input: Bytes fed to stdin, or staged as a workspace file.
    :param limits: The time and per-stream byte budgets.
    :param cancel: Optional callable polled for caller cancellation.
    :raises TypeError: An argument has the wrong type.
    :raises ProcessSpawnError: The executable or workspace is missing or
        invalid, the input cannot be staged, or the process cannot start.
    :raises ProcessLimitError: A stream exceeded its byte limit.
    :raises ProcessTimeoutError: The time budget expired.
    :raises ProcessCancelledError: ``cancel`` requested cancellation.
    """
    if not isinstance(spec, LocalInvocation):
        raise TypeError("spec must be a LocalInvocation")
    if not isinstance(limits, ProcessLimits):
        raise TypeError("limits must be ProcessLimits")
    if not isinstance(input, bytes):
        raise TypeError("input must be bytes")
    if cancel is not None and not callable(cancel):
        raise TypeError("cancel must be callable or None")
    executable = _resolve_executable(spec)
    workspace = _resolve_workspace(spec)
    arguments = spec.argv
    if spec.input_mode == "file":
        staged = _stage_input(spec, workspace, input)
        arguments = tuple(str(staged) if token == "{input}" else token for token in spec.argv)
    try:
        # Execute the configured path itself, not the resolved target. A venv
        # interpreter is commonly a symlink to a framework or base Python, and
        # some builds (notably macOS framework builds) only discover the venv
        # from the program path passed to exec. The path was validated above
        # and comes from trusted local configuration, so re-resolving it here
        # would discard the interpreter's own environment.
        proc = subprocess.Popen(
            (spec.executable, *arguments),
            shell=False,
            close_fds=True,
            cwd=str(workspace),
            env=dict(spec.environment),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as error:
        raise ProcessSpawnError(
            f"executable {executable} could not be started{_suffix(spec)}: {error}"
        ) from error
    stdin = cast(BufferedIOBase, proc.stdin)
    stdout = cast(BufferedIOBase, proc.stdout)
    stderr = cast(BufferedIOBase, proc.stderr)
    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    limit_hit: list[tuple[str, int]] = []
    stopped = threading.Event()
    threads = (
        threading.Thread(
            target=_read_stream,
            args=(stdout, "stdout", limits.max_stdout_bytes, stdout_chunks, limit_hit, stopped),
            daemon=True,
        ),
        threading.Thread(
            target=_read_stream,
            args=(stderr, "stderr", limits.max_stderr_bytes, stderr_chunks, limit_hit, stopped),
            daemon=True,
        ),
        threading.Thread(
            target=_write_stdin,
            args=(stdin, input, spec.input_mode == "stdin", stopped),
            daemon=True,
        ),
    )
    os.set_blocking(stdin.fileno(), False)
    started: list[threading.Thread] = []
    try:
        for thread in threads:
            thread.start()
            started.append(thread)
    except Exception as error:
        _finish(proc, (stdin, stdout, stderr), threads[: len(started)], stopped)
        raise ProcessSpawnError(
            f"process helper threads could not be started{_suffix(spec)}: {error}"
        ) from error
    failure: str | None = None
    try:
        deadline = time.monotonic() + limits.timeout_seconds
        while True:
            if limit_hit:
                failure = "limit"
                break
            if cancel is not None and cancel():
                failure = "cancelled"
                break
            if proc.poll() is not None:
                break
            if time.monotonic() >= deadline:
                failure = "timeout"
                break
            time.sleep(_POLL_SECONDS)
    except BaseException:
        _finish(proc, (stdin, stdout, stderr), threads, stopped)
        raise
    returncode, released = _finish(proc, (stdin, stdout, stderr), threads, stopped)
    if limit_hit:
        stream_name, stream_limit = limit_hit[0]
        raise ProcessLimitError(
            f"{stream_name} exceeded its {stream_limit}-byte limit{_suffix(spec)}"
        )
    if not released:
        raise ProcessLimitError(f"output pipes were not released{_suffix(spec)}")
    if failure == "timeout":
        raise ProcessTimeoutError(
            f"process exceeded its {limits.timeout_seconds:g}-second timeout{_suffix(spec)}"
        )
    if failure == "cancelled":
        raise ProcessCancelledError(f"process was cancelled{_suffix(spec)}")
    return ProcessResult(
        returncode=returncode,
        stdout=b"".join(stdout_chunks),
        stderr=b"".join(stderr_chunks),
    )


@dataclass(frozen=True, slots=True)
class ConfinementProfile:
    """A caller-defined confinement profile applied around one invocation.

    ``kind`` is a nonblank token recorded as the confined invocation's
    ``enforcement`` (for example ``"sandbox-exec"`` or ``"bwrap"``).
    ``argv_prefix`` is the complete argument prefix placed before the
    original executable; its first item is the confinement executable and
    must be an absolute path. ``environment`` is snapshotted and merged
    over the invocation's curated environment by :func:`confine_local`.
    ``read_roots``, ``write_roots``, and ``denied_roots`` are absolute
    display and diagnostic values only; they never substitute for the
    actual profile text carried in ``argv_prefix``. ``network`` records
    whether the profile permits network access; core records the flag
    without rejecting network-allowing profiles.

    :raises TypeError: A field has the wrong type.
    :raises ValueError: A field is blank, contains a NUL, or a root or the
        first ``argv_prefix`` item is not an absolute path.
    """

    kind: str
    argv_prefix: tuple[str, ...]
    environment: Mapping[str, str]
    read_roots: tuple[str, ...]
    write_roots: tuple[str, ...]
    denied_roots: tuple[str, ...]
    network: bool

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str):
            raise TypeError("kind must be a nonblank string token")
        if not self.kind.strip() or "\x00" in self.kind:
            raise ValueError("kind must be a nonblank string token without NUL")
        if not isinstance(self.argv_prefix, tuple):
            raise TypeError("argv_prefix must be a tuple of strings")
        if not self.argv_prefix:
            raise ValueError("argv_prefix must be a non-empty tuple of strings")
        for item in self.argv_prefix:
            if not isinstance(item, str):
                raise TypeError("argv_prefix must be a tuple of strings")
            if not item.strip() or "\x00" in item:
                raise ValueError("argv_prefix items must be nonblank strings without NUL")
        if not Path(self.argv_prefix[0]).is_absolute():
            raise ValueError("argv_prefix must start with an absolute path")
        if not isinstance(self.environment, Mapping):
            raise TypeError("environment must be a mapping of strings")
        for key, value in self.environment.items():
            if not isinstance(key, str):
                raise TypeError("environment keys must be nonblank strings")
            if not key.strip() or "=" in key or "\x00" in key:
                raise ValueError("environment keys must be nonblank and contain no '=' or NUL")
            if not isinstance(value, str):
                raise TypeError("environment values must be strings")
            if "\x00" in value:
                raise ValueError("environment values must not contain NUL")
        object.__setattr__(self, "environment", MappingProxyType(dict(self.environment)))
        for name in ("read_roots", "write_roots", "denied_roots"):
            roots = getattr(self, name)
            if not isinstance(roots, tuple):
                raise TypeError(f"{name} must be a tuple of strings")
            for item in roots:
                if not isinstance(item, str):
                    raise TypeError(f"{name} must be a tuple of strings")
                if not item.strip() or "\x00" in item:
                    raise ValueError(f"{name} items must be nonblank strings without NUL")
                if not Path(item).is_absolute():
                    raise ValueError(f"{name} items must be absolute paths")
        if type(self.network) is not bool:
            raise TypeError("network must be a bool")


def confine_local(
    invocation: LocalInvocation,
    profile: ConfinementProfile,
    *,
    workspace: Path,
) -> LocalInvocation:
    """Return *invocation* wrapped by *profile* without running anything.

    The confined invocation runs ``profile.argv_prefix`` followed by the
    original executable and argv, with the profile environment merged
    over the invocation environment and ``enforcement`` set to the
    profile kind. Workspace, input mode, and input name are preserved.
    No files are written and no process is started.

    :param invocation: The validated invocation to wrap.
    :param profile: The caller-defined confinement profile.
    :param workspace: The invocation workspace, exactly as constructed.
    :raises TypeError: An argument has the wrong type.
    :raises ValueError: ``workspace`` is not the invocation workspace.
    """
    if not isinstance(invocation, LocalInvocation):
        raise TypeError("invocation must be a LocalInvocation")
    if not isinstance(profile, ConfinementProfile):
        raise TypeError("profile must be a ConfinementProfile")
    if not isinstance(workspace, Path):
        raise TypeError("workspace must be a path")
    if workspace != invocation.workspace:
        raise ValueError("workspace must be the invocation workspace")
    return LocalInvocation(
        executable=profile.argv_prefix[0],
        argv=(*profile.argv_prefix[1:], invocation.executable, *invocation.argv),
        workspace=invocation.workspace,
        environment={**invocation.environment, **profile.environment},
        enforcement=profile.kind,
        input_mode=invocation.input_mode,
        input_name=invocation.input_name,
    )
