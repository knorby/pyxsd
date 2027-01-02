"""Command-line entry point for pyxsd."""

import sys

from pyxsd.cli import main as xml_main


def main(argv: list[str] | None = None) -> int | None:
    """Run XML processing, XSLT, Schematron, or the optional MCP server."""
    arguments = sys.argv[1:] if argv is None else argv
    if arguments[:1] == ["xinclude"]:
        from pyxsd.xinclude.cli import main as xinclude_main

        return xinclude_main(arguments[1:])
    if arguments[:1] == ["xslt"]:
        from pyxsd.xslt.cli import main as xslt_main

        return xslt_main(arguments[1:])
    if arguments[:1] == ["schematron"]:
        from pyxsd.schematron.cli import main as schematron_main

        return schematron_main(arguments[1:])
    if arguments[:1] == ["mcp"]:
        from pyxsd.mcp.__main__ import main as mcp_main

        return mcp_main(arguments[1:])
    if arguments[:1] in (["pipeline"], ["catalog"], ["providers"], ["operations"], ["validate"]):
        from pyxsd.pipeline_cli import main as pipeline_main

        return pipeline_main(arguments)
    result = xml_main(arguments)
    return None if result is None else int(result)


if __name__ == "__main__":
    raise SystemExit(main())
