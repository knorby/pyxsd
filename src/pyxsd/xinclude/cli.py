"""Explicit XInclude commands for local documents."""

import argparse
import json
import os
import stat
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from urllib.parse import unquote, urlsplit

from pyxsd.xinclude import (
    AuthorizedResource,
    ResourceRequest,
    ResourceStream,
    ResourceUnavailable,
    Source,
    XIncludeAbort,
    XIncludeError,
    XIncludeLimits,
    compose,
    inspect,
)


class _LocalReader:
    def __init__(self, root: Path, descriptor: int) -> None:
        self.root = root
        self.descriptor = descriptor

    def authorize(self, request: ResourceRequest) -> AuthorizedResource:
        parsed = urlsplit(request.uri)
        if parsed.scheme != "file" or parsed.netloc or parsed.query:
            raise ResourceUnavailable("Only files under the source root are authorized")
        path = unquote(parsed.path)
        if "\0" in path or "\\" in path or ".." in path.split("/"):
            raise ResourceUnavailable("Invalid local resource path")
        try:
            relative = Path(path).relative_to(self.root)
        except ValueError as exc:
            raise ResourceUnavailable("Resource outside source root") from exc
        if not relative.parts:
            raise ResourceUnavailable("Resource identifies the source root")
        uri = (self.root / relative).as_uri()
        return AuthorizedResource(uri, uri, mapping=relative.as_posix())

    @contextmanager
    def open(self, grant: AuthorizedResource) -> Iterator[ResourceStream]:
        assert grant.mapping is not None
        *directories, leaf = grant.mapping.split("/")
        descriptor = os.dup(self.descriptor)
        try:
            for name in directories:
                child = os.open(
                    name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY,
                    dir_fd=descriptor,
                )
                os.close(descriptor)
                descriptor = child
            fd = os.open(
                leaf,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=descriptor,
            )
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    raise ResourceUnavailable("Only regular files are authorized")
                yield ResourceStream(stream)
        except OSError as exc:
            raise ResourceUnavailable("Local XInclude resource could not be read") from exc
        finally:
            os.close(descriptor)


@contextmanager
def _reader(root: Path | None) -> Iterator[_LocalReader | None]:
    if root is None:
        yield None
        return
    if os.open not in os.supports_dir_fd or not all(
        hasattr(os, flag) for flag in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK")
    ):
        raise XIncludeAbort("unsupported-platform", "Confined source reads are unavailable")
    root = root.resolve(strict=True)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield _LocalReader(root, fd)
    finally:
        os.close(fd)


def _redact(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return "<invalid URI>"
    if parsed.username is not None:
        parsed = parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1])
    if parsed.query:
        parsed = parsed._replace(query="redacted")
    return parsed.geturl()


def main(argv: Sequence[str]) -> int:
    """Inspect authored sites or compose XML with explicit local authority."""
    parser = argparse.ArgumentParser(prog="pyxsd xinclude")
    subcommands = parser.add_subparsers(dest="command", required=True)
    for command in ("inspect", "compose"):
        options = subcommands.add_parser(command)
        options.add_argument("input", type=Path)
        options.add_argument("--version", choices=("1.0", "1.1"), required=True)
        if command == "compose":
            options.add_argument("--source-root", type=Path)
            options.add_argument("-o", "--output", type=Path)
    args = parser.parse_args(argv)
    limits = XIncludeLimits()
    try:
        path = args.input.resolve(strict=True)
        with path.open("rb") as stream:
            content = stream.read(limits.max_input_bytes + 1)
        source = Source(content, path.as_uri())
        if args.command == "inspect":
            observations = []
            for site in inspect(source, version=args.version, limits=limits):
                item = asdict(site)
                item["href"] = _redact(site.href)
                item["base_uri"] = _redact(site.base_uri)
                observations.append(item)
            sys.stdout.write(json.dumps(observations) + "\n")
        else:
            with _reader(args.source_root) as reader:
                result = compose(source, version=args.version, reader=reader, limits=limits)
            if args.output is None:
                sys.stdout.buffer.write(result.to_bytes())
            else:
                args.output.write_bytes(result.to_bytes())
    except XIncludeError as exc:
        print(f"XInclude failed: {exc.code}", file=sys.stderr)
        return 1
    except OSError:
        print("XInclude could not read input or write output", file=sys.stderr)
        return 1
    return 0
