"""The running app: connects talk key, microphone, bar, voice and the agent.

Threads: the interface lives in the main thread; one worker carries out requests one after another; one worker records
and transcribes. Workers reach the interface only through :class:`_Relay`.
"""

from __future__ import annotations

import ctypes
import logging
import os
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QColor, QDesktopServices, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from openskydive import language, macro_words, schedule, screens, theme, windows
from openskydive.agent import Result, Step
from openskydive.audio import AudioError, Microphone
from openskydive.config import Config
from openskydive.desktop import Question
from openskydive.engine import EngineError
from openskydive.geometry import Monitor, Rect
from openskydive.guard import Guard
from openskydive.hud import (
    SPOTS,
    AnnotationOverlay,
    AnnotationStyle,
    Bar,
    Display,
    Mode,
    Outline,
    TypeBox,
    palette_for,
)
from openskydive.paths import APP_DIR
from openskydive.session import Session
from openskydive.startup import StartupError, set_start_with_windows, starts_with_windows
from openskydive.steering import Earlier, steer
from openskydive.voice import Ears, Mouth, understand_reply
from openskydive.win32 import kernel32

log = logging.getLogger(__name__)

# Shorter than this, the talk key was tapped, which opens the box for typing.
TAP_S = 0.3
# A click this early was meant for whatever was there before the question.
ARM_S = 0.7
CONFIRM_S = 15.0
# A click on Yes must come from a real mouse button, pressed this recently.
CLICK_MAX_AGE_S = 1.0
# How long an answer may take before it counts as a new request.
FOLLOW_UP_S = 90.0
ERROR_ALREADY_EXISTS = 183
_OWN_PIDS = frozenset({os.getpid()})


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


