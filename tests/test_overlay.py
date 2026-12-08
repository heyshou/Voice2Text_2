"""Exercise the real WinForms/WebView2 window in an isolated process."""
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from urllib.parse import urlencode

import pytest

from backend import overlay


@pytest.mark.parametrize("enabled", [True, False])
def test_topmost_uses_native_position_without_activation(monkeypatch, enabled):
    calls = []
    monkeypatch.setattr(overlay, "_set_window_pos_api", lambda: lambda *args: calls.append(args) or True)
    overlay.set_always_on_top(123, enabled)
    assert calls == [(123, -1 if enabled else -2, 0, 0, 0, 0, 0x0013)]


@pytest.mark.skipif(sys.platform != "win32", reason="requires WinForms and WebView2")
@pytest.mark.parametrize("initial_topmost", [True, False])
def test_native_main_window_topmost_and_close(initial_topmost, tmp_path):
    import win32gui

    if not win32gui.GetForegroundWindow():
        pytest.skip("requires an interactive Windows desktop")
    project = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", "import runpy,sys; runpy.run_path(sys.argv[1], run_name='__main__')",
         str(Path(__file__).resolve()), str(initial_topmost), str(tmp_path)],
        cwd=project, capture_output=True, encoding="utf-8", errors="replace", timeout=40,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Native window checks passed" in result.stdout


