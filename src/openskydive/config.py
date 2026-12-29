"""User settings from ``config.toml`` and standing instructions from ``instructions.md``. Both files are optional."""

from __future__ import annotations

import math
import os
import re
import tempfile
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from openskydive.background import BackgroundMode
from openskydive.guard import TALK_KEYS
from openskydive.pages import is_address
from openskydive.paths import CONFIG_PATH, INSTRUCTIONS_PATH
from openskydive.policy import DEFAULT_BLOCKED_TITLES

MAX_INSTRUCTIONS = 2000

ActionSpeed = Literal["deliberate", "balanced", "fast"]
BarSize = Literal["small", "normal", "large"]
BridgeBrowser = Literal["auto", "firefox", "edge", "chrome"]
LiveWordsMode = Literal["auto", "on", "off"]
NotificationMode = Literal["off", "on-request", "watch"]
HelperName = Literal["mimo", "claude", "poe"]
# The jobs that the bigger local model can take over from Holo. Seeing and clicking always stay with Holo.
BrainJob = Literal["split", "draft", "write", "code", "sort"]
# Only an address of this computer; a name such as "localhost" could be pointed elsewhere.
LOOPBACK_URL = re.compile(r"http://(?:127\.0\.0\.1|\[::1\]):\d{2,5}/?")
# Model names are passed to other programs, so nothing that could look like an option gets through.
MODEL_NAME = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,80}$"
# Settings that take effect only after restarting OpenSkyDive (guard hooks, model servers, or bridges).
RESTART_REQUIRED_KEYS: frozenset[str] = frozenset(
    {
        "talk_key",
        "microphone",
        "mic_thresholds",
        "hands_free",
        "use_decision_model",
        "brain",
        "brain_url",
        "brain_start",
        "brain_config",
        "strata_control",
        "browser_bridge",
        "bridge_browser",
        "helpers",
        "coder",
        "skills",
        "mimo_model",
        "claude_model",
        "poe_model",
        "poe_points",
        "history_days",
        "history_picture_days",
    }
)
_BARE_TOML_KEY = re.compile(r"^[A-Za-z0-9_-]+$")
_TOML_KEY_PART = r"""(?:[A-Za-z0-9_-]+|"(?:\\.|[^"\\])*"|'[^']*')"""
_TABLE_HEADER = re.compile(r"^\s*\[([A-Za-z0-9_.-]+)\]\s*(?:#.*)?$")
_KEY_LINE = re.compile(rf"^(\s*)({_TOML_KEY_PART}(?:\s*\.\s*{_TOML_KEY_PART})*)\s*=")


@dataclass(frozen=True)
class SpeedProfile:
    """Pacing parameters for keyboard typing, pointer dragging, and window settling.

    ``pointer_hold`` is how long the pointer ring rests on a target before the click, so the person sees where it is
    about to act (CR12).
    """

    char_pause: float
    drag_pause: float
    drag_step_px: int
    settle_wait: float
    pointer_hold: float = 0.25


SPEED_PROFILES: dict[str, SpeedProfile] = {
    "deliberate": SpeedProfile(0.024, 0.012, 8, 1.0, 0.4),
    "balanced": SpeedProfile(0.016, 0.006, 12, 0.8, 0.25),
    "fast": SpeedProfile(0.010, 0.003, 20, 0.45, 0.12),
}


class ConfigError(ValueError):
    """The settings file is wrong; the message says where."""


