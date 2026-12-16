"""Pin the bounded local process interface in ``pyxsd.providers.local``."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import inspect
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import get_type_hints

import pytest

import pyxsd.providers.local as local
from pyxsd.providers import _process
from pyxsd.providers.local import (
    ConfinementProfile,
    LocalInvocation,
    LocalProcessError,
    ProcessCancelledError,
    ProcessLimitError,
    ProcessLimits,
    ProcessResult,
    ProcessSpawnError,
    ProcessTimeoutError,
    confine_local,
    run_local,
)

EXPECTED_ALL = [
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

ECHO_ENV_SCRIPT = (
    "import json, os, sys\n"
    "print(json.dumps({'marker': os.environ.get('PYXSD_MARKER'), "
    "'secret': os.environ.get('PYXSD_TEST_SECRET'), 'keys': sorted(os.environ)}))\n"
    "sys.stdout.write(sys.stdin.read())\n"
)


def _kwargs(tmp_path: Path, script: str, **overrides) -> dict:
    values = {
        "executable": sys.executable,
        "argv": ("-c", script),
        "workspace": tmp_path,
        "environment": {"PYXSD_MARKER": "curated"},
        "enforcement": "test-profile",
    }
    values.update(overrides)
    return values


def _spec(tmp_path: Path, script: str, **overrides) -> LocalInvocation:
    return LocalInvocation(**_kwargs(tmp_path, script, **overrides))


RUNTIME_ENV_KEYS = frozenset({"LC_CTYPE", "__CF_USER_TEXT_ENCODING"})


def _curated_keys(seen: dict) -> set[str]:
    return set(seen["keys"]) - RUNTIME_ENV_KEYS


def _pid(tmp_path: Path) -> int:
    return int((tmp_path / "child.pid").read_text(encoding="utf-8"))


def _try_read_pid(path: Path) -> int | None:
    # The child creates the pid file before writing/flushing the pid, so
    # existence alone is not enough: only a parseable int is ready.
    with contextlib.suppress(FileNotFoundError):
        try:
            return int(path.read_text(encoding="utf-8"))
        except ValueError:
            return None
    return None


def _assert_dead(pid: int) -> None:
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pytest.fail(f"child pid {pid} is still alive for another user")
        time.sleep(0.02)
    pytest.fail(f"child pid {pid} is still alive")


def test_stdin_run_returns_output_and_curated_environment_only(tmp_path, monkeypatch):
    monkeypatch.setenv("PYXSD_TEST_SECRET", "inherited-secret")
    result = run_local(
        _spec(tmp_path, ECHO_ENV_SCRIPT),
        input=b"payload",
        limits=ProcessLimits(),
    )
    assert result.returncode == 0
    assert result.stderr == b""
    assert result.timed_out is False
    assert result.cancelled is False
    seen = json.loads(result.stdout.decode().splitlines()[0])
    assert seen["marker"] == "curated"
    assert seen["secret"] is None
    assert _curated_keys(seen) == {"PYXSD_MARKER"}
    # The echoed stdin follows the JSON line on stdout.
    assert result.stdout.decode().endswith("payload")


def test_environment_is_snapshotted_at_construction(tmp_path):
    environment = {"PYXSD_MARKER": "first"}
    spec = _spec(tmp_path, ECHO_ENV_SCRIPT, environment=environment)
    environment["PYXSD_MARKER"] = "changed"
    environment["PYXSD_EXTRA"] = "late"
    result = run_local(spec, input=b"", limits=ProcessLimits())
    seen = json.loads(result.stdout.decode().splitlines()[0])
    assert seen["marker"] == "first"
    assert _curated_keys(seen) == {"PYXSD_MARKER"}


def test_file_run_stages_input_and_substitutes_exact_token(tmp_path):
    staged = tmp_path / "document.xml"
    staged.write_bytes(b"stale")
    staged.chmod(0o600)
    script = (
        "import json, sys\n"
        "data = open(sys.argv[1], 'rb').read()\n"
        "print(json.dumps({'argv': sys.argv[1], 'data': data.decode()}))\n"
    )
    spec = _spec(
        tmp_path,
        script,
        argv=("-c", script, "{input}"),
        input_mode="file",
        input_name="document.xml",
    )
    result = run_local(spec, input=b"<doc/>", limits=ProcessLimits())
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout.decode())
    assert seen["argv"] == str(tmp_path.resolve() / "document.xml")
    assert seen["data"] == "<doc/>"
    assert staged.read_bytes() == b"<doc/>"
    assert stat.S_IMODE(staged.stat().st_mode) == 0o644


def test_nonzero_exit_returns_result_without_raising(tmp_path):
    script = "import sys\nsys.stderr.write('boom\\n')\nraise SystemExit(3)\n"
    result = run_local(_spec(tmp_path, script), input=b"", limits=ProcessLimits())
    assert result.returncode == 3
    assert result.stdout == b""
    assert result.stderr == b"boom\n"


def test_shell_metacharacters_are_literal_argv(tmp_path):
    script = "import json, sys\nprint(json.dumps(sys.argv[1:]))\n"
    tokens = (";", "&&", "$(touch pwned)", "`touch pwned2`")
    spec = _spec(tmp_path, script, argv=("-c", script, *tokens))
    result = run_local(spec, input=b"", limits=ProcessLimits())
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout.decode()) == list(tokens)
    assert not (tmp_path / "pwned").exists()
    assert not (tmp_path / "pwned2").exists()


def test_early_child_exit_does_not_deadlock_stdin_writer(tmp_path):
    script = "raise SystemExit(3)\n"
    result = run_local(
        _spec(tmp_path, script),
        input=b"x" * (2 * 1024 * 1024),
        limits=ProcessLimits(),
    )
    assert result.returncode == 3


def test_cancel_returning_false_allows_success(tmp_path):
    script = "import sys\nsys.stdout.write('ok')\n"
    result = run_local(
        _spec(tmp_path, script),
        input=b"",
        limits=ProcessLimits(),
        cancel=lambda: False,
    )
    assert result.returncode == 0
    assert result.stdout == b"ok"


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group cleanup")
@pytest.mark.parametrize(
    ("stream", "writer"),
    [
        ("stdout", "sys.stdout.buffer.write(b'x' * 4096); sys.stdout.buffer.flush()"),
        ("stderr", "sys.stderr.buffer.write(b'x' * 4096); sys.stderr.buffer.flush()"),
    ],
)
def test_stream_limit_kills_child(tmp_path, stream, writer):
    script = (
        "import os, sys, time\n"
        "open('child.pid', 'w').write(str(os.getpid()))\n"
        f"{writer}\n"
        "time.sleep(30)\n"
    )
    limits = ProcessLimits(max_stdout_bytes=1234, max_stderr_bytes=1234)
    with pytest.raises(ProcessLimitError) as caught:
        run_local(_spec(tmp_path, script), input=b"", limits=limits)
    message = str(caught.value)
    assert stream in message
    assert "1234" in message
    assert "test-profile" in message
    _assert_dead(_pid(tmp_path))


def test_limit_detected_when_child_exits_after_flooding_stdout(tmp_path):
    script = "import sys\nsys.stdout.buffer.write(b'x' * 4096)\nsys.stdout.buffer.flush()\n"
    with pytest.raises(ProcessLimitError, match="stdout"):
        run_local(
            _spec(tmp_path, script),
            input=b"",
            limits=ProcessLimits(max_stdout_bytes=1234),
        )


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group cleanup")
def test_timeout_kills_sigterm_ignoring_child(tmp_path):
    script = (
        "import os, signal, time\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "open('child.pid', 'w').write(str(os.getpid()))\n"
        "time.sleep(30)\n"
    )
    with pytest.raises(ProcessTimeoutError) as caught:
        run_local(_spec(tmp_path, script), input=b"", limits=ProcessLimits(timeout_seconds=0.3))
    assert "test-profile" in str(caught.value)
    _assert_dead(_pid(tmp_path))


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group cleanup")
def test_timeout_without_killpg_falls_back_to_proc_kill(tmp_path, monkeypatch):
    if not hasattr(os, "killpg"):
        pytest.skip("os.killpg is unavailable on this platform")
    monkeypatch.delattr(os, "killpg")
    script = "import os, time\nopen('child.pid', 'w').write(str(os.getpid()))\ntime.sleep(30)\n"
    with pytest.raises(ProcessTimeoutError):
        run_local(_spec(tmp_path, script), input=b"", limits=ProcessLimits(timeout_seconds=0.3))
    _assert_dead(_pid(tmp_path))


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group cleanup")
def test_timeout_when_killpg_fails_falls_back_to_proc_kill(tmp_path, monkeypatch):
    if not hasattr(os, "killpg"):
        pytest.skip("os.killpg is unavailable on this platform")

    def deny_group(*args, **kwargs):
        raise OSError("no such process group")

    monkeypatch.setattr(os, "killpg", deny_group)
    script = "import os, time\nopen('child.pid', 'w').write(str(os.getpid()))\ntime.sleep(30)\n"
    with pytest.raises(ProcessTimeoutError):
        run_local(_spec(tmp_path, script), input=b"", limits=ProcessLimits(timeout_seconds=0.3))
    _assert_dead(_pid(tmp_path))


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group cleanup")
def test_cancellation_kills_child(tmp_path):
    script = "import os, time\nopen('child.pid', 'w').write(str(os.getpid()))\ntime.sleep(30)\n"

    def cancel() -> bool:
        return (tmp_path / "child.pid").exists()

    with pytest.raises(ProcessCancelledError) as caught:
        run_local(_spec(tmp_path, script), input=b"", limits=ProcessLimits(), cancel=cancel)
    assert "test-profile" in str(caught.value)
    _assert_dead(_pid(tmp_path))


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group cleanup")
def test_cancel_exception_still_cleans_up_child(tmp_path):
    script = "import os, time\nopen('child.pid', 'w').write(str(os.getpid()))\ntime.sleep(30)\n"

    def cancel() -> bool:
        if (tmp_path / "child.pid").exists():
            raise RuntimeError("caller stop")
        return False

    with pytest.raises(RuntimeError, match="caller stop"):
        run_local(_spec(tmp_path, script), input=b"", limits=ProcessLimits(), cancel=cancel)
    _assert_dead(_pid(tmp_path))


def test_missing_executable_raises_spawn_error(tmp_path):
    missing = tmp_path / "missing-python"
    with pytest.raises(ProcessSpawnError) as caught:
        run_local(
            _spec(tmp_path, "pass\n", executable=str(missing)), input=b"", limits=ProcessLimits()
        )
    assert str(missing) in str(caught.value)
    assert "test-profile" in str(caught.value)


def test_non_executable_file_raises_spawn_error(tmp_path):
    tool = tmp_path / "tool"
    tool.write_text("not runnable\n", encoding="utf-8")
    tool.chmod(0o644)
    with pytest.raises(ProcessSpawnError, match="tool"):
        run_local(
            _spec(tmp_path, "pass\n", executable=str(tool)), input=b"", limits=ProcessLimits()
        )


def test_directory_executable_raises_spawn_error(tmp_path):
    with pytest.raises(ProcessSpawnError, match="test-profile"):
        run_local(
            _spec(tmp_path, "pass\n", executable=str(tmp_path)), input=b"", limits=ProcessLimits()
        )


def test_missing_workspace_raises_spawn_error(tmp_path):
    missing = tmp_path / "missing-workspace"
    with pytest.raises(ProcessSpawnError) as caught:
        run_local(
            _spec(tmp_path, "pass\n", workspace=missing),
            input=b"",
            limits=ProcessLimits(),
        )
    assert str(missing) in str(caught.value)
    assert "test-profile" in str(caught.value)


def test_file_workspace_raises_spawn_error(tmp_path):
    workspace = tmp_path / "a-file"
    workspace.write_text("not a directory\n", encoding="utf-8")
    with pytest.raises(ProcessSpawnError, match="test-profile"):
        run_local(
            _spec(tmp_path, "pass\n", workspace=workspace),
            input=b"",
            limits=ProcessLimits(),
        )


def test_popen_oserror_raises_spawn_error(tmp_path, monkeypatch):
    def deny_spawn(*args, **kwargs):
        raise OSError("cannot spawn")

    monkeypatch.setattr(subprocess, "Popen", deny_spawn)
    with pytest.raises(ProcessSpawnError, match="cannot spawn"):
        run_local(_spec(tmp_path, "pass\n"), input=b"", limits=ProcessLimits())


def test_unstageable_input_file_raises_spawn_error(tmp_path):
    (tmp_path / "input").mkdir()
    spec = _spec(
        tmp_path,
        "pass\n",
        argv=("-c", "pass\n", "{input}"),
        input_mode="file",
        input_name="input",
    )
    with pytest.raises(ProcessSpawnError) as caught:
        run_local(spec, input=b"data", limits=ProcessLimits())
    assert "input" in str(caught.value)
    assert "test-profile" in str(caught.value)


@pytest.mark.parametrize(
    ("overrides", "error", "field"),
    [
        ({"timeout_seconds": True}, TypeError, "timeout_seconds"),
        ({"timeout_seconds": "30"}, TypeError, "timeout_seconds"),
        ({"timeout_seconds": 10**400}, TypeError, "timeout_seconds"),
        ({"timeout_seconds": 0}, ValueError, "timeout_seconds"),
        ({"timeout_seconds": -1.0}, ValueError, "timeout_seconds"),
        ({"timeout_seconds": float("inf")}, ValueError, "timeout_seconds"),
        ({"timeout_seconds": float("nan")}, ValueError, "timeout_seconds"),
        ({"max_stdout_bytes": True}, TypeError, "max_stdout_bytes"),
        ({"max_stdout_bytes": 1.5}, TypeError, "max_stdout_bytes"),
        ({"max_stdout_bytes": "16"}, TypeError, "max_stdout_bytes"),
        ({"max_stdout_bytes": 0}, ValueError, "max_stdout_bytes"),
        ({"max_stderr_bytes": True}, TypeError, "max_stderr_bytes"),
        ({"max_stderr_bytes": 2.5}, TypeError, "max_stderr_bytes"),
        ({"max_stderr_bytes": -1}, ValueError, "max_stderr_bytes"),
    ],
)
def test_invalid_process_limits(overrides, error, field):
    with pytest.raises(error, match=field):
        ProcessLimits(**overrides)


@pytest.mark.parametrize(
    ("overrides", "error", "field"),
    [
        ({"executable": 123}, TypeError, "executable"),
        ({"executable": ""}, ValueError, "executable"),
        ({"executable": "relative/python"}, ValueError, "executable"),
        ({"executable": "/tmp/py\x00thon"}, ValueError, "executable"),
        ({"argv": ["-c", "pass"]}, TypeError, "argv"),
        ({"argv": (123,)}, TypeError, "argv"),
        ({"argv": ("",)}, ValueError, "argv"),
        ({"argv": (" ",)}, ValueError, "argv"),
        ({"argv": ("a\x00b",)}, ValueError, "argv"),
        ({"workspace": "relative"}, TypeError, "workspace"),
        ({"environment": [("A", "1")]}, TypeError, "environment"),
        ({"environment": {1: "v"}}, TypeError, "environment"),
        ({"environment": {"": "v"}}, ValueError, "environment"),
        ({"environment": {"A=B": "v"}}, ValueError, "environment"),
        ({"environment": {"A\x00": "v"}}, ValueError, "environment"),
        ({"environment": {"A": 1}}, TypeError, "environment"),
        ({"environment": {"A": "v\x00"}}, ValueError, "environment"),
        ({"enforcement": 123}, TypeError, "enforcement"),
        ({"enforcement": ""}, ValueError, "enforcement"),
        ({"input_mode": 123}, TypeError, "input_mode"),
        ({"input_mode": "pipe"}, ValueError, "input_mode"),
        ({"input_mode": "file", "input_name": 123}, TypeError, "input_name"),
        ({"input_mode": "file", "input_name": ""}, ValueError, "input_name"),
        ({"input_mode": "file", "input_name": "../escape"}, ValueError, "input_name"),
        ({"input_mode": "file", "input_name": "nested/name"}, ValueError, "input_name"),
        ({"input_mode": "file", "input_name": "nested\\name"}, ValueError, "input_name"),
        ({"input_mode": "file", "input_name": ".."}, ValueError, "input_name"),
        ({"input_mode": "file", "input_name": "a\x00b"}, ValueError, "input_name"),
    ],
)
def test_invalid_local_invocation_fields(tmp_path, overrides, error, field):
    kwargs = _kwargs(tmp_path, "pass\n")
    kwargs.update(overrides)
    with pytest.raises(error, match=field):
        LocalInvocation(**kwargs)


def test_workspace_with_nul_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="workspace"):
        _spec(tmp_path, "pass\n", workspace=Path("bad\x00name"))


def test_stdin_mode_tolerates_unused_input_name(tmp_path):
    spec = _spec(tmp_path, "pass\n", input_name="../unused")
    assert spec.input_mode == "stdin"


def test_run_local_argument_types(tmp_path):
    spec = _spec(tmp_path, "pass\n")
    with pytest.raises(TypeError, match="spec"):
        run_local("not-a-spec", input=b"", limits=ProcessLimits())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="limits"):
        run_local(spec, input=b"", limits="not-limits")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="input"):
        run_local(spec, input="text", limits=ProcessLimits())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="cancel"):
        run_local(spec, input=b"", limits=ProcessLimits(), cancel=42)  # type: ignore[arg-type]


def _kill_quietly(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(pid, signal.SIGKILL)


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink staging")
def test_staged_symlink_outside_workspace_is_rejected(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"keep\n")
    outside.chmod(0o600)
    (workspace / "input").symlink_to(outside)
    spec = _spec(
        tmp_path,
        "pass\n",
        workspace=workspace,
        argv=("-c", "pass\n", "{input}"),
        input_mode="file",
        input_name="input",
    )
    with pytest.raises(ProcessSpawnError, match="input"):
        run_local(spec, input=b"escaped", limits=ProcessLimits())
    assert outside.read_bytes() == b"keep\n"
    assert stat.S_IMODE(outside.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX FIFO staging")
def test_staged_fifo_is_rejected_without_blocking(tmp_path):
    os.mkfifo(tmp_path / "input")
    spec = _spec(
        tmp_path,
        "pass\n",
        argv=("-c", "pass\n", "{input}"),
        input_mode="file",
        input_name="input",
    )
    # POSIX may refuse the FIFO at open (ENXIO) or accept it for the fstat
    # check; either way staging fails immediately instead of blocking.
    with pytest.raises(ProcessSpawnError, match=r"input cannot be staged|not a regular file"):
        run_local(spec, input=b"data", limits=ProcessLimits())


def test_staged_non_regular_file_is_rejected_by_fstat(tmp_path, monkeypatch):
    (tmp_path / "input").write_bytes(b"stale")
    real_fstat = os.fstat

    def lying_fstat(descriptor):
        real = real_fstat(descriptor)
        attributes = {name: getattr(real, name) for name in dir(real) if name.startswith("st_")}
        attributes["st_mode"] = stat.S_IFIFO
        return SimpleNamespace(**attributes)

    monkeypatch.setattr(os, "fstat", lying_fstat)
    spec = _spec(
        tmp_path,
        "pass\n",
        argv=("-c", "pass\n", "{input}"),
        input_mode="file",
        input_name="input",
    )
    with pytest.raises(ProcessSpawnError, match="not a regular file"):
        run_local(spec, input=b"data", limits=ProcessLimits())


def test_writer_waits_when_child_is_slow_to_read_stdin(tmp_path):
    script = (
        "import hashlib, sys, time\n"
        "time.sleep(0.6)\n"
        "data = sys.stdin.buffer.read()\n"
        "sys.stdout.write(f'{len(data)}:{hashlib.sha256(data).hexdigest()}')\n"
    )
    payload = b"x" * (1024 * 1024)
    result = run_local(
        _spec(tmp_path, script),
        input=payload,
        limits=ProcessLimits(timeout_seconds=10.0),
    )
    assert result.returncode == 0
    assert result.stderr == b""
    expected = f"{len(payload)}:{hashlib.sha256(payload).hexdigest()}"
    assert result.stdout.decode() == expected


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "fork") or not hasattr(os, "killpg"),
    reason="POSIX fork/killpg process-group cleanup",
)
def test_leader_exit_kills_grandchild_holding_pipes(tmp_path):
    script = (
        "import os, sys, time\n"
        "grandchild = os.fork()\n"
        "if grandchild == 0:\n"
        "    time.sleep(10)\n"
        "    os._exit(0)\n"
        "open('grandchild.pid', 'w').write(str(grandchild))\n"
        "sys.stdout.write('leader-done\\n')\n"
        "sys.stdout.flush()\n"
    )
    grandchild_pid = None
    started = time.monotonic()
    try:
        result = run_local(
            _spec(tmp_path, script),
            input=b"",
            limits=ProcessLimits(timeout_seconds=5.0),
        )
        elapsed = time.monotonic() - started
        grandchild_pid = int((tmp_path / "grandchild.pid").read_text(encoding="utf-8"))
    finally:
        if (tmp_path / "grandchild.pid").exists():
            _kill_quietly(int((tmp_path / "grandchild.pid").read_text(encoding="utf-8")))
    assert result.returncode == 0
    assert result.stdout.startswith(b"leader-done")
    assert elapsed < 5.0
    assert grandchild_pid is not None
    _assert_dead(grandchild_pid)


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "fork") or not hasattr(os, "killpg"),
    reason="POSIX fork/killpg process-group cleanup",
)
def test_escaped_grandchild_pipes_release_on_stop_without_hanging(tmp_path):
    script = (
        "import os, sys, time\n"
        "grandchild = os.fork()\n"
        "if grandchild == 0:\n"
        "    os.setsid()\n"
        "    open('grandchild.pid', 'w').write(str(os.getpid()))\n"
        "    time.sleep(10)\n"
        "    os._exit(0)\n"
        "sys.stdout.write('leader-done\\n')\n"
        "sys.stdout.flush()\n"
    )
    started = time.monotonic()
    try:
        result = run_local(
            _spec(tmp_path, script),
            input=b"",
            limits=ProcessLimits(timeout_seconds=30.0),
        )
    finally:
        pid = _try_read_pid(tmp_path / "grandchild.pid")
        if pid is not None:
            _kill_quietly(pid)
    assert time.monotonic() - started < 5.0
    assert result.returncode == 0
    assert result.stdout.startswith(b"leader-done")


@pytest.mark.skipif(os.name != "posix", reason="POSIX process cleanup")
def test_unreleased_pipes_raise_limit_after_stop_grace(tmp_path, monkeypatch):
    def stuck_reader(*args, **kwargs):
        time.sleep(30)

    monkeypatch.setattr(_process, "_read_stream", stuck_reader)
    script = "import sys\nsys.stdout.write('done\\n')\n"
    started = time.monotonic()
    with pytest.raises(ProcessLimitError, match="not released"):
        run_local(_spec(tmp_path, script), input=b"", limits=ProcessLimits(timeout_seconds=30.0))
    assert time.monotonic() - started < 5.0


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "fork") or not hasattr(os, "killpg"),
    reason="POSIX fork/killpg process-group cleanup",
)
def test_timeout_kills_grandchild_in_same_group(tmp_path):
    script = (
        "import os, time\n"
        "grandchild = os.fork()\n"
        "if grandchild == 0:\n"
        "    open('grandchild.pid', 'w').write(str(os.getpid()))\n"
        "    time.sleep(30)\n"
        "    os._exit(0)\n"
        "open('child.pid', 'w').write(str(os.getpid()))\n"
        "time.sleep(30)\n"
    )
    try:
        with pytest.raises(ProcessTimeoutError):
            run_local(
                _spec(tmp_path, script),
                input=b"",
                limits=ProcessLimits(timeout_seconds=1.0),
            )
    finally:
        for name in ("child.pid", "grandchild.pid"):
            if (tmp_path / name).exists():
                _kill_quietly(int((tmp_path / name).read_text(encoding="utf-8")))
    _assert_dead(_pid(tmp_path))
    _assert_dead(int((tmp_path / "grandchild.pid").read_text(encoding="utf-8")))


@pytest.mark.skipif(os.name != "posix", reason="POSIX process cleanup")
def test_thread_start_failure_kills_and_reaps_child(tmp_path, monkeypatch):
    script = "import os, time\nopen('child.pid', 'w').write(str(os.getpid()))\ntime.sleep(30)\n"
    real_start = threading.Thread.start
    starts = 0

    def flaky_start(thread):
        nonlocal starts
        starts += 1
        if starts == 2:
            deadline = time.monotonic() + 5.0
            while _try_read_pid(tmp_path / "child.pid") is None and time.monotonic() < deadline:
                time.sleep(0.01)
            raise RuntimeError("thread budget exhausted")
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", flaky_start)
    try:
        with pytest.raises(ProcessSpawnError) as caught:
            run_local(_spec(tmp_path, script), input=b"", limits=ProcessLimits())
    finally:
        pid = _try_read_pid(tmp_path / "child.pid")
        if pid is not None:
            _kill_quietly(pid)
    assert "thread budget exhausted" in str(caught.value)
    assert "test-profile" in str(caught.value)
    _assert_dead(_pid(tmp_path))


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink interpreter")
def test_symlinked_interpreter_keeps_configured_venv(tmp_path):
    # A venv interpreter is a symlink to the base python. The configured
    # path must be the executed program: some framework builds only discover
    # pyvenv.cfg from the program path, so executing the resolved target
    # silently drops the venv's site-packages.
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    link = venv / "bin" / "python"
    link.symlink_to(sys.executable)
    base = Path(sys.executable).resolve()
    (venv / "pyvenv.cfg").write_text(
        f"home = {base.parent}\ninclude-system-site-packages = false\n",
        encoding="utf-8",
    )
    script = "import sys\nprint(sys.executable)\nprint(sys.prefix)\n"
    result = run_local(
        _spec(tmp_path, script, executable=str(link)), input=b"", limits=ProcessLimits()
    )
    assert result.returncode == 0, result.stderr
    executable, prefix = result.stdout.decode().splitlines()
    assert executable == str(link)
    assert Path(prefix).resolve() == venv.resolve()


def test_public_exports_are_exact_and_resolve():
    assert local.__all__ == EXPECTED_ALL
    for name in EXPECTED_ALL:
        member = getattr(local, name)
        assert member is getattr(_process, name)
        assert inspect.isclass(member) or inspect.isfunction(member)
        docstring = inspect.cleandoc(member.__doc__ or "")
        assert docstring, name
        summary = docstring.splitlines()[0]
        assert summary.endswith(".")
        get_type_hints(member)


def test_public_defaults_and_result_flags():
    limits = ProcessLimits()
    assert limits.timeout_seconds == 30.0
    assert limits.max_stdout_bytes == 16 * 1024 * 1024
    assert limits.max_stderr_bytes == 1024 * 1024
    invocation_signature = inspect.signature(LocalInvocation)
    assert invocation_signature.parameters["input_mode"].default == "stdin"
    assert invocation_signature.parameters["input_name"].default == "input"
    result = ProcessResult(returncode=0, stdout=b"", stderr=b"")
    assert result.timed_out is False
    assert result.cancelled is False
    assert issubclass(ProcessSpawnError, LocalProcessError)
    assert issubclass(ProcessLimitError, LocalProcessError)
    assert issubclass(ProcessTimeoutError, LocalProcessError)
    assert issubclass(ProcessCancelledError, LocalProcessError)


def test_docs_register_local_module_and_section():
    root = Path(__file__).resolve().parents[2]
    conf = ast.parse((root / "docs" / "conf.py").read_text(encoding="utf-8"))
    (registered,) = (
        statement.value
        for statement in conf.body
        if isinstance(statement, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "PUBLIC_API_MODULES"
            for target in statement.targets
        )
    )
    assert "pyxsd.providers.local" in ast.literal_eval(registered.args[0])
    providers_doc = (root / "docs" / "providers.md").read_text(encoding="utf-8")
    assert "pyxsd.providers.local" in providers_doc
    assert "run_local" in providers_doc
    assert "ConfinementProfile" in providers_doc
    assert "confine_local" in providers_doc


def _profile_kwargs(**overrides):
    values = {
        "kind": "sandbox-exec",
        "argv_prefix": ("/usr/bin/sandbox-exec", "-p", "(version 1)", "--"),
        "environment": {"PYXSD_PROFILE": "1"},
        "read_roots": ("/",),
        "write_roots": ("/tmp/workspace",),
        "denied_roots": ("/tmp/denied",),
        "network": False,
    }
    values.update(overrides)
    return values


def _profile(**overrides) -> ConfinementProfile:
    return ConfinementProfile(**_profile_kwargs(**overrides))


def test_confinement_profile_snapshots_environment(tmp_path):
    environment = {"PYXSD_PROFILE": "first"}
    profile = _profile(environment=environment)
    environment["PYXSD_PROFILE"] = "changed"
    environment["PYXSD_EXTRA"] = "late"
    assert dict(profile.environment) == {"PYXSD_PROFILE": "first"}
    with pytest.raises(TypeError):
        profile.environment["NEW"] = "x"  # type: ignore[index]
    assert profile.kind == "sandbox-exec"
    assert profile.argv_prefix == ("/usr/bin/sandbox-exec", "-p", "(version 1)", "--")
    assert profile.read_roots == ("/",)
    assert profile.write_roots == ("/tmp/workspace",)
    assert profile.denied_roots == ("/tmp/denied",)
    assert profile.network is False


@pytest.mark.parametrize(
    ("overrides", "error", "field"),
    [
        ({"kind": 123}, TypeError, "kind"),
        ({"kind": ""}, ValueError, "kind"),
        ({"kind": " \t"}, ValueError, "kind"),
        ({"kind": "a\x00b"}, ValueError, "kind"),
        ({"argv_prefix": ["/usr/bin/sandbox-exec"]}, TypeError, "argv_prefix"),
        ({"argv_prefix": ()}, ValueError, "argv_prefix"),
        ({"argv_prefix": (123,)}, TypeError, "argv_prefix"),
        ({"argv_prefix": ("",)}, ValueError, "argv_prefix"),
        ({"argv_prefix": ("a\x00b",)}, ValueError, "argv_prefix"),
        ({"argv_prefix": ("relative/sandbox",)}, ValueError, "argv_prefix"),
        ({"argv_prefix": ("/usr/bin/sandbox-exec", "")}, ValueError, "argv_prefix"),
        ({"environment": [("A", "1")]}, TypeError, "environment"),
        ({"environment": {1: "v"}}, TypeError, "environment"),
        ({"environment": {"": "v"}}, ValueError, "environment"),
        ({"environment": {"A=B": "v"}}, ValueError, "environment"),
        ({"environment": {"A\x00": "v"}}, ValueError, "environment"),
        ({"environment": {"A": 1}}, TypeError, "environment"),
        ({"environment": {"A": "v\x00"}}, ValueError, "environment"),
        ({"read_roots": "/tmp/root"}, TypeError, "read_roots"),
        ({"read_roots": (123,)}, TypeError, "read_roots"),
        ({"read_roots": ("",)}, ValueError, "read_roots"),
        ({"read_roots": ("relative/root",)}, ValueError, "read_roots"),
        ({"read_roots": ("/tmp/bad\x00root",)}, ValueError, "read_roots"),
        ({"write_roots": "/tmp/root"}, TypeError, "write_roots"),
        ({"write_roots": (123,)}, TypeError, "write_roots"),
        ({"write_roots": (" ",)}, ValueError, "write_roots"),
        ({"write_roots": ("relative/root",)}, ValueError, "write_roots"),
        ({"denied_roots": "/tmp/root"}, TypeError, "denied_roots"),
        ({"denied_roots": (123,)}, TypeError, "denied_roots"),
        ({"denied_roots": ("",)}, ValueError, "denied_roots"),
        ({"denied_roots": ("relative/root",)}, ValueError, "denied_roots"),
        ({"denied_roots": ("/tmp/bad\x00root",)}, ValueError, "denied_roots"),
        ({"network": 1}, TypeError, "network"),
        ({"network": "no"}, TypeError, "network"),
        ({"network": None}, TypeError, "network"),
    ],
)
def test_invalid_confinement_profile_fields(overrides, error, field):
    with pytest.raises(error, match=field):
        ConfinementProfile(**_profile_kwargs(**overrides))


def test_confine_local_wraps_invocation_and_merges_environment(tmp_path):
    script = "pass\n"
    spec = _spec(
        tmp_path,
        script,
        argv=("-c", script, "{input}"),
        input_mode="file",
        input_name="document.xml",
    )
    profile = _profile(environment={"PYXSD_MARKER": "profile", "PYXSD_EXTRA": "x"})
    confined = confine_local(spec, profile, workspace=tmp_path)
    assert confined.executable == "/usr/bin/sandbox-exec"
    assert confined.argv == (
        "-p",
        "(version 1)",
        "--",
        sys.executable,
        "-c",
        script,
        "{input}",
    )
    assert dict(confined.environment) == {"PYXSD_MARKER": "profile", "PYXSD_EXTRA": "x"}
    assert confined.enforcement == "sandbox-exec"
    assert confined.workspace == tmp_path
    assert confined.input_mode == "file"
    assert confined.input_name == "document.xml"
    # The original invocation is unchanged.
    assert spec.executable == sys.executable
    assert spec.enforcement == "test-profile"
    assert dict(spec.environment) == {"PYXSD_MARKER": "curated"}


def test_confine_local_with_bare_prefix(tmp_path):
    spec = _spec(tmp_path, "pass\n")
    profile = _profile(argv_prefix=("/usr/bin/sandbox-exec",))
    confined = confine_local(spec, profile, workspace=tmp_path)
    assert confined.executable == "/usr/bin/sandbox-exec"
    assert confined.argv == (sys.executable, "-c", "pass\n")


def test_confine_local_records_network_flag_without_rejecting(tmp_path):
    # Core confinement only records the profile; rejecting a network-allowing
    # profile for renderer CLI use is the catalog adapter's decision.
    spec = _spec(tmp_path, "pass\n")
    profile = _profile(kind="custom-profile", network=True)
    confined = confine_local(spec, profile, workspace=tmp_path)
    assert confined.enforcement == "custom-profile"
    assert profile.network is True


def test_confine_local_workspace_must_be_invocation_workspace(tmp_path):
    spec = _spec(tmp_path, "pass\n")
    with pytest.raises(ValueError, match="invocation workspace"):
        confine_local(spec, _profile(), workspace=tmp_path / "elsewhere")


def test_confine_local_argument_types(tmp_path):
    spec = _spec(tmp_path, "pass\n")
    profile = _profile()
    with pytest.raises(TypeError, match="invocation"):
        confine_local("not-a-spec", profile, workspace=tmp_path)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="profile"):
        confine_local(spec, "not-a-profile", workspace=tmp_path)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="workspace"):
        confine_local(spec, profile, workspace="relative")  # type: ignore[arg-type]


def test_confine_local_writes_no_files(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    spec = _spec(workspace, "pass\n", workspace=workspace)
    confine_local(spec, _profile(), workspace=workspace)
    assert list(workspace.iterdir()) == []


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell wrapper")
def test_confined_invocation_runs_through_wrapper(tmp_path):
    wrapper = tmp_path / "wrapper"
    wrapper.write_text('#!/bin/sh\nexec "$@"\n', encoding="utf-8")
    wrapper.chmod(0o700)
    script = "import os, sys\nsys.stdout.write(os.environ.get('PYXSD_MARKER', ''))\n"
    spec = _spec(tmp_path, script)
    profile = _profile(
        kind="wrapper",
        argv_prefix=(str(wrapper),),
        environment={"PYXSD_MARKER": "confined"},
        read_roots=(),
        write_roots=(str(tmp_path),),
        denied_roots=(),
    )
    confined = confine_local(spec, profile, workspace=tmp_path)
    result = run_local(confined, input=b"", limits=ProcessLimits())
    assert result.returncode == 0, result.stderr
    assert result.stdout == b"confined"
