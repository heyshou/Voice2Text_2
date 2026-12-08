"""Windows clipboard transaction with a single Ctrl+V chord."""
import ctypes
from ctypes import wintypes
from contextlib import contextmanager
import os
import threading
import time


_UNRESTORABLE = object()


class PasteError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class ClipboardBusy(Exception):
    """The clipboard could not be opened within the native retry budget."""


class Paster:
    def __init__(self, desktop, delay=0.35, sleep=time.sleep, restore_retry_secs=0.5):
        self.desktop = desktop
        self.delay = delay
        self.sleep = sleep
        self.lock = threading.Lock()
        self.restore_retry_secs = restore_retry_secs
        self.backup = None
        self.restore_timer = None

    def _schedule_restore(self):
        if self.restore_timer is None:
            self.restore_timer = threading.Timer(self.restore_retry_secs, self._retry_restore)
            self.restore_timer.daemon = True
            self.restore_timer.start()

    def _retry_restore(self):
        with self.lock:
            self.restore_timer = None
            try:
                self._restore()
            except PasteError:
                # The initial failure was reported to the caller. Keep the backup
                # and retry while the original transaction still owns the clipboard.
                pass

    def _restore(self):
        if self.backup is None:
            return
        sequence, original = self.backup
        write_attempt = None
        try:
            with self.desktop.clipboard() as clipboard:
                if clipboard.sequence() == sequence:
                    write_attempt = clipboard
                    clipboard.write(original)
        except Exception as exc:
            if write_attempt is not None and write_attempt.committed_sequence is not None:
                # A failed write may already have emptied the clipboard.
                self.backup = (write_attempt.committed_sequence, original)
            self._schedule_restore()
            raise PasteError("CLIPBOARD_RESTORE_FAILED",
                             "剪贴板原文本暂未恢复，稍后将自动重试。新复制的内容会被保留。") from exc
        self.backup = None

    def _write_transcript(self, text):
        write_attempt = None
        try:
            with self.desktop.clipboard() as clipboard:
                original = clipboard.read()
                write_attempt = clipboard
                clipboard.write(text)
        finally:
            sequence = write_attempt.committed_sequence if write_attempt is not None else None
            if sequence is not None and original is not _UNRESTORABLE:
                self.backup = (sequence, original)
        if sequence is None:
            raise _clipboard_changed()
        return sequence

    def paste(self, text, target):
        if "\0" in text:
            raise PasteError("INVALID_TRANSCRIPT", "转写含无效字符，请重新录音。")
        with self.lock:
            self._restore()
            self.desktop.check_target(target)
            try:
                sequence = self._write_transcript(text)
                # The receiver must be able to open the clipboard as soon as it handles Ctrl+V.
                self.desktop.send_paste(sequence, target)
                self.sleep(self.delay)
            except ClipboardBusy as exc:
                raise PasteError("CLIPBOARD_BUSY", "剪贴板正被其他程序占用，请稍后重试。") from exc
            finally:
                self._restore()


def _clipboard_changed():
    return PasteError("CLIPBOARD_CHANGED_BEFORE_PASTE", "检测到新的复制操作，已取消上屏。请重新录音。")


class _MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KeyInput(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t),
    ]


class _InputData(ctypes.Union):
    _fields_ = [("ki", _KeyInput), ("mi", _MouseInput)]


class _Input(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("data", _InputData)]


class WindowsClipboard:
    TEXT_FORMATS = {1, 7, 13, 16}  # CF_TEXT, CF_OEMTEXT, CF_UNICODETEXT, CF_LOCALE

    def __init__(self, clipboard, user32):
        self.api = clipboard
        self.user32 = user32
        self.committed_sequence = None
        self.changed = False

    def read(self):
        """Return a restorable value, or a sentinel for other clipboard formats."""
        format_id = self.api.EnumClipboardFormats(0)
        if not format_id:
            return None
        while format_id:
            if format_id not in self.TEXT_FORMATS:
                return _UNRESTORABLE
            format_id = self.api.EnumClipboardFormats(format_id)
        if self.api.IsClipboardFormatAvailable(13):  # CF_UNICODETEXT
            return self.api.GetClipboardData(13)
        return _UNRESTORABLE

    def write(self, text):
        self.api.EmptyClipboard()
        self.changed = True
        if text is not None:
            self.api.SetClipboardText(text, 13)

    def sequence(self):
        return self.user32.GetClipboardSequenceNumber()

    def record_commit(self, owner):
        if self.changed:
            # CloseClipboard may advance the sequence while synthesizing text formats.
            # Accept its committed sequence only while our write window still owns it.
            sequence = self.sequence()
            if self.user32.GetClipboardOwner() == owner:
                self.committed_sequence = sequence


