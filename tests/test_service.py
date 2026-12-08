import asyncio
import shutil
import socket
import sys
import threading
from pathlib import Path
from queue import Queue
from types import SimpleNamespace

import numpy as np
import pytest

from backend.audio import Microphone, SAMPLE_RATE, rms_level
from backend.hotkey import HOTKEYS, Hotkey
from backend.paster import PasteError
from backend.service import Service
from backend.storage import History


class Capture:
    def __init__(self, level, max_recording_secs):
        self.level = level

    def start(self):
        self.level(0.42)

    def close(self):
        pass

    def finish(self):
        return np.full(SAMPLE_RATE // 5, 0.42, dtype=np.float32)


class FakePaster:
    def __init__(self):
        self.calls = []

    def paste(self, text, target):
        self.calls.append((text, target))


class SyntheticMicrophone(Microphone):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.opened = threading.Event()
        self.closed = threading.Event()

    def start(self):
        self.opened.set()

    def close(self):
        self.closed.set()

    def feed(self, seconds, amplitude):
        pcm = np.full((round(seconds * SAMPLE_RATE), 1), amplitude, dtype=np.int16)
        self._callback(pcm, len(pcm), None, SimpleNamespace(input_overflow=False))


def test_recording_state_sequence_offline_and_history(tmp_path, monkeypatch):
    def deny_network(*args, **kwargs):
        pytest.fail("Runtime attempted a network connection")

    async def run():
        monkeypatch.setattr(socket.socket, "connect", deny_network)
        now = [0]
        paster = FakePaster()
        service = Service(tmp_path, microphone=Capture, paster=paster, clock=lambda: now[0],
                          desktop=SimpleNamespace(target=lambda: (2, 3)), display_secs=0.05)
        monkeypatch.setattr("backend.stt.create_stt_engine",
                            lambda _: SimpleNamespace(transcribe=lambda *_, **kw: "local transcript"))
        source = "offline_paraformer"
        stream = service.state.events()
        try:
            assert (await anext(stream))["status"] == "idle"
            service.press().result(1)
            assert (await anext(stream))["status"] == "recording"
            assert (await anext(stream))["level"] == 0.42
            now[0] = 2.1
            service.release().result(1)
            assert (await anext(stream))["status"] == "transcribing"
            pasted = await anext(stream)
            assert pasted["status"] == "pasted"
            assert pasted["duration_ms"] == 2100
            assert pasted["source"] == source
            assert paster.calls == [(pasted["text"], (2, 3))]
            assert (await asyncio.wait_for(anext(stream), 1))["status"] == "idle"
            row = History(service.history.path).recent(1)[0]
            assert row["text"] == pasted["text"] and row["source"] == source
        finally:
            await stream.aclose()
            service.stop()

    asyncio.run(run())


def test_short_press_uses_audio_and_recovers_after_missing_model(tmp_path):
    now = [0]
    paster = FakePaster()
    service = Service(tmp_path, microphone=Capture, paster=paster, clock=lambda: now[0])
    try:
        service.press().result(1)
        assert service.press() is None
        now[0] = 0.249
        service.release().result(1)
        assert paster.calls == []
        error = service.state.snapshot()
        assert (error["status"], error["error_code"]) == ("error", "MODEL_NOT_FOUND")
        assert error["error_message"]
        service.engine = lambda: SimpleNamespace(transcribe=lambda *_, **kw: "recovered")
        service.press().result(1)
        now[0] = 2
        service.release().result(1)
        assert service.state.snapshot()["status"] == "pasted"
        assert len(paster.calls) == 1
    finally:
        service.stop()


def test_microphone_failure_can_retry(tmp_path):
    attempts = iter((False, True))

    def mic(level, max_recording_secs):
        if not next(attempts):
            raise OSError("device disconnected")
        return Capture(level, max_recording_secs)

    service = Service(tmp_path, microphone=mic)
    try:
        service.press().result(1)
        assert service.state.snapshot()["error_code"] == "MICROPHONE_UNAVAILABLE"
        assert service.release() is None
        service.press().result(1)
        assert service.state.snapshot()["status"] == "recording"
    finally:
        service.stop()


def test_pcm_rms():
    assert rms_level(np.full((800, 1), -16384, dtype=np.int16)) == 0.5
    assert rms_level(np.array([-32768], dtype=np.int16)) == 1.0
    assert rms_level(np.array([], dtype=np.int16)) == 0.0


def test_pcm_capture_never_exceeds_configured_sample_budget():
    capture = SyntheticMicrophone(lambda level: None, 1)
    capture.start()
    capture.feed(0.6, 8192)
    first = capture.drain()
    assert not capture.closed.is_set()
    assert not capture.drain().size
    capture.feed(0.6, -8192)
    tail = capture.finish()
    assert capture.closed.is_set()
    assert len(first) == 9600 and np.all(first == 0.25)
    assert len(tail) == 6400 and np.all(tail == -0.25)


def test_held_key_times_out_and_can_record_after_physical_release(tmp_path):
    captures = []
    paster = FakePaster()
    now = 0
    down = False

    class TrackedCapture(Capture):
        def start(self):
            captures.append("start")
            super().start()

        def close(self):
            captures.append("cancel")

        def finish(self):
            captures.append("finish")
            return super().finish()

    service = Service(tmp_path, microphone=TrackedCapture, clock=lambda: now, paster=paster,
                      max_recording_secs=2)
    service.engine = lambda: SimpleNamespace(transcribe=lambda *_, **kw: "local transcript")

    def synchronized(action):
        future = action()
        assert future is not None
        future.result(1)

    class TimeSteps:
        def __init__(self):
            self.sequence = iter([(0, False), (0.1, True), (1, True), (2.2, True),
                                  (3, True), (4, False), (4.1, True), (4.6, False)])

        def wait(self, seconds):
            nonlocal now, down
            step = next(self.sequence, None)
            if step is None:
                return True
            if step[0] in (3, 4, 4.1):
                assert service.state.snapshot()["error_code"] == "RECORDING_TIMEOUT"
                assert captures == ["start", "cancel"]
                assert paster.calls == []
            now, down = step
            return False

    hotkey = Hotkey(service.settings.snapshot, lambda: synchronized(service.press),
                    lambda: synchronized(service.release), lambda key: down and key == HOTKEYS["f9"],
                    cancel=lambda: synchronized(service.cancel), max_recording_secs=service.max_recording_secs,
                    clock=lambda: now)
    hotkey.stop_event = TimeSteps()
    try:
        hotkey._run()
        assert captures == ["start", "cancel", "start", "finish"]
        assert service.state.snapshot()["status"] == "pasted"
        assert len(paster.calls) == 1
    finally:
        service.stop()


@pytest.mark.parametrize("start_fails", [False, True])
def test_cancel_updates_state_before_blocked_microphone_returns(tmp_path, start_fails):
    driver_entered = threading.Event()
    driver_unblocked = threading.Event()
    closed = []
    now = [0]
    paster = FakePaster()

    class BlockedCapture(Capture):
        def start(self):
            driver_entered.set()
            assert driver_unblocked.wait(5)
            super().start()  # A late audio callback must not revive recording.
            if start_fails:
                raise OSError("driver returned an error after cancellation")

        def close(self):
            assert driver_unblocked.is_set()
            closed.append(self)

        def finish(self):
            pytest.fail("Cancelled audio must never be transcribed")

    microphones = iter((BlockedCapture, Capture))
    service = Service(tmp_path, microphone=lambda *args: next(microphones)(*args),
                      clock=lambda: now[0], paster=paster, max_recording_secs=1)
    service.engine = lambda: SimpleNamespace(transcribe=lambda *_, **kw: "local transcript")
    try:
        opening = service.press()
        assert driver_entered.wait(2)
        now[0] = 1
        cleanup = service.cancel()
        assert service.state.snapshot()["status"] == "error"
        assert service.state.snapshot()["error_code"] == "RECORDING_TIMEOUT"
        assert not opening.done() and not cleanup.done() and not closed
        assert service.press() is None
        driver_unblocked.set()
        opening.result(2)
        cleanup.result(2)
        assert len(closed) == 1
        assert service.state.snapshot()["status"] == "idle"
        assert paster.calls == []
        service.press().result(2)
        now[0] = 1.5
        service.release().result(2)
        assert service.state.snapshot()["status"] == "pasted"
        assert len(paster.calls) == 1
    finally:
        driver_unblocked.set()
        service.stop()


@pytest.mark.parametrize("blocked_phase", ["start", "close"])
def test_early_key_release_keeps_audio_deadline_until_driver_returns(tmp_path, blocked_phase):
    driver_blocked = threading.Event()
    driver_unblocked = threading.Event()
    timed_out = threading.Event()
    clock = [0]
    closed = []
    paster = FakePaster()

    class SlowCapture(Capture):
        def block(self, phase):
            if phase == blocked_phase:
                driver_blocked.set()
                assert driver_unblocked.wait(5)

        def start(self):
            self.block("start")
            super().start()

        def close(self):
            self.block("close")
            closed.append(self)

        def finish(self):
            self.close()
            return super().finish()

    service = Service(tmp_path, microphone=SlowCapture, paster=paster, clock=lambda: clock[0],
                      max_recording_secs=1)
    publish = service.state.publish

    def observe(status, **fields):
        publish(status, **fields)
        if fields.get("error_code") == "RECORDING_TIMEOUT":
            timed_out.set()

    service.state.publish = observe
    try:
        opening = service.press()
        if blocked_phase == "start":
            assert driver_blocked.wait(2)
        clock[0] = 0.09
        release = service.release()
        assert driver_blocked.wait(2)
        assert not release.done()
        assert timed_out.wait(3)
        assert service.state.snapshot()["status"] == "error"
        assert service.state.snapshot()["error_code"] == "RECORDING_TIMEOUT"
        assert not closed and service.press() is None
        driver_unblocked.set()
        opening.result(2)
        release.result(2)
        # Drain the timeout's cleanup after the already-queued physical key-up.
        service.worker.submit(lambda: None).result(2)
        assert service.state.snapshot()["status"] == "idle"
        assert len(closed) == 1 and paster.calls == []
    finally:
        driver_unblocked.set()
        service.stop()


@pytest.mark.parametrize("target_closed", [False, True])
def test_click_recording_locks_target_and_preserves_text_on_close(tmp_path, monkeypatch, target_closed):
    calls = []
    entered = threading.Event()
    proceed = threading.Event()
    mic_opened = threading.Event()
    current_target = (100, 101)
    focused = None

    def activate(target):
        nonlocal focused
        calls.append(("activate", target))
        if target_closed:
            raise PasteError("TARGET_WINDOW_CLOSED", "目标窗口已关闭。")
        focused = target

    def microphone(*args):
        capture = SyntheticMicrophone(*args)
        capture.feed(0.35, 8192)
        mic_opened.set()
        return capture

    class Paster:
        def paste(self, text, target):
            calls.append(("paste", text, target))

    def transcribe(audio, hotwords, *, punctuate):
        entered.set()
        assert proceed.wait(3)
        assert hotwords == []
        return "请打开奥卡和deep seek。"

    service = Service(tmp_path, desktop=SimpleNamespace(external_target=lambda: current_target,
                                                       target=lambda: focused, activate_target=activate),
                      microphone=microphone, paster=Paster(), display_secs=60)
    monkeypatch.setattr(service, "engine", lambda: SimpleNamespace(transcribe=transcribe))
    service.glossary.save({"hotwords": [], "replacements": [
        {"wrong": ["奥卡"], "right": "Orca", "case_insensitive": False},
    ]})
    builtin = Path(__file__).resolve().parents[1] / "config/builtin_vocab.yaml"
    shutil.copyfile(builtin, tmp_path / "config" / builtin.name)
    try:
        service.track_external_target()
        current_target = None  # Own foreground or no visible window.
        service.track_external_target()
        assert service.recording_control("start")["status"] == "recording"
        assert mic_opened.wait(2)
        current_target = (200, 201)
        service.track_external_target()
        assert service.release() is None  # An unrelated hotkey release must not stop click recording.
        assert service.cancel() is None   # Neither may an unrelated hotkey timeout.
        assert service.recording_control("stop")["status"] == "transcribing"
        assert entered.wait(2)
        assert service.recording_control("start")["status"] == "transcribing"
        assert service.recording_control("toggle")["status"] == "transcribing"
        proceed.set()
        service.worker.submit(lambda: None).result(timeout=3)
        result = service.state.snapshot()
        assert result["raw_text"] == "请打开奥卡和deep seek。"
        assert result["text"] == "请打开Orca和DeepSeek。"
        assert result["corrections_applied"] == [
            {"from": "奥卡", "to": "Orca"}, {"from": "deep seek", "to": "DeepSeek"},
        ]
        assert calls[0] == ("activate", (100, 101))
        if target_closed:
            assert result["status"] == "error"
            assert result["error_code"] == "TARGET_WINDOW_CLOSED"
            assert "目标窗口已关闭" in result["error_message"]
            assert calls == [("activate", (100, 101)), ("activate", (100, 101))]
        else:
            assert result["status"] == "pasted"
            assert calls[1:] == [("paste", "请打开Orca和DeepSeek。", (100, 101))]
        assert service.recording_control("start")["status"] == "recording"
        assert service.target == (200, 201)
    finally:
        proceed.set()
        service.stop()


def live_service(tmp_path, transcript, *, max_recording_secs=120, settings=None, click=True, **options):
    initialized = threading.Event()
    captured = []
    activations = []
    target = (10, 20)
    focused = [None if click else target]

    def activate(window):
        activations.append(window)
        focused[0] = window

    class RecordingMicrophone(SyntheticMicrophone):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            captured.append(self)
            initialized.set()

    desktop = SimpleNamespace(external_target=lambda: target, target=lambda: focused[0], activate_target=activate)
    service = Service(tmp_path, desktop=desktop, microphone=RecordingMicrophone, paster=FakePaster(),
                      display_secs=60, max_recording_secs=max_recording_secs, **options)
    service.engine = lambda: SimpleNamespace(transcribe=transcript)
    if settings is not None:
        service.settings.update(settings)
    if click:
        service.track_external_target()
        service.recording_control("start")
    else:
        service.press().result(2)
    assert initialized.wait(2) and captured[0].opened.wait(2)
    assert activations == ([target] if click else [])
    return service, captured[0], focused, activations


@pytest.fixture
def driver_streams(monkeypatch):
    streams = []

    def open_stream(*, callback, device, **kwargs):
        stream = SimpleNamespace(active=False, device=device)

        def start():
            stream.active = True

        def close():
            stream.active = False

        def feed(amplitude):
            pcm = np.full((800, 1), amplitude, dtype=np.int16)
            callback(pcm, 800, None, SimpleNamespace(input_overflow=False))

        stream.start, stream.close, stream.feed = start, close, feed
        streams.append(stream)
        return stream

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(InputStream=open_stream))
    return streams


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize(("click", "streaming"), [(False, False), (False, True), (True, False), (True, True)])
def test_real_capture_paths_include_post_stop_audio(tmp_path, driver_streams, warm, click, streaming):
    now = [0.0]
    service = Service(tmp_path, desktop=SimpleNamespace(target=lambda: None),
                      paster=FakePaster(), clock=lambda: now[0], display_secs=60)
    recognized, waits = [], []
    opened = threading.Event()
    open_microphone = service._open_microphone

    def observe_open(callback):
        capture = open_microphone(callback)
        opened.set()
        return capture

    def transcribe(audio, hotwords, *, punctuate):
        recognized.append(audio.copy())
        return "尾音。"

    def capture_tail(timeout):
        waits.append(timeout)
        for _ in range(3):
            driver_streams[-1].feed(4096)
        return False

    service.engine = lambda: SimpleNamespace(transcribe=transcribe)
    service._open_microphone = observe_open
    service.tail_interrupted.wait = capture_tail
    try:
        service.update_settings({"mic_warm_standby": warm, "streaming_paste": streaming, "hotkey": "f9"})
        assert driver_streams[0].active is warm
        if click:
            assert service.recording_control("start")["status"] == "recording"
            assert opened.wait(2)
            now[0] = 1
            assert service.recording_control("stop")["status"] == "transcribing"
            service.worker.submit(lambda: None).result(2)
        else:
            service.press().result(2)
            now[0] = 1
            service.release().result(2)
        assert waits == [0.55]
        audio, = recognized
        np.testing.assert_array_equal(audio, np.full(2400, 0.125))
        assert driver_streams[-1].active is warm
        assert service.state.snapshot()["status"] == "pasted"
        assert service.paster.calls == [("尾音。", None)]
    finally:
        service.stop()
    assert not any(stream.active for stream in driver_streams)


