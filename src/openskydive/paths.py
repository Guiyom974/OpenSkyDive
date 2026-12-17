"""Locations of models, user configuration and local data, all inside the application folder."""

from __future__ import annotations

from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[2]
MODELS_DIR = APP_DIR / "models"
DATA_DIR = APP_DIR / "data"
LOCK_PATH = APP_DIR / "models.lock.json"
CONFIG_PATH = APP_DIR / "config.toml"
INSTRUCTIONS_PATH = APP_DIR / "instructions.md"
MEMORY_PATH = DATA_DIR / "memory.md"
ROUTINES_PATH = DATA_DIR / "routines.json"
MACROS_DIR = DATA_DIR / "macros"
# The Firefox profile of the OpenSkyDive browser (CR9): its sign-ins and cookies, never the user's everyday ones.
BROWSER_PROFILE = DATA_DIR / "browser-profile"
