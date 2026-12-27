"""Settings window and three-step first-run setup (CR19).

Both windows inherit :class:`openskydive.panels._Private` so screen captures always exclude them, and use the
shared theme tokens from :mod:`openskydive.theme`. Hardware access (microphones, doctor checks, update checks) goes
through small injectable hooks so tests run cleanly offscreen without touching real audio devices or the network.
"""

from __future__ import annotations

import contextlib
import logging
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal, Protocol

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QFont, QKeyEvent, QPixmap
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from openskydive import config as cfg
from openskydive import doctor, theme
from openskydive.audio import AudioError, Microphone, list_microphones
from openskydive.config import RESTART_REQUIRED_KEYS, AgentProject, Config, ConfigError
from openskydive.guard import TALK_KEYS
from openskydive.panels import _font, _Private, _sheet
from openskydive.paths import CONFIG_PATH, SETUP_DONE_PATH
from openskydive.remote import PairingCode, RemoteError
from openskydive.theme import Palette
from openskydive.updates import UpdateError, UpdateInfo, check_for_updates
from openskydive.voice import KNOWN_VOICES

log = logging.getLogger(__name__)

SETTINGS_WIDTH_PX, SETTINGS_HEIGHT_PX = 900, 620
FIRST_RUN_WIDTH_PX, FIRST_RUN_HEIGHT_PX = 660, 520

SECTIONS: tuple[tuple[str, str], ...] = (
    ("voice", "Voice"),
    ("look", "Look"),
    ("models", "Models"),
    ("safety", "Safety"),
    ("remote", "Remote"),
    ("people", "People"),
    ("helpers", "Helpers"),
    ("privacy", "Privacy"),
)

_FRIENDLY_NAMES: dict[str, str] = {
    "talk_key": "talk key",
    "microphone": "microphone",
    "hands_free": "hands-free at start-up",
    "use_decision_model": "d1-2B decision model",
    "brain": "brain",
    "brain_url": "brain address",
    "brain_start": "brain start mode",
    "brain_config": "brain run config (deprecated)",
    "strata_control": "Strata Control folder",
    "browser_bridge": "browser bridge",
    "bridge_browser": "bridge browser",
    "helpers": "helpers",
    "coder": "program writer",
    "skills": "skills folders",
    "mimo_model": "MiMo model",
    "claude_model": "Claude model",
    "poe_model": "Poe model",
    "poe_points": "Poe max points per task",
    "history_days": "task history retention",
    "history_picture_days": "step picture retention",
    "remote": "paired-phone remote",
}

LOCAL_SUMMARY = (
    "Everything runs locally on your CPU and GPU: speech recognition (Parakeet), vision and planning (Holo), "
    "and voice (Kokoro). Audio stays in memory only, step pictures and MCP screenshots are off by default, and "
    "nothing leaves this computer unless you switch on an optional helper or explicitly ask to check for updates."
)


def needs_setup(marker: Path = SETUP_DONE_PATH) -> bool:
    """Return whether the first-run setup has not been completed or skipped yet."""
    return not marker.exists()


def mark_setup_done(marker: Path = SETUP_DONE_PATH) -> None:
    """Record that first-run setup has been completed or skipped."""
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("done\n", encoding="utf-8")


class MicTestDriver(Protocol):
    """Small interface for live microphone level testing in Settings and First-Run setup."""

    def start(self, microphone: str, on_level: Callable[[float], None], on_error: Callable[[str], None]) -> None:
        """Begin sampling ``microphone`` and push 0..1 levels to ``on_level``."""

    def stop(self) -> None:
        """Stop sampling and close the device."""


class _AudioMicTest:
    """Real WASAPI microphone tester backed by :class:`openskydive.audio.Microphone`."""

    def __init__(self) -> None:
        self._mic: Microphone | None = None
        self._timer = QTimer(interval=50)
        self._on_level: Callable[[float], None] | None = None
        self._timer.timeout.connect(self._poll)

    def start(self, microphone: str, on_level: Callable[[float], None], on_error: Callable[[str], None]) -> None:
        self.stop()
        try:
            mic = Microphone(microphone)
            mic.start()
        except AudioError as exc:
            on_error(str(exc))
            return
        self._mic = mic
        self._on_level = on_level
        self._timer.start()

    def _poll(self) -> None:
        if self._mic is not None and self._on_level is not None:
            self._on_level(self._mic.level)

    def stop(self) -> None:
        self._timer.stop()
        self._on_level = None
        if self._mic is not None:
            try:
                self._mic.stop()
            except AudioError as exc:
                log.warning("microphone stop failed: %s", exc)
            self._mic.close()
            self._mic = None


def _settings_sheet(palette: Palette) -> str:
    """Extend :func:`openskydive.panels._sheet` with combo boxes, checkboxes, and level meters."""
    base = _sheet(palette)
    extra = (
        f"QComboBox, QDoubleSpinBox {{ background: {palette.face}; color: {palette.ink};"
        f" border: 1.5px solid {palette.edge}; border-radius: 8px; padding: {theme.SPACE_S}px;"
        f" min-height: {theme.BUTTON_HEIGHT_PX - 12}px; }}"
        f"QComboBox:focus, QDoubleSpinBox:focus {{ border-color: {palette.active}; }}"
        f"QComboBox::drop-down {{ subcontrol-origin: padding; subcontrol-position: top right; width: 24px;"
        f" border-left: 1px solid {palette.edge}; }}"
        f"QComboBox::down-arrow {{ width: 0px; height: 0px; border-left: 5px solid transparent;"
        f" border-right: 5px solid transparent; border-top: 6px solid {palette.quiet}; }}"
        f"QComboBox QAbstractItemView {{ background: {palette.face}; color: {palette.ink};"
        f" border: 1.5px solid {palette.edge}; selection-background-color: {palette.active};"
        f" selection-color: {palette.button_ink}; }}"
        f"QCheckBox {{ background: transparent; color: {palette.ink}; min-height: 28px;"
        f" padding: 2px {theme.SPACE_S}px; border: 2px solid transparent; border-radius: 6px;"
        f" spacing: {theme.SPACE_S}px; }}"
        f"QCheckBox:focus {{ border-color: {palette.active}; }}"
        f"QCheckBox::indicator {{ width: 16px; height: 16px; border: 2px solid {palette.quiet};"
        f" border-radius: 4px; background: {palette.face}; }}"
        f"QCheckBox::indicator:checked {{ border-color: {palette.active}; background: {palette.active}; }}"
        f"QProgressBar {{ background: {palette.face}; color: {palette.ink}; border: 1.5px solid {palette.edge};"
        f" border-radius: 6px; min-height: 24px; text-align: center; }}"
        f"QProgressBar::chunk {{ background: {palette.active}; border-radius: 4px; }}"
        f"QTableWidget {{ background: {palette.face}; color: {palette.ink}; border: 1.5px solid {palette.edge};"
        f" border-radius: 8px; gridline-color: {palette.edge}; }}"
        f"QTableWidget::item {{ padding: 4px 6px; }}"
        f"QHeaderView::section {{ background: {palette.strap}; color: {palette.ink}; border: none;"
        f" border-bottom: 1px solid {palette.edge}; padding: {theme.SPACE_S}px; }}"
    )
    return base + extra


def _label(text: str, buddy: QWidget) -> QLabel:
    lbl = QLabel(text.replace("&", "&&"))
    lbl.setTextFormat(Qt.TextFormat.PlainText)
    lbl.setBuddy(buddy)
    lbl.setWordWrap(True)
    return lbl


def _note(text: str, palette: Palette) -> QLabel:
    lbl = QLabel(text)
    lbl.setTextFormat(Qt.TextFormat.PlainText)
    lbl.setWordWrap(True)
    lbl.setStyleSheet(f"color: {palette.quiet};")
    return lbl