class WindowsDesktop:
    def __init__(self):
        import pywintypes
        import win32api
        import win32clipboard
        import win32gui
        import win32process
        import win32security

        self.api, self.clip, self.gui = win32api, win32clipboard, win32gui
        self.process, self.security, self.error = win32process, win32security, pywintypes.error
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
        self.user32.GetClipboardOwner.restype = wintypes.HWND
        self.user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int)
        self.user32.SendInput.restype = wintypes.UINT
        self.user32.GetAsyncKeyState.argtypes = (ctypes.c_int,)
        self.user32.GetAsyncKeyState.restype = ctypes.c_short
        self.user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
        self.user32.SetForegroundWindow.restype = wintypes.BOOL
        self.user32.AttachThreadInput.argtypes = (wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
        self.user32.AttachThreadInput.restype = wintypes.BOOL
        self.user32.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
        self.user32.ShowWindowAsync.restype = wintypes.BOOL
        self.user32.PeekMessageW.argtypes = (ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                            wintypes.UINT, wintypes.UINT, wintypes.UINT)
        self.user32.PeekMessageW.restype = wintypes.BOOL

    def target(self):
        hwnd = self.gui.GetForegroundWindow()
        return hwnd, self._window_owner(hwnd)[1]

    def _window_owner(self, hwnd):
        if hwnd and self.gui.IsWindow(hwnd):
            try:
                return self.process.GetWindowThreadProcessId(hwnd)
            except self.error:
                # The HWND can disappear between IsWindow and the owner lookup.
                pass
        return 0, 0

    def external_target(self):
        hwnd, pid = self.target()
        if pid and pid != os.getpid() and self.gui.IsWindowVisible(hwnd):
            return hwnd, pid

    def _integrity(self, process):
        token = self.security.OpenProcessToken(process, 0x0008)  # TOKEN_QUERY
        try:
            sid, _ = self.security.GetTokenInformation(token, self.security.TokenIntegrityLevel)
            return sid.GetSubAuthority(sid.GetSubAuthorityCount() - 1)
        finally:
            token.Close()

    def _require_window(self, target):
        if target is None or not target[0] or not target[1] or self._window_owner(target[0])[1] != target[1]:
            raise PasteError("TARGET_WINDOW_CLOSED", "目标窗口已关闭或不可用，可复制识别文本后手动粘贴。")
        if target[1] == os.getpid():
            raise PasteError("TARGET_WINDOW_CHANGED", "请先将光标放在要输入的外部窗口，再重新录音。")

    def _check_integrity(self, target):
        try:
            process = self.api.OpenProcess(0x1000, False, target[1])
            try:
                elevated = self._integrity(process) > self._integrity(self.api.GetCurrentProcess())
            finally:
                process.Close()
        except self.error as exc:
            self._require_window(target)
            if exc.winerror != 5:
                raise
            elevated = True
        if elevated:
            raise PasteError("ELEVATED_TARGET_WINDOW", "目标窗口权限更高，请以普通权限打开目标应用，或以管理员权限运行 Voice2Text。")

    def check_target(self, target):
        self._require_window(target)
        self._check_integrity(target)
        if self.target() != target:
            self._require_window(target)
            raise PasteError("TARGET_WINDOW_CHANGED", "输入窗口已切换，请回到目标窗口重新录音。")

    def activate_target(self, target):
        self._require_window(target)
        self._check_integrity(target)
        if self.target() == target:
            return
        hwnd, _ = target
        deadline = time.monotonic() + 0.250
        if self.gui.IsIconic(hwnd):
            self.user32.ShowWindowAsync(hwnd, 9)  # SW_RESTORE
        if not self.user32.SetForegroundWindow(hwnd):
            foreground_thread, _ = self._window_owner(self.gui.GetForegroundWindow())
            current_thread = self.api.GetCurrentThreadId()
            if foreground_thread and foreground_thread != current_thread:
                # AttachThreadInput requires a message queue in the speech worker.
                self.user32.PeekMessageW(ctypes.byref(wintypes.MSG()), None, 0, 0, 0)
                if self.user32.AttachThreadInput(current_thread, foreground_thread, True):
                    try:
                        self._require_window(target)
                        self.user32.SetForegroundWindow(hwnd)
                    finally:
                        self.user32.AttachThreadInput(current_thread, foreground_thread, False)
        while True:
            self._require_window(target)
            if self.target() == target:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PasteError("TARGET_ACTIVATION_FAILED", "无法切回目标窗口，可复制识别文本后手动粘贴。")
            time.sleep(min(0.01, remaining))

    @contextmanager
    def clipboard(self):
        # An owned message-only window is required for EmptyClipboard / SetClipboardData.
        hwnd = self.gui.CreateWindowEx(0, "STATIC", "", 0, 0, 0, 0, 0, -3, 0, 0, None)
        try:
            for attempt in range(20):
                try:
                    self.clip.OpenClipboard(hwnd)
                    break
                except self.error as exc:
                    if attempt == 19:
                        raise ClipboardBusy from exc
                    time.sleep(0.02)
            clipboard = WindowsClipboard(self.clip, self.user32)
            try:
                yield clipboard
            finally:
                self.clip.CloseClipboard()
                clipboard.record_commit(hwnd)
        finally:
            self.gui.DestroyWindow(hwnd)

    def key_down(self, key):
        return bool(self.user32.GetAsyncKeyState(key) & 0x8000)

    def send_paste(self, expected_sequence, target=None):
        # Existing modifiers could turn Ctrl+V into a different shortcut.
        deadline = time.monotonic() + 0.250
        while any(self.key_down(key) for key in (0x10, 0x11, 0x12, 0x5B, 0x5C, 0x56)):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if target is not None:
                    self.check_target(target)
                raise PasteError("PASTE_MODIFIER_HELD", "请松开 Ctrl、Alt、Shift、Win 和 V 键后重新录音。")
            time.sleep(min(0.01, remaining))
        if target is not None:
            self.check_target(target)
        keys = ((0x11, 0), (0x56, 0), (0x56, 2), (0x11, 2))
        batch = (_Input * len(keys))(*(_Input(1, _InputData(ki=_KeyInput(key, 0, flags))) for key, flags in keys))
        if self.user32.GetClipboardSequenceNumber() != expected_sequence:
            raise _clipboard_changed()
        sent = self.user32.SendInput(len(batch), batch, ctypes.sizeof(_Input))
        if sent != len(batch):
            # Release any injected down edges when Windows accepted only part of the batch.
            if sent:
                release = (_Input * 2)(batch[2], batch[3])
                self.user32.SendInput(len(release), release, ctypes.sizeof(_Input))
            raise PasteError("PASTE_FAILED", "Windows 拒绝了粘贴按键，请确认目标窗口可输入后重试。")
