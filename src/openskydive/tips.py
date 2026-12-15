"""Short know-how per app that the planner gets only while that app is active.

A small model does not reliably know the shortcuts of every app, and a wrong guess costs several steps. One or two lines
at the right moment fix that without making the prompt longer for all other apps. Users add their own in ``config.toml``
under ``[tips]``; those replace the ones here.
"""

from __future__ import annotations

from collections.abc import Mapping

MAX_TIP = 400

_BROWSER = (
    "Open an address or a web search with open_url. New tab: press ctrl+t. Find on the page: press ctrl+f. "
    "Back: press alt+left."
)
_TIPS: dict[str, str] = {
    "explorer.exe": (
        "New folder: press ctrl+shift+n, then write its name into the new name field. Open a file or "
        "folder: click with kind=double. Rename: write the new name to the file itself. "
        "Delete: select it, then press delete."
    ),
    "notepad.exe": "Save: press ctrl+s. To add a line, write with mode=add; no extra enter is needed.",
    "mspaint.exe": (
        "Use draw(shapes=...) with 0..1000 canvas coordinates to draw lines, rects, triangles, circles, "
        "ellipses, arcs or polygons in one step (e.g. rect 250,480 750,860; triangle 200,480 500,180 800,480). "
        "Click a colour or brush in the ribbon first if needed. Undo: ctrl+z. Save: ctrl+s."
    ),
    "calculatorapp.exe": (
        'Use write once with the whole sum as text, such as "12*34=", to any element. Then read the display.'
    ),
    "systemsettings.exe": (
        "The list on the left holds the sections. Anything else: write into the search field, then press enter."
    ),
    "winword.exe": "Save: press ctrl+s. Go to the end: press ctrl+end. Bold: press ctrl+b.",
    "excel.exe": "Go to a cell: write its name, such as B7, into the Name Box and press enter. Save: press ctrl+s.",
    "powerpnt.exe": "New slide: press ctrl+m. Start the show: press f5. Save: press ctrl+s.",
    "outlook.exe": "New mail: press ctrl+n. Search: press ctrl+e.",
    "olk.exe": "New mail: press ctrl+n.",
    "code.exe": (
        "Open a file by name: press ctrl+p, write the name, press enter. "
        "Run a command: press ctrl+shift+p. Save: ctrl+s."
    ),
    "spotify.exe": "Play or pause: press space. Search: press ctrl+k, write, press enter.",
    "vlc.exe": "Play or pause: press space. Full screen: press f.",
    **dict.fromkeys(("chrome.exe", "msedge.exe", "firefox.exe", "brave.exe"), _BROWSER),
}


def tip_for(exe: str, own: Mapping[str, str] | None = None) -> str:
    """Return the tip for a program, preferring the user's ``own``; empty if there is none."""
    exe = exe.casefold()
    for source in (own or {}, _TIPS):
        for name, text in source.items():
            if name.casefold().removesuffix(".exe") == exe.removesuffix(".exe"):
                return " ".join(text.split())[:MAX_TIP]
    return ""
