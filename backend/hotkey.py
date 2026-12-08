"""Windows recording hotkey edges, sampled independently of recording and STT."""
from contextlib import contextmanager
import threading
import time

DEFAULT_MAX_RECORDING_SECS = 120

HOTKEYS = {
    "right_alt": 0xA5, "left_alt": 0xA4,
    "right_ctrl": 0xA3, "left_ctrl": 0xA2,
    "right_shift": 0xA1, "left_shift": 0xA0,
    "caps_lock": 0x14,
    **{f"f{number}": 0x6F + number for number in range(1, 25)},
    "insert": 0x2D, "delete": 0x2E, "home": 0x24, "end": 0x23,
    "page_up": 0x21, "page_down": 0x22, "pause": 0x13, "scroll_lock": 0x91,
    "tab": 0x09, "backquote": 0xC0,
    **{f"numpad_{number}": 0x60 + number for number in range(10)},
    **{chr(code).lower(): code for code in range(ord("A"), ord("Z") + 1)},
    **{str(number): ord("0") + number for number in range(10)},
    "mouse_middle": 0x04, "mouse_x1": 0x05, "mouse_x2": 0x06,
}

HOTKEY_LABELS = {
    "right_alt": "右 Alt", "left_alt": "左 Alt",
    "right_ctrl": "右 Ctrl", "left_ctrl": "左 Ctrl",
    "right_shift": "右 Shift", "left_shift": "左 Shift",
    "caps_lock": "大写锁定 (Caps Lock)",
    **{f"f{number}": f"F{number} 功能键" for number in range(1, 25)},
    "insert": "插入键 (Insert)", "delete": "删除键 (Delete)",
    "home": "行首键 (Home)", "end": "行尾键 (End)",
    "page_up": "向上翻页 (Page Up)", "page_down": "向下翻页 (Page Down)",
    "pause": "暂停键 (Pause)", "scroll_lock": "滚动锁定 (Scroll Lock)",
    "tab": "制表键 (Tab)", "backquote": "反引号键 (`)",
    **{f"numpad_{number}": f"数字小键盘 {number}" for number in range(10)},
    **{chr(code).lower(): f"字母键 {chr(code)}" for code in range(ord("A"), ord("Z") + 1)},
    **{str(number): f"数字键 {number}" for number in range(10)},
    "mouse_middle": "鼠标中键", "mouse_x1": "鼠标侧键 1 (XButton1)",
    "mouse_x2": "鼠标侧键 2 (XButton2)",
}

ESC = 0x1B
MODIFIERS = ("left_ctrl", "right_ctrl", "left_alt", "right_alt", "left_shift", "right_shift")
_capture_lock = threading.Lock()
_capturing = False
_capture_generation = 0


def parse_hotkey(binding):
    keys = binding.split("+")
    if (any(key not in HOTKEYS for key in keys) or len(set(keys)) != len(keys)
            or any(key not in MODIFIERS for key in keys[:-1])):
        raise ValueError("不支持该热键。")
    if len(keys) == 1:
        return tuple(keys)
    modifiers = tuple(key for key in MODIFIERS if key in keys)
    return modifiers if keys[-1] in MODIFIERS else (*modifiers, keys[-1])


@contextmanager
def _capture_session():
    global _capturing, _capture_generation
    with _capture_lock:
        if _capturing:
            raise RuntimeError("正在录制快捷键。")
        _capturing = True
        _capture_generation += 1
    try:
        yield
    finally:
        with _capture_lock:
            _capturing = False


def capture_hotkey(key_down, timeout_secs=8.0):
    def captured(keys):
        return {"status": "captured", "hotkey": "+".join(keys),
                "label": " + ".join(HOTKEY_LABELS[key] for key in keys)}

    with _capture_session():
        deadline = time.monotonic() + timeout_secs
        armed = False
        previous_modifiers = ()
        while time.monotonic() < deadline:
            if key_down(ESC):
                return {"status": "cancelled", "hotkey": None, "label": None}
            if armed:
                modifiers = tuple(key for key in MODIFIERS if key_down(HOTKEYS[key]))
                for name, key in HOTKEYS.items():
                    if name not in MODIFIERS and key_down(key):
                        return captured((*modifiers, name))
                # A modifier by itself remains a valid binding once released.
                if any(key not in modifiers for key in previous_modifiers):
                    return captured(previous_modifiers)
                previous_modifiers = modifiers
            elif not any(key_down(key) for key in range(1, 0xFF)):
                armed = True
                deadline = time.monotonic() + timeout_secs
            time.sleep(0.01)
    return {"status": "timeout", "hotkey": None, "label": None}


class Hotkey:
    def __init__(self, settings, press, release, key_down, *, cancel, max_recording_secs,
                 is_recording=None, clock=time.monotonic):
        self.settings = settings
        self.press = press
        self.release = release
        self.key_down = key_down
        self.cancel = cancel
        self.max_recording_secs = max_recording_secs
        self.is_recording = is_recording
        self.clock = clock
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, name="push-to-talk", daemon=True)

    def _run(self):
        deadline = None
        active_keys = ()
        observed = None
        armed = False
        generation = _capture_generation
        while not self.stop_event.wait(0.01):
            settings = self.settings()
            binding, mode = settings.hotkey, settings.hotkey_mode
            if observed != (binding, mode):
                keys = tuple(HOTKEYS[key] for key in parse_hotkey(binding))
            with _capture_lock:
                capture_changed = generation != _capture_generation
                generation = _capture_generation
                if deadline is not None and self.is_recording is not None and not self.is_recording():
                    deadline = None
                if deadline is not None and self.clock() >= deadline:
                    self.cancel()
                    deadline = None
                if observed != (binding, mode) or capture_changed:
                    # A hold keeps its original key-up when only the binding changes.
                    if deadline is not None and (capture_changed or mode == "toggle" or observed[1] != mode):
                        self.release()
                        deadline = None
                    observed, armed = (binding, mode), False
                if _capturing:
                    continue
                if mode == "hold" and deadline is not None:
                    if not all(self.key_down(key) for key in active_keys):
                        self.release()
                        deadline = None
                        armed = keys == active_keys
                    continue
                if not all(self.key_down(key) for key in keys):
                    armed = True
                elif armed:
                    armed = False
                    if deadline is not None:
                        self.release()
                        deadline = None
                    else:
                        self.press()
                        active_keys = keys
                        deadline = self.clock() + self.max_recording_secs

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        self.thread.join()
