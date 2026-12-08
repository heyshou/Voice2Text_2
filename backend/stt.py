"""Offline recognizer interface and model locations."""
from abc import ABC, abstractmethod
from pathlib import Path

import numpy as np

ENGINE = "paraformer_zh"
LABEL = "Paraformer-zh + CT-Transformer"
PARAFORMER_DIR = "paraformer-zh"
PUNCT_DIR = "punct-ct-transformer"
PARAFORMER_FILES = ("model.int8.onnx", "tokens.txt")
PUNCT_FILES = ("model.onnx",)
LEADING_SILENCE_SAMPLES = 2400  # 150 ms at 16 kHz


class ModelNotFound(Exception):
    pass


class BaseSTTEngine(ABC):
    @abstractmethod
    def transcribe(self, audio_np: np.ndarray, hotwords: list[str], *, punctuate: bool = True) -> str:
        pass


def has_model_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def create_stt_engine(models_dir: Path) -> BaseSTTEngine:
    from .stt_paraformer import ParaformerZhEngine

    return ParaformerZhEngine(models_dir / PARAFORMER_DIR, models_dir / PUNCT_DIR)
