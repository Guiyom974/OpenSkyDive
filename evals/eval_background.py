"""Measures the share of steps in the live task set (``evals/live_tasks.py``) that can run in the background (CR17).

Each task from ``tasks()`` and ``new_tasks()`` is represented by its canonical tool steps against realistic
UI Automation / Win32 snapshots and classified by :func:`openskydive.background.capability`. Nothing touches the
real desktop or requires running models.

Usage: uv run python evals/eval_background.py [--check]
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass

from openskydive import background
from openskydive.geometry import Layout, Monitor, Rect
from openskydive.state import Element, Snapshot, Window
from openskydive.tools import Call

LEFT = Monitor("DISPLAY5", Rect(-1920, 0, 0, 1080), Rect(-1920, 0, 0, 1032), 1.0, False)
MAIN = Monitor("DISPLAY1", Rect(0, 0, 2560, 1600), Rect(0, 0, 2560, 1528), 1.5, True)
LAYOUT = Layout((LEFT, MAIN))

CALC = Window(1, "Calculator", "CalculatorApp.exe", 1, Rect(100, 100, 500, 700))
NOTEPAD = Window(2, "notes.txt - Notepad", "notepad.exe", 2, Rect(100, 100, 900, 700))
EXPLORER = Window(3, "osd-files - File Explorer", "explorer.exe", 3, Rect(100, 100, 1000, 700))
SETTINGS = Window(4, "Settings", "SystemSettings.exe", 4, Rect(100, 100, 1100, 800))
EDGE = Window(5, "OpenSkyDive test page - Edge", "msedge.exe", 5, Rect(100, 100, 1200, 900))
TARGET = Window(6, "OpenSkyDive test target", "python.exe", 6, Rect(100, 100, 1000, 900))
PAINT = Window(7, "Untitled - Paint", "mspaint.exe", 7, Rect(100, 100, 1000, 800))


def _snap(win: Window, *elements: Element) -> Snapshot:
    return Snapshot(LAYOUT, (win,), win, elements, len(elements))


def _el(kind: str, name: str, eid: int, win: Window, *patterns: str, focused: bool = False) -> Element:
    return Element(eid, kind, name, Rect(120, 120, 300, 160), win.hwnd, focused=focused, patterns=frozenset(patterns))


@dataclass(frozen=True)
class LiveTaskSteps:
    """Canonical steps of one live task for background-capability measurement."""

    suite: str
    goal: str
    steps: tuple[tuple[Call, Snapshot, bool], ...]


def build_cases() -> list[LiveTaskSteps]:
    """Build representative snapshots and calls for the live task set in ``evals/live_tasks.py``."""
    calc_snap = _snap(CALC, _el("Text", "Display is 0", 1, CALC))
    notepad_snap = _snap(NOTEPAD, _el("Document", "Text Editor", 1, NOTEPAD, "Value", "Text"))
    explorer_snap = _snap(
        EXPLORER,
        _el("Button", "New", 1, EXPLORER, "Invoke"),
        _el("MenuItem", "Folder", 2, EXPLORER, "Invoke"),
        _el("Edit", "New folder", 3, EXPLORER, "Value", focused=True),
        _el("ListItem", "invoice.txt", 4, EXPLORER, "SelectionItem"),
    )
    settings_snap = _snap(
        SETTINGS,
        _el("Edit", "Find a setting", 1, SETTINGS, "Value"),
        _el("ListItem", "Bluetooth & devices", 2, SETTINGS, "SelectionItem"),
    )
    edge_snap = _snap(
        EDGE,
        _el("Edit", "Name", 1, EDGE, "Value"),
        _el("Edit", "Message", 2, EDGE, "Value"),
        _el("CheckBox", "Newsletter", 3, EDGE, "Toggle"),
        _el("Button", "Accept cookies", 4, EDGE, "Invoke"),
        _el("Hyperlink", "Legal notice", 5, EDGE, "Invoke"),
        _el("Button", "Send", 6, EDGE, "Invoke"),
    )
    target_snap = _snap(
        TARGET,
        _el("ComboBox", "Size", 1, TARGET, "ExpandCollapse"),
        _el("ListItem", "Large", 2, TARGET, "SelectionItem"),
        _el("CheckBox", "Night light", 3, TARGET, "Toggle"),
        _el("ListItem", "Row 3", 4, TARGET, "SelectionItem"),
        _el("Edit", "Title", 5, TARGET, "Value"),
        _el("Button", "Menu", 6, TARGET, "Invoke"),
        _el("MenuItem", "Duplicate", 7, TARGET, "Invoke"),
        _el("Button", "Button 7", 8, TARGET, "Invoke"),
        _el("Button", "Button 9", 9, TARGET, "Invoke"),
    )
    paint_snap = _snap(PAINT)

    return [
        LiveTaskSteps(
            "tuned",
            "open calculator on the left screen",
            (
                (Call("open_app", {"name": "calculator"}), calc_snap, False),
                (Call("move_window", {"window": 1, "screen": "left"}), calc_snap, False),
            ),
        ),
        LiveTaskSteps(
            "tuned",
            "multiply 12 by 34 with the calculator",
            ((Call("write", {"element": 1, "text": "12*34=", "mode": "replace"}), calc_snap, False),),
        ),
        LiveTaskSteps(
            "tuned",
            "put the calculator on the laptop screen",
            ((Call("move_window", {"window": 1, "screen": "main"}), calc_snap, False),),
        ),
        LiveTaskSteps(
            "tuned",
            "close the calculator",
            ((Call("arrange_window", {"window": 1, "how": "close"}), calc_snap, False),),
        ),
        LiveTaskSteps(
            "tuned",
            "open notepad on the left screen and write hello",
            (
                (Call("open_app", {"name": "notepad"}), notepad_snap, False),
                (Call("move_window", {"window": 1, "screen": "left"}), notepad_snap, False),
                (
                    Call("write", {"element": 1, "text": "hello from OpenSkyDive", "mode": "replace"}),
                    notepad_snap,
                    False,
                ),
            ),
        ),
        LiveTaskSteps(
            "tuned",
            "add a second line saying it works",
            ((Call("write", {"element": 1, "text": "it works", "mode": "add"}), notepad_snap, False),),
        ),
        LiveTaskSteps(
            "tuned",
            "add eggs to the shopping list and save it",
            (
                (Call("write", {"element": 1, "text": "eggs", "mode": "add"}), notepad_snap, False),
                (Call("press", {"keys": "ctrl+s"}), notepad_snap, False),
            ),
        ),
        LiveTaskSteps(
            "tuned",
            "make a new folder called Taxes",
            (
                (Call("click", {"element": 1, "kind": "left"}), explorer_snap, False),
                (Call("click", {"element": 2, "kind": "left"}), explorer_snap, False),
                (Call("write", {"element": 3, "text": "Taxes", "mode": "replace"}), explorer_snap, False),
            ),
        ),
        LiveTaskSteps(
            "tuned", "open the invoice file", ((Call("click", {"element": 4, "kind": "double"}), explorer_snap, False),)
        ),
        LiveTaskSteps(
            "tuned",
            "delete the invoice file",
            (
                (Call("click", {"element": 4, "kind": "left"}), explorer_snap, False),
                (Call("press", {"keys": "delete"}), explorer_snap, False),
            ),
        ),
        LiveTaskSteps(
            "tuned",
            "open settings and go to bluetooth",
            (
                (Call("open_app", {"name": "settings"}), settings_snap, False),
                (Call("click", {"element": 2, "kind": "left"}), settings_snap, False),
            ),
        ),
        LiveTaskSteps(
            "tuned", "close settings", ((Call("arrange_window", {"window": 1, "how": "close"}), settings_snap, False),)
        ),
        LiveTaskSteps(
            "tuned",
            "type Anna in the name field",
            ((Call("write", {"element": 1, "text": "Anna", "mode": "replace"}), edge_snap, False),),
        ),
        LiveTaskSteps(
            "tuned", "tick the newsletter box", ((Call("click", {"element": 3, "kind": "left"}), edge_snap, False),)
        ),
        LiveTaskSteps(
            "tuned",
            "click the green circle in the picture",
            ((Call("click_by_sight", {"what": "the green circle"}), edge_snap, False),),
        ),
        LiveTaskSteps("tuned", "scroll down", ((Call("scroll", {"direction": "down"}), edge_snap, True),)),
        LiveTaskSteps(
            "tuned", "scroll back up to the top of the page", ((Call("scroll", {"direction": "top"}), edge_snap, True),)
        ),
        LiveTaskSteps(
            "tuned", "accept the cookies", ((Call("click", {"element": 4, "kind": "left"}), edge_snap, False),)
        ),
        LiveTaskSteps(
            "tuned", "open the legal notice", ((Call("click", {"element": 5, "kind": "left"}), edge_snap, False),)
        ),
        LiveTaskSteps(
            "tuned", "press the send button", ((Call("click", {"element": 6, "kind": "left"}), edge_snap, False),)
        ),
        LiveTaskSteps(
            "tuned",
            "set the size to large",
            (
                (Call("click", {"element": 1, "kind": "left"}), target_snap, False),
                (Call("click", {"element": 2, "kind": "left"}), target_snap, False),
            ),
        ),
        LiveTaskSteps(
            "tuned", "turn on the night light", ((Call("click", {"element": 3, "kind": "left"}), target_snap, False),)
        ),
        LiveTaskSteps(
            "tuned", "double click row 3", ((Call("click", {"element": 4, "kind": "double"}), target_snap, False),)
        ),
        LiveTaskSteps(
            "tuned",
            "click the blue circle",
            ((Call("click_by_sight", {"what": "the blue circle"}), target_snap, False),),
        ),
        LiveTaskSteps(
            "new",
            "open paint on the left screen",
            (
                (Call("open_app", {"name": "paint"}), paint_snap, False),
                (Call("move_window", {"window": 1, "screen": "left"}), paint_snap, False),
            ),
        ),
        LiveTaskSteps(
            "new", "close paint", ((Call("arrange_window", {"window": 1, "how": "close"}), paint_snap, False),)
        ),
        LiveTaskSteps(
            "new",
            "write a short poem about rain in notepad",
            ((Call("write", {"element": 1, "text": "Rain falls softly", "mode": "replace"}), notepad_snap, False),),
        ),
        LiveTaskSteps(
            "new",
            "move notepad to the other screen",
            ((Call("move_window", {"window": 1, "screen": "left"}), notepad_snap, False),),
        ),
        LiveTaskSteps(
            "new",
            "maximize notepad",
            ((Call("arrange_window", {"window": 1, "how": "maximize"}), notepad_snap, False),),
        ),
        LiveTaskSteps("new", "open calculator (FR)", ((Call("open_app", {"name": "calculator"}), calc_snap, False),)),
        LiveTaskSteps(
            "new",
            "7 * 8 on calculator (FR)",
            ((Call("write", {"element": 1, "text": "7*8=", "mode": "replace"}), calc_snap, False),),
        ),
        LiveTaskSteps(
            "new", "close calculator (FR)", ((Call("arrange_window", {"window": 1, "how": "close"}), calc_snap, False),)
        ),
        LiveTaskSteps(
            "new",
            "rename invoice file to bill",
            ((Call("write", {"element": 4, "text": "bill", "mode": "replace"}), explorer_snap, False),),
        ),
        LiveTaskSteps(
            "new",
            "put Bob in name and see you at five in message",
            (
                (Call("write", {"element": 1, "text": "Bob", "mode": "replace"}), edge_snap, False),
                (Call("write", {"element": 2, "text": "see you at five", "mode": "replace"}), edge_snap, False),
            ),
        ),
        LiveTaskSteps(
            "new", "click on the red circle", ((Call("click_by_sight", {"what": "the red circle"}), edge_snap, False),)
        ),
        LiveTaskSteps(
            "new", "untick the newsletter box", ((Call("click", {"element": 3, "kind": "left"}), edge_snap, False),)
        ),
        LiveTaskSteps(
            "new",
            "type budget 2027 as the title and press enter",
            (
                (Call("write", {"element": 5, "text": "budget 2027", "mode": "replace"}), target_snap, False),
                (Call("press", {"keys": "enter"}), target_snap, False),
            ),
        ),
        LiveTaskSteps(
            "new",
            "clear the title",
            ((Call("write", {"element": 5, "text": "", "mode": "replace"}), target_snap, False),),
        ),
        LiveTaskSteps(
            "new",
            "choose duplicate from the menu",
            (
                (Call("click", {"element": 6, "kind": "left"}), target_snap, False),
                (Call("click", {"element": 7, "kind": "left"}), target_snap, False),
            ),
        ),
        LiveTaskSteps(
            "new",
            "press button 7 and then button 9",
            (
                (Call("click", {"element": 8, "kind": "left"}), target_snap, False),
                (Call("click", {"element": 9, "kind": "left"}), target_snap, False),
            ),
        ),
    ]


def measure() -> tuple[int, int, int, int]:
    """Return ``(bg_steps, total_steps, fully_bg_tasks, total_tasks)``."""
    cases = build_cases()
    bg_steps = 0
    total_steps = 0
    fully_bg_tasks = 0
    for task in cases:
        task_bg = True
        for call, snap, can_scroll in task.steps:
            cap = background.capability(call, snap, can_scroll=can_scroll)
            total_steps += 1
            if cap.background:
                bg_steps += 1
            else:
                task_bg = False
        if task_bg:
            fully_bg_tasks += 1
    return bg_steps, total_steps, fully_bg_tasks, len(cases)


def main() -> int:
    """Print the background-capable step share across the live task set."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="verify non-zero background share and exit 0")
    parser.parse_args()
    bg_steps, total_steps, fully_bg_tasks, total_tasks = measure()
    share = (bg_steps / total_steps * 100.0) if total_steps else 0.0
    print(
        f"background: {bg_steps}/{total_steps} steps ({share:.1f}%) can run in the background; "
        f"{fully_bg_tasks}/{total_tasks} desktop tasks need zero foreground steps"
    )
    return 0 if bg_steps > 0 and total_steps > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
