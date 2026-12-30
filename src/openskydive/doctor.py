"""``openskydive doctor``: checks everything the app needs and says what to do about problems."""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np
import sounddevice as sd

from openskydive import agents_voice, background, notifications, ocr, office, pipes, sandbox, screens, win32, windows
from openskydive.audio import AudioError, Microphone, default_devices
from openskydive.browser_bridge import (
    BROWSER_NAMES,
    MIN_CHROMIUM,
    MIN_FIREFOX,
    TESTED_CHROMIUM,
    TESTED_FIREFOX,
    ConcreteBrowser,
    browser_version,
    resolve_browser,
)
from openskydive.chat import probe, probe_context
from openskydive.config import Config
from openskydive.engine import ALL_MODELS, HOLO, SERVER_EXE, VRAM_MARGIN_MIB, free_vram_mib, plan_models
from openskydive.experience import ExperienceStore
from openskydive.geometry import Layout, Point
from openskydive.guard import Guard, GuardDead
from openskydive.helpers import ClaudeHelper, MimoHelper, PoeHelper
from openskydive.lineup import (
    BRAIN_CONTEXT,
    BRAIN_CONTEXT_TOKENS,
    brain_holds_memory,
    brain_reserve,
    memory_mib,
    plan_lineup,
)
from openskydive.loopback import brain_base_url, local_client
from openskydive.mcp_server import NOT_RUNNING, ask_app
from openskydive.paths import CONFIG_PATH, EXPERIENCE_PATH, LOCK_PATH, MODELS_DIR, SETUP_DONE_PATH
from openskydive.policy import SECRET_APPS, Policy, Tier, holds_secret, is_secret_field
from openskydive.redact import holds_key, mask
from openskydive.scope import Scope
from openskydive.skills import find_skills
from openskydive.state import Element, Window, clean
from openskydive.uia import Uia, UiaError
from openskydive.voice import live_words_enabled

Level = Literal["ok", "note", "problem"]

LISTEN_S = 1.0
# Windows 10 version 2004: the first that can leave a window out of screen captures (WDA_EXCLUDEFROMCAPTURE).
CAPTURE_EXCLUSION_BUILD = 19041


@dataclass(frozen=True)
class Finding:
    """The result of one check; ``fix`` is a safe next step or command when something is wrong (R16)."""

    level: Level
    subject: str
    text: str
    fix: str = ""


def check_models() -> Iterator[Finding]:
    """Check that every locked file is there with the right size; setup compared the contents."""
    files = json.loads(LOCK_PATH.read_text(encoding="utf-8"))["files"]
    wrong = [f["path"] for f in files if _size(f["path"]) != f["size"]]
    if wrong or not SERVER_EXE.exists():
        missing = ", ".join(wrong) or "the model engine"
        yield Finding(
            "problem",
            "Models",
            f"missing or incomplete: {missing}. Run setup.bat",
            fix="Run setup.bat to download the missing files",
        )
    else:
        yield Finding("ok", "Models", f"{len(files)} files, {sum(f['size'] for f in files) / 1e9:.1f} GB")


def _size(relative: str) -> int:
    path = MODELS_DIR / relative
    return path.stat().st_size if path.is_file() else -1


def check_gpu() -> Iterator[Finding]:
    """Check that the models fit into the GPU memory that is free right now."""
    free = free_vram_mib()
    fits, off = plan_models(free)
    need = sum(m.vram_mib for m in ALL_MODELS) + VRAM_MARGIN_MIB
    if HOLO not in fits:
        need = HOLO.vram_mib + VRAM_MARGIN_MIB
        yield Finding(
            "problem",
            "GPU",
            f"{free} MiB free, at least {need} needed. Close another app that uses the GPU",
            fix="Close another app that uses the GPU, then run: openskydive doctor",
        )
    elif off:
        yield Finding("note", "GPU", f"{free} MiB free, {need} needed for everything; it works without second opinions")
    else:
        yield Finding("ok", "GPU", f"{free} MiB free, {need} needed")


