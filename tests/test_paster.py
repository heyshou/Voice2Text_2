from contextlib import contextmanager
import threading
from types import SimpleNamespace

import pytest

from backend.paster import ClipboardBusy, PasteError, Paster, WindowsClipboard, WindowsDesktop


class Desktop:
    def __init__(self, original):
        self.text = original
        self.version = 0
        self.fail = False
        self.chords = []
        self.user32 = SimpleNamespace(GetClipboardSequenceNumber=self.sequence, SendInput=self._send_input)

    @contextmanager
    def clipboard(self):
        yield self

    def read(self):
        return self.text

    def write(self, value):
        self.text = value
        self.version += 1

    def sequence(self):
        return self.version

    @property
    def committed_sequence(self):
        return self.version

    def check_target(self, target):
        if target == "elevated":
            raise PasteError("ELEVATED_TARGET_WINDOW", "权限更高")

    def key_down(self, key):
        return False

    send_paste = WindowsDesktop.send_paste

    def _send_input(self, count, batch, size):
        if self.fail:
            raise RuntimeError("synthetic key failure")
        self.chords.append(self.text)
        return count


@pytest.mark.parametrize("original", ["已有文字\n换行🙂", None])
def test_restores_original_clipboard(original):
    desktop = Desktop(original)
    Paster(desktop, sleep=lambda _: None).paste("Orca", "target")
    assert desktop.chords == ["Orca"]
    assert desktop.text == original


def test_paste_failure_restores_clipboard_and_elevation_preserves_it():
    desktop = Desktop("backup")
    desktop.fail = True
    paster = Paster(desktop)
    with pytest.raises(RuntimeError):
        paster.paste("Orca", "target")
    assert desktop.text == "backup"
    version = desktop.version
    with pytest.raises(PasteError, match="权限") as error:
        paster.paste("Orca", "elevated")
    assert error.value.code == "ELEVATED_TARGET_WINDOW"
    assert desktop.version == version


def test_respects_new_clipboard_content():
    desktop = Desktop("backup")
    Paster(desktop, sleep=lambda _: desktop.write("new user content")).paste("Orca", "target")
    assert desktop.text == "new user content"
    assert desktop.chords == ["Orca"]


def test_aborts_paste_if_clipboard_is_replaced_before_send():
    class ConcurrentCopy(Desktop):
        def check_target(self, target):
            if self.text == "Orca":
                self.write("new user content")

    desktop = ConcurrentCopy("backup")
    with pytest.raises(PasteError) as error:
        Paster(desktop).paste("Orca", "target")
    assert error.value.code == "CLIPBOARD_CHANGED_BEFORE_PASTE"
    assert desktop.text == "new user content"
    assert desktop.chords == []


def test_copy_at_clipboard_close_cannot_be_adopted_as_our_commit():
    class ConcurrentCommit(Desktop):
        @contextmanager
        def clipboard(self):
            yield self
            if self.text == "Orca":
                self.write("new user content")

        @property
        def committed_sequence(self):
            return None

    desktop = ConcurrentCommit("backup")
    paster = Paster(desktop)
    with pytest.raises(PasteError) as error:
        paster.paste("Orca", "target")
    assert error.value.code == "CLIPBOARD_CHANGED_BEFORE_PASTE"
    assert desktop.text == "new user content"
    assert not desktop.chords and paster.backup is None


@pytest.mark.parametrize("user_copied", [False, True])
def test_restore_lock_contention_reports_error_and_retries_safely(user_copied):
    class LockedAfterPaste(Desktop):
        def __init__(self):
            super().__init__("backup")
            self.unlocked = threading.Event()
            self.reopened = threading.Event()

        @contextmanager
        def clipboard(self):
            if self.chords:
                if not self.unlocked.is_set():
                    raise ClipboardBusy
                yield self
                self.reopened.set()
            else:
                yield self

    desktop = LockedAfterPaste()
    paster = Paster(desktop, delay=0, restore_retry_secs=0.01)
    try:
        with pytest.raises(PasteError) as error:
            paster.paste("Orca", "target")
        assert error.value.code == "CLIPBOARD_RESTORE_FAILED"
        assert desktop.text == "Orca"
        assert paster.backup == (desktop.sequence(), "backup")
        if user_copied:
            desktop.write("new user content")
    finally:
        desktop.unlocked.set()
    assert desktop.reopened.wait(2)
    assert desktop.text == ("new user content" if user_copied else "backup")
    assert desktop.chords == ["Orca"]


class ClipboardWithFormats(Desktop):
    def __init__(self, formats):
        super().__init__("original")
        self.formats = formats
        self.opens = 0

    @contextmanager
    def clipboard(self):
        self.opens += 1
        yield self

    def read(self):
        return WindowsClipboard(self, self.user32).read()

    def IsClipboardFormatAvailable(self, format_id):
        return format_id in self.formats

    def EnumClipboardFormats(self, previous):
        order = [0, *self.formats, 0]
        return order[order.index(previous) + 1]

    def GetClipboardData(self, format_id):
        assert format_id == 13
        assert self.formats == (13, 1, 7, 16)
        return self.text


def test_win32_clipboard_backs_up_unicode_and_synthesized_text_formats():
    desktop = ClipboardWithFormats((13, 1, 7, 16))
    Paster(desktop, delay=0).paste("Orca", "target")
    assert desktop.chords == ["Orca"]
    assert desktop.text == "original"
    assert desktop.opens == 2