def _default_doctor_findings(config: Config) -> list[doctor.Finding]:
    """Run safe readiness checks (models, GPU, capture, rights) for the first-run wizard."""
    findings: list[doctor.Finding] = []
    for check in (doctor.check_models, doctor.check_gpu, doctor.check_capture, doctor.check_rights):
        try:
            findings.extend(check())
        except (OSError, ValueError) as exc:
            findings.append(doctor.Finding("problem", "Check", f"{type(exc).__name__}: {exc}"))
    findings.extend(doctor.check_settings(config))
    return findings


def _format_contacts(contacts: dict[str, str]) -> str:
    return "\n".join(f"{name} = {address}" for name, address in contacts.items())


def _parse_contacts(raw: str) -> dict[str, str]:
    return _parse_map(raw, "contacts", "name = address@example.com")


def _format_aliases(aliases: dict[str, str]) -> str:
    return "\n".join(f"{heard} = {written}" for heard, written in aliases.items())


def _parse_aliases(raw: str) -> dict[str, str]:
    return _parse_map(raw, "spoken names", "cloud = Claude")


def _parse_map(raw: str, what: str, example: str) -> dict[str, str]:
    """Parse ``key = value`` lines, skipping blanks and comments, for contacts and spoken names."""
    parsed: dict[str, str] = {}
    for line_no, raw_line in enumerate(raw.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ConfigError(f"{what} line {line_no}: expected '{example}'")
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not key or not value:
            raise ConfigError(f"{what} line {line_no}: both sides of '=' must not be empty")
        parsed[key] = value
    return parsed


def _parse_lines(raw: str) -> tuple[str, ...]:
    return tuple(line.strip() for line in raw.splitlines() if line.strip() and not line.lstrip().startswith("#"))


class SettingsWindow(_Private):
    """Tabbed Settings window for OpenSkyDive with validation, backup, and live apply (CR19)."""

    config_saved = Signal(object)
    _updates_checked = Signal(str)

    def __init__(
        self,
        palette: Palette,
        config: Config,
        *,
        config_path: Path = CONFIG_PATH,
        marker_path: Path = SETUP_DONE_PATH,
        loaded_summary: str = "",
        voices: Sequence[str] = KNOWN_VOICES,
        microphones: Sequence[str] | None = None,
        mic_tester: MicTestDriver | None = None,
        on_saved: Callable[[Config], None] | None = None,
        on_wipe_history: Callable[[], str] | None = None,
        on_clear_memory: Callable[[], str] | None = None,
        on_check_updates: Callable[[], UpdateInfo] | None = None,
        on_rerun_setup: Callable[[], None] | None = None,
        on_forget_ways: Callable[[], str] | None = None,
        on_pair_phone: Callable[[], PairingCode] | None = None,
        on_unpair_phones: Callable[[], int] | None = None,
    ) -> None:
        """Build the Settings window with eight grouped sections.

        ``on_forget_ways`` deletes the ways learnt from tasks that worked (CR18) and returns what to show.
        """
        super().__init__(None, Qt.WindowType.Window)
        self._palette = palette
        self._config = config
        self._config_path = config_path
        self._marker_path = marker_path
        self._loaded_summary = loaded_summary or "Models load when OpenSkyDive starts."
        self._voices = tuple(dict.fromkeys([*voices, config.voice]))
        self._mics = list(list_microphones() if microphones is None else microphones)
        self._mic_tester: MicTestDriver = mic_tester or _AudioMicTest()
        self._mic_testing = False
        self._on_saved = on_saved
        self._on_wipe_history = on_wipe_history
        self._on_clear_memory = on_clear_memory
        self._on_forget_ways = on_forget_ways
        self._on_check_updates = on_check_updates or check_for_updates
        self._on_rerun_setup = on_rerun_setup
        self._on_pair_phone = on_pair_phone
        self._on_unpair_phones = on_unpair_phones
        self._notes: list[QLabel] = []
        self._status_tone: Literal["", "good", "decide", "bad", "quiet"] = ""
        self._updates_checked.connect(self._on_updates_checked)

        self.setWindowTitle("OpenSkyDive settings")
        self.setFont(_font(theme.TEXT_FONT, theme.TEXT_PX))
        self.resize(SETTINGS_WIDTH_PX, SETTINGS_HEIGHT_PX)
        self.setMinimumSize(760, 500)

        self.section_list = QListWidget()
        self.section_list.setAccessibleName("Settings sections")
        self.section_list.setFixedWidth(180)
        for _key, title in SECTIONS:
            self.section_list.addItem(QListWidgetItem(title))
        self.section_list.currentRowChanged.connect(self._on_section_changed)

        self.stack = QStackedWidget()
        self.stack.addWidget(self._wrap(self._build_voice_page()))
        self.stack.addWidget(self._wrap(self._build_look_page()))
        self.stack.addWidget(self._wrap(self._build_models_page()))
        self.stack.addWidget(self._wrap(self._build_safety_page()))
        self.stack.addWidget(self._wrap(self._build_remote_page()))
        self.stack.addWidget(self._wrap(self._build_people_page()))
        self.stack.addWidget(self._wrap(self._build_helpers_page()))
        self.stack.addWidget(self._wrap(self._build_privacy_page()))

        body = QHBoxLayout()
        body.setSpacing(theme.SPACE_M)
        body.addWidget(self.section_list)
        body.addWidget(self.stack, 1)

        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)

        self.save_button = QPushButton("Save")
        self.save_button.setDefault(True)
        self.reset_button = QPushButton("Reset")
        self.close_button = QPushButton("Close")
        self.save_button.clicked.connect(self._save)
        self.reset_button.clicked.connect(self._reset_fields)
        self.close_button.clicked.connect(self.close_for_good)

        footer = QHBoxLayout()
        footer.setSpacing(theme.SPACE_S)
        footer.addWidget(self.status_label, 1)
        footer.addWidget(self.reset_button)
        footer.addWidget(self.close_button)
        footer.addWidget(self.save_button)

        column = QVBoxLayout(self)
        column.setContentsMargins(theme.SPACE_L, theme.SPACE_L, theme.SPACE_L, theme.SPACE_L)
        column.setSpacing(theme.SPACE_M)
        column.addLayout(body, 1)
        column.addLayout(footer)

        self.set_palette(palette)
        self.section_list.setCurrentRow(0)
        self.refresh_from_config(config, loaded_summary=self._loaded_summary)

    def _wrap(self, page: QWidget) -> QScrollArea:
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setWidget(page)
        return area

    def _add_note(self, text: str) -> QLabel:
        lbl = _note(text, self._palette)
        self._notes.append(lbl)
        return lbl

    def _make_combo(self, items: Sequence[str], accessible: str, *, editable: bool = False) -> QComboBox:
        box = QComboBox()
        box.setAccessibleName(accessible)
        box.setEditable(editable)
        box.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        for item in items:
            box.addItem(item)
        return box

    def _build_voice_page(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        form.setSpacing(theme.SPACE_M)
        self.talk_key_combo = self._make_combo(tuple(TALK_KEYS), "Talk key")
        self.speak_check = QCheckBox("Speak replies aloud with Kokoro")
        self.speak_check.setAccessibleName("Speak replies aloud")
        self.voice_combo = self._make_combo(self._voices, "Voice", editable=True)
        self.speech_speed_spin = QDoubleSpinBox()
        self.speech_speed_spin.setAccessibleName("Speech speed")
        self.speech_speed_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.speech_speed_spin.setRange(0.5, 2.0)
        self.speech_speed_spin.setSingleStep(0.05)
        self.speech_speed_spin.setSuffix("x")
        self.speech_speed_spin.setMinimumHeight(theme.BUTTON_HEIGHT_PX)

        mic_choices = ["Windows default", *[m for m in self._mics if m]]
        self.mic_combo = self._make_combo(mic_choices, "Microphone", editable=True)
        self.mic_test_button = QPushButton("Test")
        self.mic_test_button.setAccessibleName("Test microphone")
        self.mic_test_button.clicked.connect(self._toggle_mic_test)
        self.mic_level_bar = QProgressBar()
        self.mic_level_bar.setAccessibleName("Microphone level")
        self.mic_level_bar.setRange(0, 100)
        self.mic_level_bar.setValue(0)
        self.mic_level_bar.setTextVisible(False)
        self.mic_status_label = self._add_note("Click Test and speak to check your microphone.")
        mic_row = QHBoxLayout()
        mic_row.setSpacing(theme.SPACE_S)
        mic_row.addWidget(self.mic_combo, 1)
        mic_row.addWidget(self.mic_test_button)

        self.live_words_combo = self._make_combo(("auto", "on", "off"), "Live words while speaking")
        self.barge_in_check = QCheckBox("Stop speaking immediately when you talk over it")
        self.barge_in_check.setAccessibleName("Barge-in")
        self.hands_free_check = QCheckBox("Listen hands-free at start-up (off by default)")
        self.hands_free_check.setAccessibleName("Hands-free listening")
        self.wake_word_edit = QLineEdit()
        self.wake_word_edit.setAccessibleName("Wake word")
        self.wake_word_edit.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        self.listen_window_spin = QDoubleSpinBox()
        self.listen_window_spin.setAccessibleName("Follow-up listening window")
        self.listen_window_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.listen_window_spin.setRange(0.0, 60.0)
        self.listen_window_spin.setSingleStep(1.0)
        self.listen_window_spin.setSuffix(" s")
        self.listen_window_spin.setMinimumHeight(theme.BUTTON_HEIGHT_PX)

        form.addRow(_label("Talk key (applies after a restart)", self.talk_key_combo), self.talk_key_combo)
        form.addRow(_label("Speech output", self.speak_check), self.speak_check)
        form.addRow(_label("Voice", self.voice_combo), self.voice_combo)
        form.addRow(_label("Speech speed", self.speech_speed_spin), self.speech_speed_spin)
        form.addRow(_label("Microphone (applies after a restart)", self.mic_combo), mic_row)
        form.addRow(_label("Microphone level", self.mic_level_bar), self.mic_level_bar)
        form.addRow("", self.mic_status_label)
        form.addRow(_label("Live words while speaking", self.live_words_combo), self.live_words_combo)
        form.addRow(_label("Barge-in", self.barge_in_check), self.barge_in_check)
        form.addRow(_label("Hands-free (after restart)", self.hands_free_check), self.hands_free_check)
        form.addRow(_label("Wake word", self.wake_word_edit), self.wake_word_edit)
        form.addRow(_label("Follow-up window", self.listen_window_spin), self.listen_window_spin)
        return page

    def _build_look_page(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        form.setSpacing(theme.SPACE_M)
        self.theme_combo = self._make_combo(("system", "light", "dark"), "Theme")
        self.bar_size_combo = self._make_combo(("small", "normal", "large"), "Bar size")
        self.action_speed_combo = self._make_combo(("deliberate", "balanced", "fast"), "Action speed")
        self.background_combo = self._make_combo(("off", "when-possible"), "Background mode")
        form.addRow(_label("Theme", self.theme_combo), self.theme_combo)
        form.addRow(_label("Bar size", self.bar_size_combo), self.bar_size_combo)
        form.addRow(_label("Action and pointer speed", self.action_speed_combo), self.action_speed_combo)
        form.addRow(_label("Background mode", self.background_combo), self.background_combo)
        form.addRow(
            "",
            self._add_note(
                "Theme, bar size, and background mode apply immediately when you click Save. "
                "When 'when-possible', UI Automation actions stay in the background without taking your mouse or focus."
            ),
        )
        return page

    def _build_models_page(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        form.setSpacing(theme.SPACE_M)
        self.loaded_label = QLabel(self._loaded_summary)
        self.loaded_label.setTextFormat(Qt.TextFormat.PlainText)
        self.loaded_label.setWordWrap(True)
        self.decision_model_check = QCheckBox("Run LiquidAI d1-2B decision model alongside Holo (after restart)")
        self.decision_model_check.setAccessibleName("Use decision model")
        self.brain_combo = self._make_combo(("none (Holo only)", "magnitude", "strata"), "Bigger local model")
        self.brain_url_edit = QLineEdit()
        self.brain_url_edit.setAccessibleName("Brain address")
        self.brain_url_edit.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        self.brain_start_combo = self._make_combo(("manual", "auto"), "Brain start mode")
        self.brain_config_edit = QLineEdit()
        self.brain_config_edit.setAccessibleName("Brain run config")
        self.brain_config_edit.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        self.strata_control_edit = QLineEdit()
        self.strata_control_edit.setAccessibleName("Strata Control folder")
        self.strata_control_edit.setMinimumHeight(theme.BUTTON_HEIGHT_PX)

        jobs_row = QHBoxLayout()
        jobs_row.setSpacing(theme.SPACE_S)
        self.brain_job_checks: dict[str, QCheckBox] = {}
        for job in ("split", "draft", "write", "code", "sort"):
            box = QCheckBox(job)
            box.setAccessibleName(f"Brain job {job}")
            self.brain_job_checks[job] = box
            jobs_row.addWidget(box)
        jobs_row.addStretch()

        form.addRow(_label("Loaded right now", self.loaded_label), self.loaded_label)
        form.addRow(_label("Decision model", self.decision_model_check), self.decision_model_check)
        form.addRow(_label("Brain (after restart)", self.brain_combo), self.brain_combo)
        form.addRow(_label("Brain address (after restart)", self.brain_url_edit), self.brain_url_edit)
        form.addRow(_label("Brain start (after restart)", self.brain_start_combo), self.brain_start_combo)
        form.addRow(_label("Brain run config (after restart)", self.brain_config_edit), self.brain_config_edit)
        form.addRow(_label("Strata Control (after restart)", self.strata_control_edit), self.strata_control_edit)
        form.addRow("Brain jobs", jobs_row)
        return page

    def _build_safety_page(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        form.setSpacing(theme.SPACE_M)
        form.addRow(
            "",
            self._add_note(
                "These settings protect your accounts and laptop. They can only be changed here, never by voice."
            ),
        )
        self.blocked_windows_edit = QPlainTextEdit()
        self.blocked_windows_edit.setAccessibleName("Blocked window titles")
        self.blocked_windows_edit.setTabChangesFocus(True)
        self.blocked_windows_edit.setFixedHeight(110)
        self.pause_minutes_spin = QSpinBox()
        self.pause_minutes_spin.setAccessibleName("Default pause length")
        self.pause_minutes_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.pause_minutes_spin.setRange(1, 23 * 60 + 59)
        self.pause_minutes_spin.setSuffix(" min")
        self.pause_minutes_spin.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        self.mcp_agents_check = QCheckBox("Let coding agents use OpenSkyDive through openskydive mcp")
        self.mcp_agents_check.setAccessibleName("MCP agents")
        self.mcp_pictures_check = QCheckBox("Agents may ask for a picture of a window (you agree each session)")
        self.mcp_pictures_check.setAccessibleName("MCP pictures")
        self.secret_box_check = QCheckBox("Let me enter secrets directly into approved fields (off by default)")
        self.secret_box_check.setAccessibleName("Owner secret box")
        self.browser_bridge_combo = self._make_combo(("off", "own-profile"), "Browser bridge")
        self.bridge_browser_combo = self._make_combo(("auto", "firefox", "edge", "chrome"), "Bridge browser")
        self.macro_folders_edit = QPlainTextEdit()
        self.macro_folders_edit.setAccessibleName("Extra macro folders")
        self.macro_folders_edit.setTabChangesFocus(True)
        self.macro_folders_edit.setFixedHeight(84)

        form.addRow(_label("Blocked window words (one per line)", self.blocked_windows_edit), self.blocked_windows_edit)
        form.addRow(_label("Default pause length", self.pause_minutes_spin), self.pause_minutes_spin)
        form.addRow(_label("Coding agents (MCP)", self.mcp_agents_check), self.mcp_agents_check)
        form.addRow(_label("Pictures for agents", self.mcp_pictures_check), self.mcp_pictures_check)
        form.addRow(_label("Secret box", self.secret_box_check), self.secret_box_check)
        form.addRow(_label("Browser bridge (after restart)", self.browser_bridge_combo), self.browser_bridge_combo)
        form.addRow(_label("Bridge browser (after restart)", self.bridge_browser_combo), self.bridge_browser_combo)
        form.addRow(_label("Extra macro folders (one per line)", self.macro_folders_edit), self.macro_folders_edit)
        return page

    def _build_remote_page(self) -> QWidget:
        """Build CR25 controls for the optional private-network phone listener."""
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(theme.SPACE_M)
        intro = QLabel(
            "Pair a phone on your private home network to send typed requests and see the bar, queue and results. "
            "No screen pictures are sent. Strict questions always need an answer at this computer."
        )
        intro.setTextFormat(Qt.TextFormat.PlainText)
        intro.setWordWrap(True)
        self.remote_check = QCheckBox("Allow paired phones on this home network (off by default)")
        self.remote_check.setAccessibleName("Paired-phone remote")
        self.pair_phone_button = QPushButton("Pair a phone")
        self.pair_phone_button.setAccessibleName("Pair a phone with a QR code")
        self.pair_phone_button.clicked.connect(self._pair_phone_clicked)
        self.unpair_phones_button = QPushButton("Unpair all phones")
        self.unpair_phones_button.setAccessibleName("Unpair all phones")
        self.unpair_phones_button.clicked.connect(self._unpair_phones_clicked)
        self.unpair_phones_button.setEnabled(self._on_unpair_phones is not None)
        actions = QHBoxLayout()
        actions.setSpacing(theme.SPACE_S)
        actions.addWidget(self.pair_phone_button)
        actions.addWidget(self.unpair_phones_button)
        actions.addStretch(1)
        self.qr_label = QLabel("")
        self.qr_label.setAccessibleName("Phone pairing QR code")
        self.qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_label.setMinimumHeight(160)
        self.remote_url_label = QLabel("")
        self.remote_url_label.setTextFormat(Qt.TextFormat.PlainText)
        self.remote_url_label.setWordWrap(True)
        self.remote_status_label = self._add_note("Remote is off until you enable it and save.")
        layout.addWidget(intro)
        layout.addWidget(self.remote_check)
        layout.addLayout(actions)
        layout.addWidget(self.qr_label)
        layout.addWidget(self.remote_url_label)
        layout.addWidget(self.remote_status_label)
        layout.addStretch(1)
        return page

    def _pair_phone_clicked(self) -> None:
        """Display a fresh QR code without exposing its one-time secret as text."""
        if self._on_pair_phone is None:
            return
        try:
            code = self._on_pair_phone()
            pixmap = QPixmap()
            if not pixmap.loadFromData(code.png):
                raise ValueError("the QR image could not be created")
            self.qr_label.setPixmap(
                pixmap.scaled(320, 320, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            )
            self.remote_url_label.setText(
                f"Scan with your phone: {code.url.split('#', 1)[0]}\nCertificate fingerprint: {code.fingerprint}"
            )
            self.remote_status_label.setText(
                "QR code ready. The one-time secret expires after five minutes or first use."
            )
        except (RemoteError, OSError, ValueError) as exc:
            self.remote_status_label.setText(str(exc))

    def _unpair_phones_clicked(self) -> None:
        """Revoke every phone key and remove any displayed QR code."""
        if self._on_unpair_phones is None:
            return
        count = self._on_unpair_phones()
        self.qr_label.clear()
        self.remote_url_label.clear()
        self.remote_status_label.setText(f"Unpaired {count} phone(s).")

    def _build_people_page(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        form.setSpacing(theme.SPACE_M)
        self.your_name_edit = QLineEdit()
        self.your_name_edit.setAccessibleName("Your name")
        self.your_name_edit.setMaxLength(60)
        self.your_name_edit.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        self.contacts_edit = QPlainTextEdit()
        self.contacts_edit.setAccessibleName("Contacts")
        self.contacts_edit.setPlaceholderText("marek = marek@example.com")
        self.contacts_edit.setTabChangesFocus(True)
        self.contacts_edit.setFixedHeight(140)
        form.addRow(_label("Your name (for signing drafts)", self.your_name_edit), self.your_name_edit)
        form.addRow(_label("Contacts (name = email per line)", self.contacts_edit), self.contacts_edit)
        self.aliases_edit = QPlainTextEdit()
        self.aliases_edit.setAccessibleName("Spoken names")
        self.aliases_edit.setPlaceholderText("cloud = Claude")
        self.aliases_edit.setTabChangesFocus(True)
        self.aliases_edit.setFixedHeight(120)
        form.addRow(
            _label("Spoken names (misheard word = what to write, per line)", self.aliases_edit), self.aliases_edit
        )
        return page

    def _build_helpers_page(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        form.setSpacing(theme.SPACE_M)
        form.addRow(
            "",
            self._add_note(
                "Optional external models (off by default). Text leaves this computer only when a helper is enabled."
            ),
        )
        helpers_row = QHBoxLayout()
        helpers_row.setSpacing(theme.SPACE_S)
        self.helper_checks: dict[str, QCheckBox] = {}
        for name in ("mimo", "claude", "poe"):
            box = QCheckBox(name)
            box.setAccessibleName(f"Enable {name} helper")
            self.helper_checks[name] = box
            helpers_row.addWidget(box)
        helpers_row.addStretch()
        self.coder_combo = self._make_combo(("local", "mimo", "claude", "poe"), "Program writer")
        self.mimo_model_edit = QLineEdit()
        self.mimo_model_edit.setAccessibleName("MiMo model")
        self.mimo_model_edit.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        self.claude_model_edit = QLineEdit()
        self.claude_model_edit.setAccessibleName("Claude model")
        self.claude_model_edit.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        self.poe_model_edit = QLineEdit()
        self.poe_model_edit.setAccessibleName("Poe model")
        self.poe_model_edit.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        self.poe_points_spin = QSpinBox()
        self.poe_points_spin.setAccessibleName("Poe points limit")
        self.poe_points_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.poe_points_spin.setRange(0, 100_000)
        self.poe_points_spin.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        self.skills_edit = QPlainTextEdit()
        self.skills_edit.setAccessibleName("Skills folders")
        self.skills_edit.setTabChangesFocus(True)
        self.skills_edit.setFixedHeight(84)

        self.agent_projects_table = QTableWidget(0, 3)
        self.agent_projects_table.setAccessibleName("Coding agent projects")
        self.agent_projects_table.setHorizontalHeaderLabels(["Spoken name", "Folder", "Allow write"])
        self.agent_projects_table.verticalHeader().setVisible(False)
        self.agent_projects_table.verticalHeader().setDefaultSectionSize(34)
        header = self.agent_projects_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.agent_projects_table.setMinimumHeight(110)

        self.add_agent_project_button = QPushButton("Add project")
        self.add_agent_project_button.clicked.connect(lambda: self._add_agent_project_row("", "", False))
        self.remove_agent_project_button = QPushButton("Remove selected")
        self.remove_agent_project_button.clicked.connect(self._remove_agent_project_row)
        proj_buttons = QHBoxLayout()
        proj_buttons.setSpacing(theme.SPACE_S)
        proj_buttons.addWidget(self.add_agent_project_button)
        proj_buttons.addWidget(self.remove_agent_project_button)
        proj_buttons.addStretch()

        self.agent_timeout_spin = QSpinBox()
        self.agent_timeout_spin.setAccessibleName("Coding agent time limit in seconds")
        self.agent_timeout_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.agent_timeout_spin.setRange(10, 3600)
        self.agent_timeout_spin.setSuffix(" s")
        self.agent_timeout_spin.setMinimumHeight(theme.BUTTON_HEIGHT_PX)

        form.addRow("Enabled helpers (after restart)", helpers_row)
        form.addRow(_label("Program writer (after restart)", self.coder_combo), self.coder_combo)
        form.addRow(_label("MiMo model (after restart)", self.mimo_model_edit), self.mimo_model_edit)
        form.addRow(_label("Claude model (after restart)", self.claude_model_edit), self.claude_model_edit)
        form.addRow(_label("Poe model (after restart)", self.poe_model_edit), self.poe_model_edit)
        form.addRow(_label("Poe max points per task (after restart)", self.poe_points_spin), self.poe_points_spin)
        form.addRow(_label("Skills folders (after restart)", self.skills_edit), self.skills_edit)
        form.addRow(
            "",
            self._add_note(
                "Coding agent projects (CR26). Only listed folders can be used by Claude Code or Codex. "
                "Projects stay read-only unless Allow write is checked. A write run stays headless: files change "
                "only where the agent's own configuration already allows it, and no interactive prompt is shown."
            ),
        )
        form.addRow(_label("Coding agent projects", self.agent_projects_table), self.agent_projects_table)
        form.addRow("", proj_buttons)
        form.addRow(_label("Agent time limit", self.agent_timeout_spin), self.agent_timeout_spin)
        return page

    def _add_agent_project_row(self, name: str, path: str, write: bool) -> None:
        row = self.agent_projects_table.rowCount()
        self.agent_projects_table.insertRow(row)
        self.agent_projects_table.setItem(row, 0, QTableWidgetItem(name))
        self.agent_projects_table.setItem(row, 1, QTableWidgetItem(path))
        box = QCheckBox("Write")
        box.setAccessibleName(f"Allow write for {name or 'project'}")
        box.setChecked(write)
        self.agent_projects_table.setCellWidget(row, 2, box)

    def _remove_agent_project_row(self) -> None:
        row = self.agent_projects_table.currentRow()
        if row >= 0:
            self.agent_projects_table.removeRow(row)

    def _collect_agent_projects(self) -> dict[str, AgentProject]:
        projects: dict[str, AgentProject] = {}
        seen: dict[str, int] = {}
        for row in range(self.agent_projects_table.rowCount()):
            name_item = self.agent_projects_table.item(row, 0)
            path_item = self.agent_projects_table.item(row, 1)
            name = name_item.text().strip() if name_item else ""
            path = path_item.text().strip() if path_item else ""
            if not name and not path:
                continue
            if not name or not path:
                raise ConfigError(f"coding agent project row {row + 1}: name and folder must not be empty")
            key = name.casefold()
            if key in seen:
                raise ConfigError(
                    f'coding agent project row {row + 1}: "{name}" is already listed in row {seen[key] + 1} '
                    "(names ignore case)"
                )
            seen[key] = row
            box = self.agent_projects_table.cellWidget(row, 2)
            write = isinstance(box, QCheckBox) and box.isChecked()
            projects[name] = AgentProject(path=path, agent_write=write)
        return projects

    def _build_privacy_page(self) -> QWidget:
        page = QWidget()
        form = QFormLayout(page)
        form.setSpacing(theme.SPACE_M)
        self.history_days_spin = QSpinBox()
        self.history_days_spin.setAccessibleName("Keep task history days")
        self.history_days_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.history_days_spin.setRange(1, 3650)
        self.history_days_spin.setSuffix(" days")
        self.history_days_spin.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        self.history_pictures_check = QCheckBox("Save small masked step pictures (off by default)")
        self.history_pictures_check.setAccessibleName("Save step pictures")
        self.history_picture_days_spin = QSpinBox()
        self.history_picture_days_spin.setAccessibleName("Keep step pictures days")
        self.history_picture_days_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.history_picture_days_spin.setRange(1, 365)
        self.history_picture_days_spin.setSuffix(" days")
        self.history_picture_days_spin.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        # Learning from tasks that worked (CR18).
        self.experience_check = QCheckBox("Repeat tasks that worked the same way, without planning again")
        self.experience_check.setAccessibleName("Learn from tasks that worked")
        self.experience_days_spin = QSpinBox()
        self.experience_days_spin.setAccessibleName("Forget learned ways unused for days")
        self.experience_days_spin.setButtonSymbols(QAbstractSpinBox.ButtonSymbols.NoButtons)
        self.experience_days_spin.setRange(1, 3650)
        self.experience_days_spin.setSuffix(" days")
        self.experience_days_spin.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        # Windows notifications (CR24).
        self.notifications_combo = self._make_combo(("off", "on-request", "watch"), "Windows notifications")

        self.wipe_history_button = QPushButton("Delete all history")
        self.clear_memory_button = QPushButton("Clear saved memory")
        self.forget_ways_button = QPushButton("Forget learned ways")
        self.forget_ways_button.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        self.rerun_setup_button = QPushButton("Run first-run setup…")
        self.check_updates_button = QPushButton("Check for updates")
        self.wipe_history_button.clicked.connect(self._ask_wipe)
        self.clear_memory_button.clicked.connect(self._clear_memory)
        self.forget_ways_button.clicked.connect(self._forget_ways)
        self.rerun_setup_button.clicked.connect(self._rerun_setup)
        self.check_updates_button.clicked.connect(self._check_updates)

        self.confirm_wipe_bar = QWidget()
        wipe_layout = QHBoxLayout(self.confirm_wipe_bar)
        wipe_layout.setContentsMargins(theme.SPACE_S, theme.SPACE_S, theme.SPACE_S, theme.SPACE_S)
        wipe_layout.setSpacing(theme.SPACE_S)
        wipe_msg = QLabel("Delete all task logs, step pictures and learned ways?")
        wipe_msg.setTextFormat(Qt.TextFormat.PlainText)
        wipe_msg.setWordWrap(True)
        self.confirm_wipe_button = QPushButton("Delete everything")
        self.cancel_wipe_button = QPushButton("Cancel")
        self.confirm_wipe_button.clicked.connect(self._confirm_wipe)
        self.cancel_wipe_button.clicked.connect(self._cancel_wipe)
        wipe_layout.addWidget(wipe_msg, 1)
        wipe_layout.addWidget(self.cancel_wipe_button)
        wipe_layout.addWidget(self.confirm_wipe_button)
        self.confirm_wipe_bar.hide()

        actions_row = QHBoxLayout()
        actions_row.setSpacing(theme.SPACE_S)
        actions_row.addWidget(self.wipe_history_button)
        actions_row.addWidget(self.clear_memory_button)
        actions_row.addWidget(self.forget_ways_button)
        actions_row.addStretch()

        tools_row = QHBoxLayout()
        tools_row.setSpacing(theme.SPACE_S)
        tools_row.addWidget(self.rerun_setup_button)
        tools_row.addWidget(self.check_updates_button)
        tools_row.addStretch()

        self.privacy_status_label = self._add_note("")

        form.addRow(_label("Keep task history for (after restart)", self.history_days_spin), self.history_days_spin)
        form.addRow(_label("Step pictures", self.history_pictures_check), self.history_pictures_check)
        form.addRow(
            _label("Keep step pictures for (after restart)", self.history_picture_days_spin),
            self.history_picture_days_spin,
        )
        form.addRow(_label("Learn from tasks", self.experience_check), self.experience_check)
        form.addRow(_label("Forget learned ways unused for", self.experience_days_spin), self.experience_days_spin)
        form.addRow(_label("Windows notifications", self.notifications_combo), self.notifications_combo)
        form.addRow("Data", actions_row)
        form.addRow("", self.confirm_wipe_bar)
        form.addRow("Setup and updates", tools_row)
        form.addRow("", self.privacy_status_label)
        return page

    # --- navigation & population -------------------------------------------------------------------------------------

    def set_palette(self, palette: Palette) -> None:
        """Apply ``palette`` to the Settings window live (CR19)."""
        self._palette = palette
        self.setStyleSheet(_settings_sheet(palette))
        for note in self._notes:
            note.setStyleSheet(f"color: {palette.quiet};")
        if self._status_tone:
            self.status_label.setStyleSheet(f"color: {getattr(palette, self._status_tone)};")
        self.confirm_wipe_bar.setStyleSheet(
            f"background: {palette.face}; border: 1.5px solid {palette.decide}; border-radius: 8px;"
        )
        for child in self.findChildren(QWidget):
            child.setFont(self.font())

    def current_section(self) -> str:
        """Return the key of the active section (for example ``voice`` or ``safety``)."""
        idx = self.section_list.currentRow()
        return SECTIONS[idx][0] if 0 <= idx < len(SECTIONS) else "voice"

    def select_section(self, key: str) -> None:
        """Switch the Settings window to section ``key``."""
        for idx, (sec_key, _label_text) in enumerate(SECTIONS):
            if sec_key == key:
                self.section_list.setCurrentRow(idx)
                return

    def _on_section_changed(self, row: int) -> None:
        if 0 <= row < self.stack.count():
            self.stack.setCurrentIndex(row)

    def refresh_from_config(self, config: Config, loaded_summary: str | None = None) -> None:
        """Fill all widgets from ``config``."""
        self._config = config
        if loaded_summary is not None:
            self._loaded_summary = loaded_summary
            self.loaded_label.setText(loaded_summary)

        self.talk_key_combo.setCurrentText(config.talk_key)
        self.speak_check.setChecked(config.speak)
        self.voice_combo.setCurrentText(config.voice)
        self.speech_speed_spin.setValue(config.speech_speed)
        self.mic_combo.setCurrentText(config.microphone or "Windows default")
        self.live_words_combo.setCurrentText(config.live_words)
        self.barge_in_check.setChecked(config.barge_in)
        self.hands_free_check.setChecked(config.hands_free)
        self.wake_word_edit.setText(config.wake_word)
        self.listen_window_spin.setValue(config.listen_window_s)

        self.theme_combo.setCurrentText(config.theme)
        self.bar_size_combo.setCurrentText(config.bar_size)
        self.action_speed_combo.setCurrentText(config.action_speed)
        self.background_combo.setCurrentText(config.background)

        self.decision_model_check.setChecked(config.use_decision_model)
        self.brain_combo.setCurrentText(config.brain or "none (Holo only)")
        self.brain_url_edit.setText(config.brain_url)
        self.brain_start_combo.setCurrentText(config.brain_start)
        self.brain_config_edit.setText(config.brain_config)
        self.strata_control_edit.setText(config.strata_control)
        for job, box in self.brain_job_checks.items():
            box.setChecked(job in config.brain_jobs)

        self.blocked_windows_edit.setPlainText("\n".join(config.blocked_windows))
        self.pause_minutes_spin.setValue(config.pause_minutes)
        self.mcp_agents_check.setChecked(config.mcp_agents)
        self.mcp_pictures_check.setChecked(config.mcp_pictures)
        self.secret_box_check.setChecked(config.secret_box)
        self.remote_check.setChecked(config.remote)
        self.pair_phone_button.setEnabled(config.remote and self._on_pair_phone is not None)
        self.browser_bridge_combo.setCurrentText(config.browser_bridge)
        self.bridge_browser_combo.setCurrentText(config.bridge_browser)
        self.macro_folders_edit.setPlainText("\n".join(config.macro_folders))

        self.your_name_edit.setText(config.your_name)
        self.contacts_edit.setPlainText(_format_contacts(config.contacts))
        self.aliases_edit.setPlainText(_format_aliases(config.voice_aliases))

        for name, box in self.helper_checks.items():
            box.setChecked(name in config.helpers)
        self.coder_combo.setCurrentText(config.coder)
        self.mimo_model_edit.setText(config.mimo_model)
        self.claude_model_edit.setText(config.claude_model)
        self.poe_model_edit.setText(config.poe_model)
        self.poe_points_spin.setValue(config.poe_points)
        self.skills_edit.setPlainText("\n".join(config.skills))
        self.agent_projects_table.setRowCount(0)
        for proj_name, proj in config.agent_projects.items():
            self._add_agent_project_row(proj_name, proj.path, proj.agent_write)
        self.agent_timeout_spin.setValue(config.agent_timeout_s)

        self.history_days_spin.setValue(config.history_days)
        self.history_pictures_check.setChecked(config.history_pictures)
        self.history_picture_days_spin.setValue(config.history_picture_days)
        self.experience_check.setChecked(config.experience)
        self.experience_days_spin.setValue(config.experience_days)
        self.notifications_combo.setCurrentText(config.notifications)

    def bring(self, section: str | None = None) -> None:
        """Show the window in front, optionally at ``section``."""
        if section:
            self.select_section(section)
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.raise_()
        self.activateWindow()
        self.section_list.setFocus()

    # --- saving & actions --------------------------------------------------------------------------------------------

    def _collect_changes(self) -> dict[str, Any]:
        mic_text = self.mic_combo.currentText().strip()
        microphone = "" if mic_text == "Windows default" else mic_text
        brain_text = self.brain_combo.currentText().strip()
        brain = "" if brain_text.startswith("none") else brain_text
        return {
            "talk_key": self.talk_key_combo.currentText().strip(),
            "speak": self.speak_check.isChecked(),
            "voice": self.voice_combo.currentText().strip(),
            "speech_speed": round(self.speech_speed_spin.value(), 2),
            "microphone": microphone,
            "live_words": self.live_words_combo.currentText(),
            "barge_in": self.barge_in_check.isChecked(),
            "hands_free": self.hands_free_check.isChecked(),
            "wake_word": self.wake_word_edit.text().strip(),
            "listen_window_s": round(self.listen_window_spin.value(), 1),
            "theme": self.theme_combo.currentText(),
            "bar_size": self.bar_size_combo.currentText(),
            "action_speed": self.action_speed_combo.currentText(),
            "background": self.background_combo.currentText(),
            "use_decision_model": self.decision_model_check.isChecked(),
            "brain": brain,
            "brain_url": self.brain_url_edit.text().strip(),
            "brain_start": self.brain_start_combo.currentText(),
            "brain_config": self.brain_config_edit.text().strip(),
            "strata_control": self.strata_control_edit.text().strip(),
            "brain_jobs": tuple(job for job, box in self.brain_job_checks.items() if box.isChecked()),
            "blocked_windows": _parse_lines(self.blocked_windows_edit.toPlainText()),
            "pause_minutes": self.pause_minutes_spin.value(),
            "mcp_agents": self.mcp_agents_check.isChecked(),
            "mcp_pictures": self.mcp_pictures_check.isChecked(),
            "secret_box": self.secret_box_check.isChecked(),
            "remote": self.remote_check.isChecked(),
            "browser_bridge": self.browser_bridge_combo.currentText(),
            "bridge_browser": self.bridge_browser_combo.currentText(),
            "macro_folders": _parse_lines(self.macro_folders_edit.toPlainText()),
            "your_name": self.your_name_edit.text().strip(),
            "contacts": _parse_contacts(self.contacts_edit.toPlainText()),
            "voice_aliases": _parse_aliases(self.aliases_edit.toPlainText()),
            "helpers": tuple(name for name, box in self.helper_checks.items() if box.isChecked()),
            "coder": self.coder_combo.currentText(),
            "mimo_model": self.mimo_model_edit.text().strip(),
            "claude_model": self.claude_model_edit.text().strip(),
            "poe_model": self.poe_model_edit.text().strip(),
            "poe_points": self.poe_points_spin.value(),
            "skills": _parse_lines(self.skills_edit.toPlainText()),
            "agent_projects": self._collect_agent_projects(),
            "agent_timeout_s": self.agent_timeout_spin.value(),
            "history_days": self.history_days_spin.value(),
            "history_pictures": self.history_pictures_check.isChecked(),
            "history_picture_days": self.history_picture_days_spin.value(),
            "experience": self.experience_check.isChecked(),
            "experience_days": self.experience_days_spin.value(),
            "notifications": self.notifications_combo.currentText(),
        }

    def _save(self) -> None:
        try:
            changes = self._collect_changes()
            changed_keys = {k for k, v in changes.items() if getattr(self._config, k) != v}
            saved = cfg.save(changes, path=self._config_path)
        except ConfigError as exc:
            self._status_tone = "bad"
            self.status_label.setStyleSheet(f"color: {self._palette.bad};")
            self.status_label.setText(str(exc))
            return

        self._config = saved
        restart_keys = sorted(changed_keys & RESTART_REQUIRED_KEYS)
        if restart_keys:
            names = ", ".join(_FRIENDLY_NAMES.get(k, k) for k in restart_keys)
            self._status_tone = "decide"
            self.status_label.setStyleSheet(f"color: {self._palette.decide};")
            self.status_label.setText(f"Saved. Takes effect after a restart: {names}.")
        else:
            self._status_tone = "good"
            self.status_label.setStyleSheet(f"color: {self._palette.good};")
            self.status_label.setText("Saved and applied.")
        self.config_saved.emit(saved)
        if self._on_saved is not None:
            self._on_saved(saved)

    def _reset_fields(self) -> None:
        self.refresh_from_config(self._config)
        self._status_tone = "quiet"
        self.status_label.setStyleSheet(f"color: {self._palette.quiet};")
        self.status_label.setText("Reverted unsaved changes.")

    def _toggle_mic_test(self) -> None:
        if self._mic_testing:
            self._stop_mic_test()
            return
        mic_text = self.mic_combo.currentText().strip()
        mic_name = "" if mic_text == "Windows default" else mic_text
        self._mic_testing = True
        self.mic_test_button.setText("Stop")
        self.mic_status_label.setText("Listening… speak into the microphone.")

        def on_level(level: float) -> None:
            self.mic_level_bar.setValue(max(0, min(100, round(level * 100))))

        def on_error(err: str) -> None:
            self._stop_mic_test()
            self.mic_status_label.setText(err)

        self._mic_tester.start(mic_name, on_level, on_error)

    def _stop_mic_test(self) -> None:
        self._mic_tester.stop()
        self._mic_testing = False
        self.mic_test_button.setText("Test")
        self.mic_level_bar.setValue(0)
        self.mic_status_label.setText("Click Test and speak to check your microphone.")

    def _ask_wipe(self) -> None:
        self.confirm_wipe_bar.show()
        self.cancel_wipe_button.setFocus()

    def _cancel_wipe(self) -> None:
        self.confirm_wipe_bar.hide()
        self.wipe_history_button.setFocus()

    def _confirm_wipe(self) -> None:
        self.confirm_wipe_bar.hide()
        if self._on_wipe_history is not None:
            self.privacy_status_label.setText(self._on_wipe_history())

    def _clear_memory(self) -> None:
        if self._on_clear_memory is not None:
            self.privacy_status_label.setText(self._on_clear_memory())

    def _forget_ways(self) -> None:
        # Only ways learnt from tasks go, and they are learnt again by doing the tasks, so no confirmation is needed.
        if self._on_forget_ways is not None:
            self.privacy_status_label.setText(self._on_forget_ways())

    def _rerun_setup(self) -> None:
        if self._on_rerun_setup is not None:
            self._on_rerun_setup()

    def _check_updates(self) -> None:
        if not self.check_updates_button.isEnabled():
            return
        self.check_updates_button.setEnabled(False)
        self.privacy_status_label.setText("Checking for updates…")

        def run_check() -> None:
            try:
                info = self._on_check_updates()
                text = f"{info.summary} {info.notes_url}".strip()
            except UpdateError as exc:
                text = f"Update check failed: {exc}."
            with contextlib.suppress(RuntimeError):
                self._updates_checked.emit(text)

        threading.Thread(target=run_check, name="settings-update-check", daemon=True).start()

    def _on_updates_checked(self, text: str) -> None:
        self.check_updates_button.setEnabled(True)
        self.privacy_status_label.setText(text)

    def close_for_good(self) -> None:
        """Stop any microphone test and hide the window."""
        self._stop_mic_test()
        self.hide()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt name
        """Close on Esc."""
        if event.key() == Qt.Key.Key_Escape:
            if self.confirm_wipe_bar.isVisible():
                self._cancel_wipe()
            else:
                self.close_for_good()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt name
        """Hide on window close so Settings can be reopened."""
        event.ignore()
        self.close_for_good()


class FirstRunWindow(_Private):
    """Three-step first-run onboarding: microphone test, talk key, and models/GPU/privacy check (CR19)."""

    setup_finished = Signal(object)

    def __init__(
        self,
        palette: Palette,
        config: Config,
        *,
        config_path: Path = CONFIG_PATH,
        marker_path: Path = SETUP_DONE_PATH,
        microphones: Sequence[str] | None = None,
        mic_tester: MicTestDriver | None = None,
        run_doctor: Callable[[Config], Sequence[doctor.Finding]] | None = None,
        on_finished: Callable[[Config], None] | None = None,
    ) -> None:
        """Build the three-step first-run wizard."""
        super().__init__(None, Qt.WindowType.Window)
        self._palette = palette
        self._config = config
        self._config_path = config_path
        self._marker_path = marker_path
        self._mics = list(list_microphones() if microphones is None else microphones)
        self._mic_tester: MicTestDriver = mic_tester or _AudioMicTest()
        self._mic_testing = False
        self._run_doctor = run_doctor or _default_doctor_findings
        self._on_finished = on_finished
        self._notes: list[QLabel] = []

        self.setWindowTitle("OpenSkyDive setup")
        self.setFont(_font(theme.TEXT_FONT, theme.TEXT_PX))
        self.resize(FIRST_RUN_WIDTH_PX, FIRST_RUN_HEIGHT_PX)
        self.setMinimumSize(560, 440)

        self.step_heading = QLabel("")
        self.step_heading.setTextFormat(Qt.TextFormat.PlainText)
        self.step_heading.setFont(_font(theme.STATUS_FONT, theme.STATUS_PX, QFont.Weight.DemiBold))

        self.stack = QStackedWidget()
        self.stack.addWidget(self._build_step_mic())
        self.stack.addWidget(self._build_step_talk_key())
        self.stack.addWidget(self._build_step_doctor())

        self.skip_button = QPushButton("Skip setup")
        self.back_button = QPushButton("Back")
        self.next_button = QPushButton("Next")
        self.finish_button = QPushButton("Finish")
        self.finish_button.setDefault(True)

        self.skip_button.clicked.connect(self._skip)
        self.back_button.clicked.connect(lambda: self._go(self.stack.currentIndex() - 1))
        self.next_button.clicked.connect(lambda: self._go(self.stack.currentIndex() + 1))
        self.finish_button.clicked.connect(self._finish)

        buttons = QHBoxLayout()
        buttons.setSpacing(theme.SPACE_S)
        buttons.addWidget(self.skip_button)
        buttons.addStretch()
        buttons.addWidget(self.back_button)
        buttons.addWidget(self.next_button)
        buttons.addWidget(self.finish_button)

        column = QVBoxLayout(self)
        column.setContentsMargins(theme.SPACE_L, theme.SPACE_L, theme.SPACE_L, theme.SPACE_L)
        column.setSpacing(theme.SPACE_M)
        column.addWidget(self.step_heading)
        column.addWidget(self.stack, 1)
        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.hide()
        column.addWidget(self.status_label)
        column.addLayout(buttons)

        self.set_palette(palette)
        self._go(0)

    def _build_step_mic(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(theme.SPACE_M)
        intro = QLabel("Pick your microphone and click Test to check that OpenSkyDive hears you clearly.")
        intro.setTextFormat(Qt.TextFormat.PlainText)
        intro.setWordWrap(True)
        self.mic_combo = QComboBox()
        self.mic_combo.setAccessibleName("Microphone")
        self.mic_combo.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        for item in ["Windows default", *[m for m in self._mics if m]]:
            self.mic_combo.addItem(item)
        self.mic_combo.setCurrentText(self._config.microphone or "Windows default")
        self.mic_test_button = QPushButton("Test microphone")
        self.mic_test_button.clicked.connect(self._toggle_mic_test)
        row = QHBoxLayout()
        row.setSpacing(theme.SPACE_S)
        row.addWidget(self.mic_combo, 1)
        row.addWidget(self.mic_test_button)
        self.mic_level_bar = QProgressBar()
        self.mic_level_bar.setAccessibleName("Microphone level")
        self.mic_level_bar.setRange(0, 100)
        self.mic_level_bar.setTextVisible(False)
        self.mic_status_label = QLabel("Typing always works even without a microphone.")
        self.mic_status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.mic_status_label.setWordWrap(True)
        self._notes.append(self.mic_status_label)
        layout.addWidget(intro)
        layout.addLayout(row)
        layout.addWidget(self.mic_level_bar)
        layout.addWidget(self.mic_status_label)
        layout.addStretch()
        return page

    def _build_step_talk_key(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(theme.SPACE_M)
        intro = QLabel("Choose the talk key. Hold it to speak a request, or tap it to type instead.")
        intro.setTextFormat(Qt.TextFormat.PlainText)
        intro.setWordWrap(True)
        self.talk_key_combo = QComboBox()
        self.talk_key_combo.setAccessibleName("Talk key")
        self.talk_key_combo.setMinimumHeight(theme.BUTTON_HEIGHT_PX)
        for key in TALK_KEYS:
            self.talk_key_combo.addItem(key)
        self.talk_key_combo.setCurrentText(self._config.talk_key)
        hint = QLabel("Changing the talk key takes effect after a restart if OpenSkyDive is already running.")
        hint.setTextFormat(Qt.TextFormat.PlainText)
        hint.setWordWrap(True)
        self._notes.append(hint)
        layout.addWidget(intro)
        layout.addWidget(_label("Talk key", self.talk_key_combo))
        layout.addWidget(self.talk_key_combo)
        layout.addWidget(hint)
        layout.addStretch()
        return page

    def _build_step_doctor(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(theme.SPACE_M)
        self.doctor_output = QPlainTextEdit()
        self.doctor_output.setReadOnly(True)
        self.doctor_output.setTabChangesFocus(True)
        self.doctor_output.setAccessibleName("Models and GPU readiness")
        self.recheck_button = QPushButton("Re-check")
        self.recheck_button.clicked.connect(self._populate_doctor)
        self.privacy_summary = QLabel(LOCAL_SUMMARY)
        self.privacy_summary.setTextFormat(Qt.TextFormat.PlainText)
        self.privacy_summary.setWordWrap(True)
        header_row = QHBoxLayout()
        lbl = QLabel("Models and GPU memory check")
        lbl.setTextFormat(Qt.TextFormat.PlainText)
        header_row.addWidget(lbl, 1)
        header_row.addWidget(self.recheck_button)
        layout.addLayout(header_row)
        layout.addWidget(self.doctor_output, 1)
        layout.addWidget(self.privacy_summary)
        self._populate_doctor()
        return page

    def _populate_doctor(self) -> None:
        findings = self._run_doctor(self._config)
        lines = [f"{f.level.upper():7} {f.subject}: {f.text}" for f in findings]
        self.doctor_output.setPlainText("\n".join(lines) or "No checks reported.")

    def _go(self, index: int) -> None:
        clamped = max(0, min(2, index))
        if clamped != 0:
            self._stop_mic_test()
        if clamped == 2:
            self._populate_doctor()
        titles = (
            "Step 1 of 3 · Microphone test",
            "Step 2 of 3 · Talk key",
            "Step 3 of 3 · Models, GPU memory & privacy",
        )
        self.step_heading.setText(titles[clamped])
        self.stack.setCurrentIndex(clamped)
        self.back_button.setVisible(clamped > 0)
        self.next_button.setVisible(clamped < 2)
        self.finish_button.setVisible(clamped == 2)

    def _toggle_mic_test(self) -> None:
        if self._mic_testing:
            self._stop_mic_test()
            return
        mic_text = self.mic_combo.currentText().strip()
        mic_name = "" if mic_text == "Windows default" else mic_text
        self._mic_testing = True
        self.mic_test_button.setText("Stop")
        self.mic_status_label.setText("Listening… speak into the microphone.")

        def on_level(level: float) -> None:
            self.mic_level_bar.setValue(max(0, min(100, round(level * 100))))

        def on_error(err: str) -> None:
            self._stop_mic_test()
            self.mic_status_label.setText(err)

        self._mic_tester.start(mic_name, on_level, on_error)

    def _stop_mic_test(self) -> None:
        self._mic_tester.stop()
        self._mic_testing = False
        self.mic_test_button.setText("Test microphone")
        self.mic_level_bar.setValue(0)

    def _skip(self) -> None:
        self._stop_mic_test()
        mark_setup_done(self._marker_path)
        self.hide()

    def _finish(self) -> None:
        self._stop_mic_test()
        mic_text = self.mic_combo.currentText().strip()
        microphone = "" if mic_text == "Windows default" else mic_text
        talk_key = self.talk_key_combo.currentText().strip()
        changes: dict[str, Any] = {}
        if microphone != self._config.microphone:
            changes["microphone"] = microphone
        if talk_key != self._config.talk_key:
            changes["talk_key"] = talk_key
        try:
            saved = cfg.save(changes, path=self._config_path) if changes else self._config
        except ConfigError as exc:
            self.status_label.setStyleSheet(f"color: {self._palette.bad};")
            self.status_label.setText(str(exc))
            self.status_label.show()
            return
        self._config = saved
        self.status_label.clear()
        self.status_label.hide()
        mark_setup_done(self._marker_path)
        self.setup_finished.emit(saved)
        if self._on_finished is not None:
            self._on_finished(saved)
        self.hide()

    def refresh_from_config(self, config: Config) -> None:
        """Update setup controls from ``config`` so rerunning setup keeps current settings (CR19)."""
        self._config = config
        self.mic_combo.setCurrentText(config.microphone or "Windows default")
        self.talk_key_combo.setCurrentText(config.talk_key)
        self.status_label.clear()
        self.status_label.hide()

    def set_palette(self, palette: Palette) -> None:
        """Apply ``palette`` to the first-run setup window live."""
        self._palette = palette
        self.setStyleSheet(_settings_sheet(palette))
        for note in self._notes:
            note.setStyleSheet(f"color: {palette.quiet};")
        self.status_label.setStyleSheet(f"color: {palette.bad};")
        for child in self.findChildren(QWidget):
            child.setFont(self.font())
        self.step_heading.setFont(_font(theme.STATUS_FONT, theme.STATUS_PX, QFont.Weight.DemiBold))

    def bring(self) -> None:
        """Reset to step 1 and show in front."""
        self.status_label.clear()
        self.status_label.hide()
        self._go(0)
        self.show()
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.raise_()
        self.activateWindow()

    def close_for_good(self) -> None:
        """Stop microphone sampling and hide."""
        self._stop_mic_test()
        self.hide()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt name
        """Hide on Esc without losing setup state."""
        if event.key() == Qt.Key.Key_Escape:
            self.close_for_good()
        else:
            super().keyPressEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt name
        """Hide on close."""
        event.ignore()
        self.close_for_good()