class AgentProject(BaseModel):
    """A project folder that coding agents may run in (CR26). Read-only by default."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str = Field(min_length=1, max_length=400)
    agent_write: bool = False

    @field_validator("path")
    @classmethod
    def _non_blank_path(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("project path must not be blank")
        return cleaned


class Config(BaseModel):
    """All settings with their defaults. Unknown names are refused, so a typo does not go unnoticed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    talk_key: str = "right alt"
    speak: bool = True
    voice: str = "af_heart"
    speech_speed: float = Field(default=1.05, ge=0.5, le=2.0)
    action_speed: ActionSpeed = "balanced"
    # Work in another window via UIA patterns without taking focus/mouse when possible (CR17).
    background: BackgroundMode = "off"
    microphone: str = ""
    theme: Literal["system", "light", "dark"] = "system"
    bar_size: BarSize = "normal"
    use_decision_model: bool = True
    # Know-how per program, for example "excel.exe" = "...".
    tips: dict[str, str] = Field(default_factory=dict)
    blocked_windows: tuple[str, ...] = DEFAULT_BLOCKED_TITLES
    # Default pause length offered by "Pause confirmations..." (CR19).
    pause_minutes: int = Field(default=15, ge=1, le=23 * 60 + 59)
    # Minutes without speech before hands-free goes to sleep and closes the microphone (round 3, R13); 0 = never.
    hands_free_sleep_min: int = Field(default=10, ge=0, le=240)
    # How many ordinary local-form writes one plan may propose together (round 3, R16). It stays at 1, so the
    # batch execution never activates by itself; raising it is a product decision with qualified forms.
    plan_ahead: int = Field(default=1, ge=1, le=3)
    # Executables allowed for multi-field form batching (round 3, R16). The initial list is empty by design.
    local_forms: frozenset[str] = Field(default_factory=frozenset)
    # Whether coding agents may use OpenSkyDive through `openskydive mcp` and the per-user pipe (CR11).
    mcp_agents: bool = True
    # Whether coding agents may get a picture of one window (CR11/CR19); off by default, and the person agrees once
    # per agent session even when on.
    mcp_pictures: bool = False
    # Let the owner enter one secret directly into an approved password or key field (CR21); never a model.
    secret_box: bool = False
    # Allow paired phones on the private home network to send typed requests (CR25); off by default.
    remote: bool = False
    # How mails are signed; empty leaves it to the signature in Gmail.
    your_name: str = Field(default="", max_length=60)
    # Mail addresses by the name that is said, for example "marek" = "marek@example.com".
    contacts: dict[str, str] = Field(default_factory=dict)
    # Speech words the ear mishears and how the owner wants them written, for example "cloud" = "Claude" (R5).
    voice_aliases: dict[str, str] = Field(default_factory=dict)
    # Speech-detector thresholds by microphone name; "" or "default" is the default microphone (R6).
    mic_thresholds: dict[str, float] = Field(default_factory=dict)
    # Seconds after a strict yes before the step runs, so the owner can cancel; 0 turns the pause off (R7).
    send_grace_s: float = Field(default=3.0, ge=0.0, le=15.0)
    # Per-screen sight-click corrections in pixels, keyed by monitor device name (R10).
    aim_offsets: dict[str, list[int]] = Field(default_factory=dict)
    # Models outside of this computer. None is used unless it is listed here.
    helpers: tuple[HelperName, ...] = ()
    coder: Literal["local", "mimo", "claude", "poe"] = "local"
    skills: tuple[str, ...] = ()
    mimo_model: str = Field(default="xiaomi/mimo-v2.6-flash", pattern=MODEL_NAME)
    claude_model: str = Field(default="sonnet", pattern=MODEL_NAME)
    poe_model: str = Field(default="claude-haiku-4.5", pattern=MODEL_NAME)
    # The Poe model the planner looks things up with instead of asking (web-search class; empty: never search).
    # claude-haiku-5.5 is the cheapest web-search model on api.poe.com/v1/models (checked 2026-12-19) and searches by
    # default; a model whose "web_search" parameter defaults to false would answer without the web.
    poe_search_model: str = Field(default="claude-haiku-5.5", max_length=80, pattern=r"^[A-Za-z0-9._/\-]*$")
    # The model for search_web how=deep (open-ended research): gemini-3.8-flash, about 8x the quick model's cost
    # (roughly 56 points a search). Empty: deep searches use poe_search_model too.
    poe_search_deep_model: str = Field(default="gemini-3.8-flash", max_length=80, pattern=r"^[A-Za-z0-9._/\-]*$")
    # The most that one task may cost on Poe.
    poe_points: int = Field(default=2000, ge=0, le=100_000)
    # A bigger model on this computer for texts, drafts and programs: "magnitude", or "" for Holo alone.
    # "strata" is a deprecated alias for "magnitude" (one migration notice); set brain_url to http://127.0.0.1:10100.
    brain: Literal["", "magnitude", "strata"] = ""
    brain_url: str = "http://127.0.0.1:10100"
    brain_jobs: tuple[BrainJob, ...] = ("split", "draft", "write", "code", "sort")
    # Folders besides Documents, Downloads and Desktop into which macros may save downloaded files.
    macro_folders: tuple[str, ...] = ()
    # "manual": use a brain that is already running. "auto": start Magnitude after Holo and stop it at the end.
    brain_start: Literal["manual", "auto"] = "manual"
    # The model the brain serves, as Magnitude knows it (owner/repo:QUANT). See also brain_drafter.
    brain_model: str = Field(
        default="OS-Software/Swift-Qwen4-35B-A3B-Uncensored-Heretic-GGUF:UD-IQ4_XS",
        max_length=300,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._\-/]*(?::[A-Za-z0-9._\-]+)?$",
    )
    # Magnitude drafter for the brain model: auto (the preselected one), none, built-in (MTP heads), a model id,
    # a Hugging Face reference, or a GGUF path. Pull with: magnitude models pull <brain_model> --drafter <brain_drafter>
    brain_drafter: str = Field(default="auto", max_length=400, min_length=1, pattern=r"^[A-Za-z0-9._:\\/\- ]+$")
    # Deprecated and ignored: the Strata run config and Strata Control folder that brain_start = "auto" used before.
    brain_config: str = Field(default="", max_length=400)
    strata_control: str = Field(default="", max_length=400)
    # Web steps of macros through a browser in a profile of OpenSkyDive's own (CR9, CR16), after asking once per start.
    browser_bridge: Literal["off", "own-profile"] = "off"
    bridge_browser: BridgeBrowser = "auto"
    # Live partial transcripts while speaking, talking over the voice, and optional hands-free wake listening (CR13).
    live_words: LiveWordsMode = "auto"
    barge_in: bool = True
    hands_free: bool = False
    wake_word: str = Field(default="openskydive", min_length=1, max_length=60)
    listen_window_s: float = Field(default=8.0, ge=0.0, le=60.0)
    # Task history retention and optional step pictures (off by default, CR14).
    history_days: int = Field(default=30, ge=1, le=3650)
    history_pictures: bool = False
    history_picture_days: int = Field(default=7, ge=1, le=365)
    # Learning from tasks that worked (CR18): repeat a verified request without the planner, show similar ones as
    # examples, and forget ways unused for this many days.
    experience: bool = True
    experience_days: int = Field(default=90, ge=1, le=3650)
    # Windows notifications (CR24): "off", "on-request" (default; read on demand, watch when asked), or "watch"
    # (keep transient toasts in memory for 30 minutes while running).
    notifications: NotificationMode = "on-request"
    # Coding agent projects (CR26): spoken name -> folder (read-only unless agent_write = true).
    agent_projects: dict[str, AgentProject] = Field(default_factory=dict)
    agent_timeout_s: int = Field(default=600, ge=10, le=3600)

    @field_validator("brain_url")
    @classmethod
    def _on_this_computer(cls, value: str) -> str:
        if not LOOPBACK_URL.fullmatch(value):
            raise ValueError("must be http://127.0.0.1:<port> or http://[::1]:<port>: the brain runs on this computer")
        return value.rstrip("/")

    @field_validator("contacts")
    @classmethod
    def _real_addresses(cls, value: dict[str, str]) -> dict[str, str]:
        if wrong := next((name for name, address in value.items() if not is_address(address)), None):
            raise ValueError(f"the mail address of {wrong} is not valid")
        return value

    @field_validator("voice_aliases")
    @classmethod
    def _clean_aliases(cls, value: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for heard, written in value.items():
            key, word = heard.strip(), written.strip()
            if not key or not word:
                raise ValueError("a spoken name needs both the misheard word and what to write instead")
            if len(key) > 80 or len(word) > 80:
                raise ValueError("a spoken name must be at most 80 characters")
            cleaned[key] = word
        return cleaned

    @field_validator("mic_thresholds")
    @classmethod
    def _sane_mic_thresholds(cls, value: dict[str, float]) -> dict[str, float]:
        for device, threshold in value.items():
            if not 0.05 <= threshold <= 0.95:
                raise ValueError(f"the threshold for {device or 'the default microphone'} must be 0.05 to 0.95")
        return value

    @field_validator("aim_offsets")
    @classmethod
    def _sane_aim_offsets(cls, value: dict[str, list[int]]) -> dict[str, list[int]]:
        for device, offset in value.items():
            if len(offset) != 2 or any(not -40 <= part <= 40 for part in offset):
                raise ValueError(
                    f"the aim offset for {device or 'the default screen'} must be two numbers between -40 and 40"
                )
        return value

    @model_validator(mode="after")
    def _coder_is_switched_on(self) -> Config:
        if self.coder != "local" and self.coder not in self.helpers:
            raise ValueError(f"coder is {self.coder}, so helpers must contain it as well")
        return self

    @field_validator("talk_key")
    @classmethod
    def _known_key(cls, value: str) -> str:
        if value.casefold() not in TALK_KEYS:
            raise ValueError(f"must be one of: {', '.join(TALK_KEYS)}")
        return value.casefold()

    @field_validator("agent_projects", mode="before")
    @classmethod
    def _normalize_agent_projects(cls, value: object) -> object:
        if not isinstance(value, Mapping):
            return value
        normalized: dict[str, Any] = {}
        for raw_name, raw_entry in value.items():
            name = str(raw_name).strip()
            if not name:
                raise ValueError("project name must not be blank")
            if isinstance(raw_entry, str):
                normalized[name] = {"path": raw_entry, "agent_write": False}
            else:
                normalized[name] = raw_entry
        return normalized

    @field_validator("wake_word")
    @classmethod
    def _valid_wake_word(cls, value: str) -> str:
        cleaned = " ".join(value.split()).casefold()
        if not cleaned:
            raise ValueError("must not be blank")
        return cleaned


def _format_validation_error(path: Path, exc: ValidationError) -> ConfigError:
    first = exc.errors()[0]
    name = ".".join(str(part) for part in first["loc"]) or "setting"
    return ConfigError(f"{path.name}: {name}: {first['msg']}")


def load(path: Path = CONFIG_PATH) -> Config:
    """Read the settings file, or return the defaults if there is none.

    Raises:
        ConfigError: if the file is not valid TOML or a setting is unknown or out of range.
    """
    if not path.exists():
        return Config()
    try:
        return Config(**tomllib.loads(path.read_text(encoding="utf-8")))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path.name} is not valid: {exc}") from exc
    except ValidationError as exc:
        raise _format_validation_error(path, exc) from exc


