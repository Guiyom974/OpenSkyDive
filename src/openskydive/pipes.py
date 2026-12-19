"""A local named pipe between ``openskydive mcp`` and the running app (CR11), for the current Windows user only.

The pipe is ``\\\\.\\pipe\\openskydive-<user SID>``. Its security descriptor holds one entry, full access for the
current user, and is protected from inherited entries, so programs of other users can neither connect nor create
instances of it. It refuses clients on other computers (``PIPE_REJECT_REMOTE_CLIENTS``), and both ends check the user
of the process on the other side: the server drops a client of another user, the client refuses a server of another
user (who could have taken the name first). No TCP port is opened, so a web page cannot reach it either.

Messages are lines of UTF-8 JSON, one per line, never longer than the reader's limit.

Entry points: :func:`pipe_name`, :class:`PipeServer` (the app), :func:`connect` (``openskydive mcp``, the doctor),
:class:`Connection` (both). Windows only; all waits use overlapped I/O so that a stop or a timeout ends them.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import re
import threading
import time
from collections.abc import Callable

log = logging.getLogger(__name__)

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_adv = ctypes.WinDLL("advapi32", use_last_error=True)

PIPE_PREFIX = "\\\\.\\pipe\\openskydive-"
# One request line from an agent: a goal or a typed text of at most a few thousand characters, with room to spare.
MAX_REQUEST = 256 * 1024
# One reply line to an agent: a whole window's text or one picture, base64-encoded.
MAX_REPLY = 16 * 1024 * 1024
_CHUNK = 64 * 1024
# How many connections may be open at once: a long task, its stop and a status call fit with room to spare.
MAX_CLIENTS = 8

PIPE_ACCESS_DUPLEX = 0x3
FILE_FLAG_OVERLAPPED = 0x40000000
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_TYPE_BYTE = PIPE_READMODE_BYTE = PIPE_WAIT = 0x0
PIPE_REJECT_REMOTE_CLIENTS = 0x8
PIPE_UNLIMITED_INSTANCES = 255
GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
OPEN_EXISTING = 3
# The server may learn who the client is, but never act as it.
SECURITY_SQOS_PRESENT, SECURITY_IDENTIFICATION = 0x00100000, 0x00010000
ERROR_FILE_NOT_FOUND, ERROR_ACCESS_DENIED, ERROR_BROKEN_PIPE, ERROR_SEM_TIMEOUT = 2, 5, 109, 121
ERROR_PIPE_BUSY, ERROR_NO_DATA, ERROR_PIPE_NOT_CONNECTED, ERROR_PIPE_CONNECTED = 231, 232, 233, 535
ERROR_OPERATION_ABORTED, ERROR_IO_PENDING = 995, 997
WAIT_OBJECT_0, WAIT_TIMEOUT, INFINITE = 0x0, 0x102, 0xFFFFFFFF
TOKEN_QUERY, TOKEN_USER_CLASS = 0x8, 1
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SDDL_REVISION_1 = 1
DACL_SECURITY_INFORMATION, SE_KERNEL_OBJECT = 0x4, 6
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_CLOSED = frozenset({ERROR_BROKEN_PIPE, ERROR_NO_DATA, ERROR_PIPE_NOT_CONNECTED})
_ACE = re.compile(r"\((?P<kind>[A-Z]+);[^;]*;[^;]*;[^;]*;[^;]*;(?P<sid>[^);]+)\)")


class OVERLAPPED(ctypes.Structure):
    """State of one overlapped read, write or connect."""

    _fields_ = [
        ("Internal", ctypes.c_size_t),
        ("InternalHigh", ctypes.c_size_t),
        ("Offset", wt.DWORD),
        ("OffsetHigh", wt.DWORD),
        ("hEvent", wt.HANDLE),
    ]


class SECURITY_ATTRIBUTES(ctypes.Structure):
    """Who may open the pipe: a pointer to its security descriptor."""

    _fields_ = [("nLength", wt.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p), ("bInheritHandle", wt.BOOL)]


class SID_AND_ATTRIBUTES(ctypes.Structure):
    """The user part of a token (``TOKEN_USER``)."""

    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wt.DWORD)]


def _declare(function: object, result: object, *arguments: object) -> None:
    function.restype = result  # type: ignore[attr-defined]  # ctypes function pointers take these at run time
    function.argtypes = list(arguments)  # type: ignore[attr-defined]  # same as above


_OV = ctypes.POINTER(OVERLAPPED)
_DW = ctypes.POINTER(wt.DWORD)
_declare(
    _k32.CreateNamedPipeW, wt.HANDLE, wt.LPCWSTR, *[wt.DWORD] * 6, ctypes.POINTER(SECURITY_ATTRIBUTES)
)  # fmt: skip
_declare(_k32.ConnectNamedPipe, wt.BOOL, wt.HANDLE, _OV)
_declare(_k32.DisconnectNamedPipe, wt.BOOL, wt.HANDLE)
_declare(_k32.CreateFileW, wt.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE)
_declare(_k32.WaitNamedPipeW, wt.BOOL, wt.LPCWSTR, wt.DWORD)
_declare(_k32.ReadFile, wt.BOOL, wt.HANDLE, ctypes.c_void_p, wt.DWORD, _DW, _OV)
_declare(_k32.WriteFile, wt.BOOL, wt.HANDLE, ctypes.c_void_p, wt.DWORD, _DW, _OV)
_declare(_k32.GetOverlappedResult, wt.BOOL, wt.HANDLE, _OV, _DW, wt.BOOL)
_declare(_k32.CancelIoEx, wt.BOOL, wt.HANDLE, _OV)
_declare(_k32.CreateEventW, wt.HANDLE, ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR)
_declare(_k32.SetEvent, wt.BOOL, wt.HANDLE)
_declare(_k32.WaitForMultipleObjects, wt.DWORD, wt.DWORD, ctypes.POINTER(wt.HANDLE), wt.BOOL, wt.DWORD)
_declare(_k32.CloseHandle, wt.BOOL, wt.HANDLE)
_declare(_k32.GetNamedPipeClientProcessId, wt.BOOL, wt.HANDLE, ctypes.POINTER(wt.ULONG))
_declare(_k32.GetNamedPipeServerProcessId, wt.BOOL, wt.HANDLE, ctypes.POINTER(wt.ULONG))
_declare(_k32.OpenProcess, wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_declare(_k32.GetCurrentProcess, wt.HANDLE)
_declare(_k32.LocalFree, ctypes.c_void_p, ctypes.c_void_p)
_declare(_adv.OpenProcessToken, wt.BOOL, wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE))
_declare(_adv.GetTokenInformation, wt.BOOL, wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, _DW)
_declare(_adv.ConvertSidToStringSidW, wt.BOOL, ctypes.c_void_p, ctypes.POINTER(wt.LPWSTR))
_declare(
    _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW,
    wt.BOOL, wt.LPCWSTR, wt.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.ULONG),
)  # fmt: skip
_declare(
    _adv.ConvertSecurityDescriptorToStringSecurityDescriptorW,
    wt.BOOL, ctypes.c_void_p, wt.DWORD, wt.DWORD, ctypes.POINTER(wt.LPWSTR), ctypes.POINTER(wt.ULONG),
)  # fmt: skip
_declare(
    _adv.GetSecurityInfo,
    wt.DWORD, wt.HANDLE, ctypes.c_int, wt.DWORD, *[ctypes.POINTER(ctypes.c_void_p)] * 5,
)  # fmt: skip


class PipeError(OSError):
    """The pipe could not be used; the message says why in plain words."""


class NotRunningError(PipeError):
    """Nothing listens on the pipe, so the app is not running."""


class RefusedError(PipeError):
    """The other end of the pipe belongs to another user, so it is not ours."""


class ClosedError(PipeError):
    """The other end closed the pipe."""


class PipeTimeoutError(PipeError):
    """The other end did not answer in time."""


def _failure(error: int, doing: str) -> PipeError:
    """Turn a Windows error number into the matching :class:`PipeError`."""
    if error in _CLOSED:
        return ClosedError(f"the other side closed the pipe while {doing}")
    return PipeError(f"Windows error {error} while {doing}")


def _token_sid(process: int) -> str | None:
    """Return the user SID of a process handle as text, or ``None`` if it cannot be read."""
    token = wt.HANDLE()
    if not _adv.OpenProcessToken(process, TOKEN_QUERY, ctypes.byref(token)):
        return None
    try:
        size = wt.DWORD()
        _adv.GetTokenInformation(token, TOKEN_USER_CLASS, None, 0, ctypes.byref(size))
        if not size.value:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        if not _adv.GetTokenInformation(token, TOKEN_USER_CLASS, buffer, size, ctypes.byref(size)):
            return None
        user = SID_AND_ATTRIBUTES.from_buffer(buffer)
        text = wt.LPWSTR()
        if not _adv.ConvertSidToStringSidW(user.Sid, ctypes.byref(text)):
            return None
        try:
            return text.value
        finally:
            _k32.LocalFree(ctypes.cast(text, ctypes.c_void_p))
    finally:
        _k32.CloseHandle(token)


def current_user_sid() -> str:
    """Return the SID of the user this process runs as, such as ``S-1-5-21-...``.

    Raises:
        PipeError: if Windows does not tell it.
    """
    sid = _token_sid(_k32.GetCurrentProcess())
    if not sid:
        raise PipeError("Windows did not tell which user runs OpenSkyDive")
    return sid


def sid_of_process(pid: int) -> str | None:
    """Return the user SID of process ``pid``, or ``None`` if it cannot be read (such as another user's process)."""
    process = _k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not process:
        return None
    try:
        return _token_sid(process)
    finally:
        _k32.CloseHandle(process)


def pipe_name(sid: str | None = None) -> str:
    """Return the pipe's name for the user ``sid``, by default the current one."""
    return PIPE_PREFIX + (sid or current_user_sid())


def owner_only(sid: str) -> str:
    """Return the security descriptor, in SDDL, that lets only ``sid`` use the pipe.

    ``P`` protects the list from inherited entries; the one entry grants generic all access to that user.
    """
    if not re.fullmatch(r"S-1-[0-9-]+", sid):
        raise PipeError("that is not a user SID")
    return f"D:P(A;;GA;;;{sid})"


def granted_users(sddl: str) -> list[str]:
    """Return the SIDs that an SDDL access list allows, in order; denying entries are left out."""
    return [found["sid"] for found in _ACE.finditer(sddl) if found["kind"] == "A"]


def access_list(handle: int) -> str:
    """Return the access list (DACL) of a pipe handle in SDDL, to check who may use it.

    Raises:
        PipeError: if it cannot be read.
    """
    descriptor = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    error = _adv.GetSecurityInfo(
        handle, SE_KERNEL_OBJECT, DACL_SECURITY_INFORMATION, None, None, ctypes.byref(dacl), None,
        ctypes.byref(descriptor),
    )  # fmt: skip
    if error:
        raise PipeError(f"Windows error {error} while reading who may use the pipe")
    try:
        text = wt.LPWSTR()
        if not _adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, SDDL_REVISION_1, DACL_SECURITY_INFORMATION, ctypes.byref(text), None
        ):
            raise _failure(ctypes.get_last_error(), "describing who may use the pipe")
        try:
            return str(text.value)
        finally:
            _k32.LocalFree(ctypes.cast(text, ctypes.c_void_p))
    finally:
        _k32.LocalFree(descriptor)