@pytest.mark.parametrize("interruption", ["cancel", "shutdown"])
def test_stop_tail_is_interruptible(tmp_path, driver_streams, interruption):
    service = Service(tmp_path, desktop=SimpleNamespace(target=lambda: None), paster=FakePaster())
    wait_started = threading.Event()
    opened = threading.Event()
    open_microphone = service._open_microphone
    wait = service.tail_interrupted.wait
    timeouts = []

    def hold_until_interrupted(timeout):
        timeouts.append(timeout)
        wait_started.set()
        assert wait(5)
        return True

    def observe_open(callback):
        capture = open_microphone(callback)
        opened.set()
        return capture

    service.tail_interrupted.wait = hold_until_interrupted
    service._open_microphone = observe_open
    service.engine = lambda: pytest.fail("interrupted capture reached inference")
    try:
        service.recording_control("start")
        assert opened.wait(2)
        driver_streams[0].feed(4096)
        service.recording_control("stop")
        assert wait_started.wait(2)
        if interruption == "cancel":
            assert service.recording_control("cancel")["status"] == "idle"
        else:
            service.request_shutdown()
        service.capture_worker.submit(lambda: None).result(2)
        service.worker.submit(lambda: None).result(2)
        assert timeouts == [0.55]
        assert service.history.recent(1) == []
    finally:
        service.stop()
    assert not driver_streams[0].active


