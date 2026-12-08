import sys
from types import SimpleNamespace

import numpy as np
import pytest

from backend.audio import (
    Microphone,
    PAUSE_SECS,
    StreamingAudioBuffer,
    SAMPLE_RATE,
    PCM_BLOCK_SIZE,
    WarmMicManager,
    WarmMicrophone,
    _hold_threshold,
    _speech_threshold,
    extract_smart_preroll,
)


@pytest.mark.parametrize(("amplitudes", "expected"), [
    ([0] * 20, []),
    ([0] * 6 + [2600] * 14, [0] * 3 + [2600] * 14),
    ([0, 6500] + [0] * 18, []),
    ([0, 6500] + [390] * 18, []),
    ([6500] + [390] * 13 + [2600, 2600, 390, 390, 2600, 390],
     [390] * 3 + [2600, 2600, 390, 390, 2600, 390]),
    (list(range(2600, 2627)), list(range(2607, 2627))),
])
def test_smart_preroll(amplitudes, expected):
    frames = [np.full(PCM_BLOCK_SIZE, amplitude, dtype=np.int16) for amplitude in amplitudes]
    result = extract_smart_preroll(frames)
    assert [frame[0] for frame in result] == expected
    assert all(not np.shares_memory(a, b) for a, b in zip(result, frames[len(frames) - len(result):]))


class FakeStream:
    def __init__(self, *, callback, start_error=None, **options):
        self.callback = callback
        self.options = options
        self.start_error = start_error
        self.active = False
        self.closed = False

    def start(self):
        if self.start_error is not None:
            raise self.start_error
        self.active = True

    def close(self):
        self.active = False
        self.closed = True

    def feed(self, value, *, overflow=False):
        samples = np.full((PCM_BLOCK_SIZE, 1), value, dtype=np.int16)
        self.callback(samples, PCM_BLOCK_SIZE, None, SimpleNamespace(input_overflow=overflow))


@pytest.fixture
def portaudio(monkeypatch):
    streams = []
    driver = SimpleNamespace(PortAudioError=OSError, start_error=None, open_error=None)

    def open_stream(**kwargs):
        if driver.open_error is not None:
            raise driver.open_error
        stream = FakeStream(start_error=driver.start_error, **kwargs)
        streams.append(stream)
        return stream

    driver.InputStream = open_stream
    monkeypatch.setitem(sys.modules, "sounddevice", driver)
    return driver, streams


def test_warm_mic_acquires_immediately_and_resumes_standby(portaudio):
    _, streams = portaudio
    manager = WarmMicManager()
    levels = []
    try:
        manager.configure(True, None)
        stream, = streams
        assert stream.options == dict(device=None, samplerate=SAMPLE_RATE, channels=1,
                                      dtype="int16", blocksize=PCM_BLOCK_SIZE)
        for amplitude in [0] * 6 + [2600] * 14:
            stream.feed(amplitude)
        assert levels == []
        capture = manager.acquire(levels.append, 1)
        assert isinstance(capture, WarmMicrophone)
        # PortAudio may deliver new frames before the caller invokes start().
        stream.feed(4096)
        capture.start()
        pcm = capture.finish()
        np.testing.assert_array_equal(pcm * 32768, np.repeat([0, 2600, 4096], [2400, 11200, 800]))
        assert levels == [0.125]
        assert stream.active and len(streams) == 1
        stream.feed(0)
        fresh = manager.acquire(levels.append, 1)
        capture.close()  # An old session cannot detach the new owner.
        assert fresh.drain().size == 0
        stream.feed(8192)
        np.testing.assert_array_equal(fresh.finish(), np.full(PCM_BLOCK_SIZE, 0.25))
        assert levels == [0.125, 0.25]
    finally:
        manager.close()
    assert stream.closed


def test_standby_noise_estimate_is_fresh_and_active_capture_keeps_every_sample(portaudio):
    _, streams = portaudio
    manager = WarmMicManager()
    try:
        manager.configure(True, None)
        stream, = streams
        for _ in range(20):
            stream.feed(819)
        assert manager.acquire(lambda _: None, 10).finish().size == 0

        for amplitude in [0] * 18 + [328, 329]:
            stream.feed(amplitude)
        capture = manager.acquire(lambda _: None, 10)
        for amplitude in [328] + [0] * 40 + [327, 326]:
            stream.feed(amplitude)
        before_finish = capture.drain()
        tail = np.array([[325], [0], [-325]], dtype=np.int16)
        stream.callback(tail, len(tail), None, SimpleNamespace(input_overflow=False))
        actual = np.concatenate((before_finish, capture.finish())) * 32768
        expected = np.concatenate((np.repeat([0, 328, 329, 328, 0, 327, 326],
                                            np.array([3, 1, 1, 1, 40, 1, 1]) * PCM_BLOCK_SIZE),
                                   tail[:, 0]))
        np.testing.assert_array_equal(actual, expected)
    finally:
        manager.close()


def test_warm_mic_switch_disable_and_unavailable_fallback(portaudio):
    _, streams = portaudio
    manager = WarmMicManager()
    try:
        manager.configure(True, "2")
        manager.configure(True, "2")
        original, = streams
        original.feed(8192)
        interrupted = manager.acquire(lambda _: None, 1, input_device="2")
        manager.configure(True, "3")
        current = streams[1]
        assert original.closed and current.options["device"] == 3
        with pytest.raises(RuntimeError, match="stream changed"):
            interrupted.finish()
        original.feed(8192)  # Late callbacks on the old stream are ignored.
        assert manager.acquire(lambda _: None, 1, input_device="3").finish().size == 0

        current.active = False  # A disconnected stream must be released before cold capture.
        fallback = manager.acquire(lambda _: None, 1, input_device="3")
        assert current.closed and type(fallback) is Microphone
        fallback.start()
        fallback.finish()
        assert streams[2].closed

        manager.configure(True, "3")
        manager.configure(False, "3")
        assert streams[3].closed
        assert type(manager.acquire(lambda _: None, 1, input_device="3")) is Microphone
        manager.configure(True, "3")
    finally:
        manager.close()
    assert all(stream.closed for stream in streams)