class Connection:
    """One open end of the pipe: lines in, lines out."""

    def __init__(self, handle: int, stop_event: int = 0, peer_pid: int = 0) -> None:
        """Wrap ``handle``; ``stop_event`` (a Windows event) ends every wait when set."""
        self._handle = handle
        self._stop_event = stop_event
        self.peer_pid = peer_pid
        self._buffer = b""
        self._lock = threading.Lock()
        self._closed = False

    @property
    def handle(self) -> int:
        """The Windows handle of this end."""
        return self._handle

    def _io(self, start: Callable[[OVERLAPPED], bool], doing: str, timeout_s: float | None) -> int:
        """Run one overlapped call, wait for it, a stop or the timeout, and return how many bytes it moved."""
        event = _k32.CreateEventW(None, True, False, None)
        if not event:
            raise _failure(ctypes.get_last_error(), doing)
        overlapped = OVERLAPPED()
        overlapped.hEvent = event
        moved = wt.DWORD()
        try:
            if not start(overlapped):
                error = ctypes.get_last_error()
                if error != ERROR_IO_PENDING:
                    raise _failure(error, doing)
                waits = [event, self._stop_event] if self._stop_event else [event]
                handles = (wt.HANDLE * len(waits))(*waits)
                limit = INFINITE if timeout_s is None else max(0, round(timeout_s * 1000))
                woke = _k32.WaitForMultipleObjects(len(waits), handles, False, limit)
                if woke != WAIT_OBJECT_0:
                    # The call must be finished before its OVERLAPPED goes away, cancelled or not.
                    _k32.CancelIoEx(self._handle, ctypes.byref(overlapped))
                    _k32.GetOverlappedResult(self._handle, ctypes.byref(overlapped), ctypes.byref(moved), True)
                    if woke == WAIT_TIMEOUT:
                        raise PipeTimeoutError(f"no answer in time while {doing}")
                    raise ClosedError(f"stopped while {doing}")
            if not _k32.GetOverlappedResult(self._handle, ctypes.byref(overlapped), ctypes.byref(moved), True):
                raise _failure(ctypes.get_last_error(), doing)
            return int(moved.value)
        finally:
            _k32.CloseHandle(event)

    def read_line(self, limit: int = MAX_REQUEST, timeout_s: float | None = None) -> bytes | None:
        """Return the next line without its line break, or ``None`` when the other side closed the pipe.

        Raises:
            PipeError: if the line is longer than ``limit`` bytes, ends half-way, or does not come in time.
        """
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        while b"\n" not in self._buffer:
            if len(self._buffer) > limit:
                raise PipeError("the message is too long")
            buffer = ctypes.create_string_buffer(_CHUNK)
            left = None if deadline is None else max(0.0, deadline - time.monotonic())

            def read(ov: OVERLAPPED, into: ctypes.Array[ctypes.c_char] = buffer) -> bool:
                return bool(_k32.ReadFile(self._handle, into, _CHUNK, None, ctypes.byref(ov)))

            try:
                count = self._io(read, "reading", left)
            except ClosedError:
                if self._buffer:
                    raise PipeError("the message ended half-way") from None
                return None
            self._buffer += buffer.raw[:count]
        line, _, self._buffer = self._buffer.partition(b"\n")
        if len(line) > limit:
            raise PipeError("the message is too long")
        return line

    def write_line(self, data: bytes, timeout_s: float | None = 30.0) -> None:
        """Send ``data`` and a line break; ``data`` itself holds none.

        Raises:
            PipeError: if the other side is gone or does not read in time.
        """
        if b"\n" in data:
            raise PipeError("a message must be one line")
        payload = data + b"\n"
        with self._lock:
            sent = 0
            while sent < len(payload):
                chunk = ctypes.create_string_buffer(payload[sent:], len(payload) - sent)
                size = len(payload) - sent

                def write(ov: OVERLAPPED, out: ctypes.Array[ctypes.c_char] = chunk, count: int = size) -> bool:
                    return bool(_k32.WriteFile(self._handle, out, count, None, ctypes.byref(ov)))

                sent += self._io(
                    write,
                    "writing",
                    timeout_s,
                )

    def close(self) -> None:
        """Close this end; closing twice is harmless."""
        if self._closed:
            return
        self._closed = True
        _k32.CloseHandle(self._handle)