def test_mic_settings_apply_synchronously_to_desktop_only(tmp_path, driver_streams):
    server = Service(tmp_path / "server")
    injected = Service(tmp_path / "test", desktop=object(), microphone=Capture)
    try:
        for service in (server, injected):
            assert service.update_settings({"input_device": "8"})["input_device"] == "8"
        assert driver_streams == []
    finally:
        server.stop()
        injected.stop()

    desktop = Service(tmp_path / "desktop", desktop=object())
    try:
        assert desktop.update_settings({"input_device": "8"})["input_device"] == "8"
        original, selected = driver_streams
        assert not original.active
        assert selected.active and selected.device == 8
        assert desktop.update_settings({"mic_warm_standby": False})["mic_warm_standby"] is False
        assert not selected.active
        assert desktop.update_settings({"mic_warm_standby": True})["mic_warm_standby"] is True
        assert driver_streams[-1].active and driver_streams[-1].device == 8
    finally:
        desktop.stop()
    assert not any(stream.active for stream in driver_streams)


def test_whole_recording_previews_then_pastes_only_on_stop(tmp_path):
    submitted = threading.Event()
    recognized = []

    previewed = threading.Event()

    def transcribe(audio, hotwords, *, punctuate):
        if not punctuate:
            previewed.set()
            return "预览"
        recognized.append(audio)
        submitted.set()
        return "整句上屏。"

    service, mic, _, _ = live_service(tmp_path, transcribe, settings={"streaming_paste": False})
    try:
        mic.feed(6, 8192)
        mic.feed(1.2, 0)
        assert previewed.wait(2)
        assert not submitted.wait(0.2)
        assert not service.paster.calls
        # The setting takes effect at the start of the next recording.
        service.settings.update({"streaming_paste": True})
        mic.feed(0.25, 4096)
        assert service.recording_control("stop")["status"] == "transcribing"
        service.worker.submit(lambda: None).result(3)
        audio, = recognized
        np.testing.assert_array_equal(audio * 32768, np.repeat([8192, 0, 4096], [96000, 19200, 4000]))
        assert service.paster.calls == [("整句上屏。", (10, 20))]
        assert service.history.recent(2)[0]["text"] == "整句上屏。"
    finally:
        service.stop()


