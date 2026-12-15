"""User settings from ``config.toml`` and standing instructions from ``instructions.md``. Both files are optional."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from openskydive.guard import TALK_KEYS
from openskydive.paths import CONFIG_PATH, INSTRUCTIONS_PATH
from openskydive.policy import DEFAULT_BLOCKED_TITLES

MAX_INSTRUCTIONS = 2000

ActionSpeed = Literal["deliberate", "balanced", "fast"]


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
