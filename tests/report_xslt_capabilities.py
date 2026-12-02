#!/usr/bin/env python3
"""Generate and check the measured XSLT capability matrix.

Examples::

    python tests/report_xslt_capabilities.py --write
    python tests/report_xslt_capabilities.py --check

``--write`` executes every selected case under every claimed profile and writes
``docs/generated/xslt-capabilities.md``.  ``--check`` executes the same
selection and compares the regenerated document with the checked-in file; a
stale or missing document exits nonzero.  ``--check`` accepts only the default
five-second budget and rejects a non-default ``--timeout`` before running any
case; ``--write`` may use another budget.

The selected cases run with a five-second per-case budget by default and with
``PYXSD_XSLT_OPT=1`` set, so the evidence records the same execution mode for
both commands.  The generated document contains no timestamp, absolute path,
environment-specific order, or library marker.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from tests.xslt.capabilities import (  # noqa: E402
    CAPABILITIES,
    Capability,
    CapabilityError,
    Runner,
    measure_capabilities,
    render_matrix,
    validate_capabilities,
    validate_evidence,
)
from tests.xslt.catalog import CatalogError, load_catalog  # noqa: E402
from tests.xslt.dispositions import Disposition, DispositionError, load_dispositions  # noqa: E402
from tests.xslt.model import TestCase  # noqa: E402
from tests.xslt.suite import SUITE_PROFILES, run_parallel  # noqa: E402

#: The generated matrix, relative to the repository root.
GENERATED_PATH = Path("docs/generated/xslt-capabilities.md")

#: The pinned catalog, relative to the repository root.
CORPUS_PATH = Path("tests/xslt/corpus/catalog.xml")

#: The reviewed residual dispositions, relative to the repository root.
DISPOSITIONS_PATH = Path("tests/xslt/dispositions.toml")

#: Default per-case budget; the generator and check must use the same value.
DEFAULT_TIMEOUT = 5.0


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write",
        action="store_true",
        help="execute the selected cases and write the generated matrix",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help=(
            "execute the selected cases and compare the regenerated matrix; "
            f"requires the default {DEFAULT_TIMEOUT:g}-second budget"
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"per-case budget in seconds (default: {DEFAULT_TIMEOUT:g})",
    )
    parser.add_argument("--jobs", type=int, default=None, help="worker processes")
    return parser.parse_args(argv)


def make_runner(jobs: int | None) -> Runner:
    """An executor over the checked-in profiles with the requested worker count."""

    def runner(
        cases: Sequence[TestCase],
        profile,
        timeout: float,
    ):
        return run_parallel(cases, profile, timeout=timeout, jobs=jobs)

    return runner


def run(
    argv: Sequence[str] | None = None,
    *,
    repo_root: Path = REPO_ROOT,
    entries: Sequence[Capability] | None = None,
    cases: Mapping[str, TestCase] | None = None,
    dispositions: Sequence[Disposition] | None = None,
    runner: Runner | None = None,
) -> int:
    """Generate or check the matrix; return the process exit code."""
    args = parse_args(argv)
    if args.write == args.check:
        print("error: choose exactly one of --write or --check", file=sys.stderr)
        return 2
    if args.timeout <= 0:
        print(f"error: --timeout must be positive, got {args.timeout:g}", file=sys.stderr)
        return 2
    if args.check and args.timeout != DEFAULT_TIMEOUT:
        print(
            f"error: --check is supported only with the default {DEFAULT_TIMEOUT:g}-second "
            f"budget; got {args.timeout:g}",
            file=sys.stderr,
        )
        return 2
    if args.jobs is not None and args.jobs < 1:
        print(f"error: --jobs must be at least 1, got {args.jobs}", file=sys.stderr)
        return 2

    if cases is None:
        try:
            cases = load_catalog(repo_root / CORPUS_PATH).cases
        except (CatalogError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    if entries is None:
        entries = CAPABILITIES
    if dispositions is None:
        try:
            dispositions = load_dispositions(repo_root / DISPOSITIONS_PATH)
        except (DispositionError, OSError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    try:
        validate_capabilities(entries, known_cases=set(cases))
        os.environ["PYXSD_XSLT_OPT"] = "1"
        effective_runner = runner if runner is not None else make_runner(args.jobs)
        measured = measure_capabilities(
            entries,
            cases,
            profiles=SUITE_PROFILES,
            runner=effective_runner,
            timeout=args.timeout,
        )
        for item in measured:
            validate_evidence(item)
        document = render_matrix(
            entries,
            measured,
            dispositions=dispositions,
            timeout=args.timeout,
        )
    except CapabilityError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    path = repo_root / GENERATED_PATH
    if args.write:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(document.encode("utf-8"))
        print(f"wrote {GENERATED_PATH.as_posix()}")
        return 0

    try:
        existing = path.read_bytes()
    except FileNotFoundError:
        print(f"error: {GENERATED_PATH.as_posix()} is missing; run --write", file=sys.stderr)
        return 1
    except OSError as exc:
        print(
            f"error: cannot read {GENERATED_PATH.as_posix()}: {exc.strerror}",
            file=sys.stderr,
        )
        return 1
    if existing != document.encode("utf-8"):
        print(f"{GENERATED_PATH.as_posix()} is stale; run --write", file=sys.stderr)
        return 1
    print(f"{GENERATED_PATH.as_posix()} is current")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return run(argv)


if __name__ == "__main__":  # pragma: no cover - process entry point
    raise SystemExit(main())
