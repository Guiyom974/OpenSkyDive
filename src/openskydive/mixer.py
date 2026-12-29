"""The volume of the loudspeakers, of single programs and of the microphone, read and set through Windows itself.

Every function that changes something returns what Windows says afterwards, not what was asked for. The device is looked
up anew each time, because people plug in headsets. Nothing here decides anything; :mod:`openskydive.machine` does.
"""

from __future__ import annotations

import ctypes
from collections.abc import Callable
from ctypes import POINTER, c_float, c_int, c_uint, c_void_p
from ctypes.wintypes import BOOL, DWORD
from dataclasses import dataclass
from typing import Any, Literal

import comtypes
import psutil
from comtypes import COMMETHOD, GUID, HRESULT, STDMETHOD, IUnknown

from openskydive.audio import AudioDevice, AudioDevices
from openskydive.com import apart

Side = Literal["speakers", "microphone"]

_ENUMERATOR = GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
_ALL_CONTEXTS = 0x17
_SIDES: dict[Side, int] = {"speakers": 0, "microphone": 1}


class MixerError(RuntimeError):
    """There is no such device, or Windows did not let it be changed; the message can be shown."""


class _Volume(IUnknown):
    """Windows' ``IAudioEndpointVolume``. Methods without arguments only keep their places."""

    _iid_ = GUID("{5CDF2C82-841E-4546-9722-0CF74078229A}")
    _methods_ = [
        STDMETHOD(HRESULT, "RegisterControlChangeNotify"),
        STDMETHOD(HRESULT, "UnregisterControlChangeNotify"),
        STDMETHOD(HRESULT, "GetChannelCount"),
        STDMETHOD(HRESULT, "SetMasterVolumeLevel"),
        COMMETHOD([], HRESULT, "SetMasterVolumeLevelScalar", (["in"], c_float, "level"), (["in"], c_void_p, "by")),
        STDMETHOD(HRESULT, "GetMasterVolumeLevel"),
        COMMETHOD([], HRESULT, "GetMasterVolumeLevelScalar", (["out"], POINTER(c_float), "level")),
        STDMETHOD(HRESULT, "SetChannelVolumeLevel"),
        STDMETHOD(HRESULT, "SetChannelVolumeLevelScalar"),
        STDMETHOD(HRESULT, "GetChannelVolumeLevel"),
        STDMETHOD(HRESULT, "GetChannelVolumeLevelScalar"),
        COMMETHOD([], HRESULT, "SetMute", (["in"], BOOL, "mute"), (["in"], c_void_p, "by")),
        COMMETHOD([], HRESULT, "GetMute", (["out"], POINTER(BOOL), "mute")),
    ]


class _SessionControl(IUnknown):
    """Windows' ``IAudioSessionControl2`` with the nine methods of ``IAudioSessionControl`` before its own."""

    _iid_ = GUID("{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}")
    _methods_ = [
        *(STDMETHOD(HRESULT, f"_Unused{number}") for number in range(9)),
        STDMETHOD(HRESULT, "GetSessionIdentifier"),
        STDMETHOD(HRESULT, "GetSessionInstanceIdentifier"),
        COMMETHOD([], HRESULT, "GetProcessId", (["out"], POINTER(DWORD), "pid")),
    ]


class _SimpleVolume(IUnknown):
    """Windows' ``ISimpleAudioVolume``: the volume of one program."""

    _iid_ = GUID("{87CE5498-68D6-44E5-9215-6DA47EF883D8}")
    _methods_ = [
        COMMETHOD([], HRESULT, "SetMasterVolume", (["in"], c_float, "level"), (["in"], c_void_p, "by")),
        COMMETHOD([], HRESULT, "GetMasterVolume", (["out"], POINTER(c_float), "level")),
        COMMETHOD([], HRESULT, "SetMute", (["in"], BOOL, "mute"), (["in"], c_void_p, "by")),
        COMMETHOD([], HRESULT, "GetMute", (["out"], POINTER(BOOL), "mute")),
    ]


class _Sessions(IUnknown):
    """Windows' ``IAudioSessionEnumerator``."""

    _iid_ = GUID("{E2F5BB11-0570-40CA-ACDD-3AA01277DEE8}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(c_int), "count")),
        COMMETHOD([], HRESULT, "GetSession", (["in"], c_int, "number"), (["out"], POINTER(POINTER(IUnknown)), "one")),
    ]


