"""CPU-only Paraformer recognition with optional offline punctuation."""
import logging
import os
from pathlib import Path
from threading import Lock

import numpy as np

from .audio import SAMPLE_RATE
from .stt import (
    BaseSTTEngine, LEADING_SILENCE_SAMPLES, ModelNotFound, PARAFORMER_FILES,
    PUNCT_DIR, PUNCT_FILES, has_model_file,
)

log = logging.getLogger(__name__)


class ParaformerZhEngine(BaseSTTEngine):
    def __init__(self, model_path: Path, punct_path: Path | None = None):
        self.model_path = model_path.resolve()
        self.punct_path = (punct_path if punct_path is not None else model_path.parent / PUNCT_DIR).resolve()
        self.num_threads = min(8, os.cpu_count() or 4)
        self._lock = Lock()
        self._recognizer = None
        self._punctuation = None

    def transcribe(self, audio_np: np.ndarray, hotwords: list[str], *, punctuate: bool = True) -> str:
        # Paraformer's greedy decoder has no hotword input. The service applies the glossary.
        if not audio_np.size:
            return ""
        if not all(has_model_file(self.model_path / name) for name in PARAFORMER_FILES):
            raise ModelNotFound(str(self.model_path))
        import sherpa_onnx

        samples = np.empty(LEADING_SILENCE_SAMPLES + audio_np.size, dtype=np.float32)
        samples[:LEADING_SILENCE_SAMPLES] = 0
        samples[LEADING_SILENCE_SAMPLES:] = audio_np
        with self._lock:
            if self._recognizer is None:
                model, tokens = (str(self.model_path / name) for name in PARAFORMER_FILES)
                self._recognizer = sherpa_onnx.OfflineRecognizer.from_paraformer(
                    paraformer=model, tokens=tokens, num_threads=self.num_threads, provider="cpu",
                )
            stream = self._recognizer.create_stream()
            stream.accept_waveform(SAMPLE_RATE, samples)
            self._recognizer.decode_stream(stream)
            text = stream.result.text.strip()
            if text and punctuate:
                return self._add_punctuation(sherpa_onnx, text)
            return text

    def _add_punctuation(self, sherpa_onnx, text):
        model_path = self.punct_path / PUNCT_FILES[0]
        if self._punctuation is None and not has_model_file(model_path):
            return text
        try:
            if self._punctuation is None:
                model = sherpa_onnx.OfflinePunctuationModelConfig(
                    ct_transformer=str(model_path), num_threads=self.num_threads, provider="cpu",
                )
                self._punctuation = sherpa_onnx.OfflinePunctuation(
                    sherpa_onnx.OfflinePunctuationConfig(model=model),
                )
            return self._punctuation.add_punctuation(text).strip() or text
        except (OSError, RuntimeError):
            log.warning("Offline punctuation failed; returning the recognition result", exc_info=True)
            return text