@pytest.mark.parametrize("action", ["cancel", "stop-then-cancel", "timeout"])
def test_live_interruption_closes_capture_and_discards_backlog(tmp_path, action):
    entered = threading.Event()
    release = threading.Event()
    lengths = []

    def transcribe(audio, hotwords, *, punctuate):
        lengths.append((len(audio), punctuate))
        entered.set()
        assert release.wait(5)
        return "不可粘贴"

    service, mic, _, _ = live_service(tmp_path, transcribe, max_recording_secs=2)
    try:
        mic.feed(1.0, 4096)
        assert entered.wait(1)
        mic.feed(0.5, 0)
        if action == "stop-then-cancel":
            assert service.recording_control("stop")["status"] == "transcribing"
            assert mic.closed.wait(2)
        if action != "timeout":
            assert service.recording_control("cancel")["status"] == "idle"
        assert mic.closed.wait(3)
        release.set()
        service.worker.submit(lambda: None).result(3)
        assert service.state.snapshot()["error_code"] == (
            "RECORDING_TIMEOUT" if action == "timeout" else None
        )
        assert lengths == [(16000, False)]
        assert service.paster.calls == [] and service.history.recent(10) == []
    finally:
        release.set()
        service.stop()


@pytest.mark.parametrize("floor", [0.0, 0.003, 0.006, 0.010])
def test_hold_with_only_background_never_queues_recognition(tmp_path, floor):
    calls = []
    now = [0.0]
    service, mic, _, _ = live_service(tmp_path, lambda *args, **kwargs: calls.append(args) or "乱词",
                                      click=False, clock=lambda: now[0])
    session = service.live
    drains = Queue()
    drain = mic.drain

    def observe_drain():
        audio = drain()
        drains.put(audio.size)
        return audio

    mic.drain = observe_drain
    try:
        noise = np.random.default_rng(42).normal(0, floor * 32768, 3 * SAMPLE_RATE).astype(np.int16)
        for chunk in np.array_split(noise, 5):
            mic._callback(chunk[:, None], chunk.size, None, SimpleNamespace(input_overflow=False))
            while drains.get(timeout=2) == 0:
                pass
        assert drains.get(timeout=2) == 0  # all prior frames have been processed
        assert calls == [] and service.state.snapshot()["text"] == ""
        now[0] = 3.0
        service.release().result(3)
        assert service.state.snapshot()["error_code"] == "NO_SPEECH"
        assert calls == [] and service.paster.calls == [] and service.history.recent(1) == []
        assert session.capture_done
    finally:
        service.stop()


