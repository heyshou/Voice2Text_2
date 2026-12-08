"""A real consumer opens the Win32 clipboard at the sender's SendInput boundary."""
import json
import subprocess
import sys
import uuid
from pathlib import Path

import pytest


def run_process(*args):
    return subprocess.run(
        [sys.executable, "-c", "import runpy,sys; runpy.run_path(sys.argv[1], run_name='__main__')",
         str(Path(__file__).resolve()), *args],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, encoding="utf-8", errors="replace",
        timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
    )


@pytest.mark.skipif(sys.platform != "win32", reason="requires a Win32 clipboard")
def test_consumer_can_read_clipboard_at_send_input_boundary():
    producer = run_process("produce")
    assert producer.returncode == 0, producer.stdout + producer.stderr
    assert "Win32 consumer read transcript on its first OpenClipboard" in producer.stdout


def consume(station_name, desktop_name):
    import pywintypes
    import win32clipboard
    import win32service

    station = win32service.OpenWindowStation(station_name, False, 0x037F)  # WINSTA_ALL_ACCESS
    station.SetProcessWindowStation()
    desktop = win32service.OpenDesktop(desktop_name, 0, False, 0x01FF)  # DESKTOP_ALL_ACCESS
    desktop.SetThreadDesktop()
    # A single call is intentional. Retrying would hide the producer holding the lock.
    try:
        win32clipboard.OpenClipboard()
    except pywintypes.error as exc:
        print(json.dumps({"winerror": exc.winerror}))
        return
    try:
        print(json.dumps({"text": win32clipboard.GetClipboardData(13)}))  # CF_UNICODETEXT
    finally:
        win32clipboard.CloseClipboard()


def produce():
    import win32service

    from backend.paster import Paster, WindowsDesktop

    # Exercise the noninteractive clipboard so the user's copied data is untouched.
    station = win32service.CreateWindowStation(None, 0, 0x037F, None)
    name = win32service.GetUserObjectInformation(station, win32service.UOI_NAME)
    assert name.startswith("Service-"), "expected a noninteractive window station"
    station.SetProcessWindowStation()
    desktop_name = uuid.uuid4().hex
    window_desktop = win32service.CreateDesktop(desktop_name, 0, 0x01FF, None)
    window_desktop.SetThreadDesktop()

    desktop = WindowsDesktop()
    desktop.check_target = lambda target: None
    desktop.key_down = lambda key: False
    transcript = f"转写测试 Orca 🐋 {desktop_name}"
    backup = f"原剪贴板 {desktop_name}"
    observed = []

    def read_from_consumer():
        consumer = run_process("consume", name, desktop_name)
        assert consumer.returncode == 0, consumer.stdout + consumer.stderr
        return json.loads(consumer.stdout)

    def consume_at_send_input(count, batch, size):
        assert [(edge.data.ki.wVk, edge.data.ki.dwFlags) for edge in batch] == [
            (0x11, 0), (0x56, 0), (0x56, 2), (0x11, 2),
        ]
        observed.append(read_from_consumer())
        return count

    # Replace only keyboard delivery. The producer and consumer use the real
    # Win32 clipboard, and the consumer opens it before SendInput can return.
    desktop.user32.SendInput = consume_at_send_input
    with desktop.clipboard() as clipboard:
        assert clipboard.read() is None, "refusing to overwrite the noninteractive clipboard"
        assert read_from_consumer() == {"winerror": 5}  # Negative control.
    try:
        Paster(desktop, delay=0).paste(transcript, None)
        assert observed == [{"text": transcript}]
        with desktop.clipboard() as clipboard:
            assert clipboard.read() is None
            clipboard.write(backup)
        Paster(desktop, delay=0).paste(transcript, None)
        assert observed == [{"text": transcript}, {"text": transcript}]
        with desktop.clipboard() as clipboard:
            assert clipboard.read() == backup
    finally:
        with desktop.clipboard() as clipboard:
            if clipboard.read() in (transcript, backup):
                clipboard.write(None)
    print("Locked negative control returned OpenClipboard Error 5")
    print("Win32 consumer read transcript on its first OpenClipboard")


if __name__ == "__main__":
    if sys.argv[2] == "produce":
        produce()
    else:
        consume(*sys.argv[3:])