def check_audio(config: Config) -> Iterator[Finding]:
    """Open the microphone for a moment and look for a loudspeaker. The recording is measured and dropped."""
    speaker, _ = default_devices()
    try:
        microphone = Microphone(config.microphone)
        microphone.start()
        time.sleep(LISTEN_S)
        recording = microphone.stop()
        microphone.close()
    except AudioError as exc:
        yield Finding(
            "problem",
            "Microphone",
            f"{exc}. Typing still works",
            fix="Check the microphone under Windows Settings > Privacy & security > Microphone",
        )
    else:
        # Only what comes after the stream has settled counts; the first block is often empty.
        if len(recording) == 0 or float(np.abs(recording).max()) == 0.0:
            yield Finding(
                "problem",
                "Microphone",
                "delivers only silence. Is it muted or switched off by a key?",
                fix="Unmute the microphone or choose another one in OpenSkyDive Settings",
            )
        else:
            yield Finding("ok", "Microphone", config.microphone or "Windows default")
    if not speaker:
        level: Level = "note" if config.speak else "ok"
        yield Finding(level, "Loudspeaker", "none, so answers are only shown")
    else:
        yield Finding("ok", "Loudspeaker", "Windows default" if config.speak else "not used (speak = false)")


def check_voice(config: Config) -> Iterator[Finding]:
    """Report live words, barge-in, and hands-free settings (CR13)."""
    if config.live_words == "auto":
        live_state = "auto (on, plugged in)" if live_words_enabled("auto") else "auto (off, on battery)"
    else:
        live_state = config.live_words
    barge = "on (ignores its own voice)" if config.barge_in else "off"
    if config.hands_free:
        hf = f'on (wake word "{config.wake_word}", {config.listen_window_s:.0f} s window)'
    else:
        hf = "off (push-to-talk)"
    yield Finding("ok", "Voice", f"live words {live_state}; barge-in {barge}; hands-free {hf}")


def check_screens() -> Iterator[Finding]:
    """List the screens by the names that can be used in requests."""
    layout = screens.read_layout()
    names = [f"{layout.name_of(m)} ({m.rect.width}x{m.rect.height}, {m.scale:.0%})" for m in layout.monitors]
    yield Finding("ok", "Screens", "; ".join(names))


def check_guard(config: Config) -> Iterator[Finding]:
    """Check that the watching process can see the keyboard and mouse."""
    try:
        with Guard(config.talk_key):
            yield Finding("ok", "Input guard", f"running; the talk key is {config.talk_key.title()}")
    except GuardDead as exc:
        yield Finding(
            "problem",
            "Input guard",
            f"{exc}. A security program may block keyboard hooks",
            fix="Allow keyboard and mouse hooks for OpenSkyDive in your security program, then run: openskydive doctor",
        )


def check_rights() -> Iterator[Finding]:
    """Explain the limits that come from running with or without administrator rights."""
    if windows.running_as_administrator():
        yield Finding("note", "Rights", "running as administrator, which is not needed. A normal start is safer")
    else:
        yield Finding("ok", "Rights", "normal user; windows running as administrator stay out of reach")


def check_prompts() -> Iterator[Finding]:
    """Check that OpenSkyDive can tell when Windows asks the user something, such as UAC, so that it waits (CR22)."""
    name = windows.input_desktop()
    if name.casefold() == "default":
        yield Finding(
            "ok", "Windows prompts", "it can tell when Windows asks you something, and waits until you answer"
        )
    else:
        shown = f'"{name}"' if name else "not readable"
        yield Finding(
            "problem",
            "Windows prompts",
            f"the desktop that takes input is {shown}, so every action would wait. Run it in your own Windows session",
            fix="Start OpenSkyDive in your own signed-in Windows session",
        )


def check_capture(build: int | None = None) -> Iterator[Finding]:
    """Check that Windows can leave the bar, the pointer ring and the marks out of screen captures (CR12).

    ``WDA_EXCLUDEFROMCAPTURE`` exists from Windows 10 version 2004 (build 19041); before it the vision model would see
    them on its pictures. ``build`` is for tests.
    """
    build = sys.getwindowsversion().build if build is None else build
    if build >= CAPTURE_EXCLUSION_BUILD:
        yield Finding("ok", "Capture", "the bar, the pointer ring and the marks stay out of screenshots")
    else:
        yield Finding(
            "problem",
            "Capture",
            f"Windows build {build} cannot keep the bar and the pointer ring out of screenshots, so the vision model "
            "would see them. Update Windows",
            fix="Update Windows to version 2004 (build 19041) or newer",
        )