@pytest.mark.parametrize("formats", [
    (2,), (15,), (49430,), (49431,), (13, 49430), (49431, 13), (13, 2, 15),
], ids=["bitmap", "files", "html", "rtf", "unicode-html", "rtf-unicode", "mixed"])
def test_overwrites_non_text_formats_without_restoring(formats):
    desktop = ClipboardWithFormats(formats)
    paster = Paster(desktop, delay=0)
    paster.paste("Orca", "target")
    assert desktop.chords == ["Orca"]
    assert desktop.text == "Orca"
    assert desktop.opens == 1
    assert paster.backup is None


@pytest.mark.parametrize("copy_before_send", [True, False])
def test_non_text_overwrite_preserves_concurrent_copy(copy_before_send):
    desktop = ClipboardWithFormats((13, 49430))

    def check_target(target):
        if copy_before_send and desktop.text == "Orca":
            desktop.write("new user content")

    def copy_after_send(delay):
        desktop.write("new user content")

    desktop.check_target = check_target
    paster = Paster(desktop, sleep=copy_after_send)
    if copy_before_send:
        with pytest.raises(PasteError) as error:
            paster.paste("Orca", "target")
        assert error.value.code == "CLIPBOARD_CHANGED_BEFORE_PASTE"
        assert desktop.chords == []
    else:
        paster.paste("Orca", "target")
        assert desktop.chords == ["Orca"]
    assert desktop.text == "new user content"
    assert desktop.opens == 1
    assert paster.backup is None


def test_win32_input_emits_exact_ctrl_v_and_zero_enter():
    batches = []

    class User32:
        def GetClipboardSequenceNumber(self):
            return 42

        def SendInput(self, count, batch, size):
            batches.append([(item.data.ki.wVk, item.data.ki.dwFlags) for item in batch])
            return count

    desktop = object.__new__(WindowsDesktop)
    desktop.user32 = User32()
    desktop.key_down = lambda key: False
    desktop.send_paste(42)
    assert batches == [[(0x11, 0), (0x56, 0), (0x56, 2), (0x11, 2)]]
    assert all(key != 0x0D for batch in batches for key, _ in batch)


def test_external_foreground_filters_own_hidden_and_invalid_windows():
    import os

    foreground = [1]
    owners = {1: (11, os.getpid()), 2: (12, os.getpid() + 1), 3: (13, os.getpid() + 2)}
    desktop = object.__new__(WindowsDesktop)
    desktop.gui = SimpleNamespace(GetForegroundWindow=lambda: foreground[0], IsWindow=owners.__contains__,
                                  IsWindowVisible=lambda hwnd: hwnd != 2)
    desktop.process = SimpleNamespace(GetWindowThreadProcessId=owners.__getitem__)

    for hwnd in (0, 1, 2, 4):
        foreground[0] = hwnd
        assert desktop.external_target() is None
    foreground[0] = 3
    assert desktop.external_target() == (3, owners[3][1])


@pytest.mark.parametrize("result", ["direct", "attached", "closed", "denied"])
def test_activate_target_confirms_foreground_and_releases_thread_attach(monkeypatch, result):
    from backend import paster

    desktop = object.__new__(WindowsDesktop)
    foreground = [12]
    now = [0.0]
    owners = {12: (22, 32), 13: (23, 33)}
    attaches = []
    desktop._window_owner = lambda hwnd: owners.get(hwnd, (0, 0))
    desktop._check_integrity = lambda _: None
    desktop.gui = SimpleNamespace(GetForegroundWindow=lambda: foreground[0], IsIconic=lambda hwnd: False)
    desktop.api = SimpleNamespace(GetCurrentThreadId=lambda: 42)
    monkeypatch.setattr(paster.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(paster.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))

    def attach(current, other, enable):
        attaches.append((current, other, enable))
        return True

    def activate(hwnd):
        if result == "closed":
            del owners[hwnd]
            return True
        if result == "direct" or (result == "attached" and attaches):
            foreground[0] = hwnd
            return True
        return False

    desktop.user32 = SimpleNamespace(SetForegroundWindow=activate, AttachThreadInput=attach,
                                     PeekMessageW=lambda *args: None)
    target = (13, 33)
    if result in ("direct", "attached"):
        desktop.activate_target(target)
        assert desktop.target() == target
    else:
        with pytest.raises(PasteError) as error:
            desktop.activate_target(target)
        assert error.value.code == ("TARGET_WINDOW_CLOSED" if result == "closed" else "TARGET_ACTIVATION_FAILED")
    assert attaches == ([(42, 22, True), (42, 22, False)] if result in ("attached", "denied") else [])
    if result == "denied":
        assert now[0] == pytest.approx(0.250)


@pytest.mark.parametrize("release_after,changed", [(0.04, False), (0.26, False), (0.04, True)])
def test_modifier_grace_period_keeps_clipboard_and_rechecks_focus(monkeypatch, release_after, changed):
    from backend import paster

    now = [0.0]
    desktop = Desktop("backup")
    desktop.key_down = lambda key: key == 0x12 and now[0] < release_after

    def check_target(target):
        if changed and now[0] > 0:
            raise PasteError("TARGET_WINDOW_CHANGED", "输入窗口已切换。")

    desktop.check_target = check_target
    monkeypatch.setattr(paster.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(paster.time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    transaction = Paster(desktop, delay=0, sleep=lambda _: None)
    if release_after < 0.25 and not changed:
        transaction.paste("Orca", "target")
        assert desktop.chords == ["Orca"]
        assert now[0] == pytest.approx(release_after)
    else:
        with pytest.raises(PasteError) as error:
            transaction.paste("Orca", "target")
        assert error.value.code == ("TARGET_WINDOW_CHANGED" if changed else "PASTE_MODIFIER_HELD")
        assert desktop.chords == []
        assert now[0] == pytest.approx(release_after if changed else 0.25)
    assert desktop.text == "backup"
