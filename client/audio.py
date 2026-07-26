"""Microphone capture for push-to-talk.

Records while the hotkey is held (start() on press, stop() on release) and
returns the audio as WAV bytes ready to upload to the server's /api/transcribe.

Uses sounddevice's RawInputStream, which hands us raw 16-bit samples as bytes
— no numpy needed. 16 kHz mono is what speech models like Whisper expect.

While recording it also keeps a short history of loudness levels (levels()),
which the popup draws as a live waveform so the user can see it is listening.

Windows note: Settings -> Privacy & security -> Microphone must allow
desktop apps to access the microphone.
"""

import array
import io
import logging
import math
import threading
import wave
from collections import deque

log = logging.getLogger(__name__)

SAMPLE_RATE = 16_000
CHANNELS = 1
SAMPLE_WIDTH = 2  # bytes per sample (16-bit)
LEVEL_HISTORY = 64  # how many recent loudness readings the waveform shows


def rms_level(chunk: bytes) -> float:
    """Loudness of a 16-bit PCM chunk as 0.0–1.0.

    RMS (root mean square) is the standard "average loudness" measure: square
    every sample, average, take the square root. Divided by 32768 (the maximum
    magnitude of a signed 16-bit sample) it becomes a 0–1 fraction.
    Uses the stdlib `array` module — no numpy, and audioop is gone in 3.13.
    """
    if not chunk:
        return 0.0
    samples = array.array("h")               # "h" = signed 16-bit
    samples.frombytes(chunk[:len(chunk) - (len(chunk) % 2)])
    if not samples:
        return 0.0
    total = 0
    for s in samples:
        total += s * s
    return min(1.0, math.sqrt(total / len(samples)) / 32768.0)


class AudioRecorder:
    def __init__(self):
        self._stream = None
        self._chunks: list[bytes] = []
        self._lock = threading.Lock()
        # deque is thread-safe for append/iteration: the audio thread writes,
        # the UI thread reads, no extra locking needed.
        self._levels: deque[float] = deque(maxlen=LEVEL_HISTORY)

    @property
    def recording(self) -> bool:
        return self._stream is not None

    def levels(self) -> list[float]:
        """Recent loudness readings (oldest first), 0.0–1.0 — for the waveform."""
        return list(self._levels)

    def start(self) -> None:
        """Open the microphone and start collecting. No-op if already recording."""
        with self._lock:
            if self._stream is not None:
                return
            import sounddevice  # imported lazily: clear error only when used
            self._chunks = []
            self._levels.clear()

            def callback(indata, frames, time_info, status):
                if status:
                    log.warning("audio status: %s", status)
                data = bytes(indata)
                self._chunks.append(data)
                self._levels.append(rms_level(data))

            self._stream = sounddevice.RawInputStream(
                samplerate=SAMPLE_RATE, channels=CHANNELS, dtype="int16",
                blocksize=1024,          # ~64 ms per chunk: smooth level updates
                callback=callback,
            )
            self._stream.start()
            log.info("recording started")

    def stop(self) -> bytes | None:
        """Stop and return WAV bytes, or None if the clip is too short to be
        speech (an accidental tap of the hotkey)."""
        with self._lock:
            if self._stream is None:
                return None
            self._stream.stop()
            self._stream.close()
            self._stream = None
            raw = b"".join(self._chunks)
            self._chunks = []
            self._levels.clear()

        seconds = len(raw) / (SAMPLE_RATE * SAMPLE_WIDTH * CHANNELS)
        log.info("recording stopped: %.2f s", seconds)
        if seconds < 0.4:
            return None

        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as w:
            w.setnchannels(CHANNELS)
            w.setsampwidth(SAMPLE_WIDTH)
            w.setframerate(SAMPLE_RATE)
            w.writeframes(raw)
        return buffer.getvalue()
