"""Fetch and verify the pinned MusicXML resources in the catalog cache."""

import argparse
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from examples.musicxml.common.sources import (
    COMPONENT_ROOT_ENV,
    SOURCE_IDS,
    fetch_sources,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--only",
        action="append",
        metavar="SECTION",
        choices=sorted(SOURCE_IDS),
        help="fetch a single pinned resource (repeatable)",
    )
    parser.add_argument("--force", action="store_true", help="re-fetch and verify the selection")
    parser.add_argument(
        "--component-root",
        type=Path,
        default=None,
        metavar="PATH",
        help=(
            "local pyxsd-catalog checkout used to seed the publication-gated OASIS "
            f"mapping from components/musicxml/catalog.xml (or set {COMPONENT_ROOT_ENV})"
        ),
    )
    args = parser.parse_args(argv)
    for selected in fetch_sources(
        force=args.force, only=args.only, component_root=args.component_root
    ):
        print(f"verified: {selected.record_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
