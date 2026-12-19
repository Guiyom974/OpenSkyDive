"""Design tokens of the bar: colours, type, spacing and motion. Nothing else in the interface holds such values.

The look comes from a skydiver's wrist altimeter: a round dial on a strap. The dial carries meaning, so colour is used
sparingly: yellow only when the user has to decide, red only when something stopped or failed.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
from typing import Literal

Tone = Literal["calm", "active", "decide", "good", "bad"]


@dataclass(frozen=True)
class Palette:
    """One theme. Text colours reach 4.5:1 and dial colours 3:1 on ``strap`` and ``face`` (tested)."""

    strap: str
    face: str
    edge: str
    ink: str
    quiet: str
    tick: str
    calm: str
    active: str
    decide: str
    good: str
    bad: str
    button: str
    button_ink: str

    def tone(self, tone: Tone) -> str:
        """Return the dial colour for a tone."""
        return str(getattr(self, tone))


NIGHT = Palette(
    strap="#12263F", face="#0A1829", edge="#34506F", ink="#EDF3FA", quiet="#A8BDD3", tick="#4C6A8C", calm="#8FA9C4",
    active="#62C3FF", decide="#FFC93C", good="#5FD6A0", bad="#FF8A7A", button="#FFC93C", button_ink="#12263F",
)  # fmt: skip
DAY = Palette(
    strap="#FAFCFE", face="#E4ECF4", edge="#9FB4C9", ink="#10243B", quiet="#465D76", tick="#8FA5BC", calm="#5A728B",
    active="#0067B1", decide="#8A5B00", good="#0B7247", bad="#B3291B", button="#FFC93C", button_ink="#10243B",
)  # fmt: skip

# Bahnschrift is the instrument lettering that comes with Windows; longer text reads better in Segoe UI.
STATUS_FONT, TEXT_FONT = "Bahnschrift", "Segoe UI Variable Text"
ICON_FONT = "Segoe Fluent Icons"
STATUS_PX, TEXT_PX, ICON_PX, BADGE_PX = 17, 14, 20, 13

SPACE_S, SPACE_M, SPACE_L = 6, 12, 20
BAR_SCALES: dict[str, float] = {"small": 0.85, "normal": 1.0, "large": 1.25}
DIAL_PX = 64
# The strap is narrower than the dial that sits on it.
STRAP_INSET_PX = 6
STRAP_RADIUS_PX = 14
BUTTON_HEIGHT_PX, BUTTON_WIDTH_PX = 36, 92
TEXT_WIDTH_PX = 440
# Lists of steps have long lines and an indentation, which wrapping would hide.
LIST_WIDTH_PX = 580
LONG_TITLE = 90
SCREEN_MARGIN_PX = 28

FRAME_MS = 33
SWEEP_S = 2.4

# The pointer ring (CR12): its size, how long it glides to a target, and how long it stays after the click.
POINTER_PX = 44
POINTER_GLIDE_S, POINTER_LINGER_S = 0.18, 0.35
# The frame around the screen in use while a task runs (CR12).
BORDER_PX = 3
# The light outline that keeps the ring and the frame visible on dark content.
HALO = "#FFFFFF"


def motion_allowed() -> bool:
    """Return whether Windows is set to show animations (Settings > Accessibility > Visual effects)."""
    spi_get_client_area_animation = 0x1042
    enabled = ctypes.c_int(1)
    ctypes.WinDLL("user32").SystemParametersInfoW(spi_get_client_area_animation, 0, ctypes.byref(enabled), 0)
    return bool(enabled.value)


def contrast(one: str, other: str) -> float:
    """Return the WCAG contrast ratio of two ``#RRGGBB`` colours."""

    def luminance(colour: str) -> float:
        parts = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [p / 12.92 if p <= 0.04045 else ((p + 0.055) / 1.055) ** 2.4 for p in parts]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    high, low = sorted((luminance(one), luminance(other)), reverse=True)
    return (high + 0.05) / (low + 0.05)
