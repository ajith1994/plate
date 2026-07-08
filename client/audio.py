"""Microphone capture for push-to-talk.

Records while the hotkey is held (start() on press, stop() on release) and
returns the audio as WAV bytes ready to upload to the server's /api/transcribe.

Uses sounddevice's RawInputStream, which hands us raw 16-bit samples as bytes
— no numpy needed. 16 kHz mono is what speech models like Whisper expect.

Windows note: Settings -> Privacy & security -> Microphone must allow
desktop apps to access the microphone.
"""

import io
import logging
import threading
import wave

log = logging.getLogger(__name__)

SAMPLE_RATE = 16_000
CHANNELS = 1
SAMPLE_WIDTH = 2  # bytes per sample (16-bit)


class AudioRecorder:
    def __init__(self):
        self._stream = None
        self._chunks: list[bytes] = []
        self._lock = threading.Lock()

    @property
    def recording(self) -> bool:
        return self._stream is not None

    def start(self) -> None:
        """Open the microphone and start collecting. No-op if already recording."""
        with self._lock:
            if self._stream is not None:
                return
            import sounddevice  # imported lazily: clear error only when used
            self._chunks = []

            def callback(indata, frames, time_info, status):
                if status:
                    log.warning("audio status: %s", status)
                self._chunks.append(bytes(indata))

            self._stream = sounddevice.RawInputStream(
                samplerate=SAMPLE_RATE, channels=CHANNELS, dtype="int16",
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