def _new_event() -> int:
    """Return a new manual-reset Windows event, not set."""
    event = _k32.CreateEventW(None, True, False, None)
    if not event:
        raise _failure(ctypes.get_last_error(), "preparing the pipe")
    return int(event)


class PipeServer:
    """Listens on the pipe and hands each client, once checked, to ``on_client`` in a thread of its own."""

    def __init__(
        self,
        on_client: Callable[[Connection], None],
        name: str | None = None,
        max_clients: int = MAX_CLIENTS,
        user_sid: str | None = None,
    ) -> None:
        """Prepare the server; nothing listens until :meth:`start`.

        Args:
            on_client: Called with each accepted connection, in its own thread; it must close it.
            name: The pipe's name; by default that of the current user.
            max_clients: How many connections may be open at once; more are closed at once.
            user_sid: The only user whose programs may connect; by default the current one.
        """
        self._sid = user_sid or current_user_sid()
        self.name = name or pipe_name(self._sid)
        self._on_client = on_client
        self._max_clients = max_clients
        self._stop = threading.Event()
        self._stop_event = 0
        self._descriptor = ctypes.c_void_p()
        self._attributes = SECURITY_ATTRIBUTES()
        self._waiting = 0
        self._thread: threading.Thread | None = None
        self._clients: set[threading.Thread] = set()
        self._clients_lock = threading.Lock()

    def start(self) -> None:
        """Create the first instance of the pipe and start listening.

        Raises:
            PipeError: if the name is taken already, by a second OpenSkyDive or by another program.
        """
        if not _adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            owner_only(self._sid), SDDL_REVISION_1, ctypes.byref(self._descriptor), None
        ):
            raise _failure(ctypes.get_last_error(), "describing who may use the pipe")
        self._attributes = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), self._descriptor, False)
        self._stop_event = _new_event()
        # Only the very first instance may be created with this flag: if the name is taken, someone else holds it.
        self._waiting = self._instance(first=True)
        self._thread = threading.Thread(target=self._serve, name="agent-pipe", daemon=True)
        self._thread.start()

    def _instance(self, *, first: bool) -> int:
        """Create one instance of the pipe for the next client."""
        flags = PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED | (FILE_FLAG_FIRST_PIPE_INSTANCE if first else 0)
        mode = PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS
        handle = _k32.CreateNamedPipeW(
            self.name, flags, mode, PIPE_UNLIMITED_INSTANCES, _CHUNK, _CHUNK, 0, ctypes.byref(self._attributes)
        )
        if handle in (None, 0, _INVALID_HANDLE):
            error = ctypes.get_last_error()
            if error == ERROR_ACCESS_DENIED:
                raise PipeError("another program already holds the name of OpenSkyDive's pipe")
            raise _failure(error, "creating the pipe")
        return int(handle)

    def _serve(self) -> None:
        """Accept clients one after another until :meth:`stop`."""
        while not self._stop.is_set():
            handle = self._waiting
            self._waiting = 0
            try:
                if not handle:
                    handle = self._instance(first=False)
                listening = Connection(handle, self._stop_event)
                listening_ok = self._accept(listening)
            except PipeError as exc:
                if handle:
                    _k32.CloseHandle(handle)
                if self._stop.is_set():
                    return
                log.warning("agent pipe: %s", exc)
                self._stop.wait(0.5)
                continue
            if not listening_ok:
                continue
            self._hand_over(listening)

    def _accept(self, listening: Connection) -> bool:
        """Wait for a client on ``listening`` and check it; return whether it may stay."""
        handle = listening.handle

        def connect(overlapped: OVERLAPPED) -> bool:
            if _k32.ConnectNamedPipe(handle, ctypes.byref(overlapped)):
                return True
            # A client that connected between creating and waiting counts as connected.
            if ctypes.get_last_error() == ERROR_PIPE_CONNECTED:
                _k32.SetEvent(overlapped.hEvent)
                return True
            return False

        listening._io(connect, "waiting for a client", None)
        pid = wt.ULONG()
        _k32.GetNamedPipeClientProcessId(handle, ctypes.byref(pid))
        listening.peer_pid = int(pid.value)
        if sid_of_process(listening.peer_pid) != self._sid:
            # The access list should make this impossible; a client of another user is dropped all the same.
            log.warning("agent pipe: a client of another user was refused")
            _k32.DisconnectNamedPipe(handle)
            listening.close()
            return False
        return True

    def _hand_over(self, connection: Connection) -> None:
        """Run ``on_client`` for ``connection`` in a thread, unless too many are open already."""
        with self._clients_lock:
            self._clients = {t for t in self._clients if t.is_alive()}
            if len(self._clients) >= self._max_clients:
                log.warning("agent pipe: too many connections; one was closed")
                connection.close()
                return
            thread = threading.Thread(target=self._run_client, args=(connection,), name="agent-call", daemon=True)
            self._clients.add(thread)
        thread.start()

    def _run_client(self, connection: Connection) -> None:
        try:
            self._on_client(connection)
        except PipeError as exc:
            log.info("agent pipe: %s", exc)
        finally:
            connection.close()

    def stop(self, wait_s: float = 2.0) -> None:
        """Stop listening and end every wait on the pipe; connections still open are closed by their threads."""
        self._stop.set()
        if self._stop_event:
            _k32.SetEvent(self._stop_event)
        if self._thread is not None:
            self._thread.join(wait_s)
        if self._waiting:
            _k32.CloseHandle(self._waiting)
            self._waiting = 0
        with self._clients_lock:
            clients = list(self._clients)
        for thread in clients:
            thread.join(wait_s)
        if self._descriptor:
            _k32.LocalFree(self._descriptor)
            self._descriptor = ctypes.c_void_p()
        listening = self._thread is not None and self._thread.is_alive()
        if self._stop_event and not listening and not any(thread.is_alive() for thread in clients):
            # Nothing can wait on it any more; otherwise it stays open, since a busy thread must still see it set.
            _k32.CloseHandle(self._stop_event)
            self._stop_event = 0


