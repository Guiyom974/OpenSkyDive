"""User settings from ``config.toml`` and standing instructions from ``instructions.md``. Both files are optional."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from openskydive.guard import TALK_KEYS
from openskydive.pages import is_address
from openskydive.paths import CONFIG_PATH, INSTRUCTIONS_PATH
from openskydive.policy import DEFAULT_BLOCKED_TITLES

MAX_INSTRUCTIONS = 2000

ActionSpeed = Literal["deliberate", "balanced", "fast"]
HelperName = Literal["mimo", "claude", "poe"]
# The jobs that the bigger local model can take over from Holo. Seeing and clicking always stay with Holo.
BrainJob = Literal["split", "draft", "write", "code", "sort"]
# Only an address of this computer; a name such as "localhost" could be pointed elsewhere.
LOOPBACK_URL = re.compile(r"http://(?:127\.0\.0\.1|\[::1\]):\d{2,5}/?")
# Model names are passed to other programs, so nothing that could look like an option gets through.
MODEL_NAME = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,80}$"


@dataclass(frozen=True)
class SpeedProfile:
    """Pacing parameters for keyboard typing, pointer dragging, and window settling."""

    char_pause: float
    drag_pause: float
    drag_step_px: int
    settle_wait: float


SPEED_PROFILES: dict[str, SpeedProfile] = {
    "deliberate": SpeedProfile(0.024, 0.012, 8, 1.0),
    "balanced": SpeedProfile(0.016, 0.006, 12, 0.8),
    "fast": SpeedProfile(0.010, 0.003, 20, 0.45),
}


class ConfigError(ValueError):
    """The settings file is wrong; the message says where."""


class Config(BaseModel):
    """All settings with their defaults. Unknown names are refused, so a typo does not go unnoticed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    talk_key: str = "right alt"
    speak: bool = True
    voice: str = "af_heart"
    speech_speed: float = Field(default=1.05, ge=0.5, le=2.0)
    action_speed: ActionSpeed = "balanced"
    microphone: str = ""
    theme: Literal["system", "light", "dark"] = "system"
    use_decision_model: bool = True
    # Know-how per program, for example "excel.exe" = "...".
    tips: dict[str, str] = Field(default_factory=dict)
    blocked_windows: tuple[str, ...] = DEFAULT_BLOCKED_TITLES
    # How mails are signed; empty leaves it to the signature in Gmail.
    your_name: str = Field(default="", max_length=60)
    # Mail addresses by the name that is said, for example "marek" = "marek@example.com".
    contacts: dict[str, str] = Field(default_factory=dict)
    # Models outside of this computer. None is used unless it is listed here.
    helpers: tuple[HelperName, ...] = ()
    coder: Literal["local", "mimo", "claude", "poe"] = "local"
    skills: tuple[str, ...] = ()
    mimo_model: str = Field(default="xiaomi/mimo-v2.6-flash", pattern=MODEL_NAME)
    claude_model: str = Field(default="sonnet", pattern=MODEL_NAME)
    poe_model: str = Field(default="claude-haiku-4.5", pattern=MODEL_NAME)
    # The most that one task may cost on Poe.
    poe_points: int = Field(default=2000, ge=0, le=100_000)
    # A bigger model on this computer for texts, drafts and programs: "strata" (Qwen4 on Strata), or "" for Holo alone.
    brain: Literal["", "strata"] = ""
    brain_url: str = "http://127.0.0.1:8080"
    brain_jobs: tuple[BrainJob, ...] = ("split", "draft", "write", "code", "sort")
    # Folders besides Documents, Downloads and Desktop into which macros may save downloaded files.
    macro_folders: tuple[str, ...] = ()
    # "manual": use a brain that is already running. "auto": start Strata after Holo and stop it at the end.
    brain_start: Literal["manual", "auto"] = "manual"
    # For "auto": the Strata run config to serve, and Strata Control's folder (empty: the newest installed one).
    brain_config: str = Field(default="", max_length=400)
    strata_control: str = Field(default="", max_length=400)
    # Web steps of macros through Firefox in a profile of OpenSkyDive's own (CR9), after asking once per start.
    browser_bridge: Literal["off", "own-profile"] = "off"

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
        first = exc.errors()[0]
        name = ".".join(str(part) for part in first["loc"]) or "setting"
        raise ConfigError(f"{path.name}: {name}: {first['msg']}") from exc


def instructions(path: Path = INSTRUCTIONS_PATH) -> str:
    """Return the user's standing instructions, without comment lines, cut at a sensible length."""
    if not path.exists():
        return ""
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("<!--")]
    return "\n".join(lines).strip()[:MAX_INSTRUCTIONS]