def check_ocr(languages: Callable[[], list[ocr.OcrLanguage]] = ocr.available_languages) -> Iterator[Finding]:
    """List installed Windows OCR languages (CR15); ``languages`` is for tests."""
    try:
        installed = languages()
    except ocr.OcrUnavailableError as exc:
        yield Finding("note", "OCR", f"{exc}; apps without UI Automation use vision only")
        return
    if not installed:
        yield Finding(
            "note",
            "OCR",
            "no Windows OCR language packs installed; install English or French in Windows Settings",
            fix="Install a language pack under Windows Settings > Time & language > Language & region",
        )
        return
    shown = ", ".join(f"{lang.name} [{lang.tag}]" for lang in installed)
    yield Finding("ok", "OCR", f"{len(installed)} language(s) installed: {shown}")


def check_office(
    detect: Callable[[], dict[office.OfficeApp, str]] = office.detect_installed,
) -> Iterator[Finding]:
    """Report installed Microsoft Office apps detected via read-only registry keys (CR20)."""
    installed = detect()
    if not installed:
        yield Finding(
            "note",
            "Office",
            "Microsoft Office is not installed; Excel, Word and PowerPoint requests fall back to the screen",
        )
        return
    parts = [f"{office.APP_DISPLAY[app]} ({ver})" for app, ver in installed.items()]
    yield Finding("ok", "Office", "; ".join(parts))


def check_helpers(config: Config) -> Iterator[Finding]:
    """Check the sandbox for programs and the models outside of this computer. Nothing is sent to them."""
    state = sandbox.status()
    yield Finding("ok" if state == "ready" else "note", "Sandbox", state)
    problems = {
        "mimo": lambda: MimoHelper(config.mimo_model).problem(),
        "claude": lambda: ClaudeHelper(config.claude_model).problem(),
        "poe": lambda: PoeHelper(config.poe_model, config.poe_points).problem(),
    }
    for name in config.helpers:
        problem = problems[name]()
        yield Finding(
            "problem" if problem else "ok", f"Helper {name}", problem or "installed; the sign-in is not checked"
        )
    if not config.helpers:
        yield Finding("ok", "Helpers", "none switched on; nothing is sent to other models")
    if config.skills:
        yield Finding("ok", "Skills", f"{len(find_skills(config.skills))} for programming tasks")


def check_brain(config: Config) -> Iterator[Finding]:
    """Check the bigger local model, if one is switched on. Only its list of models is asked for."""
    if not config.brain:
        yield Finding("ok", "Brain", "none; Holo writes texts, drafts and programs")
        return
    if config.brain == "strata":
        yield Finding(
            "note",
            "Brain",
            "brain = 'strata' is a deprecated name for Magnitude; set brain = 'magnitude' and "
            "brain_url = 'http://127.0.0.1:10100'",
        )
    name = probe(local_client(brain_base_url(config.brain_url)))
    repo = config.brain_model.split(":", 1)[0]
    if name:
        jobs = ", ".join(config.brain_jobs) or "no jobs"
        yield Finding(
            "ok",
            "Brain",
            f"{name} at {config.brain_url} for {jobs}; target {config.brain_model} (drafter: {config.brain_drafter})",
        )
        if repo and repo not in name:
            yield Finding(
                "note",
                "Brain",
                f"the answering model is not the configured one; install it with: "
                f"magnitude models pull {config.brain_model} --drafter {config.brain_drafter}",
            )
        context = probe_context(local_client(brain_base_url(config.brain_url)))
        if context > BRAIN_CONTEXT_TOKENS:
            # Magnitude's Automatic (768K) context needs 19 GB and fails to load beside Holo on a 16 GB card (CR64).
            yield Finding(
                "note",
                "Brain",
                f"it is served with a {context // 1024}K context; beside Holo that can fail to load on this card: "
                f"set 32K with: magnitude models context {name} {BRAIN_CONTEXT}",
            )
    else:
        yield Finding(
            "note",
            "Brain",
            f"nothing answers at {config.brain_url}; start Magnitude, Holo writes until then",
            fix=f"Start Magnitude with its server on {config.brain_url}, or run: openskydive run",
        )


