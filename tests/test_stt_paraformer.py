import sys
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from backend.stt import ModelNotFound, create_stt_engine


@pytest.fixture
def sherpa(tmp_path, monkeypatch):
    stream = SimpleNamespace(accept_waveform=Mock(), result=SimpleNamespace(text="  今天天气good  "))
    recognizer = Mock()
    recognizer.create_stream.return_value = stream
    punctuation = Mock()
    punctuation.add_punctuation.return_value = "今天天气good。"
    module = SimpleNamespace(
        OfflineRecognizer=SimpleNamespace(from_paraformer=Mock(return_value=recognizer)),
        OfflinePunctuationModelConfig=Mock(),
        OfflinePunctuationConfig=Mock(),
        OfflinePunctuation=Mock(return_value=punctuation),
    )
    monkeypatch.setitem(sys.modules, "sherpa_onnx", module)
    monkeypatch.setattr("backend.stt_paraformer.os.cpu_count", lambda: 24)
    return module, recognizer, stream, punctuation


def test_preview_cpu_factory_padding_and_optional_punctuation(tmp_path, sherpa):
    module, recognizer, stream, punctuation = sherpa
    model_dir = tmp_path / "paraformer-zh"
    model_dir.mkdir()
    (model_dir / "model.int8.onnx").write_bytes(b"stub")
    (model_dir / "tokens.txt").write_text("token 0", encoding="utf-8")
    punct_dir = tmp_path / "punct-ct-transformer"
    punct_dir.mkdir()
    punct_file = punct_dir / "model.onnx"
    punct_file.touch()
    engine = create_stt_engine(tmp_path)
    pcm = np.array([0.2, -0.4], dtype=np.float64)

    assert engine.transcribe(pcm, ["good"], punctuate=False) == "今天天气good"
    assert engine.transcribe(pcm, []) == "今天天气good"
    module.OfflinePunctuation.assert_not_called()
    module.OfflineRecognizer.from_paraformer.assert_called_once_with(
        paraformer=str(model_dir / "model.int8.onnx"), tokens=str(model_dir / "tokens.txt"),
        num_threads=8, provider="cpu",
    )
    sample_rate, padded = stream.accept_waveform.call_args.args
    assert sample_rate == 16000 and padded.dtype == np.float32
    np.testing.assert_array_equal(padded[:2400], np.zeros(2400))
    np.testing.assert_allclose(padded[2400:], pcm)
    recognizer.decode_stream.assert_called_with(stream)

    punct_file.write_bytes(b"stub")
    assert engine.transcribe(pcm, []) == "今天天气good。"
    assert engine.transcribe(pcm, [], punctuate=False) == "今天天气good"
    assert engine.transcribe(pcm, []) == "今天天气good。"
    module.OfflinePunctuationModelConfig.assert_called_once_with(
        ct_transformer=str(punct_file), num_threads=8, provider="cpu",
    )
    module.OfflinePunctuation.assert_called_once()
    assert punctuation.add_punctuation.call_count == 2
    assert module.OfflineRecognizer.from_paraformer.call_count == 1


def test_empty_audio_and_missing_model_never_load_native_recognizer(tmp_path, sherpa):
    module, _, _, _ = sherpa
    engine = create_stt_engine(tmp_path)
    assert engine.transcribe(np.empty(0), []) == ""
    with pytest.raises(ModelNotFound, match="paraformer-zh"):
        engine.transcribe(np.ones(800), [])
    module.OfflineRecognizer.from_paraformer.assert_not_called()