def connect(name: str | None = None, timeout_s: float = 2.0, user_sid: str | None = None) -> Connection:
    """Open the app's pipe and check that the app on the other side runs as the same user.

    Raises:
        NotRunningError: if nothing listens, so the app is not running.
        RefusedError: if the pipe belongs to a program of another user.
        PipeError: if the pipe stays busy for ``timeout_s`` or cannot be opened.
    """
    sid = user_sid or current_user_sid()
    name = name or pipe_name(sid)
    deadline = time.monotonic() + timeout_s
    while True:
        handle = _k32.CreateFileW(
            name, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING,
            FILE_FLAG_OVERLAPPED | SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION, None,
        )  # fmt: skip
        if handle not in (None, 0, _INVALID_HANDLE):
            break
        error = ctypes.get_last_error()
        if error == ERROR_FILE_NOT_FOUND:
            raise NotRunningError("OpenSkyDive is not running")
        if error == ERROR_ACCESS_DENIED:
            raise RefusedError("the pipe belongs to another user")
        left = deadline - time.monotonic()
        if error != ERROR_PIPE_BUSY or left <= 0:
            raise PipeError("OpenSkyDive's pipe is busy" if error == ERROR_PIPE_BUSY else f"Windows error {error}")
        _k32.WaitNamedPipeW(name, max(1, round(min(left, 0.5) * 1000)))
    connection = Connection(int(handle))
    pid = wt.ULONG()
    if not _k32.GetNamedPipeServerProcessId(connection.handle, ctypes.byref(pid)):
        connection.close()
        raise _failure(ctypes.get_last_error(), "asking who serves the pipe")
    connection.peer_pid = int(pid.value)
    if sid_of_process(connection.peer_pid) != sid:
        connection.close()
        raise RefusedError("a program of another user holds OpenSkyDive's pipe name")
    return connection