@pytest.mark.parametrize("amplitude", [0, 98, 196, 327],
                         ids=["silence", "floor-0.003", "floor-0.006", "floor-0.010"])
def test_steady_background_never_queues_recognition(tmp_path, amplitude):
    calls = []
    service, mic, _, _ = live_service(tmp_path, lambda *args, **kwargs: calls.append(args) or "乱词",
                                      click=False)
    try:
        mic.feed(3.0, amplitude)
        service.release().result(3)
        assert calls == [] and service.paster.calls == [] and service.history.recent(1) == []
        assert service.state.snapshot()["error_code"] == "NO_SPEECH"
    finally:
        service.stop()


@pytest.mark.parametrize("recognized,expected", [("好", "好"), (" ！。", None), ("感谢观看！", None)])
def test_short_quiet_word_previews_once_and_filters_marginal_results(tmp_path, recognized, expected):
    calls = Queue()

    def transcribe(audio, hotwords, *, punctuate):
        calls.put(punctuate)
        return recognized

    service, mic, _, _ = live_service(tmp_path, transcribe, click=False)
    try:
        mic.feed(0.35, 98)  # RMS ~0.003 floor
        mic.feed(0.15, 656)  # RMS ~0.020 and 150 ms of voice
        mic.feed(0.55, 98)
        assert calls.get(timeout=3) is False
        mic.feed(0.8, 98)
        service.release().result(3)
        assert calls.get(timeout=2) is True and calls.empty()
        if expected:
            assert service.paster.calls == [(expected, (10, 20))]
            assert service.history.recent(1)[0]["text"] == expected
        else:
            assert service.state.snapshot()["error_code"] == "NO_SPEECH"
            assert service.paster.calls == [] and service.history.recent(1) == []
    finally:
        service.stop()