class App:
    """The controller. It implements :class:`openskydive.desktop.Interface` for the agent."""

    def __init__(self, config: Config, guard: Guard, qt: QApplication) -> None:
        """Build the windows and start loading; the app is usable when the bar says so."""
        self.config, self.guard, self._qt = config, guard, qt
        palette = palette_for(config.theme)
        self._palette = palette
        self._relay = _Relay()
        self.bar, self.box, self.outline = Bar(palette), TypeBox(palette), Outline(palette)
        self._overlays: dict[str, AnnotationOverlay] = {}
        self.bar.answered.connect(self._clicked)
        self.box.submitted.connect(self._typed)
        self.box.closed.connect(self._back_to_work)
        self.session = Session(config, guard)
        self.session.on_news = lambda text: self._relay.soon.emit(lambda: self._news(text))
        self.session.on_due = self._due
        self._tasks = ThreadPoolExecutor(1, "task")
        self._speech = ThreadPoolExecutor(1, "speech")
        self._microphone: Microphone | None = None
        self._ears: Ears | None = None
        self._mouth: Mouth | None = None
        self._ready = self._recording = False
        self._running = 0
        self._talk_started = 0.0
        self._pending: _Pending | None = None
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
        self._hide_timer = QTimer(singleShot=True)
        self._hide_timer.timeout.connect(self.bar.hide)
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
        tray.setToolTip(f"OpenSkyDive: hold {self.config.talk_key.title()} and speak")
        menu = QMenu()
        for text, action in (
            ("Type a request", self._open_box),
            ("Stop the current task", self.guard.request_stop),
            ("Pause or continue the macro", self._toggle_pause),
            ("Clear screen annotations", self.clear_annotations),
            ("Clear saved memory", self._clear_memory),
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

    def _load(self) -> None:
        """Load everything, in the task worker, so that early requests simply wait for it."""
        try:
            with ThreadPoolExecutor(3) as pool:
                ears = pool.submit(Ears)
                mouth = pool.submit(Mouth, self.config.voice, self.config.speech_speed) if self.config.speak else None
                self.session.start()
                self._ears = ears.result()
                self._mouth = mouth.result() if mouth else None
        except (EngineError, AudioError, OSError, RuntimeError, ValueError) as exc:
            log.exception("loading failed")
            text = str(exc) if isinstance(exc, (EngineError, AudioError)) else "see data/openskydive.log"
            self._relay.soon.emit(lambda: self._show(Display("failed", "OpenSkyDive could not start", text)))
            return
        hint = f"Hold {self.config.talk_key.title()} and speak, or tap it to type."
        if self.session.engine.off:
            hint = "GPU memory is short, so answers are less certain. " + hint
        try:
            self._microphone = Microphone(self.config.microphone)
            self._microphone.prepare()
        except AudioError as exc:
            log.warning("no microphone: %s", exc)
            self._microphone = None
            hint = f"{exc}. Tap {self.config.talk_key.title()} to type instead."
        self._ready = True
        self._relay.soon.emit(lambda: self._show(Display("ready", "Ready", hint), hide_after=9))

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
        self._events.stop()
        self.guard.request_stop()
        for overlay in self._overlays.values():
            overlay.clear()
        if self._pending:
            self._pending.settle(False)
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
        for pool in (self._speech, self._tasks):
            pool.shutdown(wait=True, cancel_futures=True)

    # --- showing -----------------------------------------------------------------------------------------------------

    def _show(self, display: Display, hide_after: float = 0) -> None:
        """Show the state of the task, unless the user is talking or typing; then it waits until they finished."""
        self._display = display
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
        # Never into an open microphone.
        if self._mouth and not self._recording:
            self._mouth.say(text)

    # --- keys --------------------------------------------------------------------------------------------------------

    def _pump(self) -> None:
        """Handle what the guard saw since the last call."""
        if self._recording and self._microphone:
            self.bar.set_level(self._microphone.level)
        while event := self.guard.next_event():
            kind, _when = event
            if kind == "talk_down":
                self._talk_down()
            elif kind == "talk_up":
                self._talk_up()
            elif kind == "approve" and self._pending and self._is_armed():
                self._pending.settle(True)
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
        return self._pending is not None and time.perf_counter() - self._pending.shown > ARM_S

    def _clear_overlays(self) -> None:
        """Take all drawings and numbers off the screen."""
        self.session.recent.hide()
        for overlay in self._overlays.values():
            overlay.clear()

    def _stopped(self) -> None:
        if self._mouth:
            self._mouth.hush()
        self._clear_overlays()
        if self._pending:
            self._pending.settle(False)
        self._open_question = None
        macros = self.session.macros
        if self._running:
            self._show(Display("stopped", "Stopping"))
        elif macros and macros.set_aside():
            kept = 'Say "reopen the draft" to go on with it.' if macros.has_draft else ""
            self._show(Display("stopped", "I left macro mode", kept), hide_after=5)
        elif self.session.lookout.stop():
            # Nothing else was running, so the stop can only mean the watching.
            self._show(Display("stopped", "I stopped watching"), hide_after=4)
        elif self._ready:
            self.bar.hide()

    def _talk_down(self) -> None:
        if not self._ready or self._recording:
            return
        self._talk_started = time.perf_counter()
        if self._mouth:
            self._mouth.hush()
        if self._microphone is None:
            return
        self._recording = True
        self._speech_job(self._record)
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

    def _talk_up(self) -> None:
        if not self._ready:
            return
        held = time.perf_counter() - self._talk_started
        was_recording, self._recording = self._recording, False
        if was_recording:
            self._speech_job(self._listen, held >= TAP_S)
        if held < TAP_S and not self._pending:
            self._open_box()

    def _listen(self, wanted: bool) -> None:
        """Finish the recording and, unless the key was only tapped, work out what was said."""
        assert self._microphone is not None  # noqa: S101 - it was recording
        assert self._ears is not None  # noqa: S101 - loaded before the microphone
        recording = self._microphone.stop()
        if wanted:
            text = self._ears.understand(recording)
            self._relay.soon.emit(lambda: self._heard(text))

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

    def _typed(self, text: str) -> None:
        self._back_to_work()
        self._request(text)

    def _heard(self, text: str) -> None:
        reply = understand_reply(text)
        if self._pending:
            self._reply(reply)
        elif not text:
            if self._running:
                self._show(self._display)
            else:
                hint = f"Hold {self.config.talk_key.title()} while you speak."
                self._show(Display("ready", "I did not hear anything", hint), hide_after=4)
        elif reply == "stop" and not self._running and self.session.macros and self.session.macros.listening:
            self._stopped()
        elif reply == "stop" or (reply == "no" and self._running and len(text.split()) == 1):
            self.guard.request_stop()
        else:
            self._request(text)

    def _reply(self, reply: str) -> None:
        """Use a spoken reply to the open question."""
        assert self._pending is not None  # noqa: S101 - checked by the caller
        if reply == "stop":
            self.guard.request_stop()
        elif reply == "no":
            self._pending.settle(False)
        elif reply == "yes" and not self._pending.question.strict and self._is_armed():
            self._pending.settle(True)
        elif reply == "yes":
            self._say("Please click Yes for this one.")
        else:
            self._say("Yes or no?")

    def _request(self, text: str) -> None:
        """Queue a request. During a task it replaces that task, or corrects it if it sounds like a correction.

        A command in French is first put into the English that the fast paths understand (CR10); the bar still shows
        it as it was said.
        """
        shown = text
        translated = language.to_english(text)
        self._language = translated.code if translated else ""
        text = translated.text if translated else text
        if self.session.macro_running and (wanted := macro_words.steering(text)):
            # The one thing that must not replace the task: it only holds the macro or lets it go on.
            self._set_paused(wanted == "pause")
            return
        if self._running:
            self.guard.request_stop()
        goal = said = text
        if self.session.macros and self.session.macros.listening:
            # An answer, a change or a description for macro mode, which needs exactly these words.
            self._open_question = None
        elif self._open_question and time.monotonic() - self._open_question[3] < FOLLOW_UP_S:
            old_goal, old_said, question, _ = self._open_question
            goal = f'{old_goal}. (You asked: "{question}" The user answered: "{text}")'
            said = f"{old_said} {text}"
        elif (
            self._earlier
            and (self._running or time.monotonic() - self._earlier_ended < FOLLOW_UP_S)
            and (steered := steer(text, self._earlier))
        ):
            goal, said = steered
        self._open_question = None
        self._earlier = Earlier(goal, said, "running")
        self._running += 1
        self._show(Display("thinking", shown, "Deciding what to do"))
        self._tasks.submit(self._work, goal, said, shown, self.guard.stops)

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

    def _work(self, goal: str, said: str, title: str, stops_before: int) -> None:
        """Carry out one request, in the task worker."""
        try:
            base = Display("thinking", title, "Deciding what to do")

            def plan(text: str) -> None:
                nonlocal base
                base = replace(base, mode="acting", detail=text, step=base.step + 1)
                shown = base

                def show() -> None:
                    self._targets = ()
                    self._show(shown)

                self._relay.soon.emit(show)

            def stepped(_step: Step) -> None:
                shown = replace(base, mode="thinking", detail="Checking the result")
                self._relay.soon.emit(lambda: self._show(shown))

            result = self.session.run_task(goal, self, stepped, plan, said, stops_before)
        except Exception:  # noqa: BLE001 - whatever happens, the user must hear that the task is over
            log.exception("task failed")
            result = Result("fail", "Something went wrong inside OpenSkyDive. The details are in data/openskydive.log.")
        self._relay.soon.emit(lambda: self._finished(goal, said, result))

    def _finished(self, goal: str, said: str, result: Result) -> None:
        self._running -= 1
        self._targets = ()
        if self._running:
            return  # the next request is already on its way; its display stays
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
            hint = f"Hold {self.config.talk_key.title()} to answer, or tap it to type."
            self._show(Display("ready", text, hint), hide_after=30)
        else:
            mode: Mode = "done" if result.end == "done" else "failed"
            reading_time = 4 + len(text) / 14 + len(result.detail) / 20
            self._show(Display(mode, text, result.detail, step=len(result.steps)), hide_after=reading_time)
        self._say(text)

    def _due(self, due: schedule.Due) -> bool:
        """Called from the scheduler: ask whether to run a schedule now (CR6). Never while a task or question is open.

        Only a physical yes (the question is strict) starts it, and then it is carried out as the user's own request.
        """
        if self._running or self._pending is not None:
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
        if self._running:
            self._unheard.append(text)
            return
        self._show(Display("done", text), hide_after=30)
        self._say(text)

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

    def confirm(self, question: Question) -> bool:
        """Ask the user and wait. No answer, a stop, or a broken interface all count as no."""
        pending = _Pending(question)

        def ask() -> None:
            self._pending = pending
            pending.shown = time.perf_counter()
            self.bar.arm(False)
            reason = question.why[:1].upper() + question.why[1:]
            self._hide_timer.stop()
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
            self._show(self._display)

        self._relay.now.emit(ask)
        self._say(question.text)
        pending.done.wait(CONFIRM_S)
        pending.settle(False)
        self._relay.now.emit(end)
        return bool(pending.answer)

    def _clicked(self, answer: bool) -> None:
        if not self._pending:
            return
        if not answer:
            self._pending.settle(False)
        elif self._is_armed() and time.perf_counter() - self.guard.last_physical_click < CLICK_MAX_AGE_S:
            self._pending.settle(True)
        else:
            log.warning("a click on Yes without a real mouse button was ignored")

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

    def waiting(self) -> None:
        """Tell the user why nothing happens."""
        shown = replace(self._display, mode="waiting", detail="Waiting until you let go of mouse and keyboard")
        self._relay.soon.emit(lambda: self._show(shown))

    def annotate(self, rect: Rect, style: str, label: str) -> None:
        """Highlight ``rect`` on screen with a click-through overlay."""

        def draw_callout() -> None:
            monitor = screens.read_layout().monitor_of(rect)
            if monitor is None:
                return
            chosen: AnnotationStyle = "circle" if style == "circle" else "arrow" if style == "arrow" else "box"
            self._overlay_on(monitor).add_annotation(rect, chosen, label, monitor)

        self._relay.soon.emit(draw_callout)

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