class _SessionManager(IUnknown):
    """Windows' ``IAudioSessionManager2``."""

    _iid_ = GUID("{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}")
    _methods_ = [
        STDMETHOD(HRESULT, "GetAudioSessionControl"),
        STDMETHOD(HRESULT, "GetSimpleAudioVolume"),
        COMMETHOD([], HRESULT, "GetSessionEnumerator", (["out"], POINTER(POINTER(_Sessions)), "sessions")),
    ]


@dataclass(frozen=True)
class Level:
    """How loud something is, from 0 to 100, and whether it is muted."""

    percent: int
    muted: bool


@dataclass(frozen=True)
class AppLevel:
    """The volume of one program in the volume mixer."""

    exe: str
    percent: int


def level(side: Side = "speakers") -> Level:
    """Return the volume of the loudspeakers or the microphone in use.

    Raises:
        MixerError: if there is no such device.
    """
    return _with_volume(side, _read)


def set_level(percent: int, side: Side = "speakers") -> Level:
    """Set the volume and return what it is now. A muted device stays muted.

    Raises:
        MixerError: if there is no such device.
    """

    def change(volume: Any) -> Level:
        volume.SetMasterVolumeLevelScalar(min(max(percent, 0), 100) / 100, None)
        return _read(volume)

    return _with_volume(side, change)


def set_muted(muted: bool, side: Side = "speakers") -> Level:
    """Mute or unmute, and return what it is now.

    Raises:
        MixerError: if there is no such device.
    """

    def change(volume: Any) -> Level:
        volume.SetMute(muted, None)
        return _read(volume)

    return _with_volume(side, change)


def apps() -> list[AppLevel]:
    """Return the programs that play sound now or did so lately, with their own volume.

    Raises:
        MixerError: if there is no loudspeaker.
    """
    return _with_sessions(lambda exe, volume: AppLevel(exe, round(volume.GetMasterVolume() * 100)))


def set_app_level(exe: str, percent: int) -> int | None:
    """Set the volume of the program ``exe`` and return what it is now; ``None`` if it plays nothing.

    Raises:
        MixerError: if there is no loudspeaker.
    """

    def change(name: str, volume: Any) -> int | None:
        if name != exe:
            return None
        volume.SetMasterVolume(min(max(percent, 0), 100) / 100, None)
        return round(volume.GetMasterVolume() * 100)

    changed = [now for now in _with_sessions(change) if now is not None]
    return changed[0] if changed else None


def _read(volume: Any) -> Level:
    return Level(round(volume.GetMasterVolumeLevelScalar() * 100), bool(volume.GetMute()))


def _activate(side: Side, interface: Any) -> Any:
    devices: Any = comtypes.CoCreateInstance(_ENUMERATOR, AudioDevices)
    device: Any = ctypes.POINTER(AudioDevice)()
    devices.GetDefaultAudioEndpoint(_SIDES[side], 0, ctypes.byref(device))
    found: Any = ctypes.POINTER(IUnknown)()
    device.Activate(ctypes.byref(interface._iid_), c_uint(_ALL_CONTEXTS), None, ctypes.byref(found))
    return found.QueryInterface(interface)


def _with_volume(side: Side, work: Callable[[Any], Level]) -> Level:
    try:
        return apart(lambda: work(_activate(side, _Volume)))
    except comtypes.COMError as exc:
        raise MixerError(f"Windows has no {side} in use") from exc


def _with_sessions[T](work: Callable[[str, Any], T]) -> list[T]:
    def each() -> list[T]:
        sessions = _activate("speakers", _SessionManager).GetSessionEnumerator()
        done = []
        for number in range(sessions.GetCount()):
            session = sessions.GetSession(number)
            pid = session.QueryInterface(_SessionControl).GetProcessId()
            try:
                # Process 0 stands for the sounds of Windows itself.
                exe = psutil.Process(pid).name().casefold() if pid else ""
            except psutil.Error:
                continue
            if exe:
                done.append(work(exe, session.QueryInterface(_SimpleVolume)))
        return done

    try:
        return apart(each)
    except comtypes.COMError as exc:
        raise MixerError("Windows has no loudspeakers in use") from exc
