"""Starts, watches and stops the local ``llama-server`` processes.

Two models run side by side: Holo plans the steps and finds things on screen; the decider answers jev-type questions
about text and pictures. Which ones start depends on free GPU memory; nothing else on the GPU is touched.

Servers bind 127.0.0.1 on a free port, require a random key that is passed through the environment (not the command
line, which other programs can read), and are tied to this process by a Windows job object so they cannot outlive it.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import os
import secrets
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import psutil

from openskydive.loopback import local_client
from openskydive.paths import DATA_DIR, MODELS_DIR

log = logging.getLogger(__name__)

SERVER_EXE = MODELS_DIR / "engine" / "bin" / "llama-server.exe"
START_TIMEOUT_S = 120.0
# Left free for the desktop itself and for the other models' compute peaks.
VRAM_MARGIN_MIB = 600


class EngineError(RuntimeError):
    """A model server could not be started."""


@dataclass(frozen=True)
class ModelSpec:
    """How to run one model: its files, measured GPU memory and server flags."""

    name: str
    files: tuple[str, ...]
    vram_mib: int
    args: tuple[str, ...]

    def missing_files(self) -> list[Path]:
        """Return the model files that are not on disk."""
        return [p for f in self.files if not (p := MODELS_DIR / f).exists()]


# vram_mib values were measured on an RTX 5080 Laptop with llama.cpp b13327 (Study/06).
# Two slots: one keeps the planner's long fixed prompt cached, the other takes pictures.
PLANNER_SLOT, VISION_SLOT = 0, 1
HOLO = ModelSpec(
    "holo",
    ("holo/Holo-3.1-4B.Q5_K_M.gguf", "holo/Holo-3.1-4B.mmproj-f16.gguf"),
    4600,
    ("-m", "{0}", "--mmproj", "{1}", "-c", "16384", "-np", "2", "--jinja", "-fa", "on", "--image-max-tokens", "1280"),
)
DECIDER = ModelSpec(
    "decider",
    ("decider/d1-2B-Q8_0.gguf", "decider/mmproj-d1-2B-F16.gguf"),
    3400,
    ("-m", "{0}", "--mmproj", "{1}", "-c", "8192", "-b", "4096", "-ub", "4096"),
)
# Most important first: this is the order in which memory is handed out.
ALL_MODELS = (HOLO, DECIDER)


def free_vram_mib() -> int:
    """Return free GPU memory in MiB, or 0 when there is no usable NVIDIA GPU."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        ).stdout
        return max(int(line) for line in out.split())
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        log.warning("cannot read GPU memory: %s", exc)
        return 0


def plan_models(free_mib: int) -> tuple[list[ModelSpec], list[ModelSpec]]:
    """Split the models into those that fit in ``free_mib`` and those that stay off."""
    fits: list[ModelSpec] = []
    off: list[ModelSpec] = []
    budget = free_mib - VRAM_MARGIN_MIB
    for spec in ALL_MODELS:
        if spec.vram_mib <= budget:
            fits.append(spec)
            budget -= spec.vram_mib
        else:
            off.append(spec)
    return fits, off


