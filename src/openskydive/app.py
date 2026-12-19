"""The running app: connects talk key, microphone, bar, voice and the agent.

Threads: the interface lives in the main thread; one worker carries out requests one after another; one worker records
and transcribes. Workers reach the interface only through :class:`_Relay`.
"""

from __future__ import annotations

import ctypes
import logging
import os
import queue
import threading
import time
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

import numpy as np
from PySide6.QtCore import QObject, QPoint, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QDesktopServices, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QDialog, QMenu, QSystemTrayIcon

from openskydive import (
    approval,
    background,
    language,
    macro_words,
    mcp_host,
    modes,
    schedule,
    scope,
    screens,
    theme,
    updates,
    windows,
)
from openskydive import config as cfg
from openskydive.agent import Result, Step
from openskydive.audio import RATE, AudioError, Microphone, Samples
from openskydive.config import Config, ConfigError
from openskydive.desktop import Question
from openskydive.engine import EngineError
from openskydive.geometry import Monitor, Point, Rect
from openskydive.guard import Guard
from openskydive.history import HistoryStore
from openskydive.hud import (
    ANNOTATION_TTL_MS,
    SPOTS,
    AnnotationOverlay,
    AnnotationStyle,
    Bar,
    Display,
    Mode,
    Outline,
    PointerRing,
    ScreenBorder,
    TypeBox,
    palette_for,
)
from openskydive.loopback import local_client
from openskydive.panels import AgentResultWindow, ChatWindow, HistoryWindow, PauseDialog, ScopeDialog
from openskydive.paths import APP_DIR, CONFIG_PATH, DATA_DIR, HISTORY_PICTURES_DIR, LOG_DIR, SETUP_DONE_PATH
from openskydive.pipes import PipeError, PipeServer
from openskydive.quick import SettingCommand, understand_setting
from openskydive.remote import PairingCode, RemoteError, RemoteService
from openskydive.secret_box import SecretBoxWindow, SecretRequest
from openskydive.session import BRAIN_TIMEOUT_S, QueuedRequest, Session, strip_next_prefix, understand_queue
from openskydive.settings_panel import FirstRunWindow, SettingsWindow, needs_setup
from openskydive.startup import StartupError, set_start_with_windows, starts_with_windows
from openskydive.steering import Earlier, steer
from openskydive.talk import Conversation
from openskydive.voice import (
    KNOWN_VOICES,
    MIN_SECONDS,
    BargeInDetector,
    EarlyEndpoint,
    Ears,
    HandsFreeListener,
    LiveTranscriber,
    Mouth,
    SileroStream,
    is_bare_cancel,
    live_words_enabled,
    understand_hands_free,
    understand_reply,
)
from openskydive.waiver import spoken
from openskydive.win32 import kernel32

log = logging.getLogger(__name__)

# Shorter than this, the talk key was tapped, which opens the box for typing.
TAP_S = 0.3
CONFIRM_S = 15.0
SECRET_WAIT_S = 300.0
# How long an answer may take before it counts as a new request.
FOLLOW_UP_S = 90.0
ERROR_ALREADY_EXISTS = 183
_OWN_PIDS = frozenset({os.getpid()})
# How long switching the agent pipe off may wait for each of its threads (CR11).
PIPE_STOP_S = 2.0


class _Relay(QObject):
    """Runs functions in the interface thread on behalf of workers."""

    soon = Signal(object)
    now = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.soon.connect(self._run, Qt.ConnectionType.QueuedConnection)
        self.now.connect(self._run, Qt.ConnectionType.BlockingQueuedConnection)

    @staticmethod
    def _run(function: Callable[[], None]) -> None:
        function()


class _Pending:
    """A confirmation that is waiting for the user."""

    def __init__(self, question: Question) -> None:
        self.question = question
        self.shown = time.perf_counter()
        self.answer: bool | None = None
        self.done = threading.Event()

    def settle(self, answer: bool) -> None:
        """Record the first answer; later ones change nothing."""
        if self.answer is None:
            self.answer = answer
            self.done.set()


class _SecretPending:
    """One owner-panel result; the first completion wins and no text is stored."""

    def __init__(self, request: SecretRequest) -> None:
        self.request = request
        self.value: bytearray | None = None
        self.done = threading.Event()

    def settle(self, value: bytearray | None) -> None:
        """Complete once; later signals cannot replace or reuse the value."""
        if self.done.is_set():
            if value is not None:
                value[:] = b"\0" * len(value)
            return
        self.value = value
        self.done.set()


class _AgentStation:
    """What coding agents over MCP get from the app (CR11): the bar, its questions and the session.

    Each call runs in the task worker, like a request of the person, so there is one bar, one guard and one policy. The
    pipe that the calls come over is served only while ``mcp_agents`` is on.
    """

    def __init__(self, app: App) -> None:
        self._app = app
        self.host = mcp_host.AgentHost(self)
        self._server: PipeServer | None = None
        # The thread that stops a pipe switched off a moment ago.
        self._closing: threading.Thread | None = None

    @property
    def serving(self) -> bool:
        """Whether agents can connect now."""
        return self._server is not None

    def serve(self) -> str:
        """Start listening on the pipe; return what went wrong, or ``""``."""
        if self._server is not None:
            return ""
        if self._closing is not None:
            # The pipe that was just switched off must have let go of its name first.
            self._closing.join(PIPE_STOP_S)
            self._closing = None
        server = PipeServer(self.host.serve)
        try:
            server.start()
        except PipeError as exc:
            log.warning("agent pipe: %s", exc)
            return str(exc)
        self._server = server
        log.info("agents can connect over %s", server.name)
        return ""

    def close(self, *, wait: bool = False) -> None:
        """Stop listening, and stop the agent that drives: switching access off must end what it does now too.

        The pipe's threads are waited for in a thread of their own, so that the settings window does not freeze;
        ``wait`` waits here instead, as when the app quits.
        """
        server, self._server = self._server, None
        if server is None:
            return
        self.host.stop_by_user()
        if wait:
            server.stop(PIPE_STOP_S)
            return
        self._closing = threading.Thread(target=server.stop, args=(PIPE_STOP_S,), name="agent-pipe-stop", daemon=True)
        self._closing.start()

    def busy(self) -> str:
        """Return why an agent must wait now, or ``""``."""
        app = self._app
        session = app.session
        if not getattr(app, "_ready", False) or getattr(app, "_closing", False):
            return "OpenSkyDive is not ready"
        if app._running:
            return "the person's own task is running"
        if app._pending is not None:
            return "a question is open on the bar"
        if session.macro_running or (session.macros is not None and session.macros.listening):
            return "macro mode is open"
        return ""

    def pictures_allowed(self) -> bool:
        """Return whether pictures may be sent to agents at all."""
        return bool(self._app.config.mcp_pictures)

    def ask(self, question: Question) -> bool:
        """Ask the person on the bar."""
        return self._app.confirm(question)

    def observe(self, client: str, window: str, picture: bool) -> tuple[str, bytes | None]:
        """Read the desktop for ``client``."""
        return self._run(client, lambda ui, place, _plan, _stops: self._app.session.agent_observe(
            client, window, picture, ui, place))  # fmt: skip

    def act(self, client: str, action: str, args: dict[str, Any]) -> str:
        """Carry out one action of ``client``."""
        return self._run(client, lambda ui, place, plan, stops: self._app.session.agent_act(
            client, action, args, ui, plan, place, stops))  # fmt: skip

    def task(self, client: str, goal: str, progress: Callable[[str], None]) -> mcp_host.Reply:
        """Carry out a whole goal of ``client`` and return its end and steps."""

        def plan_too(plan: Callable[[str], None]) -> Callable[[str], None]:
            def both(text: str) -> None:
                plan(text)
                progress(text)

            return both

        result = self._run(client, lambda ui, place, plan, stops: self._app.session.agent_task(
            client, goal, ui, plan_too(plan), place, stops))  # fmt: skip
        return mcp_host.task_reply(result)

    def read(self, client: str, window: str) -> str:
        """Read a window or document for ``client``."""
        return self._run(
            client, lambda ui, place, _plan, _stops: self._app.session.agent_read(client, window, ui, place)
        )

    def stop(self) -> None:
        """Stop the agent's running call; the person's queued requests stay."""
        self._app._keep_queue_on_stop = getattr(self._app, "_keep_queue_on_stop", 0) + 1
        self._app.guard.request_stop()

    def status(self) -> dict[str, str]:
        """Return the mode and the scope."""
        session = self._app.session
        limit = session.scope
        return {"Mode": modes.MODE_NAMES[session.mode], "Scope": f"only {limit.name}" if limit else "everything"}

    def _run(self, client: str, job: Callable[[Any, Callable[[str], None], Callable[[str], None], int], Any]) -> Any:
        """Run ``job`` in the task worker while the bar says that ``client`` is working, and return what it returns."""
        app = self._app
        stops = app.guard.stops
        relay = app._relay.soon
        relay.emit(lambda: app._agent_started(client))

        def place(name: str) -> None:
            relay.emit(lambda: app._agent_place(client, name))

        def plan(text: str) -> None:
            relay.emit(lambda: app._agent_plan(text))

        try:
            return app._tasks.submit(job, app, place, plan, stops).result()
        finally:
            relay.emit(app._agent_finished)