@pytest.mark.parametrize("failure", ["open_error", "start_error"])
def test_warm_mic_failure_logs_and_falls_back(portaudio, caplog, failure):
    driver, streams = portaudio
    setattr(driver, failure, OSError("no input device"))
    manager = WarmMicManager()
    try:
        manager.configure(True, None)
        assert "Could not start microphone warm standby" in caplog.text
        assert all(stream.closed for stream in streams)
        capture = manager.acquire(lambda _: None, 1)
        assert type(capture) is Microphone
        setattr(driver, failure, None)
        capture.start()
        capture.finish()
        assert streams[-1].closed
    finally:
        manager.close()



@pytest.mark.parametrize("floor", [0.0, 0.003, 0.006, 0.010])
def test_adaptive_gate_preserves_preroll_pause_and_partial_frames(floor):
    window = StreamingAudioBuffer()
    noise = np.random.default_rng(42).normal(0, floor, 3 * SAMPLE_RATE).astype(np.float32)
    voice = np.tile([0.036, -0.036], SAMPLE_RATE // 8).astype(np.float32)
    assert list(window.feed(noise)) == []
    assert not window.has_speech and window.voiced_samples == 0
    assert list(window.feed(voice[:1])) == []
    list(window.feed(voice[1:]))
    assert window.evidence.can_decode and window.voiced_samples == len(voice)
    pause = noise[:round(1.5 * SAMPLE_RATE)]
    list(window.feed(pause[:-1]))
    assert window.trailing_silence_secs < 1.5
    list(window.feed(pause[-1:]))
    assert window.trailing_silence_secs == 1.5
    tail = noise[:3]
    list(window.feed(tail, final=True))
    np.testing.assert_array_equal(window.window_audio(), np.concatenate((noise[-4000:], voice, pause, tail)))


def _frame(amplitude):
    return np.full(PCM_BLOCK_SIZE, amplitude, dtype=np.float32)


def test_noise_floor_cannot_snowball_while_reading_continuously():
    window = StreamingAudioBuffer()
    room = _frame(0.004)
    for _ in range(20):  # A second of quiet room seeds the floor at 0.004.
        list(window.feed(room))
    assert window.frames.noise_floor == pytest.approx(0.004, abs=1e-6)
    assert window.blocks == [] and not window.has_speech
    onset = _speech_threshold(window.frames.noise_floor)
    hold = _hold_threshold(onset)
    assert hold < 0.008 < onset  # Light syllables are kept alive by the hold cutoff alone.

    # Loud onsets, normal syllables, light syllables and one 0.3 s breath.
    # No 1.5 s pause anywhere, so the whole reading must stay in a single window.
    phrase = [0.035] * 3 + [0.025] * 4 + [0.012] * 3 + [0.008] * 2 + [0.018] * 3
    breath = [0.004] * 6
    amplitudes = phrase * 12 + breath + phrase  # 10 s of continuous reading.
    for amplitude in amplitudes:
        list(window.feed(_frame(amplitude)))
        # Phrase-level light syllables must never be absorbed into the floor: doing so
        # raised the cutoff to 0.05+ and cut every sentence off after 1.5 s.
        assert window.frames.noise_floor <= 0.006
        assert _speech_threshold(window.frames.noise_floor) <= 0.022
        assert window.trailing_silence_secs < PAUSE_SECS
    assert window.has_speech and window.evidence.can_decode
    assert window.voiced_samples == (len(amplitudes) - len(breath)) * PCM_BLOCK_SIZE
    expected = np.concatenate([room] * 5 + [_frame(amplitude) for amplitude in amplitudes])
    np.testing.assert_array_equal(window.window_audio(), expected)


def test_three_sentences_keep_their_soft_tails_across_pauses():
    window = StreamingAudioBuffer()
    room = _frame(0.004)
    for _ in range(10):  # Half a second of quiet room before the first phrase.
        list(window.feed(room))
    strong, soft = _frame(0.028), _frame(0.012)
    sentence = [strong] * 30 + [soft] * 30  # 3 s, closing with a 1.5 s light tail.
    pause = [room] * 36  # A 1.8 s pause splits the previous sentence exactly once.
    committed = []
    for _ in range(3):
        for frame in sentence:
            list(window.feed(frame))
            assert window.trailing_silence_secs == 0  # The light tail still counts as speech.
        for frame in pause:
            list(window.feed(frame))
            if window.trailing_silence_secs >= PAUSE_SECS:
                committed.append((window.window_audio(), window.voiced_samples))
                window.reset_window()
    assert len(committed) == 3
    expected = np.concatenate([room] * 5 + sentence + [room] * 30)
    for audio, voiced in committed:
        np.testing.assert_array_equal(audio, expected)
        assert voiced == len(sentence) * PCM_BLOCK_SIZE  # Not one soft tail frame was dropped.


@pytest.mark.parametrize("amplitude", [0.0, 0.003, 0.006, 0.010])
def test_steady_background_never_opens_a_speech_window(amplitude):
    window = StreamingAudioBuffer()
    noise = np.full(3 * SAMPLE_RATE, amplitude, dtype=np.float32)
    assert list(window.feed(noise)) == []
    assert not window.has_speech and not window.evidence.can_decode
    assert window.voiced_samples == 0 and window.window_samples == 0 and window.blocks == []