def check_lineup(config: Config) -> Iterator[Finding]:
    """Say which models fit now: GPU and RAM free, what would start, and the reserve for a hand-started Magnitude."""
    gpu, (ram, commit) = free_vram_mib(), memory_mib()
    yield Finding(
        "ok", "Memory", f"{gpu / 1024:.1f} GB GPU, {ram / 1024:.1f} GB RAM, {commit / 1024:.1f} GB commit free"
    )
    if not config.brain:
        return
    answering = probe(local_client(brain_base_url(config.brain_url))) if config.brain_start == "auto" else ""
    if answering and brain_holds_memory(answering) is not False:
        # Same rule as Session._lineup: a brain whose model already holds GPU memory (or whose state cannot be told)
        # is used as it is. Planning a start would count the GPU memory it already holds as missing (CR64).
        wanted = ALL_MODELS if config.use_decision_model else (HOLO,)
        names = ", ".join(spec.name for spec in wanted)
        yield Finding("ok", "Line-up", f"the brain already answers, so it is used, not started; would start {names}")
    elif config.brain_start == "auto":
        # A brain that answers with its model stopped or failed still has to load: plan from the free memory (CR65).
        plan = plan_lineup(gpu, ram, want_brain=True, want_decider=config.use_decision_model)
        sorter = {"decider": "d1-2B", "brain": "the brain", "": "nobody"}[plan.sorter]
        text = f"would start {', '.join(plan.start)}; requests sorted by {sorter}"
        yield Finding("note" if plan.off else "ok", "Line-up", "; ".join([text, *plan.notes]))
    else:
        reserve = brain_reserve(config.use_decision_model)
        yield Finding(
            "ok",
            "Line-up",
            f"start Magnitude, then set its reserve with: magnitude memory set --vram-reserve {reserve}MiB "
            f"--ram-reserve 8G (so that Holo fits)",
        )


def _infer_browser_kind(path: Path) -> ConcreteBrowser:
    name = path.name.casefold()
    if "msedge" in name or "edge" in name:
        return "edge"
    if "chrome" in name:
        return "chrome"
    return "firefox"


def check_bridge(
    config: Config,
    firefox: Path | None = None,
    version: int | None = None,
    *,
    kind: ConcreteBrowser | None = None,
) -> Iterator[Finding]:
    """Check the browser bridge (CR9, CR16): is the selected browser installed and new enough?

    ``firefox``, ``version`` and ``kind`` are injectable for tests.
    """
    if config.browser_bridge == "off":
        yield Finding("ok", "Browser bridge", "off; web steps use the browser through UI Automation")
        return
    resolved_kind: ConcreteBrowser
    browser_path: Path | None
    if firefox is not None:
        resolved_kind = kind or _infer_browser_kind(firefox)
        browser_path = firefox
    else:
        found = resolve_browser(config.bridge_browser)
        if found is None:
            if config.bridge_browser == "auto":
                message = (
                    "No supported browser (Firefox, Edge or Chrome) is installed; "
                    "install one or set browser_bridge = off"
                )
            else:
                label = BROWSER_NAMES[config.bridge_browser]
                message = f"{label} is not installed; install it or set browser_bridge = off"
            yield Finding("problem", "Browser bridge", message)
            return
        resolved_kind, browser_path = found
    label = BROWSER_NAMES[resolved_kind]
    min_ver = MIN_FIREFOX if resolved_kind == "firefox" else MIN_CHROMIUM
    tested_ver = TESTED_FIREFOX if resolved_kind == "firefox" else TESTED_CHROMIUM
    version = browser_version(resolved_kind, browser_path) if version is None else version
    if version < min_ver:
        yield Finding("problem", "Browser bridge", f"{label} {version or '?'} is older than {min_ver}; update it")
    elif version > tested_ver:
        yield Finding("note", "Browser bridge", f"{label} {version} is newer than the tested {tested_ver}")
    else:
        yield Finding("ok", "Browser bridge", f"{label} {version}; asks before it starts its own profile")