def native_probe(initial_topmost, root):
    import os

    import httpx
    import webview
    import win32api
    import win32gui
    import win32process

    from backend import app as entry
    from backend.storage import SettingsStore

    front = root / "frontend"
    front.mkdir()
    (front / "settings.html").write_text("<!doctype html><title>Settings</title>", encoding="utf-8")
    if not initial_topmost:
        SettingsStore(root / "config/settings.local.yaml").update({"always_on_top": False})
    with socket.socket() as listener:
        listener.bind((entry.HOST, int(os.environ.get("VOICE2ORCA_TEST_DESKTOP_PORT", "0"))))
        port = listener.getsockname()[1]
    entry.port = lambda: port
    sys.argv[1:] = ["--root", str(root)]
    url = f"http://{entry.HOST}:{port}"
    observed = []
    errors = []

    def wait_for(predicate):
        deadline = time.monotonic() + 10
        while not predicate():
            if time.monotonic() >= deadline:
                raise AssertionError(f"Timed out waiting for {predicate}")
            time.sleep(0.02)

    def exercise():
        try:
            wait_for(lambda: webview.windows and webview.windows[0].events.loaded.is_set())
            assert len(webview.windows) == 1
            window = webview.windows[0]
            hwnd = int(window.native.Handle.ToInt64())
            observed.append(hwnd)
            assert win32gui.IsWindowVisible(hwnd)
            assert (window.title, window.initial_width, window.initial_height, window.min_size) == (
                "Voice2Text_2", 560, 230, (420, 180),
            )
            assert win32gui.GetWindowLong(hwnd, -16) & 0x00040000  # WS_THICKFRAME
            assert window.evaluate_js("window.location.href") == f"{url}/settings.html?{urlencode({'api': url})}"

            def is_topmost():
                return bool(win32gui.GetWindowLong(hwnd, -20) & 0x0008)

            assert is_topmost() is initial_topmost
            with httpx.Client(base_url=url, trust_env=False) as client:
                for enabled in (not initial_topmost, initial_topmost):
                    result = client.put("/api/settings", json={"always_on_top": enabled})
                    assert result.json()["always_on_top"] is enabled
                    wait_for(lambda: is_topmost() is enabled)
                    for mode, size in (("expanded", (760, 600)), ("compact", (560, 230))):
                        result = client.post("/api/window/mode", json={"mode": mode}, headers={"Origin": url})
                        assert result.json() == {"mode": mode, "width": size[0], "height": size[1]}
                        assert (window.width, window.height) == size
                        assert is_topmost() is enabled
                area = win32api.GetMonitorInfo(win32api.MonitorFromWindow(hwnd))["Work"]
                x = win32gui.GetWindowRect(hwnd)[0]

                def move_to(y):
                    win32gui.SetWindowPos(hwnd, 0, x, y, 0, 0, 0x0015)  # NOSIZE, NOZORDER, NOACTIVATE

                def resize(**dimensions):
                    response = client.post("/api/window/resize", json=dimensions, headers={"Origin": url})
                    assert response.status_code == 200, response.text
                    return response.json()

                move_to(area[1])
                assert resize(height=220, width=610) == {"width": 610, "height": 220}
                assert resize(height=260) == {"width": 610, "height": 260}
                assert win32gui.GetWindowRect(hwnd)[:2] == (x, area[1])
                resize(height=10**30)
                _, top, _, bottom = win32gui.GetWindowRect(hwnd)
                assert (area[3] - area[1]) * 72 // 100 - 1 <= bottom - top <= (area[3] - area[1]) * 72 // 100

                scale = window.native._scale
                near_bottom = area[3] - int(220 * scale)
                move_to(near_bottom)
                assert resize(height=900)["height"] == 220
                assert win32gui.GetWindowRect(hwnd)[:2] == (x, near_bottom)
                assert win32gui.GetWindowRect(hwnd)[3] <= area[3]
                move_to(area[3] - 20)
                assert resize(height=900)["height"] == 180
                assert win32gui.GetWindowRect(hwnd)[3] == area[3]
                assert resize(height=-(10**30), width=-(10**30)) == {"width": 420, "height": 180}
                assert is_topmost() is initial_topmost
                assert SettingsStore(root / "config/settings.local.yaml").snapshot().always_on_top is initial_topmost

            if initial_topmost:
                # Run the actual second-instance entry point against the bound port.
                env = os.environ | {"VOICE2TEXT2_PORT": str(port), "PYTHONUTF8": "1"}
                with subprocess.Popen(
                    [sys.executable, "-c", "import os; print(os.getpid(), flush=True); "
                     "from backend.app import main; main()", "--root", str(root)], env=env,
                    creationflags=subprocess.CREATE_NO_WINDOW, stdout=subprocess.PIPE, text=True,
                ) as second:
                    # A Windows virtualenv may launch Python in a second process.
                    python_pid = int(second.stdout.readline())
                    dialogs = []

                    def find_dialog(candidate, _):
                        if (win32gui.GetClassName(candidate) == "#32770"
                                and win32process.GetWindowThreadProcessId(candidate)[1] == python_pid):
                            dialogs.append(candidate)

                    def dialog_found():
                        win32gui.EnumWindows(find_dialog, None)
                        return bool(dialogs)

                    try:
                        wait_for(dialog_found)
                        assert win32gui.GetWindowText(dialogs[0]) == "Voice2Text_2"
                        # EnumWindows can see the dialog before Windows creates its child controls.
                        wait_for(lambda: win32gui.FindWindowEx(
                            dialogs[0], 0, "Static", "Voice2Text_2 已在运行中，请查看已打开的窗口。",
                        ))
                        win32gui.PostMessage(dialogs[0], 0x0010, 0, 0)  # WM_CLOSE
                        assert second.wait(timeout=5) == 0
                    finally:
                        if dialogs and win32gui.IsWindow(dialogs[0]):
                            win32gui.PostMessage(dialogs[0], 0x0010, 0, 0)
                        if second.poll() is None:
                            second.kill()
        except Exception:
            errors.append(traceback.format_exc())
        finally:
            for window in webview.windows:
                if window.native is not None:
                    win32gui.PostMessage(int(window.native.Handle.ToInt64()), 0x0010, 0, 0)

    driver = threading.Thread(target=exercise, daemon=True)
    driver.start()
    entry.main()
    driver.join(timeout=2)
    assert not driver.is_alive()
    assert not errors, errors
    assert len(observed) == 1 and not win32gui.IsWindow(observed[0])
    assert not any(thread.name in {"system-tray", "push-to-talk", "desktop-monitor"}
                   for thread in threading.enumerate())
    with socket.socket() as rebound:
        rebound.bind((entry.HOST, port))
    print("Native window checks passed")


if __name__ == "__main__":
    native_probe(sys.argv[-2] == "True", Path(sys.argv[-1]))
