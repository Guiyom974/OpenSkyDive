"""The light start of ``openskydive mcp`` (CR11): the stdio MCP server, without the rest of the command line.

``python -m openskydive mcp`` (the command that ``--print-config`` gives to agents) comes here straight from
:mod:`openskydive.__main__`, before :mod:`openskydive.cli` would import the session, the engine and the chat client.
This module imports only :mod:`openskydive.mcp_server`, :mod:`openskydive.paths` and :mod:`openskydive.redact`, so
the process that an agent starts can load no model. It keeps stdout for MCP messages and logs to ``mcp.log``,
appending, so that the running app's own log is never started afresh.

Entry points: :func:`add_arguments` (shared with :mod:`openskydive.cli`), :func:`run`, :func:`main`.
"""

from __future__ import annotations

import argparse
import logging
import sys

from openskydive import mcp_server
from openskydive.paths import DATA_DIR
from openskydive.redact import MaskingFormatter

AGENTS = (*mcp_server.CLIENTS, "all")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the options of ``openskydive mcp`` to ``parser``."""
    parser.add_argument(
        "--print-config",
        choices=AGENTS,
        metavar="AGENT",
        help="print the settings that add this server to claude, codex, cursor, opencode or all, then stop",
    )


def run(print_config: str | None) -> int:
    """Serve one coding agent over stdin and stdout, or print the settings that add this server to an agent.

    Several agents may each run their own ``openskydive mcp`` while the app runs, so the log is appended to, never
    started afresh, and stdout carries nothing but MCP messages.
    """
    if print_config:
        return mcp_server.print_config(print_config)
    DATA_DIR.mkdir(exist_ok=True)
    handler = logging.FileHandler(DATA_DIR / "mcp.log", mode="a", encoding="utf-8")
    handler.setFormatter(MaskingFormatter("%(asctime)s %(process)d %(name)s %(levelname)s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    return mcp_server.main()


def main(argv: list[str]) -> int:
    """Run ``openskydive mcp`` with ``argv``, the options after ``mcp``, and return the exit code."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="openskydive mcp", description="let a coding agent use the running app")
    add_arguments(parser)
    return run(parser.parse_args(argv).print_config)
