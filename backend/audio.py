"""Capture 16 kHz mono PCM and report RMS levels."""
from collections import deque
from dataclasses import dataclass
import logging
import threading

import numpy as np

SAMPLE_RATE = 16000
PCM_BLOCK_SIZE = SAMPLE_RATE // 20
PREROLL_THRESHOLD = 0.006
WARM_RING_FRAMES = 20
MAX_NOISE_FLOOR = 0.03
PRE_ROLL_FRAMES = 5  # 250 ms
PAUSE_SECS = 1.5
# Onset/hold gate. The onset cutoff tracks the measured floor but stays pinned inside
# the human-voice band, and the hold cutoff keeps lightly voiced speech alive after
# onset. The floor only moves while no speech is open, so light syllables can never
# be absorbed into it and push the cutoff up until real speech is cut off.
ONSET_CEILING = 0.022
ONSET_MARGIN = 1.1  # a stationary standby ring is never an onset
HOLD_FLOOR = 0.004
HOLD_RATIO = 0.55
COLD_START_LEVEL = 0.010
QUIET_LEVEL_MAX = 0.015
QUIET_ONSET_RATIO = 0.75
NOISE_FLOOR_FALL_STEP = 0.03
NOISE_FLOOR_RISE_STEP = 0.01
log = logging.getLogger(__name__)


def list_input_devices():
    """Return PortAudio input IDs and the current system default."""
    empty = {"default_id": None, "devices": []}
    try:
        import sounddevice as sd

        default = sd.default.device[0]
        devices = [
            {"id": str(index), "name": device["name"], "is_default": index == default,
             "sample_rate": round(device["default_samplerate"])}
            for index, device in enumerate(sd.query_devices())
            if device["max_input_channels"] > 0
        ]
    except Exception:
        log.exception("Could not enumerate input devices")
        return empty
    return {"default_id": next((device["id"] for device in devices if device["is_default"]), None),
            "devices": devices}


def rms_level(samples) -> float:
    normalized = samples.astype(np.float64) / 32768.0
    return float(np.clip(np.sqrt(np.mean(normalized ** 2)), 0.0, 1.0)) if samples.size else 0.0


def _noise_floor(levels):
    if levels:
        floor = float(np.percentile(levels, 20))
        if floor <= MAX_NOISE_FLOOR:
            return floor
    return None


def _speech_threshold(noise_floor, minimum=PREROLL_THRESHOLD):
    """Onset cutoff for a measured floor, capped inside the human-voice band."""
    floor = noise_floor or 0.0
    return max(minimum, min(ONSET_CEILING, floor * 1.8 + 0.0035), floor * ONSET_MARGIN)


def _hold_threshold(onset_cutoff):
    """Hysteresis cutoff that keeps lightly voiced speech alive after onset."""
    return max(HOLD_FLOOR, onset_cutoff * HOLD_RATIO)


def extract_smart_preroll(ring_frames, *, threshold=PREROLL_THRESHOLD, max_frames=WARM_RING_FRAMES,
                          silence_gap_frames=3, pad_frames=3) -> list[np.ndarray]:
    """Select pre-start audio using a fresh estimate from the standby ring."""
    if max_frames <= 0:
        return []
    frames = list(ring_frames)[-max_frames:]
    levels = [rms_level(frame) for frame in frames]
    cutoff = _speech_threshold(_noise_floor(levels), threshold)
    if not any(level >= cutoff for level in levels[-silence_gap_frames:]):
        return []

    silence = 0
    onset = len(frames)
    for index in range(len(frames) - 1, -1, -1):
        if levels[index] >= cutoff:
            silence = 0
            onset = index
        else:
            silence += 1
            if silence == silence_gap_frames:
                break
    return [frame.copy() for frame in frames[max(0, onset - pad_frames):]]


