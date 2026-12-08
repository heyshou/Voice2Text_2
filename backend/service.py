"""Recording, offline inference, correction and paste workflow."""
import logging
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from queue import SimpleQueue
from unicodedata import category

import numpy as np

from . import stt
from .audio import (PAUSE_SECS, SAMPLE_RATE, Microphone, SpeechEvidence, StreamingAudioBuffer,
                    WarmMicManager, WarmMicrophone)
from .downloader import PARAFORMER, PUNCTUATION, ModelDownloadManager, component_ready
from .glossary import Glossary, correct, extract_terms, read_uploaded_file_text
from .hotkey import DEFAULT_MAX_RECORDING_SECS, capture_hotkey
from .paster import PasteError
from .startup import launch_on_startup
from .state import State, now_ms
from .storage import History, SettingsStore

log = logging.getLogger(__name__)
NO_SPEECH = ("NO_SPEECH", "没有识别到语音，请靠近麦克风后重试。")
RECORDING_TAIL_SECS = 0.55
PREVIEW_INTERVAL_SAMPLES = SAMPLE_RATE * 3 // 5
OFFLINE_SOURCE = "offline_paraformer"
SILENCE_PHRASES = frozenset(("感谢观看", "谢谢观看"))


@dataclass
class StreamWork:
    kind: str
    audio: np.ndarray | None
    speech: SpeechEvidence


@dataclass
class LiveRecording:
    target: tuple | None
    started_at: float
    restore_target: bool
    split_on_pause: bool = True
    opened: Future = field(default_factory=Future)
    processing: Future | None = None
    stop_capture: threading.Event = field(default_factory=threading.Event)
    work: SimpleQueue = field(default_factory=SimpleQueue)
    preview_lock: threading.Lock = field(default_factory=threading.Lock)
    queued_preview: StreamWork | None = None
    stopped_at: float | None = None
    cancelled: bool = False
    inline_hidden: bool = False
    paste_started: bool = False
    capture_done: bool = False
    capture_error: tuple | None = None

    def offer_preview(self, audio, speech):
        with self.preview_lock:
            if self.queued_preview is not None:
                self.queued_preview.audio = audio
                self.queued_preview.speech = speech
            else:
                self.queued_preview = StreamWork("preview", audio, speech)
                self.work.put(self.queued_preview)

    def offer_commit(self, audio, speech):
        with self.preview_lock:
            if self.queued_preview is not None:
                # The final decode supersedes this preview, but must stay in FIFO order.
                self.queued_preview.audio = None
            self.queued_preview = None
            self.work.put(StreamWork("commit", audio, speech))

    def next_work(self):
        work = self.work.get()
        with self.preview_lock:
            if work is self.queued_preview:
                self.queued_preview = None
        return work


def join_transcripts(before, after):
    if (before and after and before[-1].isascii() and after[0].isascii()
            and (before[-1].isalnum() or before[-1] in ".,;:!?") and after[0].isalnum()):
        return before + " " + after
    return before + after


def merge_recognition(committed, recognition, text):
    source = committed.get("source")
    committed.update(
        text=text,
        raw_text=join_transcripts(committed.get("raw_text", ""), recognition["raw_text"]),
        corrections_applied=committed.get("corrections_applied", []) + recognition["corrections_applied"],
        source=source if source == "fallback_offline" else recognition["source"],
    )


