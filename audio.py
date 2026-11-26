"""Audio helpers. Vobiz carries 8 kHz mu-law both ways, and Soniox hears and speaks it directly,
so no audio is ever converted. The bridge only measures loudness and re-slices frames."""

from __future__ import annotations

from array import array
from collections import deque


def _ulaw_decode(b: int) -> int:
    b = ~b & 0xFF
    sign, exponent, mantissa = b & 0x80, (b >> 4) & 0x07, b & 0x0F
    sample = (((mantissa << 3) + 0x84) << exponent) - 0x84
    return -sample if sign else sample


ULAW_TO_PCM = array("h", [_ulaw_decode(i) for i in range(256)])


def loudness(ulaw: bytes) -> int:
    """Mean absolute amplitude of a frame: a cheap speech/silence signal."""
    if not ulaw:
        return 0
    return sum(abs(ULAW_TO_PCM[b]) for b in ulaw) // len(ulaw)


class SpeechDetector:
    """Is the caller talking right now? Energy above an adaptive noise floor, sustained.

    A frame counts as speech when its loudness is well above the line's recent noise floor (the
    20th percentile of the last 5 s). The caller is talking when `needed` of the last `window`
    frames are speech: about 300 ms out of 400 ms by default, which a cough or a tap rarely is.
    """

    def __init__(self, needed: int = 15, window: int = 20, min_level: int = 250,
                 ratio: float = 4.0) -> None:
        self.needed, self.min_level, self.ratio = needed, min_level, ratio
        self.history: deque[int] = deque(maxlen=250)
        self.recent: deque[bool] = deque(maxlen=window)
        self.floor = 0
        self.frames = 0
        self.peak = 0  # for the end-of-call log

    @property
    def threshold(self) -> int:
        return max(self.min_level, int(self.ratio * self.floor))

    def feed(self, level: int) -> bool:
        self.history.append(level)
        self.frames += 1
        if self.frames < 25 or self.frames % 25 == 0:  # re-estimate the floor twice a second
            self.floor = sorted(self.history)[len(self.history) // 5]
        speech = level > self.threshold
        self.recent.append(speech)
        self.peak = max(self.peak, level)
        return speech

    @property
    def talking(self) -> bool:
        return sum(self.recent) >= self.needed

    def reset(self) -> None:
        self.recent.clear()


class Reslicer:
    """Soniox sends audio in chunks of any size; Vobiz plays 20 ms frames, which keeps
    clearAudio responsive."""

    FRAME = 160  # 20 ms of 8 kHz mu-law

    def __init__(self) -> None:
        self.buf = bytearray()

    def feed(self, chunk: bytes) -> list[bytes]:
        self.buf += chunk
        n = self.FRAME
        frames = [bytes(self.buf[i:i + n]) for i in range(0, len(self.buf) - n + 1, n)]
        del self.buf[: len(frames) * n]
        return frames

    def flush(self) -> bytes | None:
        if not self.buf:
            return None
        frame = bytes(self.buf) + b"\xff" * (self.FRAME - len(self.buf))
        self.buf.clear()
        return frame