class _VoiceFrames:
    def __init__(self, noise_floor):
        self.pending = np.empty(0, dtype=np.float32)
        self.noise_floor = noise_floor
        self.speaking = False

    def reset(self):
        """Forget that a window was open; the measured floor is kept."""
        self.speaking = False

    def _track_floor(self, level, onset_cutoff):
        # The floor may only move in a genuinely quiet moment: while speech is open it
        # stays frozen, so a phrase's own light syllables cannot be absorbed into it.
        if self.noise_floor is None or self.speaking:
            return
        if level >= onset_cutoff * QUIET_ONSET_RATIO or level > QUIET_LEVEL_MAX:
            return
        # Follow quiet values down quickly and creep up slowly.
        step = NOISE_FLOOR_FALL_STEP if level < self.noise_floor else NOISE_FLOOR_RISE_STEP
        self.noise_floor += step * (level - self.noise_floor)

    def feed(self, audio, *, final=False):
        if self.pending.size:
            audio = np.concatenate((self.pending, audio))
        end = audio.size if final else audio.size // PCM_BLOCK_SIZE * PCM_BLOCK_SIZE
        self.pending = audio[end:].copy()
        for start in range(0, end, PCM_BLOCK_SIZE):
            block = audio[start:min(start + PCM_BLOCK_SIZE, end)]
            level = float(np.sqrt(np.mean(block ** 2)))
            if self.noise_floor is None and level <= COLD_START_LEVEL:
                # Bootstrap cold capture from quiet startup audio. Louder onsets
                # keep the minimum threshold so their first frame is preserved.
                self.noise_floor = level
            onset_cutoff = _speech_threshold(self.noise_floor)
            cutoff = _hold_threshold(onset_cutoff) if self.speaking else onset_cutoff
            voiced = level >= cutoff
            if voiced:
                self.speaking = True
            self._track_floor(level, onset_cutoff)
            yield block, level / onset_cutoff, voiced