class _JobObject:
    """A Windows job that kills its member processes when this process ends, even after a crash."""

    _KILL_ON_JOB_CLOSE = 0x2000
    _EXTENDED_LIMIT_INFORMATION = 9

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wt.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wt.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wt.DWORD),
            ("SchedulingClass", wt.DWORD),
        ]

    def __init__(self) -> None:
        basic = self._BasicLimits

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("Basic", basic),
                ("IoInfo", ctypes.c_uint64 * 6),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._k32.CreateJobObjectW.restype = wt.HANDLE
        self._k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
        self._k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
        self._handle = self._k32.CreateJobObjectW(None, None)
        limits = ExtendedLimits()
        limits.Basic.LimitFlags = self._KILL_ON_JOB_CLOSE
        if not self._k32.SetInformationJobObject(
            self._handle, self._EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            raise EngineError(f"cannot configure job object (error {ctypes.get_last_error()})")

    def add(self, process: subprocess.Popen[bytes]) -> None:
        """Tie ``process`` to the lifetime of this one."""
        if not self._k32.AssignProcessToJobObject(self._handle, int(process._handle)):  # type: ignore[attr-defined]
            raise EngineError(f"cannot adopt model server (error {ctypes.get_last_error()})")


@dataclass
class RunningModel:
    """A started model server and the client that talks to it."""

    spec: ModelSpec
    process: subprocess.Popen[bytes]
    client: httpx.Client


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _require_own_listener(port: int, pid: int) -> None:
    """Make sure the program answering on ``port`` is the server we started and not one that took the port first.

    Raises:
        EngineError: if it is another program.
    """
    listening = {c.laddr.port for c in psutil.Process(pid).net_connections("tcp") if c.status == psutil.CONN_LISTEN}
    if port not in listening:
        raise EngineError("another program is answering in place of the model server")


@dataclass
class Engine:
    """Owns the model servers for one application run. Use as a context manager."""

    running: dict[str, RunningModel] = field(default_factory=dict)
    off: list[str] = field(default_factory=list)
    _job: _JobObject | None = None

    def adopt(self, process: subprocess.Popen[bytes]) -> None:
        """Tie another process the app started (the brain server) to this process's lifetime."""
        self._job = self._job or _JobObject()
        self._job.add(process)

    def start(self, wanted: tuple[ModelSpec, ...] = ALL_MODELS, *, free_mib: int | None = None) -> Engine:
        """Start every wanted model that fits in free GPU memory, in parallel.

        Args:
            wanted: Model specifications requested for this run.
            free_mib: Pre-measured free GPU memory in MiB to avoid running ``nvidia-smi`` twice at startup (CR54).

        Raises:
            EngineError: if Holo, without which nothing works, cannot run.
        """
        if not SERVER_EXE.exists():
            raise EngineError("the model engine is not installed; run setup.bat")
        free = free_vram_mib() if free_mib is None else free_mib
        fits, off = plan_models(free)
        chosen = [s for s in fits if s in wanted]
        self.off = [s.name for s in off if s in wanted]
        for spec in chosen:
            if missing := spec.missing_files():
                raise EngineError(f"model file missing: {missing[0].name}; run setup.bat")
        if HOLO in wanted and HOLO not in chosen:
            raise EngineError(
                f"only {free} MiB of GPU memory is free and the main model needs {HOLO.vram_mib + VRAM_MARGIN_MIB}; "
                "close another app that uses the GPU and try again"
            )
        self._job = self._job or _JobObject()
        with ThreadPoolExecutor(max_workers=len(ALL_MODELS)) as pool:
            futures = [pool.submit(self._start_one, spec) for spec in chosen]
        errors = [exc for f in futures if (exc := f.exception())]
        if errors:
            self.stop()
            raise EngineError(str(errors[0])) from errors[0]
        return self

    def _start_one(self, spec: ModelSpec) -> None:
        port, key = _free_port(), secrets.token_urlsafe(24)
        args = [a.format(*(str(MODELS_DIR / f) for f in spec.files)) for a in spec.args]
        DATA_DIR.mkdir(exist_ok=True)
        with (DATA_DIR / f"{spec.name}.log").open("wb") as sink:
            process = subprocess.Popen(
                [str(SERVER_EXE), "--host", "127.0.0.1", "--port", str(port), "-ngl", "99", "--no-webui", *args],
                stdout=sink,
                stderr=subprocess.STDOUT,
                # LLAMA_ARG_OFFLINE stops the server from ever looking for models online.
                env={**os.environ, "LLAMA_API_KEY": key, "LLAMA_ARG_OFFLINE": "1"},
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        assert self._job is not None  # noqa: S101 - set by start() before any worker runs
        self._job.add(process)
        client = local_client(f"http://127.0.0.1:{port}", key)
        self.running[spec.name] = RunningModel(spec, process, client)
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise EngineError(f"{spec.name} stopped while loading; see data/{spec.name}.log")
            try:
                if client.get("/health", timeout=1).status_code == httpx.codes.OK:
                    _require_own_listener(port, process.pid)
                    log.info("%s ready", spec.name)
                    return
            except httpx.TransportError:
                pass  # not listening yet
            time.sleep(0.1)
        raise EngineError(f"{spec.name} did not become ready within {START_TIMEOUT_S:.0f} s")

    def client(self, name: str) -> httpx.Client | None:
        """Return the client of a running model, or ``None`` when that model is off or has died."""
        model = self.running.get(name)
        return model.client if model and model.process.poll() is None else None

    def stop(self) -> None:
        """Stop every server started by this engine."""
        for model in self.running.values():
            model.client.close()
            if model.process.poll() is None:
                model.process.terminate()
        for model in self.running.values():
            try:
                model.process.wait(10)
            except subprocess.TimeoutExpired:
                model.process.kill()
        self.running.clear()

    def __enter__(self) -> Engine:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()
