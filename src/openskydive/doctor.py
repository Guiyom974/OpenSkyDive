"""``openskydive doctor``: checks everything the app needs and says what to do about problems."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import numpy as np
import sounddevice as sd

from openskydive import sandbox, screens, windows
from openskydive.audio import AudioError, Microphone, default_devices
from openskydive.browser_bridge import MIN_FIREFOX, TESTED_FIREFOX, find_firefox, firefox_version
from openskydive.chat import probe
from openskydive.config import Config
from openskydive.engine import ALL_MODELS, HOLO, SERVER_EXE, VRAM_MARGIN_MIB, free_vram_mib, plan_models
from openskydive.guard import Guard, GuardDead
from openskydive.helpers import ClaudeHelper, MimoHelper, PoeHelper
from openskydive.lineup import memory_mib, plan_lineup, strata_reserve
from openskydive.loopback import local_client
from openskydive.paths import LOCK_PATH, MODELS_DIR
from openskydive.skills import find_skills

Level = Literal["ok", "note", "problem"]

LISTEN_S = 1.0


@dataclass(frozen=True)
class Finding:
    """The result of one check."""

    level: Level
    subject: str
    text: str


def check_models() -> Iterator[Finding]:
    """Check that every locked file is there with the right size; setup compared the contents."""
    files = json.loads(LOCK_PATH.read_text(encoding="utf-8"))["files"]
    wrong = [f["path"] for f in files if _size(f["path"]) != f["size"]]
    if wrong or not SERVER_EXE.exists():
        missing = ", ".join(wrong) or "the model engine"
        yield Finding("problem", "Models", f"missing or incomplete: {missing}. Run setup.bat")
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
        yield Finding("problem", "GPU", f"{free} MiB free, at least {need} needed. Close another app that uses the GPU")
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
        yield Finding("problem", "Microphone", f"{exc}. Typing still works")
    else:
        # Only what comes after the stream has settled counts; the first block is often empty.
        if len(recording) == 0 or float(np.abs(recording).max()) == 0.0:
            yield Finding("problem", "Microphone", "delivers only silence. Is it muted or switched off by a key?")
        else:
            yield Finding("ok", "Microphone", config.microphone or "Windows default")
    if not speaker:
        level: Level = "note" if config.speak else "ok"
        yield Finding(level, "Loudspeaker", "none, so answers are only shown")
    else:
        yield Finding("ok", "Loudspeaker", "Windows default" if config.speak else "not used (speak = false)")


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
        yield Finding("problem", "Input guard", f"{exc}. A security program may block keyboard hooks")


def check_rights() -> Iterator[Finding]:
    """Explain the limits that come from running with or without administrator rights."""
    if windows.running_as_administrator():
        yield Finding("note", "Rights", "running as administrator, which is not needed. A normal start is safer")
    else:
        yield Finding("ok", "Rights", "normal user; windows running as administrator stay out of reach")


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
    name = probe(local_client(config.brain_url))
    if name:
        jobs = ", ".join(config.brain_jobs) or "no jobs"
        yield Finding("ok", "Brain", f"{name} at {config.brain_url} for {jobs}")
    else:
        yield Finding("note", "Brain", f"nothing answers at {config.brain_url}; start Strata, Holo writes until then")


def check_lineup(config: Config) -> Iterator[Finding]:
    """Say which models fit now: GPU and RAM free, what would start, and the reserve for a hand-started Strata."""
    gpu, (ram, commit) = free_vram_mib(), memory_mib()
    yield Finding(
        "ok", "Memory", f"{gpu / 1024:.1f} GB GPU, {ram / 1024:.1f} GB RAM, {commit / 1024:.1f} GB commit free"
    )
    if not config.brain:
        return
    if config.brain_start == "auto" and probe(local_client(config.brain_url)):
        # Same rule as Session._lineup: a brain that answers is used as it is. Planning a start would count the GPU
        # memory it already holds as missing and wrongly report that the brain stays off.
        wanted = ALL_MODELS if config.use_decision_model else (HOLO,)
        names = ", ".join(spec.name for spec in wanted)
        yield Finding("ok", "Line-up", f"the brain already answers, so it is used, not started; would start {names}")
    elif config.brain_start == "auto":
        plan = plan_lineup(gpu, ram, want_brain=True, want_decider=config.use_decision_model)
        sorter = {"decider": "d1-2B", "brain": "the brain", "": "nobody"}[plan.sorter]
        text = f"would start {', '.join(plan.start)}; requests sorted by {sorter}"
        yield Finding("note" if plan.off else "ok", "Line-up", "; ".join([text, *plan.notes]))
    else:
        reserve = strata_reserve(config.use_decision_model)
        yield Finding("ok", "Line-up", f"start Strata with --vram-reserve-mib {reserve} or more so that Holo fits")


def check_bridge(config: Config, firefox: Path | None = None, version: int | None = None) -> Iterator[Finding]:
    """Check the browser bridge (CR9): is Firefox there and new enough? ``firefox`` and ``version`` are for tests."""
    if config.browser_bridge == "off":
        yield Finding("ok", "Browser bridge", "off; web steps use the browser through UI Automation")
        return
    firefox = firefox or find_firefox()
    if firefox is None:
        yield Finding("problem", "Browser bridge", "Firefox is not installed; install it or set browser_bridge = off")
        return
    version = firefox_version(firefox) if version is None else version
    if version < MIN_FIREFOX:
        yield Finding("problem", "Browser bridge", f"Firefox {version or '?'} is older than {MIN_FIREFOX}; update it")
    elif version > TESTED_FIREFOX:
        yield Finding("note", "Browser bridge", f"Firefox {version} is newer than the tested {TESTED_FIREFOX}")
    else:
        yield Finding("ok", "Browser bridge", f"Firefox {version}; asks before it starts its own profile")


def run_checks(config: Config) -> int:
    """Run all checks, print the findings, and return 1 if something needs fixing."""
    checks: tuple[Callable[[], Iterator[Finding]], ...] = (
        check_models,
        check_gpu,
        lambda: check_audio(config),
        check_screens,
        lambda: check_guard(config),
        check_rights,
        lambda: check_helpers(config),
        lambda: check_brain(config),
        lambda: check_lineup(config),
        lambda: check_bridge(config),
    )
    problems = 0
    for check in checks:
        try:
            findings = list(check())
        except (OSError, ValueError, sd.PortAudioError) as exc:
            findings = [Finding("problem", "Check", f"{type(exc).__name__}: {exc}")]
        for finding in findings:
            print(f"{finding.level.upper():8} {finding.subject}: {finding.text}")
            problems += finding.level == "problem"
    print("\nEverything is ready." if not problems else f"\n{problems} thing(s) to fix.")
    return 1 if problems else 0