def _toml_string(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\b", "\\b")
        .replace("\t", "\\t")
        .replace("\n", "\\n")
        .replace("\f", "\\f")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def _toml_key(key: str) -> str:
    return key if _BARE_TOML_KEY.fullmatch(key) else _toml_string(key)


def _toml_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ConfigError(f"non-finite float {value!r} is not valid in TOML")
        rendered = repr(round(value, 6))
        if "." not in rendered and "e" not in rendered and "E" not in rendered:
            rendered += ".0"
        return rendered
    if isinstance(value, str):
        return _toml_string(value)
    if isinstance(value, AgentProject):
        if not value.agent_write:
            return _toml_string(value.path)
        return f"{{ path = {_toml_string(value.path)}, agent_write = true }}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    raise ConfigError(f"unsupported setting value type: {type(value).__name__}")


def _split_inline_comment(line: str) -> str:
    """Return any trailing ``  # comment`` on a single-line assignment, or ``""``."""
    in_string = False
    quote = ""
    escaped = False
    bracket_depth = 0
    for index, ch in enumerate(line):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                in_string = False
            continue
        if ch in {'"', "'"}:
            in_string = True
            quote = ch
        elif ch in {"[", "{"}:
            bracket_depth += 1
        elif ch in {"]", "}"}:
            bracket_depth = max(0, bracket_depth - 1)
        elif ch == "#" and bracket_depth == 0:
            prefix = line[:index]
            ws = prefix[len(prefix.rstrip(" \t")) :]
            return ws + line[index:]
    return ""


def _bracket_delta(text: str) -> int:
    """Return net ``[`` / ``{`` bracket balance outside TOML strings and comments."""
    in_string = False
    quote = ""
    escaped = False
    depth = 0
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                in_string = False
            continue
        if ch in {'"', "'"}:
            in_string = True
            quote = ch
        elif ch in {"[", "{"}:
            depth += 1
        elif ch in {"]", "}"}:
            depth -= 1
        elif ch == "#":
            break
    return depth


def _parse_toml_key(raw_key: str) -> str | None:
    """Return the unquoted single key name for a TOML key expression, or ``None`` if dotted/invalid."""
    if _BARE_TOML_KEY.fullmatch(raw_key):
        return raw_key
    try:
        parsed = tomllib.loads(f"{raw_key} = 1")
    except tomllib.TOMLDecodeError:
        return None
    if len(parsed) == 1:
        key, val = next(iter(parsed.items()))
        if val == 1:
            return key
    return None


def _assignment_end(lines: list[str], start_idx: int, rhs: str) -> int:
    """Return the inclusive last line index of a TOML assignment starting at ``start_idx``."""
    balance = _bracket_delta(rhs)
    if balance <= 0 and '"""' not in rhs and "'''" not in rhs:
        return start_idx
    end_idx = start_idx
    while end_idx + 1 < len(lines):
        if balance <= 0:
            try:
                tomllib.loads("\n".join(lines[start_idx : end_idx + 1]))
                return end_idx
            except tomllib.TOMLDecodeError:
                pass
        end_idx += 1
        balance += _bracket_delta(lines[end_idx])
    return end_idx


def _update_toml(raw_text: str, changes: Mapping[str, Any], newline: str = "\n") -> str:
    """Update ``raw_text`` with ``changes`` while keeping existing comments and key order."""
    scalar_changes = {k: v for k, v in changes.items() if not isinstance(v, Mapping)}
    table_changes = {k: dict(v) for k, v in changes.items() if isinstance(v, Mapping)}
    lines = raw_text.splitlines() if raw_text else []

    out: list[str] = []
    section = ""
    handled_scalars: set[str] = set()
    handled_tables: set[str] = set()
    idx = 0

    def emit_missing_scalars() -> None:
        for key, value in scalar_changes.items():
            if key not in handled_scalars:
                out.append(f"{_toml_key(key)} = {_toml_value(value)}")
                handled_scalars.add(key)

    def emit_table_entries(name: str) -> None:
        if name in table_changes and name not in handled_tables:
            for k, v in table_changes[name].items():
                out.append(f"{_toml_key(str(k))} = {_toml_value(v)}")
            handled_tables.add(name)

    while idx < len(lines):
        line = lines[idx]
        if header := _TABLE_HEADER.match(line):
            if section == "":
                emit_missing_scalars()
            elif section in table_changes:
                emit_table_entries(section)
            section = header[1]
            out.append(line)
            idx += 1
            continue

        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            out.append(line)
            idx += 1
            continue

        if section == "" and (match := _KEY_LINE.match(line)):
            indent = match[1]
            key = _parse_toml_key(match[2])
            end_idx = _assignment_end(lines, idx, line[match.end() :])
            if key is not None and key in scalar_changes:
                comment = _split_inline_comment(line) if end_idx == idx else ""
                out.append(f"{indent}{_toml_key(key)} = {_toml_value(scalar_changes[key])}{comment}")
                handled_scalars.add(key)
            else:
                out.extend(lines[idx : end_idx + 1])
            idx = end_idx + 1
            continue

        if section in table_changes and (match := _KEY_LINE.match(line)):
            # Replace all active key lines in an edited table together at the end of that section, keeping comments.
            idx = _assignment_end(lines, idx, line[match.end() :]) + 1
            continue

        out.append(line)
        idx += 1

    if section == "":
        emit_missing_scalars()
    elif section in table_changes:
        emit_table_entries(section)

    for table_name, entries in table_changes.items():
        if table_name not in handled_tables:
            if out and out[-1].strip():
                out.append("")
            out.append(f"[{table_name}]")
            for k, v in entries.items():
                out.append(f"{_toml_key(str(k))} = {_toml_value(v)}")
            handled_tables.add(table_name)

    return newline.join(out) + (newline if out else "")


def save(changes: Mapping[str, Any], path: Path = CONFIG_PATH) -> Config:
    """Validate ``changes``, back up ``path`` to ``<name>.bak``, write TOML keeping comments, and reload.

    Raises:
        ConfigError: if ``path`` or any value in ``changes`` is invalid; nothing is written or backed up on failure.
    """
    if path.exists():
        raw_bytes = path.read_bytes()
        try:
            raw_text = raw_bytes.decode("utf-8")
            current_data = tomllib.loads(raw_text)
        except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"{path.name} is not valid: {exc}") from exc
    else:
        raw_bytes = b""
        raw_text = ""
        current_data = {}

    merged = {**current_data, **changes}
    try:
        validated = Config(**merged)
    except ValidationError as exc:
        raise _format_validation_error(path, exc) from exc

    # Normalize validated values for keys being saved (for instance, lower-cased talk_key or stripped brain_url).
    normalized = {key: getattr(validated, key) for key in changes}
    newline = "\r\n" if "\r\n" in raw_text else "\n"
    updated_text = _update_toml(raw_text, normalized, newline=newline)
    try:
        Config(**tomllib.loads(updated_text))
    except (tomllib.TOMLDecodeError, ValidationError) as exc:
        raise ConfigError(f"could not serialize {path.name}: {exc}") from exc

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.with_name(f"{path.name}.bak").write_bytes(raw_bytes)

    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(updated_text)
        temp_path.replace(path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return load(path)


def instructions(path: Path = INSTRUCTIONS_PATH) -> str:
    """Return the user's standing instructions, without comment lines, cut at a sensible length."""
    if not path.exists():
        return ""
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("<!--")]
    return "\n".join(lines).strip()[:MAX_INSTRUCTIONS]
