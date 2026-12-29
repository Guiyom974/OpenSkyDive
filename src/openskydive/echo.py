"""Takes OpenSkyDive's own voice out of what the microphone heard, so that only somebody else's voice is left.

Entry point: :func:`remove_echo`. What was played is known exactly; what is not known is how late and how changed it
reaches the microphone. Both are worked out afresh for every piece of about two and a half seconds: the delay from where
the two sounds fit best, the room as the short filter per frequency that explains the microphone sound best. A small
loudspeaker at full volume also distorts, and a bare room echoes for longer than the filter reaches; what usually stays
behind for these reasons is weakened in a second step. Nothing is kept between pieces, so another room, loudspeaker or
volume needs no time to get used to.

Assumptions: both sounds are 16 kHz mono, and the delay stays the same within one piece. Where that does not hold, less
is taken out; the caller must therefore still compare the words it hears with its own.
"""

from __future__ import annotations

import numpy as np
import numpy.typing as npt

from openskydive.audio import Samples

_Spectrum = npt.NDArray[np.complex64]
_Power = npt.NDArray[np.float32]

FRAME = 1024
HOP = 256
# The filter looks this many hops back (0.29 s), which covers the echo of a living room, and one ahead, since the delay
# is only found to within a few samples.
TAPS = 18
AHEAD = 1
# The second step: what the own voice usually leaves behind is read from the quieter share of all moments, when nobody
# else speaks, and this many times as much is taken away. A little is always kept, because holes are hard to understand.
QUIET_SHARE = 0.3
TAKE = 2.0
KEEP = 0.05
# Power that is left of an echo one hop later; this is 60 dB in about 0.6 s, a room with bare walls.
FADE = 0.7
_WINDOW = np.sqrt(np.hanning(FRAME + 1)[:-1]).astype(np.float32)
# A periodic Hann window at a quarter hop adds up to this.
_SUM = 2.0


def _spectrum(sound: Samples) -> _Spectrum:
    """Return the spectra of overlapping frames, one row per frequency."""
    frames = np.lib.stride_tricks.sliding_window_view(sound, FRAME)[::HOP] * _WINDOW
    return np.fft.rfft(frames, axis=1).astype(np.complex64).T


def _sound(spectrum: _Spectrum, length: int) -> Samples:
    """Turn spectra back into ``length`` samples."""
    frames = np.fft.irfft(spectrum.T, FRAME, axis=1).astype(np.float32) * _WINDOW
    out = np.zeros(length, np.float32)
    for number, frame in enumerate(frames):
        out[number * HOP : number * HOP + FRAME] += frame
    return out / _SUM


def find_delay(heard: Samples, played: Samples) -> int:
    """Return at which sample of ``played`` the sound begins that ``heard`` holds, by where the two fit best.

    Loudness per frequency is levelled out first, because a room makes some frequencies much louder than others.
    """
    size = 1 << (len(heard) + len(played)).bit_length()
    cross = np.fft.rfft(played, size) * np.conj(np.fft.rfft(heard, size))
    fit = np.fft.irfft(cross / (np.abs(cross) + 1e-9 + 1e-3 * np.abs(cross).max()), size)
    return int(np.argmax(np.abs(fit[: max(1, len(played) - len(heard) + 1)])))


def _power(spectrum: _Spectrum) -> _Power:
    return np.square(spectrum.real) + np.square(spectrum.imag)


def _smooth(power: _Power) -> _Power:
    """Return the mean over five frequencies and five moments, since single values jump about."""
    for axis in (0, 1):
        padded = np.pad(power, [(3, 2) if a == axis else (0, 0) for a in (0, 1)])
        total = np.cumsum(padded, axis=axis, dtype=np.float64)
        size = power.shape[axis]
        upper = total.take(range(5, size + 5), axis=axis)
        power = ((upper - total.take(range(size), axis=axis)) / 5).astype(np.float32)
    return power


def _weaken_leftovers(rest: _Spectrum, own: _Spectrum) -> _Spectrum:
    """Return ``rest`` without what the own voice usually leaves in it; ``own`` is the part that was taken out."""
    fading = _power(own)
    for at in range(1, fading.shape[1]):
        np.maximum(fading[:, at], FADE * fading[:, at - 1], out=fading[:, at])
    source, left = _smooth(fading), _smooth(_power(rest))
    # Moments in which the own voice was silent say nothing about what it leaves behind; they sort to the end.
    loud = source > 1e-3 * source.max(axis=1, keepdims=True)
    share = np.sort(np.where(loud, left / np.maximum(source, 1e-12), np.inf), axis=1)
    count = loud.sum(axis=1)
    usual = np.where(count > 0, share[np.arange(len(share)), (QUIET_SHARE * count).astype(int)], 0.0)
    keep = 1 - TAKE * usual[:, None] * source / np.maximum(left, 1e-12)
    return (rest * np.sqrt(np.clip(keep, KEEP, 1))).astype(np.complex64)


def remove_echo(heard: Samples, played: Samples) -> Samples:
    """Return ``heard`` without the part that comes from ``played``.

    Args:
        heard: What the microphone heard.
        played: What was played, up to the same moment. It has to reach further back than ``heard``, by at least the
            delay of the loudspeaker; what is shorter leaves nothing to compare and returns ``heard`` as it is.
    """
    length = (len(heard) - FRAME) // HOP * HOP + FRAME
    if length < FRAME + (2 * TAPS) * HOP or len(played) < length or not np.any(played):
        return heard
    heard = heard[-length:]
    start = find_delay(heard, played)
    # The filter needs what was played before the piece begins as well.
    before = (TAPS - 1 - AHEAD) * HOP
    padded = np.concatenate([np.zeros(before, np.float32), played, np.zeros(AHEAD * HOP, np.float32)])
    source = _spectrum(padded[start : start + before + length + AHEAD * HOP])
    target = _spectrum(heard)
    # One row of recent spectra per frequency and frame, newest first.
    recent = np.lib.stride_tricks.sliding_window_view(source, TAPS, axis=1)[:, : target.shape[1], ::-1]
    turned = np.conj(recent.transpose(0, 2, 1))
    square = turned @ recent
    power = np.einsum("fii->f", square).real / TAPS
    square[:, np.arange(TAPS), np.arange(TAPS)] += (1e-3 * power + 1e-6 * power.max() + 1e-9)[:, None]
    room = np.linalg.solve(square, turned @ target[:, :, None])
    own: _Spectrum = np.asarray((recent @ room)[:, :, 0], np.complex64)
    return _sound(_weaken_leftovers(target - own, own), length)
