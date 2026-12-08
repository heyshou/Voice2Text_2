"""Preview must remain UI-only across recognition revisions and capture races."""
from queue import Queue
from threading import Event
from types import SimpleNamespace

import numpy as np
import pytest

from backend.audio import SAMPLE_RATE

from test_service import live_service


@pytest.mark.parametrize("click", [False, True], ids=["hold-f9", "click"])
def test_preview_revisions_with_short_pause_never_paste(tmp_path, click):
    previews = Queue()
    guesses = iter(("草稿", "已修订草稿"))

    def transcribe(audio, hotwords, *, punctuate):
        if punctuate:
            assert len(audio) == round(2.4 * SAMPLE_RATE)
            return "完整句子。"
        return next(guesses)

    now = [0.0]
    service, mic, _, _ = live_service(tmp_path, transcribe, click=click, clock=lambda: now[0])
    publish = service.state.publish

    def observe(status, **fields):
        publish(status, **fields)
        if status == "recording" and fields.get("text"):
            previews.put(fields["text"])

    service.state.publish = observe
    try:
        mic.feed(1.0, 8192)
        assert previews.get(timeout=3) == "草稿"
        mic.feed(0.4, 0)
        mic.feed(1.0, 8192)
        while previews.get(timeout=3) != "已修订草稿":
            pass
        assert service.paster.calls == []
        assert service.history.recent(2) == []
        now[0] = 2.4
        if click:
            service.recording_control("stop")
        else:
            service.release()
        service.worker.submit(lambda: None).result(3)
        assert service.paster.calls == [("完整句子。", (10, 20))]
        row, = service.history.recent(2)
        assert row["text"] == "完整句子。"
    finally:
        service.stop()


@pytest.mark.parametrize("click", [False, True], ids=["release-f9", "click-stop"])
def test_stop_flushes_tail_with_inflight_and_queued_previews(tmp_path, click):
    blocked = Event()
    unblock = Event()
    queued = Event()
    expected_tail_samples = round(1.55 * SAMPLE_RATE)
    calls = []

    def transcribe(audio, hotwords, *, punctuate):
        calls.append((len(audio), punctuate))
        if punctuate:
            assert audio[-1] == 0.125
            return "最后结果。"
        blocked.set()
        assert unblock.wait(5)
        return "过时的预览"

    now = [0.0]
    service, mic, _, _ = live_service(tmp_path, transcribe, click=click, clock=lambda: now[0])
    session = service.live
    offer_preview = session.offer_preview

    def observe_preview(audio, speech):
        offer_preview(audio, speech)
        if len(audio) == round(1.2 * SAMPLE_RATE):
            queued.set()

    def capture_post_stop_audio(capture):
        mic.feed(0.20, 4096)
        return True

    session.offer_preview = observe_preview
    service._wait_for_recording_tail = capture_post_stop_audio
    try:
        mic.feed(0.6, 8192)
        assert blocked.wait(3)
        mic.feed(0.6, 8192)
        assert queued.wait(3)
        mic.feed(0.15, 8192)
        now[0] = 1.35
        if click:
            assert service.recording_control("stop")["status"] == "transcribing"
        else:
            service.release()
        service.capture_worker.submit(lambda: None).result(3)
        assert service.paster.calls == []
        unblock.set()
        session.processing.result(3)
        row, = service.history.recent(10)
        assert row["text"] == "最后结果。"
        assert service.paster.calls == [("最后结果。", (10, 20))]
        assert calls == [(round(0.6 * SAMPLE_RATE), False), (expected_tail_samples, True)]
    finally:
        unblock.set()
        service.stop()



