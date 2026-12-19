"""Allows ``python -m openskydive``.

``python -m openskydive mcp``, which coding agents start (CR11), goes to the light :mod:`openskydive.mcp_main`, so that
it imports no session, engine or chat client; everything else goes to :mod:`openskydive.cli`.
"""

import sys

MCP = sys.argv[1:2] == ["mcp"]
if not MCP:
    # As always for the app, also when the guard process imports this module: the command line comes first, and its
    # first import makes the process DPI aware.
    import openskydive.cli


def main() -> int:
    """Run the command line, or ``openskydive mcp`` with the options after it, and return the exit code."""
    if MCP:
        from openskydive.mcp_main import main as serve

        return serve(sys.argv[2:])
    return openskydive.cli.main()


# The guard process imports this module again under another name; only the real start may run the app.
if __name__ == "__main__":
    raise SystemExit(main())
