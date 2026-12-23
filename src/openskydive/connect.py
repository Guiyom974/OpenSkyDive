"""Write the OpenSkyDive MCP server entry into a coding agent's own settings file (R16).

``openskydive connect <agent>`` is the write counterpart of ``openskydive mcp --print-config``: it adds the same entry
to the agent's user-level settings, keeping every other setting and leaving a ``.bak`` copy of the file it changed.
JSON files are merged as objects; Codex's TOML file gets one ``[mcp_servers.openskydive]`` table. Nothing is sent to
the network and no agent is started.

Entry points: :func:`connect`, :func:`config_path`, :class:`ConnectError`.
"""

from __future__ import annotations

import json
import shutil
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openskydive.mcp_server import SERVER_NAME, client_config

AGENTS = ("claude", "codex", "cursor", "opencode")


class ConnectError(RuntimeError):
    """The agent's settings file could not be read or updated safely."""


@dataclass(frozen=True)
class Connected:
    """What :func:`connect` did: the settings file, its backup when one was made, and whether it changed."""

    agent: str
    path: Path
    backup: Path | None
    changed: bool


def config_path(agent: str, home: Path | None = None) -> Path:
    """Return the user-level settings file of ``agent`` (``home`` is for tests)."""
    base = Path.home() if home is None else home
    if agent == "claude":
        return base / ".claude.json"
    if agent == "cursor":
        return base / ".cursor" / "mcp.json"
    if agent == "opencode":
        return base / ".config" / "opencode" / "opencode.json"
    if agent == "codex":
        return base / ".codex" / "config.toml"
    raise ConnectError(f"no settings file is known for {agent!r}; choose one of: {', '.join(AGENTS)}")


def _entry_for(agent: str, command: Sequence[str]) -> dict[str, Any]:
    if agent == "claude":
        return {"type": "stdio", "command": command[0], "args": list(command[1:]), "env": {}}
    if agent == "cursor":
        return {"command": command[0], "args": list(command[1:])}
    if agent == "opencode":
        return {"type": "local", "command": list(command), "enabled": True}
    raise ConnectError(f"no entry format for {agent!r}")


def _json_file(agent: str, path: Path, command: Sequence[str]) -> tuple[str, bool]:
    """Merge the entry into a JSON settings file and return the new text and whether it changed."""
    if path.exists():
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConnectError(f"{path} is not readable JSON ({exc}); it was left untouched") from exc
        if not isinstance(current, dict):
            raise ConnectError(f"{path} does not hold a JSON object; it was left untouched")
    else:
        current = {}
    root_key = "mcp" if agent == "opencode" else "mcpServers"
    servers = current.get(root_key, {})
    if not isinstance(servers, dict):
        raise ConnectError(f'"{root_key}" in {path} is not an object; it was left untouched')
    wanted = _entry_for(agent, command)
    changed = servers.get(SERVER_NAME) != wanted
    if not changed:
        return path.read_text(encoding="utf-8"), False
    servers[SERVER_NAME] = wanted
    current[root_key] = servers
    return json.dumps(current, indent=2, ensure_ascii=False) + "\n", True


def _toml_file(path: Path, command: Sequence[str]) -> tuple[str, bool]:
    """Add or replace the ``[mcp_servers.openskydive]`` table of a Codex settings file."""
    block = client_config("codex", list(command)).rstrip("\n").splitlines()
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines()
    header = f"[mcp_servers.{SERVER_NAME}]"
    start = next((i for i, line in enumerate(lines) if line.strip() == header), None)
    end = len(lines)
    if start is None:
        existing_table = None
    else:
        end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
        existing_table = lines[start:end]
    if existing_table is not None and [line.strip() for line in existing_table if line.strip()] == block:
        return text, False
    if start is None:
        merged = [*lines, *([""] if lines and lines[-1].strip() else []), *block]
    else:
        merged = [*lines[:start], *block, *lines[end:]]
    return "\n".join(merged).rstrip("\n") + "\n", True


def connect(agent: str, command: Sequence[str] | None = None, *, home: Path | None = None) -> Connected:
    """Write the MCP server entry for ``agent`` into its user-level settings, backing up any file it changes.

    Raises:
        ConnectError: for an unknown agent, or a settings file that cannot be read or is not shaped as expected.
    """
    if agent not in AGENTS:
        raise ConnectError(f"unknown agent {agent!r}; choose one of: {', '.join(AGENTS)}")
    cmd = list(command) if command is not None else [sys.executable, "-m", "openskydive", "mcp"]
    path = config_path(agent, home)
    try:
        text, changed = _toml_file(path, cmd) if agent == "codex" else _json_file(agent, path, cmd)
    except OSError as exc:
        raise ConnectError(f"could not update {path}: {exc}") from exc
    if not changed:
        return Connected(agent, path, None, False)
    backup: Path | None = None
    if path.exists():
        backup = path.with_name(path.name + ".bak")
        shutil.copy2(path, backup)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return Connected(agent, path, backup, True)