class App:
    """The controller. It implements :class:`openskydive.desktop.Interface` for the agent."""

    def __init__(self, config: Config, guard: Guard, qt: QApplication) -> None:
        """Build the windows and start loading; the app is usable when the bar says so."""
        self.config, self.guard, self._qt = config, guard, qt
        self._config_path = CONFIG_PATH
        self._setup_marker = SETUP_DONE_PATH
        palette = palette_for(config.theme)
        self._palette = palette
        self._relay = _Relay()
        self.bar, self.box, self.outline = (
            Bar(palette, config.bar_size),
            TypeBox(palette, config.bar_size),
            Outline(palette),
        )
        # CR12: the ring that rests on a target before each click, and the frame around the screen in use.
        self.pointer, self.border = PointerRing(palette), ScreenBorder(palette)
        self._overlays: dict[str, AnnotationOverlay] = {}
        self.bar.answered.connect(self._clicked)
        self.bar.menu_wanted.connect(self._bar_menu)
        self.box.submitted.connect(self._typed)
        self.box.closed.connect(self._back_to_work)
        self.session = Session(config, guard)
        self.session.bar_rect = self._bar_rect
        self.session.on_news = lambda text: self._relay.soon.emit(lambda: self._news(text))
        self.session.on_due = self._due
        self.session.on_agent_result = lambda answer: self._relay.soon.emit(lambda: self._open_agent_result(answer))
        self._remote: RemoteService | None = None
        self._hear_ms_queue: deque[float] = deque()
        self._tasks = ThreadPoolExecutor(1, "task")
        self._speech = ThreadPoolExecutor(1, "speech")
        self._live_pool = ThreadPoolExecutor(1, "live")
        self._microphone: Microphone | None = None
        self._ears: Ears | None = None
        self._mouth: Mouth | None = None
        self._mouth_loading = False
        self._pending_speech: str | None = None
        self._closing = False
        self._ready = self._recording = False
        self._hands_free = config.hands_free
        self._monitoring = False
        self._live_inflight = False
        self._live_transcriber: LiveTranscriber | None = None
        self._barge_in: BargeInDetector | None = None
        self._hands_free_listener: HandsFreeListener | None = None
        self._early_endpoint = EarlyEndpoint(clock=time.perf_counter)
        self._pending_listen_window = False
        self._audio_queue: queue.SimpleQueue[Samples | None] = queue.SimpleQueue()
        self._audio_thread: threading.Thread | None = None
        self._running = 0
        self._keep_queue_on_stop = 0
        self._talk_started = 0.0
        # When the guard saw the talk key go down last; a question counts only keys and speech from after it (CR22).
        self._talk_pressed = 0.0
        self._pending: _Pending | None = None
        self._secret_box: SecretBoxWindow | None = None
        self._secret_pending: _SecretPending | None = None
        self._secret_lock = threading.Lock()
        # A question of the agent that the next request may answer: (goal, the user's words, question, time).
        self._open_question: tuple[str, str, str, float] | None = None
        # The request that runs or has just ended, and when it ended, for corrections such as "no, the other one".
        self._earlier: Earlier | None = None
        self._earlier_ended = 0.0
        # The language of the last request when it was not English, for the short fixed answers (CR10).
        self._language = ""
        # What the lookout found while a task was using the bar.
        self._unheard: list[str] = []
        self._last_window = 0
        self._monitor: Monitor | None = None
        # What is about to be used, so the bar must not cover it.
        self._targets: tuple[Rect, ...] = ()
        self._display = Display("loading", "Getting ready", "Loading the models. This takes about ten seconds.")
        # While the step waits (for the user, or for Windows): what the bar says, and what it said before (CR22).
        self._wait_display: Display | None = None
        self._before_wait = self._display
        self._hide_timer = QTimer(singleShot=True)
        self._hide_timer.timeout.connect(self._on_hide_timeout)
        self._live_timer = QTimer(interval=400)
        self._live_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._live_timer.timeout.connect(self._poll_live_words)
        # Tells the user when a pause of the confirmations has run out.
        self._pause_timer = QTimer(singleShot=True)
        self._pause_timer.timeout.connect(self._pause_over)
        # Made on first use, then only hidden, so that the conversation stays until the app quits.
        self._chat: ChatWindow | None = None
        self._agent_result: AgentResultWindow | None = None
        self._history: HistoryWindow | None = None
        self._settings: SettingsWindow | None = None
        self._first_run: FirstRunWindow | None = None
        # Coding agents over MCP (CR11): served once the models are loaded, if mcp_agents is on. Questions are asked one
        # at a time, since an agent's question and "<agent> is working. Stop it?" can come from different threads.
        self._agents = _AgentStation(self)
        self._agent_display: Display | None = None
        self._confirm_lock = threading.Lock()
        self._events = QTimer(interval=15)
        self._events.timeout.connect(self._pump)
        self._events.start()
        self.tray = self._make_tray(palette)
        self._show(self._display)
        self._tasks.submit(self._load)

    # --- start and end -----------------------------------------------------------------------------------------------

    def _make_tray(self, palette: theme.Palette) -> QSystemTrayIcon:
        picture = QPixmap(64, 64)
        picture.fill(QColor(0, 0, 0, 0))
        painter = QPainter(picture)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # The dial alone, in colours that show on both a light and a dark taskbar.
        painter.setPen(QColor(theme.NIGHT.active))
        painter.setBrush(QColor(theme.NIGHT.face))
        painter.drawEllipse(3, 3, 58, 58)
        pen = painter.pen()
        pen.setWidth(7)
        pen.setColor(QColor(theme.NIGHT.decide))
        painter.setPen(pen)
        painter.drawLine(32, 34, 44, 16)
        painter.end()
        tray = QSystemTrayIcon(QIcon(picture))
        tray.setToolTip(f"OpenSkyDive: hold {self._active_talk_key().title()} and speak")
        menu = QMenu()
        self._add_menu_entries(menu)
        # The pause entry says how long the pause runs, which changes; it is worded again each time the menu opens.
        menu.aboutToShow.connect(lambda: self._word_menu_entries(menu))
        for text, action in (
            ("Type a request", self._open_box),
            ("Stop the current task", self.guard.request_stop),
            ("Pause or continue the macro", self._toggle_pause),
            ("Clear screen annotations", self.clear_annotations),
            ("Clear saved memory", self._clear_memory),
            ("Check for updates", self._check_updates_from_tray),
            ("Open the app folder", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(APP_DIR)))),
            ("Quit", self._qt.quit),
        ):
            entry = QAction(text, menu)
            entry.triggered.connect(lambda _checked=False, run=action: run())
            menu.addAction(entry)
        starting = QAction("Start with Windows", menu, checkable=True, checked=starts_with_windows())
        starting.triggered.connect(self._set_startup)
        menu.insertAction(menu.actions()[-1], starting)
        self._starting = starting
        tray.setContextMenu(menu)
        self._menu = menu  # the tray icon does not keep it alive
        tray.show()
        return tray

    # --- the right-click menu: pausing confirmations, and the chat with the brain ------------------------------------

    def _add_menu_entries(self, menu: QMenu) -> None:
        """Put the entries shared by the tray menu and the bar's right-click menu at the end of ``menu``."""
        choose = QMenu("Mode", menu)
        group = QActionGroup(choose)
        for mode in modes.MODES:
            entry = QAction(modes.MODE_NAMES[mode], choose, checkable=True)
            entry.setData(mode)
            entry.triggered.connect(lambda _checked=False, wanted=mode: self._set_mode(wanted))
            group.addAction(entry)
            choose.addAction(entry)
        menu.addMenu(choose).setObjectName("mode")
        limit = QAction(menu)
        limit.setObjectName("scope")
        limit.triggered.connect(lambda _checked=False: self._choose_scope())
        menu.addAction(limit)
        hands_free = QAction("Hands-free listening", menu, checkable=True)
        hands_free.setObjectName("hands_free")
        hands_free.triggered.connect(lambda checked=False: self._set_hands_free(checked))
        menu.addAction(hands_free)
        bg_mode = QAction("Background mode", menu, checkable=True)
        bg_mode.setObjectName("background")
        bg_mode.triggered.connect(lambda checked=False: self._set_background(checked))
        menu.addAction(bg_mode)
        menu.addSeparator()
        pause, chat, agent_res, hist, settings = (
            QAction(menu),
            QAction(menu),
            QAction("Last coding agent answer…", menu),
            QAction("History…", menu),
            QAction("Settings…", menu),
        )
        pause.setObjectName("pause")
        chat.setObjectName("chat")
        agent_res.setObjectName("agent_result")
        hist.setObjectName("history")
        settings.setObjectName("settings")
        pause.triggered.connect(lambda _checked=False: self._pause_or_resume())
        chat.triggered.connect(lambda _checked=False: self._open_chat())
        agent_res.triggered.connect(lambda _checked=False: self._open_agent_result())
        hist.triggered.connect(lambda _checked=False: self._open_history())
        settings.triggered.connect(lambda _checked=False: self._open_settings())
        # The same as saying "forget how you did that" (CR18).
        forget = QAction("Forget how the last task was done", menu)
        forget.setObjectName("forget_way")
        forget.triggered.connect(lambda _checked=False: self._forget_last_way())
        menu.addAction(pause)
        menu.addAction(chat)
        menu.addAction(agent_res)
        menu.addAction(hist)
        menu.addAction(forget)
        menu.addAction(settings)
        menu.addSeparator()
        self._word_menu_entries(menu)

    def _word_menu_entries(self, menu: QMenu) -> None:
        """Word the shared entries for the current state."""
        for entry in menu.actions():
            if entry.objectName() == "mode" and isinstance(choose := entry.menu(), QMenu):
                entry.setText(f"Mode: {modes.MODE_NAMES[self.session.mode]}")
                for choice in choose.actions():
                    choice.setChecked(choice.data() == self.session.mode)
            elif entry.objectName() == "scope":
                limit = self.session.scope
                name = limit.name.replace("&", "&&") if limit else ""
                entry.setText(f"Scope: only {name}…" if limit else "Scope…")
            elif entry.objectName() == "hands_free":
                entry.setChecked(bool(getattr(self, "_hands_free", False)))
            elif entry.objectName() == "background":
                entry.setChecked(bool(getattr(self.session, "background", False)))
            elif entry.objectName() == "pause":
                until = self.session.waiver.until()
                entry.setText(f"Resume confirmations (paused until {until})" if until else "Pause confirmations…")
            elif entry.objectName() == "chat":
                entry.setEnabled(bool(self.config.brain))
                entry.setText("Chat with the brain" if self.config.brain else "Chat with the brain (none set up)")
            elif entry.objectName() == "agent_result":
                service = getattr(self.session, "coding_agents", None)
                last = getattr(service, "last_answer", None) if service is not None else None
                entry.setEnabled(last is not None)

    def _set_mode(self, mode: modes.Mode) -> None:
        """Switch the mode from the menu, and say what it means."""
        self.session.set_mode(mode)
        self._update_badge()
        self._mode_notice(modes.MODE_SAID[mode])

    def _forget_last_way(self) -> None:
        """Forget how the last request was done, so that it is planned again next time (CR18)."""
        forget = getattr(self.session, "forget_last_way", None)
        if forget is not None:
            self._mode_notice(self._reply_text(forget()))

    def _set_background(self, on: bool) -> None:
        """Switch background mode on or off for this session from the menu (CR17)."""
        self.session.set_background(on)
        self._update_badge()
        msg = (
            "Background mode is on: UI Automation actions stay in the background."
            if on
            else "Background mode is off: actions use the foreground as usual."
        )
        self._mode_notice(self._reply_text(msg))

    def _choose_scope(self) -> None:
        """Ask where OpenSkyDive may look and act, offering the programs with an open window and the screens."""
        offered = scope.choices(windows.list_windows(_OWN_PIDS), screens.read_layout())
        dialog = ScopeDialog(self._palette, offered, self.session.scope)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        chosen = dialog.chosen()
        had = self.session.scope is not None
        self.session.set_scope(chosen)
        self._update_badge()
        self._mode_notice(chosen.told() if chosen else scope.LIFTED if had else scope.NOTHING_TO_LIFT)

    def _mode_notice(self, text: str) -> None:
        """Say a change of mode or scope without hiding what a running task shows on the bar."""
        if self._running or self._pending:
            self.tray.showMessage("OpenSkyDive", text, QSystemTrayIcon.MessageIcon.Information, 5000)
        else:
            self._show(Display("ready", text), hide_after=6)

    def _active_talk_key(self) -> str:
        """Return the talk key the input guard currently listens for (updates only on restart)."""
        guard = getattr(self, "guard", None)
        cfg_obj = getattr(self, "config", None)
        fallback = cfg_obj.talk_key if cfg_obj is not None else "right alt"
        return str(getattr(guard, "talk_key", fallback))

    def _update_badge(self) -> None:
        """Show the mode and the scope on the bar, and in the tray icon's tip."""
        badge = self.session.badge() if hasattr(self.session, "badge") else ""
        remote = getattr(self, "_remote", None)
        if remote is not None and remote.address is not None:
            badge = " · ".join(part for part in (badge, "remote on") if part)
        self.bar.set_badge(badge)
        tip = f"OpenSkyDive: hold {self._active_talk_key().title()} and speak"
        self.tray.setToolTip(f"{tip}. {badge}" if badge else tip)

    def _bar_menu(self, where: QPoint) -> None:
        """Show the right-click menu of the bar at ``where``."""
        menu = QMenu()
        self._add_menu_entries(menu)
        menu.exec(where)

    def _pause_or_resume(self) -> None:
        """End the pause of confirmations, or ask for how long to start one."""
        waiver = self.session.waiver
        if waiver.end():
            self._pause_timer.stop()
            self._notice("Confirmations are back", "OpenSkyDive asks you again before risky steps.")
            return
        dialog = PauseDialog(self._palette, default_minutes=self.config.pause_minutes)
        if dialog.exec() != QDialog.DialogCode.Accepted or not (seconds := dialog.duration()):
            return
        waiver.start(seconds)
        log.info("confirmations paused for %d s", seconds)
        self._pause_timer.start(seconds * 1000)
        self._notice(
            f"Confirmations paused for {spoken(seconds)}",
            f"Until {waiver.until()}. Deleting, running commands and sending still ask. "
            "Right-click the bar or the tray icon to resume.",
        )

    def _pause_over(self) -> None:
        if not self.session.waiver.active:
            self._notice("Confirmations are back", "The pause has ended; OpenSkyDive asks again before risky steps.")

    def _notice(self, title: str, detail: str) -> None:
        """Tell the user about the pause without hiding what a running task shows on the bar."""
        until = self.session.waiver.until()
        tip = f"OpenSkyDive: hold {self._active_talk_key().title()} and speak"
        self.tray.setToolTip(f"{tip}. Confirmations paused until {until}" if until else tip)
        if self._running or self._pending:
            self.tray.showMessage(title, detail, QSystemTrayIcon.MessageIcon.Information, 6000)
        else:
            self._show(Display("ready", title, detail), hide_after=8)

    def _open_chat(self) -> None:
        """Show the chat with the brain, made on first use."""
        if not self.config.brain:
            self._show(Display("failed", "No brain is set up", 'Set brain = "strata" in config.toml.'), hide_after=6)
            return
        if self._chat is None:
            client = local_client(self.config.brain_url, timeout=BRAIN_TIMEOUT_S)
            self._chat = ChatWindow(self._palette, Conversation(client), self.session.brain_name or "the brain")
        self._chat.bring()

    def _open_agent_result(self, answer: object | None = None) -> None:
        """Show the private window with the full answer of the last coding-agent run (CR26)."""
        target = answer
        if target is None:
            service = getattr(self.session, "coding_agents", None)
            target = getattr(service, "last_answer", None) if service is not None else None
        if target is None:
            self._show(Display("ready", "No coding agent has answered yet."), hide_after=4)
            return
        if getattr(self, "_agent_result", None) is None or self._agent_result is None:
            self._agent_result = AgentResultWindow(self._palette, target)
            self._agent_result.bring()
        else:
            self._agent_result.bring(target)

    def _open_history(self) -> None:
        """Show the task history and replay window, made on first use."""
        if self._history is None:
            self._history = HistoryWindow(
                self._palette,
                HistoryStore(LOG_DIR, HISTORY_PICTURES_DIR, experience=getattr(self.session, "experience", None)),
                history_days=self.config.history_days,
                picture_days=self.config.history_picture_days,
                pictures_enabled=self.config.history_pictures,
                lang="fr" if getattr(self, "_language", "") == "fr" else "en",
                on_wipe_memory=self.session.clear_recent_requests,
            )
            self._history.rerun_requested.connect(self._request)
        self._history.bring()

    def _loaded_models_summary(self) -> str:
        """Describe which local models and brain are currently loaded for Settings > Models."""
        engine = getattr(self.session, "engine", None)
        off = set(getattr(engine, "off", ()))
        parts = ["Holo3.1-4B (loaded)" if getattr(self, "_ready", False) else "Holo3.1-4B (loading)"]
        if self.config.use_decision_model:
            parts.append("d1-2B (off: low GPU memory)" if "decider" in off else "d1-2B (loaded)")
        brain = getattr(self.session, "brain_name", "") or (self.config.brain if self.config.brain else "none")
        parts.append(f"Brain: {brain}")
        return ", ".join(parts)

    def _wipe_history_from_settings(self) -> str:
        store = HistoryStore(LOG_DIR, HISTORY_PICTURES_DIR, experience=getattr(self.session, "experience", None))
        res = store.wipe(on_wipe_memory=self.session.clear_recent_requests)
        if getattr(self, "_history", None) is not None and self._history is not None:
            self._history.refresh()
        return res.summary()

    def _clear_memory_from_settings(self) -> str:
        removed = self.session.memory.clear()
        return f"Removed {removed} saved note(s)." if removed else "No saved notes to remove."

    def _forget_ways_from_settings(self) -> str:
        """Delete every way learnt from tasks that worked (CR18) and say how many."""
        store = getattr(self.session, "experience", None)
        removed = store.clear() if store is not None else 0
        return f"Forgot {removed} learned way(s)." if removed else "No learned ways to forget."

    def _open_settings(self, section: str | None = None) -> None:
        """Show the Settings window, optionally at ``section`` (CR19)."""
        if getattr(self, "_settings", None) is None or self._settings is None:
            mouth = getattr(self, "_mouth", None)
            voices = (
                mouth.available_voices() if mouth is not None and hasattr(mouth, "available_voices") else KNOWN_VOICES
            )
            self._settings = SettingsWindow(
                self._palette,
                self.config,
                config_path=getattr(self, "_config_path", CONFIG_PATH),
                marker_path=getattr(self, "_setup_marker", SETUP_DONE_PATH),
                loaded_summary=self._loaded_models_summary(),
                voices=voices,
                on_saved=self._apply_config,
                on_wipe_history=self._wipe_history_from_settings,
                on_clear_memory=self._clear_memory_from_settings,
                on_check_updates=updates.check_for_updates,
                on_rerun_setup=self._open_first_run,
                on_forget_ways=self._forget_ways_from_settings,
                on_pair_phone=self._pair_phone,
                on_unpair_phones=self._unpair_phones,
            )
        else:
            self._settings.refresh_from_config(self.config, loaded_summary=self._loaded_models_summary())
        self._settings.bring(section)

    def _open_first_run(self) -> None:
        """Show the three-step first-run setup window (CR19)."""
        if getattr(self, "_first_run", None) is None or self._first_run is None:
            self._first_run = FirstRunWindow(
                self._palette,
                self.config,
                config_path=getattr(self, "_config_path", CONFIG_PATH),
                marker_path=getattr(self, "_setup_marker", SETUP_DONE_PATH),
                on_finished=self._apply_config,
            )
        else:
            self._first_run.refresh_from_config(self.config)
        self._first_run.bring()

    def _apply_config(self, new_config: Config) -> None:
        """Apply updated settings live where possible without restarting (CR19)."""
        self.config = new_config
        if hasattr(self.session, "update_config"):
            self.session.update_config(new_config)
        else:
            self.session.config = new_config
            if hasattr(self.session, "audit"):
                self.session.audit._save_pictures = new_config.history_pictures
        palette = palette_for(new_config.theme)
        self._palette = palette
        if hasattr(self.bar, "set_palette"):
            self.bar.set_palette(palette)
        if hasattr(self.bar, "set_bar_size"):
            self.bar.set_bar_size(new_config.bar_size)
        if hasattr(self.box, "set_palette"):
            self.box.set_palette(palette)
        if hasattr(self.box, "set_bar_size"):
            self.box.set_bar_size(new_config.bar_size)
        if hasattr(self.border, "set_palette"):
            self.border.set_palette(palette)
        if getattr(self, "_agent_result", None) is not None and self._agent_result is not None:
            self._agent_result.set_palette(palette)
        if getattr(self, "_history", None) is not None and self._history is not None:
            self._history.set_palette(palette)
            self._history.set_pictures_enabled(new_config.history_pictures)
        if getattr(self, "_settings", None) is not None and self._settings is not None:
            self._settings.set_palette(palette)
            self._settings.refresh_from_config(new_config, loaded_summary=self._loaded_models_summary())
        if getattr(self, "_first_run", None) is not None and self._first_run is not None:
            self._first_run.set_palette(palette)
            self._first_run.refresh_from_config(new_config)
        if self._mouth is not None:
            if not new_config.speak:
                self._mouth.hush()
                self._pending_speech = None
            elif hasattr(self._mouth, "set_voice"):
                try:
                    self._mouth.set_voice(new_config.voice, new_config.speech_speed)
                except AudioError as exc:
                    log.warning("voice update failed: %s", exc)
        elif (
            new_config.speak
            and getattr(self, "_ready", False)
            and hasattr(self, "_relay")
            and not getattr(self, "_mouth_loading", False)
        ):
            self._load_mouth_async()
        if self._hands_free_listener is not None:
            self._hands_free_listener.set_options(
                new_config.wake_word,
                live_words_enabled(new_config.live_words),
            )
        self._update_audio_monitoring()
        self._update_badge()
        if getattr(self, "_ready", False):
            self._serve_agents(new_config.mcp_agents)
            self._serve_remote(new_config.remote)

    def _load_mouth_async(self) -> None:
        """Load Kokoro in a worker thread when speech is turned on after starting with ``speak = false``."""
        self._mouth_loading = True

        def load_mouth() -> None:
            try:
                mouth = Mouth(self.config.voice, self.config.speech_speed)
            except (AudioError, OSError, RuntimeError, ValueError) as exc:
                log.warning("cannot enable speech: %s", exc)
                self._relay.soon.emit(lambda: setattr(self, "_mouth_loading", False))
                return
            self._relay.soon.emit(lambda m=mouth: self._on_mouth_loaded(m))

        threading.Thread(target=load_mouth, name="mouth-load", daemon=True).start()

    def _on_mouth_loaded(self, mouth: Mouth) -> None:
        self._mouth_loading = False
        if getattr(self, "_closing", False):
            mouth.close()
            return
        self._mouth = mouth
        mouth.on_speaking = lambda _speaking: self._relay.soon.emit(self._update_audio_monitoring)
        if hasattr(mouth, "set_voice"):
            try:
                mouth.set_voice(self.config.voice, self.config.speech_speed)
            except AudioError as exc:
                log.warning("voice update failed: %s", exc)
        self._update_audio_monitoring()
        pending = getattr(self, "_pending_speech", None)
        self._pending_speech = None
        if pending and self.config.speak and not getattr(self, "_recording", False):
            mouth.say(pending)

    def _check_updates_from_tray(self) -> None:
        """Check GitHub releases manually in a worker thread when requested from the tray menu (CR19)."""

        def run_check() -> None:
            try:
                info = updates.check_for_updates()
            except updates.UpdateError as exc:
                self._relay.soon.emit(
                    lambda msg=f"Update check failed: {exc}": self._show_update_notice("failed", msg, "")
                )
                return
            self._relay.soon.emit(
                lambda i=info: self._show_update_notice("done" if i.newer else "ready", i.summary, i.notes_url)
            )

        threading.Thread(target=run_check, name="update-check", daemon=True).start()

    def _show_update_notice(self, mode: Mode, title: str, detail: str) -> None:
        if self._running or self._pending:
            self.tray.showMessage(
                "OpenSkyDive", f"{title} {detail}".strip(), QSystemTrayIcon.MessageIcon.Information, 6000
            )
        else:
            self._show(Display(mode, title, detail), hide_after=10)

    def _handle_setting_command(self, cmd: SettingCommand, lang_code: str) -> None:
        """Apply a safe spoken setting change or open Settings at the requested section (CR19)."""
        if cmd.action == "open":
            self._open_settings(cmd.section)
            reply = self._reply_text(cmd.message, lang_code)
            if self._running or self._pending:
                self.tray.showMessage("OpenSkyDive", reply, QSystemTrayIcon.MessageIcon.Information, 4000)
            else:
                self._show(Display("ready", reply), hide_after=4)
            return

        try:
            saved = cfg.save(cmd.changes, path=getattr(self, "_config_path", CONFIG_PATH))
        except ConfigError as exc:
            msg = str(exc)
            if self._running or self._pending:
                self.tray.showMessage("OpenSkyDive", msg, QSystemTrayIcon.MessageIcon.Warning, 5000)
            else:
                self._show(Display("failed", msg), hide_after=6)
            return

        self._apply_config(saved)
        reply = self._reply_text(cmd.message, lang_code)
        if self._running or self._pending:
            self.tray.showMessage("OpenSkyDive", reply, QSystemTrayIcon.MessageIcon.Information, 4000)
        else:
            self._language = lang_code
            self._show(Display("ready", reply), hide_after=5)
            self._say(reply)

    def _bar_rect(self) -> Rect | None:
        """Return the bar's screen rectangle while visible, so history pictures paint over it (CR14)."""
        result: list[Rect | None] = [None]

        def read() -> None:
            if self.bar.isVisible():
                result[0] = windows.rect_of(int(self.bar.winId()))

        if QThread.currentThread() == self._relay.thread():
            read()
        else:
            self._relay.now.emit(read)
        return result[0]

    def _load(self) -> None:
        """Load everything, in the task worker, so that early requests simply wait for it."""
        try:
            with ThreadPoolExecutor(3) as pool:
                ears = pool.submit(Ears)
                mouth = pool.submit(Mouth, self.config.voice, self.config.speech_speed) if self.config.speak else None
                self.session.start()
                self._ears = ears.result()
                self._mouth = mouth.result() if mouth else None
        except Exception as exc:  # noqa: BLE001 - onnxruntime raises direct Exception subclasses; show startup failure
            log.exception("loading failed")
            text = str(exc) if isinstance(exc, (EngineError, AudioError)) else "see data/openskydive.log"
            self._relay.soon.emit(lambda: self._show(Display("failed", "OpenSkyDive could not start", text)))
            return
        hint = f"Hold {self._active_talk_key().title()} and speak, or tap it to type."
        if self.session.engine.off:
            hint = "GPU memory is short, so answers are less certain. " + hint
        try:
            self._microphone = Microphone(self.config.microphone)
            self._microphone.prepare()
        except AudioError as exc:
            log.warning("no microphone: %s", exc)
            self._microphone = None
            hint = f"{exc}. Tap {self._active_talk_key().title()} to type instead."
        if self._ears is not None:
            self._live_transcriber = LiveTranscriber(self._ears.recognise_window)
            try:
                self._barge_in = BargeInDetector(SileroStream())
                self._hands_free_listener = HandsFreeListener(
                    SileroStream(),
                    self._ears.recognise_window,
                    lambda text, started: self._relay.soon.emit(
                        lambda t=text, s=started: self._heard(t, s, hands_free=True)
                    ),
                    wake_word=self.config.wake_word,
                    on_partial=lambda text: self._relay.soon.emit(lambda t=text: self._show_partial(t)),
                    on_listening=lambda active: self._relay.soon.emit(lambda a=active: self._hf_listening(a)),
                    live_words=live_words_enabled(self.config.live_words),
                    clock=time.perf_counter,
                )
            except Exception as exc:  # noqa: BLE001 - onnxruntime raises direct Exception subclasses; optional VAD must not block startup
                log.warning("voice VAD setup failed: %s", type(exc).__name__)
        if self._mouth is not None:
            self._mouth.on_speaking = lambda _speaking: self._relay.soon.emit(self._update_audio_monitoring)
        if self._microphone is not None and (self._barge_in is not None or self._hands_free_listener is not None):
            self._audio_thread = threading.Thread(target=self._audio_worker, name="audio-monitor", daemon=True)
            self._audio_thread.start()
        self._ready = True
        self._relay.soon.emit(lambda: self._after_ready(hint))

    def _after_ready(self, hint: str) -> None:
        self.bar.set_hands_free(self._hands_free)
        self._update_badge()
        self._show(Display("ready", "Ready", hint), hide_after=9)
        self._update_audio_monitoring()
        self._serve_agents(self.config.mcp_agents)
        self._serve_remote(self.config.remote)
        if needs_setup(getattr(self, "_setup_marker", SETUP_DONE_PATH)):
            self._open_first_run()

    # --- paired phones on the private network (CR25) -----------------------------------------------------------------

    def _serve_remote(self, on: bool) -> None:
        """Start or stop the only non-loopback listener, without opening it during startup or when disabled."""
        if not on:
            if (remote := getattr(self, "_remote", None)) is not None:
                remote.enabled = False
                remote.stop()
            self._update_badge()
            return
        try:
            if self._remote is None:
                self._remote = RemoteService(DATA_DIR, self._submit_remote, enabled=True)
            self._remote.enabled = True
            self._remote.start()
        except (RemoteError, OSError, ValueError) as exc:
            log.warning("phone remote could not start: %s", exc)
            self._show(Display("failed", "Phone remote could not start", str(exc)), hide_after=8)
        self._update_badge()

    def _pair_phone(self) -> PairingCode:
        """Create a fresh QR code from the running service for Settings > Remote."""
        if self._remote is None:
            raise RemoteError(503, "turn on Remote and save first")
        return self._remote.pairing_code()

    def _unpair_phones(self) -> int:
        """Revoke all phone keys at the physical computer."""
        return self._remote.unpair_all() if self._remote is not None else 0

    def _submit_remote(self, text: str, language: str, origin: str) -> dict[str, object]:
        """Accept one authenticated phone request in the Qt thread, preserving its non-user origin."""
        if self._closing:
            raise RemoteError(503, "OpenSkyDive is closing")

        answers: list[dict[str, object]] = []
        failures: list[RemoteError] = []

        def submit() -> None:
            try:
                if self._running:
                    item = QueuedRequest(text, text, language, origin)
                    if not self.session.queue.add(item):
                        raise RemoteError(429, "the request queue is full")
                    self._update_queue()
                    answers.append({"accepted": True, "queued": True})
                    return
                self._running += 1
                self._language = language
                self._earlier = Earlier(text, text, "running")
                self._show(Display("thinking", text, "Deciding what to do"))
                self._mark_screen()
                self._enqueue_hear_ms(0.0)
                self._tasks.submit(self._work, text, text, text, self.guard.stops, origin=origin)
                answers.append({"accepted": True, "queued": False})
            except RemoteError as exc:
                failures.append(exc)

        self._relay.now.emit(submit)
        if failures:
            raise failures[0]
        if not answers:
            raise RemoteError(503, "OpenSkyDive could not accept the request in its interface thread")
        return answers[0]

    # --- coding agents over MCP (CR11) -------------------------------------------------------------------------------

    def _serve_agents(self, on: bool, *, wait: bool = False) -> None:
        """Let coding agents connect, or stop that, as ``mcp_agents`` says; ``wait`` waits for the pipe to close."""
        agents = getattr(self, "_agents", None)
        if agents is None:
            return
        if not on:
            agents.close(wait=wait)
            return
        if problem := agents.serve():
            self.tray.showMessage(
                "OpenSkyDive", f"Coding agents cannot connect: {problem}.", QSystemTrayIcon.MessageIcon.Warning, 6000
            )

    def _agent_working(self) -> bool:
        """Return whether a coding agent's call runs now."""
        agents = getattr(self, "_agents", None)
        return agents is not None and agents.host.working

    def _agent_started(self, client: str) -> None:
        """Show on the bar that ``client`` is working, and frame the screen in use."""
        self._agent_display = Display("acting", mcp_host.working_title(client, ""), "Looking at the screen")
        self._show(self._agent_display)
        self.border.mark(self._screen_in_use())

    def _agent_place(self, client: str, place: str) -> None:
        """Name the program the agent works in, as in "Claude Code is working in Excel"."""
        if self._agent_display is not None:
            self._agent_display = replace(self._agent_display, title=mcp_host.working_title(client, place))
            self._show(self._agent_display)

    def _agent_plan(self, text: str) -> None:
        """Show what the agent's step does now."""
        if self._agent_display is not None:
            shown = self._agent_display
            self._agent_display = replace(shown, mode="acting", detail=text, step=shown.step + 1)
            self._show(self._agent_display)

    def _agent_finished(self) -> None:
        """Leave the bar a moment after the agent's call; the agent usually goes on with its next one."""
        shown, self._agent_display = self._agent_display, None
        if self._running or self._pending is not None:
            return  # the person's own request or a question has the bar now
        self.border.hide()
        if shown is not None:
            self._show(replace(shown, mode="ready", detail="Waiting for its next step"), hide_after=6)

    def _agent_command(self, command: str) -> None:
        """Carry out "stop the agent" or "which agent is working?"."""
        agents = getattr(self, "_agents", None)
        client = agents.host.driving() if agents is not None else ""
        if command == "stop":
            stopped = agents.host.stop_by_user() if agents is not None else ""
            text = f"I stopped {stopped}." if stopped else "No agent is working."
        elif client:
            text = f"{client} is using OpenSkyDive."
        else:
            text = "No agent is connected." if agents is not None and agents.serving else "Coding agents are off."
        if self._running or self._pending:
            self.tray.showMessage("OpenSkyDive", text, QSystemTrayIcon.MessageIcon.Information, 4000)
        else:
            self._show(Display("ready", self._reply_text(text)), hide_after=5)

    def _ask_to_stop_agent(self, client: str, text: str) -> None:
        """Ask whether the working agent should stop for the person's request ``text``; run it if so (CR11)."""
        agents = self._agents

        def ask() -> None:
            question = Question(f"{client} is working. Stop it?", "you asked for something else", False)
            if not self.confirm(question):
                gone_on = Display("ready", f"Okay, {client} goes on.", "Say it again when it has finished.")
                self._relay.soon.emit(lambda: self._show(gone_on, hide_after=5))
                return
            agents.host.stop_by_user()
            # The request runs once the agent's call has ended, so the two never share the screen.
            agents.host.wait_idle(5.0)
            self._relay.soon.emit(lambda: self._request(text))

        threading.Thread(target=ask, name="agent-stop-question", daemon=True).start()

    def _speech_job(self, function: Callable[..., None], *args: object) -> None:
        """Run ``function`` in the speech worker; an error there must not pass unnoticed."""

        def job() -> None:
            try:
                function(*args)
            except Exception:  # noqa: BLE001 - reported below, whatever it is
                log.exception("speech failed")
                text = "I could not process that. The details are in data/openskydive.log."
                self._relay.soon.emit(lambda: self._show(Display("failed", text), hide_after=8))

        self._speech.submit(job)

    def close(self) -> None:
        """Stop the current task and release everything."""
        self._closing = True
        # No agent may begin anything while the app closes.
        self._serve_agents(False, wait=True)
        self._serve_remote(False)
        self._events.stop()
        self._live_timer.stop()
        self._hands_free = False
        self._monitoring = False
        self._audio_queue.put(None)
        if self._microphone and hasattr(self._microphone, "stop_listening"):
            self._microphone.stop_listening()
        self.guard.request_stop()
        for overlay in self._overlays.values():
            overlay.clear()
        self.pointer.hide()
        self.border.hide()
        if self._pending:
            self._pending.settle(False)
        self.session.waiver.end()
        if self._chat is not None:
            self._chat.close_for_good()
        if getattr(self, "_agent_result", None) is not None and self._agent_result is not None:
            self._agent_result.hide()
        if getattr(self, "_history", None) is not None and self._history is not None:
            self._history.close_for_good()
        if getattr(self, "_settings", None) is not None and self._settings is not None:
            self._settings.close_for_good()
        if getattr(self, "_first_run", None) is not None and self._first_run is not None:
            self._first_run.close_for_good()
        self.tray.hide()
        ending = threading.Thread(target=self._end_workers, name="ending")
        ending.start()
        while ending.is_alive():
            # A worker may still be waiting for something to be shown.
            self._qt.processEvents()
            ending.join(0.01)
        if self._microphone:
            self._microphone.close()
        if self._mouth:
            self._mouth.close()
        self.session.close()

    def _end_workers(self) -> None:
        for pool in (self._live_pool, self._speech, self._tasks):
            pool.shutdown(wait=True, cancel_futures=True)

    # --- showing and audio monitoring (CR13) -------------------------------------------------------------------------

    def _on_hide_timeout(self) -> None:
        """Hide the bar when idle, or keep it visible with the lit microphone while hands-free listens."""
        if getattr(self, "_hands_free", False) and not self._running and not self._pending:
            in_win = self._hands_free_listener.in_window if self._hands_free_listener else False
            self.bar.set_hands_free(True, window=in_win)
            detail = (
                "Listening for your next request."
                if in_win
                else f'Say "{self.config.wake_word}" or hold {self._active_talk_key().title()}.'
            )
            self._show(Display("ready", "Listening" if in_win else "Hands-free ready", detail))
            return
        self.bar.hide()

    def _set_hands_free(self, on: bool) -> None:
        """Toggle hands-free wake-word listening for this session only (never saved to disk)."""
        if on and self._microphone is None and self._ready:
            self._show(Display("failed", "No microphone is available for hands-free listening"), hide_after=5)
            return
        self._hands_free = on
        if not on:
            self._pending_listen_window = False
        if self._hands_free_listener is not None:
            self._hands_free_listener.reset()
        if hasattr(self, "bar") and hasattr(self.bar, "set_hands_free"):
            self.bar.set_hands_free(on)
        self._update_audio_monitoring()
        text = self._reply_text("Hands-free listening is on." if on else "Hands-free listening is off.")
        if self._running or self._pending:
            self.tray.showMessage("OpenSkyDive", text, QSystemTrayIcon.MessageIcon.Information, 4000)
        else:
            self._show(Display("ready", text), hide_after=4)

    def _reply_text(self, message: str, lang: str | None = None) -> str:
        """Translate a fixed status reply when the request or active task is in another language."""
        code = getattr(self, "_language", "") if lang is None else lang
        return language.reply(message, code) if code else message

    def _update_queue(self) -> None:
        """Refresh the queued-request summary shown on the bar."""
        q = getattr(self.session, "queue", None)
        text = q.summary() if q is not None else ""
        if hasattr(self, "bar") and hasattr(self.bar, "set_queue"):
            self.bar.set_queue(text)
        if (remote := getattr(self, "_remote", None)) is not None and remote.address is not None and q is not None:
            remote.update_queue([item.shown for item in q.items])

    def _notify_queue(self, title: str, detail: str = "") -> None:
        """Notify the user briefly about queue changes without hiding the active task."""
        if self._running or self._pending:
            self.tray.showMessage(
                "OpenSkyDive", f"{title} {detail}".strip(), QSystemTrayIcon.MessageIcon.Information, 4000
            )
        else:
            self._show(Display("ready", title, detail), hide_after=4)

    def _update_audio_monitoring(self) -> None:
        """Start or stop microphone frame streaming for hands-free listening and barge-in.

        When hands-free is off and OpenSkyDive is not speaking, the microphone stream stays stopped and zero audio is
        processed.
        """
        mic = getattr(self, "_microphone", None)
        if mic is None or not getattr(self, "_ready", False):
            self._monitoring = False
            return
        speaking = self._mouth is not None and self._mouth.speaking
        want = not self._recording and (
            self._hands_free or (self.config.barge_in and speaking and self._barge_in is not None)
        )
        if want and not getattr(self, "_monitoring", False):
            if hasattr(mic, "start_listening"):
                try:
                    mic.start_listening(self._enqueue_audio_frame)
                    self._monitoring = True
                except AudioError as exc:
                    log.warning("cannot start listening: %s", exc)
        elif not want and getattr(self, "_monitoring", False):
            self._monitoring = False
            if hasattr(mic, "stop_listening"):
                mic.stop_listening()
            if self._barge_in is not None:
                self._barge_in.reset()
        if not speaking and getattr(self, "_pending_listen_window", False):
            self._pending_listen_window = False
            listener = getattr(self, "_hands_free_listener", None)
            if (
                not self._running
                and not self._recording
                and not self._pending
                and (listener is None or not getattr(listener, "capturing", False))
            ):
                self._start_listen_window()

    def _enqueue_audio_frame(self, frame: Samples) -> None:
        """Hand a 32 ms frame from the audio callback to the worker without blocking PortAudio."""
        if getattr(self, "_monitoring", False):
            self._audio_queue.put(frame)

    def _audio_worker(self) -> None:
        """Process 32 ms microphone frames for barge-in and hands-free wake/capture."""
        while (frame := self._audio_queue.get()) is not None:
            try:
                self._on_audio_frame(frame)
            except Exception:  # noqa: BLE001 - worker must stay alive across transient audio errors
                log.exception("audio monitor failed")

    def _on_audio_frame(self, frame: Samples) -> None:
        """Inspect one 32 ms frame: gate echo for barge-in during speech, or run hands-free when enabled."""
        if not getattr(self, "_ready", False) or getattr(self, "_recording", False):
            return
        mouth = getattr(self, "_mouth", None)
        if mouth is not None and mouth.speaking:
            barge = getattr(self, "_barge_in", None)
            if self.config.barge_in and barge is not None and barge.feed(frame, mouth.echo_window(0.4)):
                mouth.hush()
                barge.reset()
                self._pending_listen_window = False
                if getattr(self, "_hands_free", False) and self._hands_free_listener is not None:
                    self._hands_free_listener.start_capture()
                    self._hands_free_listener.feed(frame)
            return
        if not getattr(self, "_hands_free", False):
            return
        listener = getattr(self, "_hands_free_listener", None)
        if listener is not None:
            listener.feed(frame)

    def _start_listen_window(self) -> None:
        """Open the post-answer listening window when hands-free is active."""
        if not getattr(self, "_hands_free", False):
            return
        listener = getattr(self, "_hands_free_listener", None)
        if listener is not None and self.config.listen_window_s > 0:
            listener.open_window(self.config.listen_window_s)
            if hasattr(self, "bar") and hasattr(self.bar, "set_hands_free"):
                self.bar.set_hands_free(True, window=True)
            if getattr(self, "_display", None) is not None and self._display.title == "Hands-free ready":
                self._on_hide_timeout()

    def _show_partial(self, text: str) -> None:
        """Show live partial words on the bar in a lighter colour without logging them."""
        if self._pending or not text:
            return
        hint = "Listening..." if self._hands_free and not self._recording else "Let go when you are done."
        self._hide_timer.stop()
        self.bar.show_display(Display("listening", text, hint, partial=True), self._working_monitor())

    def _hf_listening(self, active: bool) -> None:
        """Update the bar when hands-free capture begins or ends."""
        if not self._hands_free or self._pending:
            return
        if active:
            self.bar.dial.level = 0.0
            self._hide_timer.stop()
            self.bar.set_hands_free(True, window=True)
            self.bar.show_display(Display("listening", "Listening", "Speak now."), self._working_monitor())
        elif not self._running:
            in_win = self._hands_free_listener.in_window if self._hands_free_listener else False
            self.bar.set_hands_free(True, window=in_win)
            if self._display.title == "Listening" and not in_win:
                self._on_hide_timeout()
            elif not self._hide_timer.isActive():
                self._show(self._display)

    def _show(self, display: Display, hide_after: float = 0) -> None:
        """Show the state of the task, unless the user is talking or typing; then it waits until they finished."""
        self._display = display
        if (remote := getattr(self, "_remote", None)) is not None and remote.address is not None:
            remote.update_status(display.title, display.detail, display.mode)
        if self._recording or self.box.isVisible():
            return
        self._hide_timer.stop()
        self.bar.show_display(display, self._working_monitor())
        self._keep_clear()
        if hide_after:
            self._hide_timer.start(round(hide_after * 1000))

    def _working_monitor(self) -> Monitor:
        """Return the monitor of the window in front, or the main one."""
        layout = screens.read_layout()
        if (front := windows.foreground(_OWN_PIDS)) and (monitor := layout.monitor_of(windows.rect_of(front))):
            self._monitor = monitor
        if self._monitor not in layout.monitors:
            self._monitor = layout.main
        assert self._monitor is not None  # noqa: S101 - set just above
        return self._monitor

    def _say(self, text: str) -> None:
        # Never into an open microphone, and never when speech output is switched off.
        cfg_obj = getattr(self, "config", None)
        if (cfg_obj is not None and not cfg_obj.speak) or self._recording:
            return
        if self._mouth:
            self._mouth.say(text)
        elif getattr(self, "_mouth_loading", False):
            self._pending_speech = text

    # --- keys --------------------------------------------------------------------------------------------------------

    def _pump(self) -> None:
        """Handle what the guard saw since the last call."""
        if self._recording and self._microphone:
            self.bar.set_level(self._microphone.level)
        while event := self.guard.next_event():
            kind, when = event
            if kind == "talk_down":
                self._talk_pressed = when
                self._talk_down()
            elif kind == "talk_up":
                self._talk_up()
            elif kind == "approve" and self._pending:
                if approval.keys_count(self._pending.shown, self._talk_pressed, when, time.perf_counter()):
                    self._pending.settle(True)
                else:
                    log.warning("talk key + Enter that began before the question was ignored")
            elif kind == "esc":
                if self._mouth:
                    self._mouth.hush()
                self._clear_overlays()
            elif kind == "stop":
                self._stopped()
        if self._pending:
            self.bar.arm(self._is_armed())
            self.guard.set_prompt_open(self._is_armed())

    def _is_armed(self) -> bool:
        return self._pending is not None and approval.armed(self._pending.shown, time.perf_counter())

    def _clear_overlays(self) -> None:
        """Take all drawings and numbers off the screen."""
        self.session.recent.hide()
        for overlay in self._overlays.values():
            overlay.clear()

    def _stopped(self) -> None:
        self._pending_listen_window = False
        if self._mouth:
            self._mouth.hush()
        self._clear_overlays()
        if getattr(self, "_keep_queue_on_stop", 0) > 0:
            self._keep_queue_on_stop -= 1
        else:
            q = getattr(self.session, "queue", None)
            if q is not None and q.clear():
                self._update_queue()
        if self._pending:
            self._pending.settle(False)
        if (secret_box := getattr(self, "_secret_box", None)) is not None:
            secret_box.cancel()
        self._open_question = None
        # A stop also forgets a preview that waits; "go ahead" must not carry it out afterwards (CR12).
        self.session.drop_preview(self)
        macros = self.session.macros
        agents = getattr(self, "_agents", None)
        # End an agent's lease whenever no task of the person's own is running (also past ACTIVE_S while the agent's
        # model thinks, still inside LEASE_S), or when the agent is actively working. A stop of the person's own task
        # leaves an idle agent's lease alone. The guard has already stopped a call that runs.
        if agents and ((not self._running and agents.host.driving()) or agents.host.acting()):
            stopped_agent = agents.host.stop_by_user(interrupt=False)
        else:
            stopped_agent = ""
        if self._running or self._agent_working():
            # An agent's call stops like a task of the person's (CR11); macro mode and watching are not touched.
            self._show(Display("stopped", "Stopping"))
        elif stopped_agent:
            self._show(
                Display("stopped", f"I stopped {stopped_agent}", "It has to ask you before it goes on."), hide_after=5
            )
        elif macros and macros.set_aside():
            kept = 'Say "reopen the draft" to go on with it.' if macros.has_draft else ""
            self._show(Display("stopped", "I left macro mode", kept), hide_after=5)
        elif self.session.lookout.stop() + (
            self.session.notifications.stop_watches() if hasattr(self.session, "notifications") else 0
        ):
            # Nothing else was running, so the stop can only mean the watching.
            self._show(Display("stopped", "I stopped watching"), hide_after=4)
        elif self._ready:
            if getattr(self, "_hands_free", False):
                self._on_hide_timeout()
            else:
                self.bar.hide()

    def _talk_down(self) -> None:
        if not self._ready or self._recording:
            return
        self._talk_started = time.perf_counter()
        self._early_endpoint.repress()
        if self._mouth:
            self._mouth.hush()
        if self._microphone is None:
            return
        self._recording = True
        self._update_audio_monitoring()
        if self._live_transcriber is not None:
            self._live_transcriber.reset()
        self._speech_job(self._record)
        if live_words_enabled(self.config.live_words) and self._live_transcriber is not None:
            self._live_timer.start()
        if not self._pending:
            self.bar.dial.level = 0.0
            listening = Display("listening", "Listening", "Let go when you are done.")
            self._hide_timer.stop()
            self.bar.show_display(listening, self._working_monitor())

    def _record(self) -> None:
        assert self._microphone is not None  # noqa: S101 - checked by the caller
        try:
            self._microphone.start()
        except AudioError as exc:
            text = str(exc)
            self._relay.soon.emit(lambda: self._show(Display("failed", text), hide_after=6))

    def _poll_live_words(self) -> None:
        """Periodically run Parakeet on the trailing 2 s window while the user holds the talk key."""
        if (
            not self._recording
            or self._live_inflight
            or self._pending is not None
            or self._live_transcriber is None
            or self._microphone is None
            or not hasattr(self._microphone, "snapshot")
        ):
            return
        samples = self._microphone.snapshot()
        if len(samples) < int(RATE * MIN_SECONDS):
            return
        self._live_inflight = True
        transcriber = self._live_transcriber

        def run() -> None:
            try:
                text = transcriber.step(samples, force=True)
            except Exception:  # noqa: BLE001 - live partial failure must never break final recognition
                text = None
            self._relay.soon.emit(lambda t=text: self._on_live_result(t))

        self._live_pool.submit(run)

    def _on_live_result(self, text: str | None) -> None:
        self._live_inflight = False
        if self._recording and text:
            self._show_partial(text)

    def _talk_up(self) -> None:
        if not self._ready:
            return
        self._live_timer.stop()
        held = time.perf_counter() - self._talk_started
        was_recording, self._recording = self._recording, False
        if was_recording:
            early_audio = (
                self._microphone.snapshot()
                if held >= TAP_S and self._microphone is not None and hasattr(self._microphone, "snapshot")
                else None
            )
            self._speech_job(self._listen, held >= TAP_S, self._talk_pressed, early_audio)
        self._update_audio_monitoring()
        if held < TAP_S and not self._pending:
            self._open_box()

    def _listen(self, wanted: bool, pressed: float, early_audio: Samples | None = None) -> None:
        """Finish the recording and, unless the key was only tapped, work out what was said.

        Starts the final pass on ``early_audio`` already buffered at key release and discards it if speech continued
        into the trailing tail or the talk key was pressed again (CR13).
        """
        assert self._microphone is not None  # noqa: S101 - it was recording
        assert self._ears is not None  # noqa: S101 - loaded before the microphone
        if not wanted:
            self._microphone.stop()
            return
        hear_started = time.perf_counter()
        if early_audio is not None and len(early_audio) >= int(RATE * MIN_SECONDS):
            gen, _ = self._early_endpoint.release()
            early_text = self._ears.understand(early_audio)
            recording = self._microphone.stop()
            if self._recording or self._early_endpoint._gen != gen:
                return
            tail = recording[len(early_audio) :]
            if len(tail) > 0 and float(np.abs(tail).max()) > 0.03:
                text = self._ears.understand(recording)
            else:
                text = early_text
        else:
            recording = self._microphone.stop()
            text = self._ears.understand(recording)
        hear_ms = (time.perf_counter() - hear_started) * 1000
        self._relay.soon.emit(lambda: self._heard(text, pressed, hear_ms=hear_ms))

    # --- requests ----------------------------------------------------------------------------------------------------

    def _open_box(self) -> None:
        if self._ready and not self._pending:
            self._last_window = windows.foreground(_OWN_PIDS)
            self.guard.hold(True)
            self.bar.hide()
            self.box.open(self._working_monitor())
            windows.focus(int(self.box.winId()))

    def _back_to_work(self) -> None:
        """Give the keyboard back to the app the user came from."""
        self.guard.hold(False)
        if self._last_window and windows.exists(self._last_window):
            windows.focus(self._last_window)
        if self._running:
            self._show(self._display)
        elif getattr(self, "_hands_free", False) and not getattr(self, "_pending", None):
            self._on_hide_timeout()

    def _typed(self, text: str) -> None:
        self._back_to_work()
        self._request(text)

    def _heard(self, text: str, pressed: float = 0.0, *, hands_free: bool = False, hear_ms: float = 0.0) -> None:
        if hands_free and not getattr(self, "_hands_free", False):
            return
        reply = understand_reply(text)
        if self._pending:
            self._reply(reply, pressed, hands_free=hands_free)
        elif not text:
            if self._running:
                self._show(self._display)
            elif not hands_free:
                hint = f"Hold {self._active_talk_key().title()} while you speak."
                self._show(Display("ready", "I did not hear anything", hint), hide_after=4)
        elif reply == "stop" and not self._running and self.session.macros and self.session.macros.listening:
            self._stopped()
        elif reply == "stop" or (
            self._running and (is_bare_cancel(text) or (reply == "no" and len(text.split()) == 1))
        ):
            self.guard.request_stop()
        else:
            self._request(text, hear_ms=hear_ms)

    def _reply(self, reply: str, pressed: float, *, hands_free: bool = False) -> None:
        """Use a spoken reply to the open question; ``pressed`` is when the talk key or speech began."""
        assert self._pending is not None  # noqa: S101 - checked by the caller
        pending, now = self._pending, time.perf_counter()
        if reply == "stop":
            self.guard.request_stop()
        elif reply == "no":
            pending.settle(False)
        elif reply == "yes" and approval.speech_counts(
            pending.shown, pressed, now, strict=pending.question.strict, hands_free=hands_free
        ):
            pending.settle(True)
        elif reply == "yes" and pending.question.strict:
            self._say("Please click Yes for this one.")
        elif reply == "yes":
            # Said while the talk key was held from before the question: it may have been meant for something else.
            self._say("Please say yes again now.")
        else:
            self._say("Yes or no?")

    def _request(self, text: str, hear_ms: float = 0.0) -> None:
        """Run, correct, or queue a request (CR13).

        A command in French is first put into the English that the fast paths understand (CR10); the bar still shows
        it as it was said. During a running task, a correction interrupts and updates it, while any other request is
        queued (up to three) and runs after the current task finishes.
        """
        shown = text
        translated = language.to_english(text)
        lang_code = translated.code if translated else ""
        text = translated.text if translated else text
        q = getattr(self.session, "queue", None)
        if (q_cmd := understand_queue(text)) is not None:
            if q_cmd == "cancel_next":
                removed = q.cancel_next() if q is not None else None
                self._update_queue()
                if not self._running:
                    self._language = lang_code
                    msg = "Cancelled the next request." if removed else "There is nothing in the queue."
                    self._show(Display("ready", self._reply_text(msg)), hide_after=4)
            else:
                count = q.clear() if q is not None else 0
                self._update_queue()
                if not self._running:
                    self._language = lang_code
                    msg = "Queue cleared." if count else "There is nothing in the queue."
                    self._show(Display("ready", self._reply_text(msg)), hide_after=4)
            return
        if (hf := understand_hands_free(text)) is not None:
            if not self._running:
                self._language = lang_code
            self._set_hands_free(hf == "on")
            return
        if (setting := understand_setting(text, getattr(self, "config", Config()))) is not None:
            self._handle_setting_command(setting, lang_code)
            return
        agents = getattr(self, "_agents", None)
        if agents is not None and (about_agent := mcp_host.understand(text)) is not None:
            self._language = lang_code
            self._agent_command(about_agent)
            return
        if agents is not None and (client := agents.host.acting()):
            # One driver at a time (CR11): the person decides whether the agent makes way for this request.
            self._ask_to_stop_agent(client, shown)
            return
        raw_text = text.strip()
        text = strip_next_prefix(raw_text)
        had_next_prefix = text != raw_text
        shown = strip_next_prefix(shown.strip())
        if self.session.macro_running and (wanted := macro_words.steering(text)):
            # The one thing that must not replace the task: it only holds the macro or lets it go on.
            self._set_paused(wanted == "pause")
            return
        if self._running and self.session.guiding and modes.is_stuck(text):
            # Guide goes on and plans again from the screen as it is (CR12); a stuck person must not lose the guide.
            self.session.stuck.set()
            self._show(replace(self._display, mode="thinking", detail="Looking again"))
            return
        goal = said = text
        if self._running:
            if (
                not had_next_prefix
                and not self.session.is_mode_command(text)
                and self._earlier is not None
                and (steered := steer(text, self._earlier))
            ):
                goal, said = steered
                self._keep_queue_on_stop = getattr(self, "_keep_queue_on_stop", 0) + 1
                self.guard.request_stop()
            elif q is not None:
                if not q.add(QueuedRequest(text, shown, lang_code)):
                    self._notify_queue(self._reply_text("The queue is full (at most 3 requests).", lang_code))
                else:
                    self._update_queue()
                return
            else:
                self.guard.request_stop()
        elif self.session.macros and self.session.macros.listening:
            # An answer, a change or a description for macro mode, which needs exactly these words.
            self._open_question = None
        elif self.session.is_mode_command(text):
            # "Go ahead", "no", "preview mode" or "only work in Excel" stand on their own (CR12).
            self._open_question = None
        elif self._open_question and time.monotonic() - self._open_question[3] < FOLLOW_UP_S:
            old_goal, old_said, question, _ = self._open_question
            goal = f'{old_goal}. (You asked: "{question}" The user answered: "{text}")'
            said = f"{old_said} {text}"
        elif (
            not had_next_prefix
            and self._earlier
            and time.monotonic() - self._earlier_ended < FOLLOW_UP_S
            and (steered := steer(text, self._earlier))
        ):
            goal, said = steered
        self._pending_listen_window = False
        self._language = lang_code
        self._open_question = None
        self._earlier = Earlier(goal, said, "running")
        self._running += 1
        bg_wish = background.understand(text)
        will_bg = getattr(self.session, "mode", "act") == "act" and (
            bool(getattr(self.session, "background", False)) or (bg_wish is not None and bg_wish.kind == "run")
        )
        if bg_wish is not None and bg_wish.kind == "mode":
            self._show(Display("thinking", shown, "Updating background mode"))
        else:
            self._show(Display("thinking", "Working in the background" if will_bg else shown, "Deciding what to do"))
        self._mark_screen()
        self._enqueue_hear_ms(hear_ms)
        self._tasks.submit(self._work, goal, said, shown, self.guard.stops)

    def _screen_in_use(self) -> Monitor:
        """Return the screen that a task works on: that of a screen scope, else that of the window in front."""
        limit = self.session.scope
        layout = screens.read_layout()
        if limit is not None and limit.kind == "screen":
            chosen = next((m for m in layout.monitors if m.device == limit.key), None)
            if chosen is not None:
                return chosen
        return self._working_monitor()

    def _mark_screen(self) -> None:
        """Frame the screen in use while a task runs (CR12)."""
        if self._running:
            self.border.mark(self._screen_in_use())

    def _toggle_pause(self) -> None:
        if self.session.macro_running:
            self._set_paused(not self.session.pause.on)

    def _set_paused(self, paused: bool) -> None:
        """Hold the running macro after its current step, or let it go on."""
        if paused:
            self.session.pause.hold()
            self._show(
                replace(self._display, mode="waiting", detail='Pausing after this step. Say "continue" to go on')
            )
        else:
            self.session.pause.release()
            self._show(replace(self._display, mode="acting", detail="Going on"))

    def _enqueue_hear_ms(self, hear_ms: float) -> None:
        queue_attr: deque[float] = self.__dict__.setdefault("_hear_ms_queue", deque())
        queue_attr.append(hear_ms)

    def _work(self, goal: str, said: str, title: str, stops_before: int, origin: str = "") -> None:
        """Carry out one request in the task worker, retaining whether it came from a person, agent, or phone."""
        hear_ms = self._hear_ms_queue.popleft() if getattr(self, "_hear_ms_queue", None) else 0.0
        try:
            bg_wish = background.understand(goal)
            start_bg = getattr(self.session, "mode", "act") == "act" and (
                bool(getattr(self.session, "background", False)) or (bg_wish is not None and bg_wish.kind == "run")
            )
            base = Display("thinking", "Working in the background" if start_bg else title, "Deciding what to do")

            def _current_title() -> str:
                if getattr(self.session, "background_active", False):
                    return self.session.background_label()
                return title

            def plan(text: str) -> None:
                nonlocal base
                base = replace(base, mode="acting", title=_current_title(), detail=text, step=base.step + 1)
                shown = base

                def show() -> None:
                    self._targets = ()
                    self._show(shown)
                    self._mark_screen()

                self._relay.soon.emit(show)

            def stepped(_step: Step) -> None:
                shown = replace(base, mode="thinking", title=_current_title(), detail="Checking the result")
                self._relay.soon.emit(lambda: self._show(shown))

            result = self.session.run_task(
                goal,
                self,
                stepped,
                plan,
                said,
                stops_before,
                shown=title,
                hear_ms=hear_ms,
                origin=origin,
                lang=self._language,
            )
        except Exception:  # noqa: BLE001 - whatever happens, the user must hear that the task is over
            log.exception("task failed")
            result = Result("fail", "Something went wrong inside OpenSkyDive. The details are in data/openskydive.log.")
        self._relay.soon.emit(lambda: self._finished(goal, said, result, origin))

    def _finished(self, goal: str, said: str, result: Result, origin: str = "") -> None:
        self._targets = ()
        if origin.startswith("remote:") and (remote := getattr(self, "_remote", None)) is not None:
            remote.add_result(goal, result.message, result.end)
        # The request may have changed the mode or the scope (CR12).
        self._update_badge()
        if getattr(self, "_history", None) is not None and self._history is not None and self._history.isVisible():
            self._history.refresh()
        q = getattr(self.session, "queue", None)
        if self._running == 1 and result.end not in {"stopped", "ask"} and q is not None and (next_item := q.pop()):
            self._update_queue()
            self._language = next_item.language
            self._open_question = None
            self._earlier = Earlier(next_item.text, next_item.text, "running")
            self._show(Display("thinking", next_item.shown, "Deciding what to do"))
            self._mark_screen()
            self._enqueue_hear_ms(0.0)
            self._tasks.submit(
                self._work, next_item.text, next_item.text, next_item.shown, self.guard.stops, origin=next_item.origin
            )
            return
        self._running -= 1
        if self._running:
            return  # the next request is already on its way; its display stays
        self.border.hide()
        self._earlier = Earlier(goal, said, "done" if result.end == "done" else "stopped")
        self._earlier_ended = time.monotonic()
        # What the lookout found meanwhile is said together with how the task ended; one would hide the other.
        news, self._unheard = " ".join(self._unheard), []
        if result.end == "stopped":
            # A macro says how far it got, which the user needs to go on later.
            more = result.message if result.message.rstrip(".") != "Stopped" else ""
            self._show(Display("stopped", "Stopped", more), hide_after=8 if more else 3)
            if news:
                self._news(news)
            return
        message = language.reply(result.message, self._language) if self._language else result.message
        text = f"{message} {news}".strip()
        if result.stays:
            self._show(
                Display(
                    "ready" if result.end == "done" else "failed" if result.end == "fail" else "ready",
                    text,
                    result.detail,
                )
            )
        elif result.end == "ask":
            self._open_question = (goal, said, result.message, time.monotonic())
            hint = f"Hold {self._active_talk_key().title()} to answer, or tap it to type."
            self._show(Display("ready", text, hint), hide_after=30)
        else:
            mode: Mode = "done" if result.end == "done" else "failed"
            reading_time = 4 + len(text) / 14 + len(result.detail) / 20
            self._show(Display(mode, text, result.detail, step=len(result.steps)), hide_after=reading_time)
        self._say(text)
        if self._mouth is not None and self._mouth.speaking:
            self._pending_listen_window = bool(getattr(self, "_hands_free", False) and self.config.listen_window_s > 0)
        else:
            self._start_listen_window()

    def _due(self, due: schedule.Due) -> bool:
        """Called from the scheduler: ask whether to run a schedule now (CR6). Never while a task or question is open.

        Only a physical yes (the question is strict) starts it, and then it is carried out as the user's own request.
        """
        if self._running or self._pending is not None or self._agent_working():
            return False
        if due.schedule.mode == "notify":
            self.session.on_news(f'"{due.schedule.name}" is due: {due.reason}.')
            return True

        def ask() -> None:
            question = Question(
                f'Run "{due.schedule.name}" now?', f"it is scheduled {due.schedule.when.text()}, and {due.reason}", True
            )
            if self.confirm(question):
                self._relay.soon.emit(lambda: self._request(due.schedule.request))

        threading.Thread(target=ask, name="scheduled", daemon=True).start()
        return True

    def _news(self, text: str) -> None:
        """Pass on what the lookout found; during a task it waits until the bar is free."""
        lang = getattr(self, "_language", "")
        shown = language.reply(text, lang) if lang else text
        if self._running:
            self._unheard.append(shown)
            return
        self._show(Display("done", shown), hide_after=30)
        self._say(shown)

    def _set_startup(self, on: bool) -> None:
        try:
            set_start_with_windows(on)
        except StartupError as exc:
            log.warning("%s", exc)
            self._starting.setChecked(not on)
            self._show(Display("failed", str(exc)), hide_after=6)
            return
        text = "OpenSkyDive starts when you sign in" if on else "OpenSkyDive no longer starts by itself"
        self._show(Display("ready", text), hide_after=4)

    # --- what the agent needs (called from the task worker) ----------------------------------------------------------

    def ask_secret(self, request: SecretRequest) -> bytearray | None:
        """Show one private panel in the Qt thread and wait for its byte-only answer in the task worker."""
        lock: threading.Lock | None = getattr(self, "_secret_lock", None)
        if lock is None:
            lock = self._secret_lock = threading.Lock()
        with lock:
            pending = _SecretPending(request)

            def show() -> None:
                panel = SecretBoxWindow(self._palette, request, lang=getattr(self, "_language", ""))
                self._secret_box = panel
                self._secret_pending = pending
                panel.accepted.connect(pending.settle)
                panel.cancelled.connect(lambda: pending.settle(None))
                panel.bring()

            def end() -> None:
                panel = getattr(self, "_secret_box", None)
                self._secret_box = None
                self._secret_pending = None
                if panel is not None:
                    panel.cancel()

            try:
                self._relay.now.emit(show)
                deadline = time.monotonic() + SECRET_WAIT_S
                while not pending.done.wait(0.1):
                    self.guard.check_running()
                    if time.monotonic() >= deadline:
                        break
            finally:
                self._relay.now.emit(end)
            return pending.value

    def confirm(self, question: Question) -> bool:
        """Ask the user and wait. No answer, a stop, or a broken interface all count as no.

        Questions from different threads (a task, an agent, a schedule) wait for each other: the bar holds one.
        """
        lock: threading.Lock | None = getattr(self, "_confirm_lock", None)
        if lock is None:
            return self._confirm(question)
        with lock:
            return self._confirm(question)

    def _confirm(self, question: Question) -> bool:
        pending = _Pending(question)

        def ask() -> None:
            self._pending = pending
            pending.shown = time.perf_counter()
            self.bar.arm(False)
            reason = question.why[:1].upper() + question.why[1:]
            self._hide_timer.stop()
            if getattr(self, "_hands_free", False) and not question.strict and self._hands_free_listener is not None:
                self._hands_free_listener.open_window(CONFIRM_S)
                if hasattr(self.bar, "set_hands_free"):
                    self.bar.set_hands_free(True, window=True)
            self.bar.show_display(
                Display("confirm", question.text, f"{reason}.", strict=question.strict, seconds=CONFIRM_S,
                        picture=question.crop),
                self._working_monitor(),
            )  # fmt: skip
            self._targets = (question.target,) if question.target else ()
            self._keep_clear()

        def end() -> None:
            self._pending = None
            self.guard.set_prompt_open(False)
            if getattr(self, "_hands_free", False) and self._hands_free_listener is not None:
                self._hands_free_listener.reset()
                if hasattr(self.bar, "set_hands_free"):
                    self.bar.set_hands_free(True, window=False)
            self._show(self._display)

        remote_question = ""
        origin = getattr(getattr(self, "session", None), "_request_origin", "")
        if (remote := getattr(self, "_remote", None)) is not None and origin.startswith("remote:"):
            remote_question = remote.offer_question(question, origin=origin, settle=pending.settle)
        try:
            self._relay.now.emit(ask)
            self._say(question.text)
            pending.done.wait(CONFIRM_S)
            pending.settle(False)
            return bool(pending.answer)
        finally:
            if remote_question and remote is not None:
                remote.clear_question(remote_question)
            self._relay.now.emit(end)

    def _clicked(self, answer: bool) -> None:
        if not self._pending:
            return
        if not answer:
            self._pending.settle(False)
            return
        click = self.guard.last_real_click
        if approval.click_counts(self._pending.shown, time.perf_counter(), click, self._yes_area()):
            self._pending.settle(True)
        else:
            log.warning("a click on Yes without a real mouse button going down and up on it was ignored")

    def _yes_area(self) -> Rect:
        """Return where the bar's Yes is on the desktop, in the physical pixels in which the guard sees the mouse."""
        return self.bar.yes_area(windows.rect_of(int(self.bar.winId())))

    def highlight(self, rect: Rect, *also: Rect) -> None:
        """Frame the control that is about to be used, and get out of the way of it and of everything in ``also``."""

        def frame() -> None:
            monitor = screens.read_layout().monitor_of(rect)
            if monitor and rect.width and rect.height:
                self.outline.around(rect, monitor)
            self._targets = (rect, *also)
            self._keep_clear()

        self._relay.now.emit(frame)

    def _keep_clear(self) -> None:
        """Move the bar to where it covers nothing that is about to be used."""
        if not self._targets or not self.bar.isVisible() or not self._covers_target():
            return
        for spot in SPOTS:
            self.bar.place(self._monitor, spot)
            if not self._covers_target():
                return
        # Nowhere is free. The first target is the one that is used next, and it is rarely at the top of the screen.
        self.bar.place(self._monitor, "top")

    def _covers_target(self) -> bool:
        mine = windows.rect_of(int(self.bar.winId()))
        shared = [mine.intersect(target) for target in self._targets]
        return any(s.width > 0 and s.height > 0 for s in shared)

    def waiting(self, why: str = "") -> None:
        """Tell the user why nothing happens: ``why``, or by default that they are still using mouse or keyboard."""

        def show() -> None:
            # A second reason during the same wait replaces the first; both go back to what the step showed before.
            if self._display is not self._wait_display:
                self._before_wait = self._display
            detail = why or "Waiting until you let go of mouse and keyboard"
            self._wait_display = replace(self._before_wait, mode="waiting", detail=detail)
            self._show(self._wait_display)

        self._relay.soon.emit(show)

    def resumed(self) -> None:
        """Show again what the step showed before it waited, unless something newer is on the bar already."""

        def show() -> None:
            if self._wait_display is not None and self._display is self._wait_display:
                self._show(self._before_wait)
            self._wait_display = None

        self._relay.soon.emit(show)

    def annotate(self, rect: Rect, style: str, label: str, seconds: float = 0.0) -> None:
        """Highlight ``rect`` on screen with a click-through overlay, for ``seconds`` or, with 0, the usual time."""
        milliseconds = round(seconds * 1000) if seconds > 0 else ANNOTATION_TTL_MS

        def draw_callout() -> None:
            monitor = screens.read_layout().monitor_of(rect)
            if monitor is None:
                return
            chosen: AnnotationStyle = "circle" if style == "circle" else "arrow" if style == "arrow" else "box"
            self._overlay_on(monitor).add_annotation(rect, chosen, label, monitor, milliseconds)

        self._relay.soon.emit(draw_callout)

    def point(self, at: Point, hold: float) -> float:
        """Glide the pointer ring to ``at``, where a click is about to land; return how long to wait for it (CR12)."""
        wait = [0.0]

        def show() -> None:
            monitor = screens.read_layout().monitor_at(at)
            if monitor is not None:
                wait[0] = self.pointer.glide_to(at, monitor, hold)

        # Blocking: the click must wait for the ring, and the time it needs is only known in the interface thread.
        self._relay.now.emit(show)
        return wait[0]

    def show_numbers(self, rects: Sequence[Rect]) -> None:
        """Put the numbers 1, 2, 3 and so on next to ``rects``, on whichever screens they are."""

        def draw() -> None:
            for overlay in self._overlays.values():
                overlay.clear()
            layout = screens.read_layout()
            placed: dict[str, tuple[Monitor, list[tuple[int, Rect]]]] = {}
            for number, rect in enumerate(rects, 1):
                if monitor := layout.monitor_of(rect):
                    placed.setdefault(monitor.device, (monitor, []))[1].append((number, rect))
            for monitor, numbered in placed.values():
                self._overlay_on(monitor).show_numbers(numbered, monitor)

        self._relay.soon.emit(draw)

    def _overlay_on(self, monitor: Monitor) -> AnnotationOverlay:
        """Return the overlay of ``monitor``; made once, in the interface thread."""
        if monitor.device not in self._overlays:
            self._overlays[monitor.device] = AnnotationOverlay(self._palette)
        return self._overlays[monitor.device]

    def clear_annotations(self) -> None:
        """Hide all active on-screen visual annotations."""

        self._relay.soon.emit(self._clear_overlays)

    def _clear_memory(self) -> None:
        removed = self.session.memory.clear()
        detail = f"Removed {removed} saved note(s)." if removed else "No saved notes to remove."
        self._show(Display("ready", "Memory cleared", detail), hide_after=4)


def _only_one() -> Any:
    """Return a handle that marks this process as the running one, or ``None`` if there already is one."""
    handle = kernel32.CreateMutexW(None, False, "OpenSkyDive-running")
    return None if ctypes.get_last_error() == ERROR_ALREADY_EXISTS else handle


def run(config: Config) -> int:
    """Start the bar and stay until the user quits."""
    handle = _only_one()
    if handle is None:
        print("OpenSkyDive is already running; look for its dial next to the clock.")
        return 1
    qt = QApplication([])
    qt.setApplicationName("OpenSkyDive")
    qt.setQuitOnLastWindowClosed(False)
    with Guard(config.talk_key) as guard:
        app = App(config, guard, qt)
        try:
            return int(qt.exec())
        finally:
            app.close()
