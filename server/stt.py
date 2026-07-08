"""Speech-to-text: a thin wrapper around faster-whisper (local Whisper).

Runs on the SERVER so the GPU/CPU doing the work lives in one place and
clients (web page, tray app, phone browser) just upload audio bytes.

The model loads lazily on the first request (takes a few seconds) and then
stays in memory, so later transcriptions are fast. faster-whisper is listed
in requirements-server.txt; if it isn't installed the API returns a clear
message instead of crashing.
"""

import io
import logging
import threading

log = logging.getLogger(__name__)


class STT:
    def __init__(self, cfg: dict):
        s = cfg.get("stt", {}) or {}
        self.model_size = s.get("model_size", "small")
        self.language = s.get("language", "en")
        # "cpu" works everywhere; set stt.device: "cuda" in config.yaml to use
        # an NVIDIA GPU (needs the CUDA libraries faster-whisper documents).
        self.device = s.get("device", "cpu")
        self._model = None
        self._lock = threading.Lock()  # only one thread may load/use the model

    def available(self) -> bool:
        try:
            import faster_whisper  # noqa: F401
            return True
        except ImportError:
            return False

    def _get_model(self):
        if self._model is None:
            from faster_whisper import WhisperModel
            log.info("Loading Whisper model %r on %s (first request only)…",
                     self.model_size, self.device)
            self._model = WhisperModel(self.model_size, device=self.device,
                                       compute_type="auto")
        return self._model

    def transcribe(self, audio_bytes: bytes) -> str:
        """Audio bytes in (webm/ogg/wav/mp3 — ffmpeg formats), plain text out."""
        with self._lock:
            model = self._get_model()
            segments, _info = model.transcribe(
                io.BytesIO(audio_bytes),
                language=self.language or None,   # None = auto-detect
                vad_filter=True,                  # skip silence around speech
            )
            text = " ".join(seg.text.strip() for seg in segments).strip()
        log.info("stt: %r", text)
        return text