@dataclass(frozen=True)
class SpeechEvidence:
    voiced_samples: int
    peak_over_threshold: float

    @property
    def has_speech(self):
        return self.voiced_samples > 0

    @property
    def can_decode(self):
        # Require sustained voice, with a shorter path for a distinct short word.
        return (self.voiced_samples >= SAMPLE_RATE // 4
                or (self.voiced_samples >= SAMPLE_RATE // 10 and self.peak_over_threshold >= 1.5))


class StreamingAudioBuffer:
    """Track voice evidence and retain the PCM around each speech window."""

    def __init__(self, *, noise_floor=None):
        self.frames = _VoiceFrames(noise_floor)
        self.pre_roll = deque(maxlen=PRE_ROLL_FRAMES)
        self.reset_window()

    def feed(self, audio, *, final=False):
        for block, strength, voiced in self.frames.feed(audio, final=final):
            if voiced:
                if not self.has_speech:
                    self.blocks.extend(self.pre_roll)
                    self.pre_roll.clear()
                self.voiced_samples += block.size
                self.peak_over_threshold = max(self.peak_over_threshold, strength)
                self.silent_samples = 0
            elif not self.has_speech:
                self.pre_roll.append(block.copy())
                continue
            else:
                self.silent_samples += block.size
            self.blocks.append(block)
            self.window_samples += block.size
            yield

    @property
    def has_speech(self):
        return self.voiced_samples > 0

    @property
    def trailing_silence_secs(self):
        return self.silent_samples / SAMPLE_RATE

    @property
    def evidence(self):
        return SpeechEvidence(self.voiced_samples, self.peak_over_threshold)

    def window_audio(self):
        return np.concatenate(self.blocks)

    def reset_window(self):
        self.blocks = []
        self.voiced_samples = self.silent_samples = self.window_samples = 0
        self.peak_over_threshold = 0.0
        self.frames.reset()


class Microphone:
    def __init__(self, on_level, max_recording_secs, *, input_device=None):
        self.on_level = on_level
        self.input_device = input_device
        self.stream = None
        self.noise_floor = None
        self.blocks = []
        self.buffer_lock = threading.Lock()
        self.samples_remaining = int(SAMPLE_RATE * max_recording_secs)
        self.failed = threading.Event()

    def _callback(self, samples, frames, time_info, status):
        if status.input_overflow:
            self.failed.set()
        chunk = self._buffer_samples(samples)
        if chunk is not None:
            self.on_level(rms_level(chunk))

    def _buffer_samples(self, samples):
        with self.buffer_lock:
            count = min(self.samples_remaining, len(samples))
            if count:
                chunk = samples[:count, 0].copy()
                self.samples_remaining -= count
                self.blocks.append(chunk)
                return chunk

    def start(self):
        import sounddevice as sd

        if self.input_device is not None:
            try:
                device = int(self.input_device)
                if device < 0:
                    raise ValueError("Invalid PortAudio input device ID")
                self._open(sd, device)
                return
            except (ValueError, sd.PortAudioError):
                log.warning("Input device %r unavailable, trying the default", self.input_device,
                            exc_info=True)
        self._open(sd, None)

    def _open(self, sd, device):
        self.stream = _start_input_stream(sd, device, self._callback)

    def close(self):
        if self.stream is not None:
            try:
                self.stream.close()
            finally:
                self.stream = None

    def finish(self):
        self.close()
        return self.drain()

    def drain(self):
        """Take buffered audio without stopping capture or resetting its sample budget."""
        with self.buffer_lock:
            blocks, self.blocks = self.blocks, []
        if self.failed.is_set():
            raise RuntimeError("PCM input overflow")
        if not blocks:
            return np.empty(0, dtype=np.float32)
        return np.concatenate(blocks).astype(np.float32) / 32768.0


def _start_input_stream(sd, device, callback):
    stream = sd.InputStream(
        device=device, samplerate=SAMPLE_RATE, channels=1, dtype="int16",
        blocksize=PCM_BLOCK_SIZE, callback=callback,
    )
    try:
        stream.start()
    except BaseException:
        try:
            stream.close()
        except Exception:
            log.warning("Could not close microphone after failed start", exc_info=True)
        raise
    return stream


class WarmMicrophone(Microphone):
    """A recording session on the manager's already-running input stream."""

    def __init__(self, manager, on_level, max_recording_secs, input_device):
        super().__init__(on_level, max_recording_secs, input_device=input_device)
        self._manager = manager
        self.interrupted = threading.Event()

    def start(self):
        # The manager routes frames to this session as soon as it is acquired.
        pass

    def close(self):
        self._manager._release(self)

    def drain(self):
        if self.interrupted.is_set():
            raise RuntimeError("Microphone stream changed during recording")
        return super().drain()


class WarmMicManager:
    def __init__(self):
        self._lifecycle_lock = threading.Lock()
        self._capture_lock = threading.Lock()
        self._ring = None
        self._capture = None
        self._stream = None
        self._input_device = None

    def configure(self, enabled: bool, input_device: str | None):
        with self._lifecycle_lock:
            if enabled and input_device == self._input_device and self._stream_active():
                return
            self._close_stream()
            if not enabled:
                return

            ring = deque(maxlen=WARM_RING_FRAMES)
            with self._capture_lock:
                self._ring = ring
            try:
                import sounddevice as sd

                device = None if input_device is None else int(input_device)
                if device is not None and device < 0:
                    raise ValueError("Invalid PortAudio input device ID")
                self._stream = _start_input_stream(
                    sd, device, lambda samples, frames, time_info, status:
                    self._on_samples(ring, samples, status),
                )
                self._input_device = input_device
            except Exception:
                self._close_stream()
                log.warning("Could not start microphone warm standby", exc_info=True)

    def acquire(self, on_level, max_recording_secs, input_device=None):
        with self._lifecycle_lock:
            if self._stream is not None:
                if not self._stream_active():
                    self._close_stream()
                elif input_device == self._input_device:
                    with self._capture_lock:
                        if self._capture is not None:
                            raise RuntimeError("Warm microphone is already recording")
                        capture = WarmMicrophone(self, on_level, max_recording_secs, input_device)
                        capture.noise_floor = _noise_floor([rms_level(frame) for frame in self._ring])
                        capture.blocks = extract_smart_preroll(self._ring)
                        self._ring.clear()
                        self._capture = capture
                        return capture
        return Microphone(on_level, max_recording_secs, input_device=input_device)

    def close(self):
        with self._lifecycle_lock:
            self._close_stream()

    def _stream_active(self):
        try:
            return self._stream is not None and self._stream.active
        except Exception:
            log.warning("Could not check warm microphone stream", exc_info=True)
            return False

    def _close_stream(self):
        with self._capture_lock:
            if self._capture is not None:
                self._capture.interrupted.set()
                self._capture = None
            self._ring = None
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.close()
            except Exception:
                log.warning("Could not close warm microphone stream", exc_info=True)

    def _release(self, capture):
        with self._capture_lock:
            if self._capture is capture:
                self._capture = None

    def _on_samples(self, ring, samples, status):
        with self._capture_lock:
            # Ignore callbacks from a stream being closed or replaced.
            if self._ring is not ring:
                return
            capture = self._capture
            if capture is None:
                if status.input_overflow:
                    ring.clear()
                ring.append(samples[:, 0].copy())
                return
            if status.input_overflow:
                capture.failed.set()
            chunk = capture._buffer_samples(samples)
        # PortAudio close waits for callbacks; do not call service code under our lock.
        if chunk is not None:
            capture.on_level(rms_level(chunk))
