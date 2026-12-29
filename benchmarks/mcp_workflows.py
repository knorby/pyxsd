"""Measure clean-worker schema reuse without inventing release thresholds.

The benchmark reports observable counts and resource figures only. It asserts
the structural cache contract: one compile per cold clean worker, none for a
warm revision, and one after a dependency changes.
"""

import hashlib
import json
import resource
import shutil
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from benchmarks import musicxml_schema

from pyxsd import __version__
from pyxsd.mcp.cache import CompileRequest, SchemaCache
from pyxsd.mcp.captures import CaptureFile, InputCapture, InputPolicyError
from pyxsd.mcp.config import Limits
from pyxsd.mcp.contracts import FileRef, SchemaRef

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "mcp"


def _manifest(root: Path, names: list[str]) -> tuple[CaptureFile, ...]:
    entries = []
    for name in sorted(names):
        content = (root / name).read_bytes()
        entries.append(CaptureFile(name, hashlib.sha256(content).hexdigest(), len(content)))
    return tuple(entries)


def _run(cache: SchemaCache, capture: InputCapture, schema: str, document: str) -> float:
    request = CompileRequest(
        capture=capture,
        schema_ref=SchemaRef(source=FileRef(path=schema)),
        hints=(),
        processor_version=__version__,
    )
    started = time.perf_counter()
    with cache.acquire(request) as compiled:
        parsed = compiled.parse("/workspace/" + document)
        assert parsed.report.error_count == 0
    return (time.perf_counter() - started) * 1000


def _small_fixture_metrics(work: Path, limits: Limits) -> dict[str, object]:
    source = work / "small"
    shutil.copytree(FIXTURE, source)
    names = ["catalog.xsd", "types.xsd", "document.xml"]
    capture = InputCapture("benchmark", 1, source, _manifest(source, names))
    cache = SchemaCache(limits)
    try:
        before = cache.info().misses
        cold_ms = _run(cache, capture, "catalog.xsd", "document.xml")
        cold_compiles = cache.info().misses - before
        before = cache.info().misses
        warm_ms = _run(cache, capture, "catalog.xsd", "document.xml")
        warm_compiles = cache.info().misses - before
        changed = source / "types.xsd"
        changed.write_text(
            changed.read_text(encoding="utf-8").replace(
                "</xs:schema>", "  <!-- dependency revision two -->\n</xs:schema>"
            ),
            encoding="utf-8",
        )
        invalidated = InputCapture("benchmark", 2, source, _manifest(source, names))
        before = cache.info().misses
        invalidated_ms = _run(cache, invalidated, "catalog.xsd", "document.xml")
        invalidated_compiles = cache.info().misses - before
        assert (cold_compiles, warm_compiles, invalidated_compiles) == (1, 0, 1)
        return {
            "dataset": "checked-in-small",
            "files": len(names),
            "cold_ms": round(cold_ms, 3),
            "warm_ms": round(warm_ms, 3),
            "dependency_changed_ms": round(invalidated_ms, 3),
            "cold_compiles": cold_compiles,
            "warm_compiles": warm_compiles,
            "dependency_changed_compiles": invalidated_compiles,
            "cache": cache.info().__dict__,
        }
    finally:
        cache.close()


@contextmanager
def _musicxml_workdir() -> Iterator[tuple[Path, str]]:
    if not musicxml_schema.is_ready(musicxml_schema.CACHE):
        raise FileNotFoundError(musicxml_schema.SETUP_HINT)
    with tempfile.TemporaryDirectory(prefix="musicxml-") as directory:
        root = Path(directory)
        schemas = root / "schema"
        schemas.mkdir()
        for name in musicxml_schema.UPSTREAM_DIGESTS:
            shutil.copyfile(musicxml_schema.CACHE / name, schemas / name)
        (root / "instance.xml").write_bytes(musicxml_schema.INSTANCE)
        yield root, "schema/musicxml.xsd"


def _musicxml_metrics(limits: Limits) -> dict[str, object]:
    try:
        workdir = _musicxml_workdir()
        with workdir as (example, schema_name):
            schema_root = example / "schema"
            names = sorted(
                ["instance.xml"]
                + [str(path.relative_to(example)) for path in schema_root.rglob("*.xsd")]
            )
            capture = InputCapture("benchmark", 1, example, _manifest(example, names))
            cache = SchemaCache(limits)
            try:
                before = cache.info().misses
                cold_ms = _run(cache, capture, schema_name, "instance.xml")
                cold_compiles = cache.info().misses - before
                before = cache.info().misses
                warm_ms = _run(cache, capture, schema_name, "instance.xml")
                warm_compiles = cache.info().misses - before
                assert (cold_compiles, warm_compiles) == (1, 0)
                return {
                    "dataset": "musicxml",
                    "available": True,
                    "instance": "synthetic MusicXML 4.0 schema fixture",
                    "files": len(names),
                    "cold_ms": round(cold_ms, 3),
                    "warm_ms": round(warm_ms, 3),
                    "cold_compiles": cold_compiles,
                    "warm_compiles": warm_compiles,
                    "cache": cache.info().__dict__,
                }
            except InputPolicyError as exc:
                return {
                    "dataset": "musicxml",
                    "available": True,
                    "benchmarked": False,
                    "instance": "synthetic MusicXML 4.0 schema fixture",
                    "reason": f"{type(exc).__name__}: {exc}",
                }
            finally:
                cache.close()
    except FileNotFoundError:
        return {
            "dataset": "musicxml",
            "available": False,
            "reason": musicxml_schema.SETUP_HINT,
        }


def main() -> int:
    limits = Limits(workers=1)
    with tempfile.TemporaryDirectory(prefix="pyxsd-mcp-benchmark-") as directory:
        metrics = {
            "python": sys.version.split()[0],
            "pyxsd": __version__,
            "limits": {"workers": limits.workers, "cache_entries": limits.cache_entries},
            "rss_maxrss": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
            "rss_units": "KiB on Linux, bytes on macOS",
            "small": _small_fixture_metrics(Path(directory), limits),
            "musicxml": _musicxml_metrics(limits),
        }
        encoded = json.dumps(metrics, sort_keys=True)
        metrics["serialized_result_bytes"] = len(encoded.encode("utf-8"))
        print(json.dumps(metrics, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