class Service:
    def __init__(self, root: Path, *, desktop=None, paster=None,
                 microphone=Microphone, clock=time.monotonic, display_secs=1.5,
                 max_recording_secs=DEFAULT_MAX_RECORDING_SECS):
        if not 1 <= max_recording_secs <= 600:
            raise ValueError("最大录音时长必须为 1 到 600 秒。")
        self.root = root
        self.models_dir = root / "models"
        self.downloader = ModelDownloadManager(self.models_dir)
        self.logs_dir = root / "logs"
        self.state = State()
        self.glossary = Glossary(root / "config/glossary.yaml")
        self.settings = SettingsStore(root / "config/settings.local.yaml")
        self.history = History(root / "config/history.json")
        self.desktop, self.paster = desktop, paster
        self.inline_preview = None
        self.resize_window = None
        self.resize_window_content = None
        self.microphone, self.clock, self.display_secs = microphone, clock, display_secs
        self.max_recording_secs = max_recording_secs
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="speech")
        self.capture_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="capture")
        self.stopping = threading.Event()
        self.tail_interrupted = threading.Event()
        self.recording_lock = threading.Lock()
        self.starting = False
        self.releasing = False
        self.recording_deadline = None
        self.cancel_requested = False
        self.capture = None
        self.timer = None
        self.started_at = 0.0
        self.target = None
        self.last_external_target = None
        self.click_recording = False
        self.live = None
        self.stt = None
        self._engine_lock = threading.Lock()
        self._mic_settings_lock = threading.Lock()
        self.warm_mic = None
        if desktop is not None and microphone is Microphone:
            self.warm_mic = WarmMicManager()
            settings = self.settings.snapshot()
            self.warm_mic.configure(settings.mic_warm_standby, settings.input_device)

    def set_window_mode(self, mode):
        if mode not in ("compact", "expanded"):
            raise ValueError("窗口模式必须为 compact 或 expanded。")
        resize = self.resize_window
        if resize is None or self.stopping.is_set():
            raise RuntimeError("语音窗口尚未就绪。")
        width, height = resize(mode)
        return {"mode": mode, "width": width, "height": height}

    def set_window_size(self, height, width=None):
        resize = self.resize_window_content
        if resize is None or self.stopping.is_set():
            raise RuntimeError("语音窗口尚未就绪。")
        width, height = resize(height, width)
        return {"width": width, "height": height}

    def extract_glossary(self, text):
        data, _ = self.glossary.snapshot()
        return extract_terms(text, data.hotwords)

    def extract_glossary_files(self, files):
        processed_files, skipped_files, texts = [], [], []
        for filename, payload in files:
            text = read_uploaded_file_text(filename, payload) if payload is not None else None
            if text is None:
                skipped_files.append(filename)
            else:
                processed_files.append(filename)
                texts.append(text)
        return self.extract_glossary("\n\n".join(texts)) | {
            "processed_files": processed_files, "skipped_files": skipped_files,
        }

    def capture_hotkey(self):
        if self.desktop is None:
            raise RuntimeError("请启动 Voice2Text 桌面窗口后再录制快捷键。")
        return capture_hotkey(self.desktop.key_down)

    def settings_payload(self, settings=None):
        settings = settings if settings is not None else self.settings.snapshot()
        return settings.model_dump() | {"model_ready": component_ready(self.models_dir, PARAFORMER)}

    def update_settings(self, patch):
        with self._mic_settings_lock:
            previous = self.settings.snapshot()
            settings = self.settings.update(
                patch, apply_startup=lambda enabled: launch_on_startup(enabled, self.root),
            )
            if (self.warm_mic is not None and not self.stopping.is_set()
                    and (settings.mic_warm_standby != previous.mic_warm_standby
                         or settings.input_device != previous.input_device)):
                self.warm_mic.configure(settings.mic_warm_standby, settings.input_device)
        return self.settings_payload(settings)

    def models_payload(self):
        return self.downloader.models()

    def runtime_payload(self):
        directory = self.models_dir.resolve() / stt.PARAFORMER_DIR
        ready = component_ready(self.models_dir, PARAFORMER)
        punct_ready = component_ready(self.models_dir, PUNCTUATION)
        return {
            "stt_engine": stt.ENGINE,
            "model_ready": ready,
            "model_dir": str(directory),
            "active_device": "cpu",
            "download_hint": None if ready and punct_ready else "请在设置页下载离线识别与标点模型。",
            "engines": {stt.ENGINE: {
                "ready": ready, "punct_ready": punct_ready, "label": stt.LABEL,
                "model_dir": str(directory),
                "punct_dir": str(self.models_dir.resolve() / stt.PUNCT_DIR),
                "device": "cpu",
            }},
        }

    def engine(self):
        with self._engine_lock:
            if self.stt is None:
                self.stt = stt.create_stt_engine(self.models_dir)
            return self.stt

    def track_external_target(self):
        target = self.desktop.external_target()
        if target is not None:
            with self.recording_lock:
                self.last_external_target = target

    def recording_control(self, action):
        with self.recording_lock:
            status = self.state.snapshot()["status"]
            if action == "toggle":
                action = "stop" if status == "recording" else "start"
            if action == "start":
                self._request_start(click=True)
            elif not self.stopping.is_set():
                if self.live is not None:
                    if action == "stop" and status == "recording":
                        self._finish_live(self.live)
                    elif (action == "cancel" and status in ("recording", "transcribing")
                          and not self.live.paste_started):
                        self._cancel_live()
                elif status == "recording" or (status == "transcribing" and self.releasing):
                    if action == "stop" and status == "recording":
                        self._request_finish(show_transcribing=True)
                    elif action == "cancel" and self.recording_deadline is not None:
                        self._disarm_deadline()
                        self.cancel_requested = True
                        self.tail_interrupted.set()
                        self.state.publish("idle")
                        self.worker.submit(self._cancel, False)
            return self.state.snapshot()

    def press(self):
        with self.recording_lock:
            return self._request_start(click=False)

    def hotkey_recording(self):
        with self.recording_lock:
            return (not self.click_recording and not self.releasing
                    and self.state.snapshot()["status"] == "recording")

    def _request_start(self, *, click):
        if (self.live is not None or self.cancel_requested or self.stopping.is_set()
                or self.state.snapshot()["status"] not in ("idle", "pasted", "error")):
            return
        if click and (self.desktop is None or self.paster is None):
            self._error("RECORDING_UNAVAILABLE", "请启动 Voice2Text 桌面窗口后再录音。")
            return
        live = click or (self.paster is not None and callable(getattr(self.microphone, "drain", None)))
        target = self.last_external_target if click else None
        if live and not click and self.desktop is not None:
            try:
                target = self.desktop.target()
            except Exception:
                log.exception("Could not locate the recording target")
                self._error("RECORDING_UNAVAILABLE", "无法获取输入窗口，请返回目标应用后重试。")
                return
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        self.click_recording = click
        self.target = target
        self.starting = not live
        self.releasing = False
        self.tail_interrupted.clear()
        started_at = self.clock()
        self.started_at = started_at
        self.state.publish("recording")
        # The audio deadline survives key-up while the worker waits on a driver.
        self.recording_deadline = threading.Timer(self.max_recording_secs, self._deadline_expired)
        self.recording_deadline.daemon = True
        self.recording_deadline.start()
        if live:
            settings = self.settings.snapshot()
            self.live = session = LiveRecording(target, started_at, restore_target=click,
                                                split_on_pause=settings.streaming_paste)
            self._show_inline(session, "recording", "")
            session.opened.set_running_or_notify_cancel()
            session.processing = self.worker.submit(self._process_live, session)
            self.capture_worker.submit(self._capture_live, session)
            return session.opened
        return self.worker.submit(self._start, started_at)

    def release(self):
        with self.recording_lock:
            if not self.click_recording:
                if self.live is not None:
                    return self._finish_live(self.live)
                return self._request_finish()

    def _finish_live(self, session):
        if self.stopping.is_set() or session.stop_capture.is_set():
            return
        stopped_at = self.clock()
        elapsed = stopped_at - session.started_at
        if elapsed >= self.max_recording_secs:
            self._cancel_live(timed_out=True)
        else:
            session.stopped_at = stopped_at
            self._publish_transcribing(session)
            session.stop_capture.set()
        return session.processing

    def _request_finish(self, *, show_transcribing=False):
        if self.stopping.is_set() or self.releasing or self.recording_deadline is None:
            return
        self.releasing = True
        at = self.clock()
        if show_transcribing:
            self.state.publish("transcribing", duration_ms=max(0, round((at - self.started_at) * 1000)))
        return self.worker.submit(self._finish, at, restore_target=show_transcribing)

    def cancel(self):
        with self.recording_lock:
            if not self.click_recording:
                if self.live is not None:
                    session = self.live
                    if not session.cancelled and not session.paste_started and not self.stopping.is_set():
                        self._cancel_live(timed_out=True)
                    return session.processing
                return self._request_timeout()

    def _deadline_expired(self):
        with self.recording_lock:
            if self.recording_deadline is threading.current_thread():
                self._request_timeout()

    def _request_timeout(self):
        if self.stopping.is_set() or self.recording_deadline is None:
            return
        if self.live is not None:
            self._cancel_live(timed_out=True)
            return
        self._mark_timeout()
        return self.worker.submit(self._cancel, self.starting or self.releasing)

    def _disarm_deadline(self):
        if self.recording_deadline is not None:
            self.recording_deadline.cancel()
            self.recording_deadline = None

    def _mark_timeout(self):
        self._disarm_deadline()
        self.cancel_requested = True
        self.tail_interrupted.set()
        self._error("RECORDING_TIMEOUT", "录音已达到时长上限并取消。请松开热键后重新录音。")

    def _cancel(self, return_to_idle):
        capture, self.capture = self.capture, None
        try:
            if capture is not None:
                capture.close()
        except Exception:
            log.exception("Cancelled microphone failed to close")
            return_to_idle = False
        finally:
            with self.recording_lock:
                self.cancel_requested = False
                if return_to_idle:
                    self.state.publish("idle")

    def _error(self, code, message, **fields):
        self.state.publish("error", error_code=code, error_message=message, **fields)

    def _level(self, started, level, session=None):
        with self.recording_lock:
            if session is not None and self.live is not session:
                return
            elapsed_ms = round((self.clock() - started) * 1000)
            self.state.publish(
                "recording", only_if="recording", level=level,
                duration_ms=min(self.max_recording_secs * 1000, max(0, elapsed_ms)),
                **self._current_transcript(),
            )

    def _current_transcript(self):
        state = self.state.snapshot()
        return {key: state[key] for key in ("text", "raw_text", "corrections_applied", "source")}

    def _publish_transcribing(self, session):
        end = session.stopped_at if session.stopped_at is not None else self.clock()
        self.state.publish("transcribing", duration_ms=max(0, round((end - session.started_at) * 1000)),
                           **self._current_transcript())

    def _cancel_live(self, *, timed_out=False):
        session = self.live
        self._disarm_deadline()
        session.cancelled = True
        self._hide_inline(session)
        self.tail_interrupted.set()
        session.stop_capture.set()
        if session.capture_done:
            self.live = None
        if timed_out:
            self._error("RECORDING_TIMEOUT", "录音已达到时长上限并取消。请重新录音。",
                        **self._current_transcript())
        else:
            self.state.publish("idle")

    def _open_microphone(self, callback):
        if self.warm_mic is not None:
            with self._mic_settings_lock:
                selected = self.settings.snapshot().input_device
                return self.warm_mic.acquire(callback, self.max_recording_secs, input_device=selected)
        selected = self.settings.snapshot().input_device
        options = {"input_device": selected} if selected is not None else {}
        return self.microphone(callback, self.max_recording_secs, **options)

    def _wait_for_recording_tail(self, capture):
        # An injected capture has no hardware buffer to flush.
        if type(capture) in (Microphone, WarmMicrophone):
            return not self.tail_interrupted.wait(RECORDING_TAIL_SECS)
        return not self.tail_interrupted.is_set()

    def _capture_stream(self, capture, session):
        window = StreamingAudioBuffer(noise_floor=getattr(capture, "noise_floor", None))
        last_preview_at = last_preview_voiced = 0

        def commit_window():
            nonlocal last_preview_at, last_preview_voiced
            if window.has_speech and window.evidence.can_decode:
                session.offer_commit(window.window_audio(), window.evidence)
            window.reset_window()
            last_preview_at = last_preview_voiced = 0

        def queue_audio(audio, *, final=False):
            nonlocal last_preview_at, last_preview_voiced
            for _ in window.feed(audio, final=final):
                if session.cancelled or self.stopping.is_set():
                    return False
                if session.split_on_pause and window.trailing_silence_secs >= PAUSE_SECS:
                    commit_window()
            if final:
                commit_window()
            elif (window.has_speech and window.voiced_samples > last_preview_voiced
                    and window.window_samples - last_preview_at >= PREVIEW_INTERVAL_SAMPLES
                    and window.evidence.can_decode):
                session.offer_preview(window.window_audio(), window.evidence)
                last_preview_at = window.window_samples
                last_preview_voiced = window.voiced_samples
            return True

        while not session.stop_capture.wait(0.05):
            if not queue_audio(capture.drain()):
                return False

        if session.cancelled or session.stopped_at is None or self.stopping.is_set():
            return False
        if not self._wait_for_recording_tail(capture):
            return False
        queue_audio(capture.finish(), final=True)
        return True

    def _capture_live(self, session):
        capture = None
        opened = False
        try:
            if session.stop_capture.is_set() and session.stopped_at is None:
                return
            if session.restore_target and session.target is not None:
                try:
                    self.desktop.activate_target(session.target)
                except Exception:
                    log.warning("Could not return focus at recording start", exc_info=True)
            if session.stop_capture.is_set() and session.stopped_at is None:
                return
            capture = self._open_microphone(lambda level: self._level(session.started_at, level, session))
            capture.start()
            opened = True
            session.opened.set_result(None)
            if callable(getattr(capture, "drain", None)):
                if self._capture_stream(capture, session):
                    capture = None
            else:
                session.stop_capture.wait()
                if (not session.cancelled and session.stopped_at is not None and not self.stopping.is_set()
                        and self._wait_for_recording_tail(capture)):
                    audio = capture.finish()
                    window = StreamingAudioBuffer(noise_floor=getattr(capture, "noise_floor", None))
                    for _ in window.feed(audio, final=True):
                        pass
                    if window.has_speech and window.evidence.can_decode:
                        session.offer_commit(window.window_audio(), window.evidence)
                    capture = None
        except Exception:
            log.exception("Live microphone capture failed")
            message = ("无法读取录音，请检查麦克风和音频设备后重试。" if opened
                       else "无法打开麦克风，请检查设备连接和 Windows 麦克风权限。")
            session.capture_error = ("MICROPHONE_UNAVAILABLE", message)
        finally:
            try:
                if capture is not None:
                    capture.close()
            except Exception:
                log.exception("Live microphone failed to close")
                if session.capture_error is None:
                    session.capture_error = ("MICROPHONE_UNAVAILABLE", "无法关闭麦克风，请检查音频设备。")
            finally:
                with self.recording_lock:
                    session.capture_done = True
                    if self.live is session:
                        self._disarm_deadline()
                        if session.cancelled:
                            self.live = None
                        elif self.state.snapshot()["status"] == "recording":
                            self._publish_transcribing(session)
                session.work.put(None)
                if not session.opened.done():
                    session.opened.set_result(None)

    def _show_inline(self, session, status, text):
        if self.inline_preview is not None:
            terms = ()
            if text:
                glossary, _ = self.glossary.snapshot()
                terms = tuple(glossary.hotwords) + tuple(rule.right for rule in glossary.replacements)
            self.inline_preview.update(session.target, status, text, terms)

    def _hide_inline(self, session):
        if session.inline_hidden:
            return
        session.inline_hidden = True
        if self.inline_preview is not None:
            return self.inline_preview.hide()

    def _process_live(self, session):
        committed = {}
        error = None
        while (work := session.next_work()) is not None:
            if session.cancelled or self.stopping.is_set() or error is not None or session.capture_error:
                continue
            preview = work.kind == "preview"
            if preview and (work.audio is None or session.stop_capture.is_set()):
                continue
            try:
                recognition = self._recognize(work.audio, self.settings.snapshot(), punctuate=not preview,
                                              speech=work.speech)
            except Exception as exc:
                if preview:
                    log.debug("Preview failed; continuing capture", exc_info=True)
                    continue
                error = self._transcription_error(exc)
                session.stop_capture.set()
                continue

            with self.recording_lock:
                if self.live is not session or session.cancelled or self.stopping.is_set():
                    continue
                state = self.state.snapshot()
                if preview:
                    if session.stop_capture.is_set():
                        continue
                    fields = committed | {
                        "text": join_transcripts(committed.get("text", ""), recognition.get("text", "")),
                        "source": committed.get("source") or recognition.get("source"),
                    }
                else:
                    if recognition:
                        text = join_transcripts(committed.get("text", ""), recognition["text"])
                        merge_recognition(committed, recognition, text)
                    fields = committed
                status = state["status"]
                self._show_inline(session, status, fields.get("text", ""))
                if status == "recording":
                    self.state.publish(status, level=state["level"],
                                       duration_ms=state["duration_ms"], **fields)

        with self.recording_lock:
            if self.live is not session or session.cancelled or self.stopping.is_set():
                return
            fields = committed | {"duration_ms": self.state.snapshot()["duration_ms"]}
            error = error or session.capture_error
            if self._hide_inline(session) is False and committed and error is None:
                error = ("PREVIEW_HIDE_TIMEOUT", "预览窗口未及时关闭，可复制识别文本后手动粘贴。")

        if committed and error is None:
            try:
                self._paste(committed["text"], session.target,
                            restore_target=session.restore_target, session=session)
            except Exception as exc:
                error = self._transcription_error(exc)

        with self.recording_lock:
            if self.live is not session or session.cancelled:
                return
            self.live = None
            if self.stopping.is_set() and not session.paste_started:
                return
            if committed and not self._write_history(fields):
                return
            if self.stopping.is_set():
                return
            if error is not None or not committed:
                self._error(*(error or NO_SPEECH), **fields)
            else:
                self._display_pasted(fields)

    def _start(self, at):
        failure = False
        try:
            if self.stopping.is_set() or self.cancel_requested:
                return
            if not self.click_recording and self.desktop is not None:
                self.target = self.desktop.target()
            self.capture = self._open_microphone(lambda level: self._level(at, level))
            if not self.cancel_requested and not self.stopping.is_set():
                self.capture.start()
        except Exception:
            failure = True
            log.exception("Microphone initialization failed")
            try:
                if self.capture is not None:
                    self.capture.close()
            finally:
                self.capture = None
        finally:
            with self.recording_lock:
                self.starting = False
                if failure and not self.cancel_requested:
                    self._disarm_deadline()
                    self._error("MICROPHONE_UNAVAILABLE", "无法打开麦克风，请检查设备连接和 Windows 麦克风权限。")

    def _finish(self, at, *, restore_target):
        if self.capture is None:
            return
        elapsed = at - self.started_at
        duration = max(0, round(elapsed * 1000))
        timed_out = elapsed >= self.max_recording_secs
        discard = self.stopping.is_set()
        with self.recording_lock:
            if self.cancel_requested:
                return
            if timed_out:
                self._mark_timeout()
            elif not discard and self.state.snapshot()["status"] == "recording":
                self.state.publish("transcribing", duration_ms=duration)
        if timed_out:
            self._cancel(return_to_idle=True)
            return
        if not discard and not self._wait_for_recording_tail(self.capture):
            return
        capture, self.capture = self.capture, None
        failed = False
        try:
            if discard:
                capture.close()
            else:
                audio = capture.finish()
        except Exception:
            failed = True
            log.exception("Microphone capture failed")
        with self.recording_lock:
            if self.cancel_requested:
                return
            self._disarm_deadline()
            if failed:
                self._error("MICROPHONE_UNAVAILABLE", "无法读取录音，请检查麦克风和音频设备后重试。")
                return
            if discard:
                self.state.publish("idle")
                return
        fields = {"duration_ms": duration}
        error = self._segment(audio, self.target, fields, restore_target=restore_target,
                              noise_floor=getattr(capture, "noise_floor", None))
        if self.stopping.is_set():
            return
        if error is not None:
            self._error(*error, **(fields if "text" in fields else {}))
            return
        if "text" not in fields:
            self._error(*NO_SPEECH)
            return
        if self._write_history(fields):
            with self.recording_lock:
                self._display_pasted(fields)

    def _cloud_text(self, settings, hotwords, **content):
        try:
            from .cloud import enhance

            return enhance(settings, hotwords, **content)
        except Exception as exc:
            # Network exceptions can carry request URLs, credentials or transcripts.
            log.warning("Cloud %s unavailable (%s); using local transcription",
                        settings.cloud_mode, type(exc).__name__)
            return None

    def _recognize(self, audio, settings, *, punctuate=True, speech=None, noise_floor=None):
        if speech is None:
            window = StreamingAudioBuffer(noise_floor=noise_floor)
            for _ in window.feed(audio, final=True):
                pass
            speech = window.evidence
        # Each submission represents a fresh window. Empty or repeated results
        # cannot reach paste on the strength of voice from an earlier window.
        if not speech.has_speech or not speech.can_decode:
            return {}
        glossary, rules, builtin_hotwords, builtin_rules = self.glossary.correction_snapshot()
        raw = None
        cloud = punctuate and settings.cloud_enabled
        source = "fallback_offline" if cloud else OFFLINE_SOURCE
        if cloud and settings.cloud_mode == "stt":
            raw = self._cloud_text(settings, glossary.hotwords, audio=audio)
            if raw:
                source = "cloud_stt"
        if not raw:
            raw = self.engine().transcribe(audio, glossary.hotwords, punctuate=punctuate).strip()
        significant = "".join(ch for ch in raw if not ch.isspace() and not category(ch).startswith("P"))
        if not significant:
            return {}
        if (source != "cloud_stt" and significant in SILENCE_PHRASES
                and speech.voiced_samples < SAMPLE_RATE // 4 and speech.peak_over_threshold < 2.5):
            return {}
        try:
            from .itn import normalize_local_itn
        except ImportError:
            normalized = raw
        else:
            normalized = normalize_local_itn(raw)
        corrected, corrections = correct(normalized, rules, glossary.hotwords, builtin_hotwords, builtin_rules)
        if corrected and cloud and settings.cloud_mode == "llm_polish":
            polished = self._cloud_text(settings, glossary.hotwords, text=corrected)
            if polished:
                corrected = polished
                source = "cloud_polish"
        if not any(not ch.isspace() and not category(ch).startswith("P") for ch in corrected):
            return {}
        return {"text": corrected, "raw_text": raw, "corrections_applied": corrections, "source": source}

    def _paste(self, text, target, *, restore_target, session=None):
        if self.stopping.is_set() or (session is not None and session.cancelled):
            return False
        if restore_target and self.desktop.target() != target:
            self.desktop.activate_target(target)
        # Admit the paste after restoring focus so cancellation can win while activation waits.
        with self.recording_lock:
            if self.stopping.is_set() or (session is not None and session.cancelled):
                return False
            if session is not None:
                session.paste_started = True
        self.paster.paste(text, target)
        return True

    def _segment(self, audio, target, fields, *, restore_target, session=None, noise_floor=None):
        recognition = {}
        try:
            recognition = self._recognize(audio, self.settings.snapshot(), noise_floor=noise_floor)
            if recognition and self._paste(recognition["text"], target, restore_target=restore_target, session=session):
                fields.update(recognition)
        except Exception as exc:
            # Preserve the whole transcript for recovery when the paste fails.
            if session is not None:
                fields.update(recognition)
            return self._transcription_error(exc)

    def _transcription_error(self, exc):
        if isinstance(exc, stt.ModelNotFound):
            return "MODEL_NOT_FOUND", "本地模型缺失，请在设置页下载所选模型。"
        if isinstance(exc, PasteError):
            return exc.code, str(exc)
        log.exception("Transcription or paste failed")
        return "TRANSCRIPTION_OR_PASTE_FAILED", "识别或上屏失败，请检查本地模型、设备设置和剪贴板后重试。"

    def _write_history(self, fields):
        try:
            self.history.add({"id": str(uuid.uuid4()), "timestamp": now_ms(), **fields})
        except OSError:
            log.exception("Text was pasted but local history could not be written")
            self._error("HISTORY_WRITE_FAILED", "历史记录保存失败，请检查项目目录的写入权限。", **fields)
            return False
        return True

    def _display_pasted(self, fields):
        self.state.publish("pasted", **fields)
        self.timer = threading.Timer(self.display_secs, self._clear_pasted)
        self.timer.daemon = True
        self.timer.start()

    def _clear_pasted(self):
        with self.recording_lock:
            if self.timer is threading.current_thread():
                self.timer = None
                self.state.publish("idle", only_if="pasted")

    def request_shutdown(self):
        with self.recording_lock:
            self.stopping.set()
            self.tail_interrupted.set()
            self._disarm_deadline()
            if self.live is not None:
                self._hide_inline(self.live)
                self.live.stop_capture.set()

    def stop(self):
        self.request_shutdown()
        if self.warm_mic is not None:
            with self._mic_settings_lock:
                self.warm_mic.close()
        self.downloader.stop()
        self.capture_worker.shutdown(wait=True)
        self.worker.shutdown(wait=True, cancel_futures=True)
        if self.timer is not None:
            self.timer.cancel()
        if self.capture is not None:
            self.capture.close()
