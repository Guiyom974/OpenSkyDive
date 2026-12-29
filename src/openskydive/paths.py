"""Locations of models, user configuration and local data, all inside the application folder."""

from __future__ import annotations

from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[2]
MODELS_DIR = APP_DIR / "models"
DATA_DIR = APP_DIR / "data"
LOCK_PATH = APP_DIR / "models.lock.json"
CONFIG_PATH = APP_DIR / "config.toml"
SETUP_DONE_PATH = DATA_DIR / "setup-done"
INSTRUCTIONS_PATH = APP_DIR / "instructions.md"
MEMORY_PATH = DATA_DIR / "memory.md"
# Notes the owner taught for one program, kept apart from the global notes (CR32).
APP_MEMORY_PATH = DATA_DIR / "app_memory.json"
# Shopping, to-do and other lists the owner keeps by voice.
LISTS_PATH = DATA_DIR / "lists.json"
ROUTINES_PATH = DATA_DIR / "routines.json"
MACROS_DIR = DATA_DIR / "macros"
LOG_DIR = DATA_DIR / "log"
# Small 480 px step JPEGs when history_pictures = true (CR14); off by default.
HISTORY_PICTURES_DIR = DATA_DIR / "history"
# Ways that worked, kept to repeat them without the planner and to show as examples (CR18).
EXPERIENCE_PATH = DATA_DIR / "experience.json"
# The profiles of the OpenSkyDive browser (CR9, CR16): kept separate per browser and never the user's everyday ones.
BROWSER_PROFILE = DATA_DIR / "browser-profile"
EDGE_PROFILE = DATA_DIR / "browser-profile-edge"
CHROME_PROFILE = DATA_DIR / "browser-profile-chrome"