def check_config_keys(path: Path = CONFIG_PATH) -> Iterator[Finding]:
    """Report a key or token written into ``config.toml``, which is easily copied or shown; never print it."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    except (OSError, UnicodeDecodeError):
        yield Finding("note", "Keys", "config.toml could not be read")
        return
    if holds_key(text):
        yield Finding(
            "problem",
            "Keys",
            "config.toml holds something that looks like a key or a token",
            fix="Move the key to .poe.env in your user folder or an environment variable, then delete it",
        )
    else:
        yield Finding("ok", "Keys", "no key or token in config.toml")


def check_settings(config: Config, marker: Path = SETUP_DONE_PATH) -> Iterator[Finding]:
    """Report active theme, bar size, talk key, speech speed, and first-run setup status (CR19)."""
    setup_state = "done" if marker.exists() else "pending (runs on next start)"
    yield Finding(
        "ok",
        "Settings",
        f"theme {config.theme}, bar {config.bar_size}, talk key {config.talk_key.title()}, "
        f"speed {config.speech_speed:g}x; first-run setup {setup_state}",
    )


def check_background(
    config: Config, learned_store: background.ForegroundControlStore | None = None
) -> Iterator[Finding]:
    """Report CR17 background mode setting and learned foreground-only controls."""
    store = learned_store or background.ForegroundControlStore()
    learned = store.count()
    extra = f"; {learned} learned foreground-only control(s)" if learned else ""
    state = (
        f"when-possible (UIA patterns run in background{extra})"
        if config.background == "when-possible"
        else f"off (say 'in the background, ...' or set background = \"when-possible\"{extra})"
    )
    yield Finding("ok", "Background mode", state)


def check_experience(config: Config, store: ExperienceStore | None = None) -> Iterator[Finding]:
    """Report learning from tasks that worked (CR18): whether it is on, what is kept, and whether it can verify."""
    if not config.experience:
        yield Finding("ok", "Learning from tasks", "off (set experience = true to repeat tasks that worked)")
        return
    if not config.use_decision_model:
        # Without a decision model (d1-2B, or the brain sorting in its place) there is no finish check, so no task can
        # be verified and nothing is learnt.
        yield Finding(
            "note",
            "Learning from tasks",
            "nothing is learnt: it needs the finish check of the decision model (use_decision_model = true)",
        )
        return
    worked, failed = (store or ExperienceStore(EXPERIENCE_PATH, config.experience_days)).counts()
    yield Finding(
        "ok",
        "Learning from tasks",
        f"on; {worked} way(s) that worked and {failed} that did not, each kept {config.experience_days} days after "
        "its last use",
    )


def check_notifications(config: Config, source: notifications.NotificationSource | None = None) -> Iterator[Finding]:
    """Report Windows notification mode and listener permission status (CR24); ``source`` is for tests."""
    if config.notifications == "off":
        yield Finding("ok", "Notifications", 'off (set notifications = "on-request" or "watch" to read them)')
        return
    probe_source = source or notifications.default_source()
    try:
        access = probe_source.status()
    finally:
        if source is None:
            close = getattr(probe_source, "close", None)
            if close is not None:
                close()
    if access == "allowed":
        yield Finding(
            "ok",
            "Notifications",
            f"{config.notifications}; using {probe_source.source_name}",
        )
    elif access == "unspecified":
        yield Finding(
            "note",
            "Notifications",
            f"{config.notifications}; Windows will ask permission once on first read "
            "(falls back to UI Automation on visible toasts if declined)",
        )
    else:
        yield Finding(
            "note",
            "Notifications",
            f"{config.notifications}; UserNotificationListener is {access}, "
            "falling back to UI Automation on visible toasts",
        )


def check_mcp(config: Config, ask_status: Callable[[], dict[str, object]] | None = None) -> Iterator[Finding]:
    """Report whether coding agents can use OpenSkyDive through ``openskydive mcp`` (CR11).

    ``ask_status`` asks the running app over its pipe; by default the real pipe of this user is asked, once.
    """
    if not config.mcp_agents:
        yield Finding("ok", "Coding agents", "off (set mcp_agents = true to let agents use OpenSkyDive)")
        return
    pictures = "pictures allowed after you agree" if config.mcp_pictures else "no pictures"
    reply = (ask_status or _ask_app_status)()
    text = str(reply.get("text", ""))
    if reply.get("ok") is True:
        yield Finding("ok", "Coding agents", f"the app answers on its pipe; {pictures}")
    elif text == NOT_RUNNING:
        yield Finding(
            "note", "Coding agents", f"OpenSkyDive is not running; start it before an agent uses it; {pictures}"
        )
    else:
        yield Finding("problem", "Coding agents", text or "the app's pipe did not answer")


def check_coding_agents(
    config: Config,
    *,
    find_exe: Callable[[agents_voice.AgentId], Path | None] = agents_voice.find_agent_exe,
    runner: agents_voice.AgentRunner | None = None,
) -> Iterator[Finding]:
    """Report listed coding-agent projects and verify installed agent CLIs via ``--help`` (CR26)."""
    if not config.agent_projects:
        yield Finding("note", "Coding agent projects", "none listed; add folders under [agent_projects] in Settings")
    else:
        for name, proj in config.agent_projects.items():
            mode = "write allowed" if proj.agent_write else "read-only"
            try:
                resolved = agents_voice.resolve_project_path(proj.path)
            except agents_voice.AgentPathError as exc:
                yield Finding("problem", "Coding agent projects", f"{name} ({mode}): {exc}")
            else:
                yield Finding("ok", "Coding agent projects", f"{name} ({mode}): {resolved}")
    probe_runner = runner or agents_voice.SubprocessAgentRunner()
    for agent_id in agents_voice.SUPPORTED_AGENTS:
        exe = find_exe(agent_id)
        if exe is None:
            yield Finding("note", f"Coding agent {agent_id}", f"{agents_voice.AGENT_TITLES[agent_id]} not installed")
            continue
        report = agents_voice.probe_flags(agent_id, exe, probe_runner)
        if report.ok:
            yield Finding("ok", f"Coding agent {agent_id}", f"{exe.name} supports required read-only flags")
        else:
            missing = ", ".join(report.missing)
            yield Finding(
                "problem",
                f"Coding agent {agent_id}",
                f"{exe.name} is missing required flag(s): {missing}",
            )


def _ask_app_status() -> dict[str, object]:
    """Ask the running app for its status over the pipe, as ``openskydive mcp`` would."""
    request = {"session": "0" * 32, "client": "doctor", "tool": "status", "args": {}}
    return ask_app(pipes.connect, request)


_LEVELS = {"ok": 0, "note": 1, "problem": 2}
_CATEGORIES = {
    "Models": "models",
    "GPU": "gpu",
    "Microphone": "microphone",
    "Loudspeaker": "loudspeaker",
    "Voice": "voice",
    "Settings": "settings",
    "Background": "background",
    "Experience": "experience",
    "Screens": "screens",
    "Input guard": "input_guard",
    "Rights": "rights",
    "Windows prompts": "windows_prompts",
    "Capture": "capture",
    "OCR": "ocr",
    "Office": "office",
    "Sandbox": "sandbox",
    "Brain": "brain",
    "Memory": "memory",
    "Line-up": "line_up",
    "Exposure": "exposure",
}


def _safe_control_dict(element: Element) -> dict[str, object]:
    """Return a sanitized description of a UIA control, masking secrets and password values (CR58)."""
    secret = is_secret_field(element) or element.password
    raw_name = clean(element.name, 120)
    shown_name = "[masked]" if (holds_key(raw_name) or holds_secret(raw_name)) else mask(raw_name)
    raw_value = clean(element.value, 120) if element.value else ""
    shown_value = (
        "[masked]"
        if (secret or (raw_value and (holds_key(raw_value) or holds_secret(raw_value))))
        else (mask(raw_value) if raw_value else "")
    )
    return {
        "type": element.type,
        "name": shown_name,
        "rect": list(element.rect),
        "password": element.password,
        "secret_field": secret,
        "value": shown_value,
        "patterns": sorted(element.patterns),
    }


def probe_point(
    x: int,
    y: int,
    config: Config,
    *,
    layout: Layout | None = None,
    root_at: Callable[[Point], int] = windows.root_at,
    describe_window: Callable[[int], Window] = windows.describe,
    element_at: Callable[[Point, int], Element | None] | None = None,
    is_capture_blocked: Callable[[int], bool] = win32.capture_blocked,
    scope: Scope | None = None,
) -> dict[str, object]:
    """Inspect ``(x, y)`` read-only: monitor, window flags, masked control, and ``Policy.click`` tier (CR58).

    Never injects input, never clicks, and never reads controls inside blocked, password-manager, elevated, or
    capture-blocked windows.
    """
    point = Point(x, y)
    active_layout = layout or screens.read_layout()
    monitor = next((m for m in active_layout.monitors if m.rect.contains(point)), None)
    monitor_info: dict[str, object] | None = (
        {
            "name": active_layout.name_of(monitor),
            "device": monitor.device,
            "rect": list(monitor.rect),
            "scale": monitor.scale,
            "primary": monitor.primary,
        }
        if monitor is not None
        else None
    )
    hwnd = root_at(point)
    win = describe_window(hwnd) if hwnd else None
    policy = Policy("", config.blocked_windows)
    out_of_scope = bool(
        scope is not None
        and (not scope.holds_point(point, active_layout) or (win is not None and not scope.holds(win, active_layout)))
    )
    if win is None:
        return {
            "point": {"x": x, "y": y},
            "monitor": monitor_info,
            "window": None,
            "control": None,
            "policy": {
                "tier": Tier.REFUSE.name,
                "why": "no window at this point",
                "lasting": False,
                "out_of_scope": out_of_scope,
            },
        }
    blocked = policy._matches_blocked(win.title, win.exe)
    secret_app = win.exe.casefold() in SECRET_APPS
    elevated = bool(win.elevated)
    sensitive = policy.is_sensitive(win)
    cap_blocked = bool(is_capture_blocked(win.hwnd))
    protected = sensitive or cap_blocked
    control: Element | None = None
    if not protected:
        if element_at is not None:
            control = element_at(point, win.hwnd)
        else:
            uia: Uia | None = None
            try:
                uia = Uia()
                control = uia.at_point(point, win.hwnd)
            except (UiaError, OSError):
                control = None
            finally:
                if uia is not None:
                    uia.close()
    verdict = policy.click(control, win)
    if out_of_scope and verdict.tier < Tier.REFUSE:
        tier_name, why, lasting = Tier.REFUSE.name, "this point is outside the active scope", False
    else:
        tier_name, why, lasting = verdict.tier.name, verdict.why, verdict.lasting
    window_info: dict[str, object] = {
        "hwnd": win.hwnd,
        "exe": win.exe,
        "title": "[masked]" if protected else mask(clean(win.title, 160)),
        "rect": list(win.rect),
        "blocked": blocked,
        "secret_app": secret_app,
        "elevated": elevated,
        "sensitive": sensitive,
        "capture_blocked": cap_blocked,
        "out_of_scope": out_of_scope,
    }
    return {
        "point": {"x": x, "y": y},
        "monitor": monitor_info,
        "window": window_info,
        "control": _safe_control_dict(control) if control is not None else None,
        "policy": {"tier": tier_name, "why": why, "lasting": lasting, "out_of_scope": out_of_scope},
    }


def exposure_audit(
    config: Config,
    *,
    list_windows: Callable[[], Sequence[Window]] = windows.list_windows,
    is_capture_blocked: Callable[[int], bool] = win32.capture_blocked,
) -> dict[str, int]:
    """Classify visible windows into privacy exposure counts only: zero titles, URLs, or text (CR58)."""
    policy = Policy("", config.blocked_windows)
    seen = list(list_windows())
    readable = 0
    sensitive_secret_apps = 0
    blocked_windows = 0
    elevated_windows = 0
    capture_blocked_windows = 0
    protected_total = 0
    for win in seen:
        is_secret_app = win.exe.casefold() in SECRET_APPS
        is_blocked = policy._matches_blocked(win.title, win.exe)
        is_elevated = bool(win.elevated)
        is_cap = bool(is_capture_blocked(win.hwnd))
        if is_secret_app:
            sensitive_secret_apps += 1
        if is_blocked:
            blocked_windows += 1
        if is_elevated:
            elevated_windows += 1
        if is_cap:
            capture_blocked_windows += 1
        if is_secret_app or is_blocked or is_elevated or is_cap:
            protected_total += 1
        else:
            readable += 1
    return {
        "total_windows": len(seen),
        "readable": readable,
        "protected_total": protected_total,
        "sensitive_secret_apps": sensitive_secret_apps,
        "blocked_windows": blocked_windows,
        "elevated_windows": elevated_windows,
        "capture_blocked_windows": capture_blocked_windows,
    }


def check_exposure(
    config: Config,
    *,
    list_windows: Callable[[], Sequence[Window]] = windows.list_windows,
    is_capture_blocked: Callable[[int], bool] = win32.capture_blocked,
) -> Iterator[Finding]:
    """Yield one categories-and-counts exposure summary without naming any window title or text (CR58)."""
    counts = exposure_audit(config, list_windows=list_windows, is_capture_blocked=is_capture_blocked)
    yield Finding(
        "ok",
        "Exposure",
        f"{counts['readable']} readable, {counts['protected_total']} protected "
        f"({counts['sensitive_secret_apps']} secret-app, {counts['blocked_windows']} blocked, "
        f"{counts['elevated_windows']} elevated, {counts['capture_blocked_windows']} capture-blocked) "
        f"out of {counts['total_windows']} visible window(s)",
    )


def run_exposure(
    config: Config,
    *,
    as_json: bool = False,
    list_windows: Callable[[], Sequence[Window]] = windows.list_windows,
    is_capture_blocked: Callable[[int], bool] = win32.capture_blocked,
) -> int:
    """Print the read-only exposure self-audit (categories and counts only, nothing written to disk, CR58)."""
    counts = exposure_audit(config, list_windows=list_windows, is_capture_blocked=is_capture_blocked)
    if as_json:
        print(json.dumps({"exposure": counts}, indent=2, ensure_ascii=False))
        return 0
    print("Exposure self-audit (categories and counts only; no window titles or contents):")
    print(f"  Visible windows total:   {counts['total_windows']}")
    print(f"  Readable windows:        {counts['readable']}")
    print(f"  Protected windows total: {counts['protected_total']}")
    print(f"    Secret / password apps:  {counts['sensitive_secret_apps']}")
    print(f"    Blocked (exe / title):   {counts['blocked_windows']}")
    print(f"    Elevated (admin):        {counts['elevated_windows']}")
    print(f"    Capture-blocked (WDA):   {counts['capture_blocked_windows']}")
    return 0


def _category(subject: str) -> str:
    """Return the stable category key of a finding subject, for the readiness snapshot (R16)."""
    return _CATEGORIES.get(subject, "_".join(subject.casefold().split()) or "check")


def readiness_snapshot(findings: Sequence[Finding]) -> dict[str, object]:
    """Return the categories-only readiness snapshot that an agent may read without learning any content (R16).

    Only category keys and their worst level are kept; problem entries carry the category and the safe fix, never a
    window title, path or other text from the checks.
    """
    categories: dict[str, str] = {}
    for finding in findings:
        key = _category(finding.subject)
        known = categories.get(key)
        if known is None or _LEVELS[finding.level] > _LEVELS[known]:
            categories[key] = finding.level
    problems = [
        {"category": _category(finding.subject), "fix": finding.fix}
        for finding in findings
        if finding.level == "problem"
    ]
    return {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "ready": not problems,
        "categories": categories,
        "problems": problems,
    }


def run_checks(
    config: Config,
    *,
    as_json: bool = False,
    snapshot_path: Path | None = None,
    exposure: bool = False,
) -> int:
    """Run all checks, print the findings, and return 1 if something needs fixing.

    With ``as_json`` one JSON object with the findings (each problem carrying its safe ``fix``) and the readiness
    snapshot is printed instead of text (R16). When ``snapshot_path`` is given, the categories-only snapshot is written
    there as ``readiness.json``. When ``exposure`` is ``True``, window exposure counts (categories only, never titles
    or text) are included (CR58).
    """
    checks: list[Callable[[], Iterator[Finding]]] = [
        check_models,
        check_gpu,
        lambda: check_audio(config),
        lambda: check_voice(config),
        lambda: check_settings(config),
        check_config_keys,
        lambda: check_background(config),
        lambda: check_experience(config),
        check_screens,
        lambda: check_guard(config),
        check_rights,
        check_prompts,
        check_capture,
        check_ocr,
        check_office,
        lambda: check_notifications(config),
        lambda: check_helpers(config),
        lambda: check_brain(config),
        lambda: check_lineup(config),
        lambda: check_bridge(config),
        lambda: check_mcp(config),
        lambda: check_coding_agents(config),
    ]
    exposure_counts: dict[str, int] | None = None
    if exposure:
        exposure_counts = exposure_audit(config)
        counts = exposure_counts
        checks.append(
            lambda: iter(
                [
                    Finding(
                        "ok",
                        "Exposure",
                        f"{counts['readable']} readable, {counts['protected_total']} protected "
                        f"({counts['sensitive_secret_apps']} secret-app, {counts['blocked_windows']} blocked, "
                        f"{counts['elevated_windows']} elevated, {counts['capture_blocked_windows']} capture-blocked) "
                        f"out of {counts['total_windows']} visible window(s)",
                    )
                ]
            )
        )
    all_findings: list[Finding] = []
    for check in checks:
        try:
            all_findings.extend(check())
        except (OSError, ValueError, sd.PortAudioError) as exc:
            all_findings.append(Finding("problem", "Check", f"{type(exc).__name__}: {exc}"))
    problems = sum(finding.level == "problem" for finding in all_findings)
    snapshot = readiness_snapshot(all_findings)
    if snapshot_path is not None:
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        snapshot_path.write_text(json.dumps(snapshot, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if as_json:
        payload: dict[str, object] = {
            "ready": not problems,
            "problems": problems,
            "findings": [
                {"level": finding.level, "subject": finding.subject, "text": finding.text, "fix": finding.fix}
                for finding in all_findings
            ],
            "readiness": snapshot,
        }
        if exposure_counts is not None:
            payload["exposure"] = exposure_counts
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 1 if problems else 0
    for finding in all_findings:
        print(f"{finding.level.upper():8} {finding.subject}: {finding.text}")
        if finding.fix:
            print(f"         fix: {finding.fix}")
    print("\nEverything is ready." if not problems else f"\n{problems} thing(s) to fix.")
    return 1 if problems else 0