@pytest.mark.parametrize("click", [False, True], ids=["release-f9", "click-stop"])
@pytest.mark.parametrize("long_voice", [False, True], ids=["short", "over-30-seconds"])
def test_segments_keep_speech_and_preroll_across_silence(tmp_path, click, long_voice):
    previews = Queue()
    final_calls = []
    first_commit = Event()

    def transcribe(audio, hotwords, *, punctuate):
        if punctuate:
            final_calls.append(audio.copy())
            return "第一段。" if len(final_calls) == 1 else "后续轻声。"
        previews.put(audio.copy())
        return "预览"

    now = [0.0]
    service, mic, _, _ = live_service(tmp_path, transcribe, click=click, clock=lambda: now[0])
    lead = [0, 16384, 328] + [8192] * 797
    initial = [8192] * SAMPLE_RATE
    first_pause = [0] * (round(1.5 * SAMPLE_RATE) - 3)
    rest_pause = [0] * (SAMPLE_RATE // 2 + 3)
    quiet = [328, -327] * (SAMPLE_RATE // 2 * (31 if long_voice else 1))
    tail = [123, 0, -321]

    def feed(samples):
        pcm = np.asarray(samples, dtype=np.int16).reshape(-1, 1)
        mic._callback(pcm, len(pcm), None, SimpleNamespace(input_overflow=False))

    def drain_tail(capture):
        feed(tail)
        return True

    update = service.state.publish

    def observe_commit(status, **fields):
        update(status, **fields)
        if status == "recording" and fields.get("text") == "第一段。":
            first_commit.set()

    service.state.publish = observe_commit
    service._wait_for_recording_tail = drain_tail
    try:
        feed(lead + initial)
        first_preview = previews.get(timeout=3)
        np.testing.assert_array_equal(first_preview * 32768, lead + initial)
        feed(first_pause[:SAMPLE_RATE])
        assert previews.empty()
        assert service.paster.calls == [] and final_calls == []
        feed(first_pause[SAMPLE_RATE:] + rest_pause)
        assert first_commit.wait(3)
        assert service.paster.calls == []
        feed(quiet)
        expected = lead + initial + first_pause + rest_pause + quiet
        preroll = rest_pause[-SAMPLE_RATE // 4:]
        np.testing.assert_array_equal(previews.get(timeout=3) * 32768, preroll + quiet)
        assert len(final_calls) == 1 and service.history.recent(2) == []
        now[0] = len(expected) / SAMPLE_RATE
        if click:
            assert service.recording_control("stop")["status"] == "transcribing"
        else:
            service.release()
        service.worker.submit(lambda: None).result(3)
        first, last = final_calls
        np.testing.assert_array_equal(first * 32768, lead + initial + first_pause + rest_pause[:3])
        np.testing.assert_array_equal(last * 32768, preroll + quiet + tail)
        assert service.paster.calls == [("第一段。后续轻声。", (10, 20))]
        row, = service.history.recent(2)
        assert row["text"] == "第一段。后续轻声。"
    finally:
        service.stop()



def test_inline_preview_and_commit_use_itn_then_glossary_and_hide_before_paste(tmp_path):
    events = Queue()

    def transcribe(audio, hotwords, *, punctuate):
        return "v十七。" if punctuate else "v十七"

    service, mic, _, _ = live_service(tmp_path, transcribe)
    service.glossary.save({"hotwords": [], "replacements": [
        {"wrong": ["V17"], "right": "版本代号", "case_insensitive": False},
    ]})
    service.inline_preview = SimpleNamespace(update=lambda *args: events.put(args),
                                             hide=lambda: events.put(("hide",)))
    paste = service.paster.paste

    def observe_paste(text, target):
        events.put(("paste", text))
        paste(text, target)

    service.paster.paste = observe_paste
    try:
        mic.feed(0.6, 8192)
        assert events.get(timeout=3) == ((10, 20), "recording", "版本代号", ("版本代号",))
        assert service.paster.calls == []
        mic.feed(1.5, 0)
        assert events.get(timeout=3) == ((10, 20), "recording", "版本代号。", ("版本代号",))
        assert service.paster.calls == []
        assert service.history.recent(1) == []
        service.recording_control("stop")
        service.worker.submit(lambda: None).result(3)
        assert events.get(timeout=3) == ("hide",)
        assert events.get(timeout=3) == ("paste", "版本代号。")
        assert events.empty()
        row, = service.history.recent(2)
        assert row["text"] == "版本代号。"
        assert row["corrections_applied"] == [{"from": "V17", "to": "版本代号"}]
    finally:
        service.stop()


@pytest.mark.parametrize("cancel", [False, True], ids=["finish", "cancel"])
def test_inline_preview_keeps_two_pause_commits_and_the_current_draft(tmp_path, cancel):
    events = Queue()
    drafts = iter(("First", "Second", "Third"))
    finals = iter(("First.", "Second.", "Third."))

    def transcribe(audio, hotwords, *, punctuate):
        return next(finals if punctuate else drafts)

    service, mic, _, _ = live_service(tmp_path, transcribe, click=False, settings={"hotkey": "right_alt"})
    service.inline_preview = SimpleNamespace(
        update=lambda target, status, text, terms: events.put((status, text)),
        hide=lambda: events.put(("hide",)),
    )
    service.paster.paste = lambda text, target: events.put(("paste", text, target))
    session = service.live
    try:
        for draft, committed in (("First", "First."), ("First. Second", "First. Second.")):
            mic.feed(0.6, 8192)
            assert events.get(timeout=3) == ("recording", draft)
            mic.feed(1.5, 0)
            assert events.get(timeout=3) == ("recording", committed)
            assert events.empty()
        mic.feed(0.6, 8192)
        assert events.get(timeout=3) == ("recording", "First. Second. Third")
        assert service.history.recent(2) == []
        if cancel:
            assert service.recording_control("cancel")["status"] == "idle"
            assert events.get_nowait() == ("hide",)
            session.processing.result(3)
            assert service.history.recent(2) == []
        else:
            service.release().result(3)
            assert events.get_nowait() == ("transcribing", "First. Second. Third.")
            assert events.get_nowait() == ("hide",)
            assert events.get_nowait() == ("paste", "First. Second. Third.", (10, 20))
            row, = service.history.recent(2)
            assert row["text"] == "First. Second. Third."
        assert events.empty()
    finally:
        service.stop()