def test_preview_hide_timeout_preserves_text_without_pasting(tmp_path):
    service, mic, _, _ = live_service(tmp_path, lambda *args, **kwargs: "手动上屏", click=False)
    service.inline_preview = SimpleNamespace(update=lambda *_: None, hide=lambda: False)
    try:
        mic.feed(0.3, 8192)
        service.release().result(3)
        assert service.state.snapshot()["error_code"] == "PREVIEW_HIDE_TIMEOUT"
        assert service.paster.calls == []
        assert service.history.recent(1)[0]["text"] == "手动上屏"
    finally:
        service.stop()


def test_only_fresh_voice_can_commit_the_same_word_again(tmp_path):
    calls = []
    pastes = Queue()
    committed = Queue()

    def transcribe(audio, hotwords, *, punctuate):
        calls.append(punctuate)
        return "好"

    service, mic, _, _ = live_service(tmp_path, transcribe, click=False)
    service.paster.paste = lambda text, target: pastes.put(text)
    service.inline_preview = SimpleNamespace(update=lambda _, status, text, terms: committed.put(text),
                                             hide=lambda: True)
    try:
        mic.feed(0.3, 8192)
        mic.feed(3, 0)
        assert committed.get(timeout=3) == "好"
        assert pastes.empty()
        mic.feed(0.2, 8192)
        service.release().result(3)
        assert pastes.get(timeout=3) == "好好" and pastes.empty()
        assert calls == [True, True]
        assert service.history.recent(1)[0]["text"] == "好好"
    finally:
        service.stop()
