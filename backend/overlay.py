"""Single Windows settings window, tray, and desktop background services."""
import ctypes
from ctypes import wintypes
from functools import lru_cache
import logging
from math import ceil
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from urllib.parse import urlencode

import uvicorn

from .floating_pill import FloatingPillController, is_main_minimized_or_hidden
from .hotkey import Hotkey
from .inline_preview import InlinePreviewController
from .server import HOST

HWND_TOPMOST = -1
HWND_NOTOPMOST = -2
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010

log = logging.getLogger(__name__)
WINDOW_SIZES = {"compact": (560, 230), "expanded": (760, 600)}
MIN_WINDOW_SIZE = (420, 180)
APP_ICON_CANDIDATES = (("Voice2Text_2.ico",),
                       ("frontend", "assets", "voice2text.ico"))


def resolve_app_icon(root: Path) -> Path | None:
    """First existing Voice2Text icon, so window, taskbar and tray share one image."""
    root = Path(root)
    candidates = [root.joinpath(*parts) for parts in APP_ICON_CANDIDATES]
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:  # Frozen builds unpack the frontend beside the executable.
        candidates.append(Path(bundle).joinpath("frontend", "assets", "voice2text.ico"))
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


@lru_cache(maxsize=1)
def _set_window_pos_api():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    function = user32.SetWindowPos
    function.argtypes = (wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                         ctypes.c_int, ctypes.c_int, wintypes.UINT)
    function.restype = wintypes.BOOL
    return function


def set_always_on_top(hwnd, enabled):
    after = HWND_TOPMOST if enabled else HWND_NOTOPMOST
    flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
    if not _set_window_pos_api()(hwnd, after, 0, 0, 0, 0, flags):
        raise ctypes.WinError(ctypes.get_last_error())


def invoke_window(window, action):
    if not window.events.shown.is_set() or window.events.closed.is_set():
        raise RuntimeError("语音窗口尚未就绪。")

    from System import Action, InvalidOperationException

    # pywebview 6.2.1's WinForms resize accesses the native form directly.
    try:
        window.native.Invoke(Action(action))
    except InvalidOperationException as exc:
        raise RuntimeError("语音窗口尚未就绪。") from exc


def set_window_mode(window, mode):
    width, height = WINDOW_SIZES[mode]
    def resize():
        native = window.native
        scale = native._scale
        # Round up to preserve the logical size when pywebview truncates on readback.
        native.SetBounds(native.Left, native.Top, ceil(width * scale), ceil(height * scale))

    invoke_window(window, resize)
    return width, height


def resize_window_content(window, height, width=None):
    from System.Windows.Forms import Screen

    applied = None

    def resize():
        nonlocal applied
        native = window.native
        area = Screen.FromControl(native).WorkingArea
        # WinForms work areas, window bounds and minimum sizes are physical pixels.
        scale = native._scale  # The same per-monitor conversion pywebview uses.
        minimum = native.MinimumSize
        height_cap = max(minimum.Height, min(area.Height * 72 // 100, area.Bottom - native.Top))
        # Clamp in logical units before converting to avoid huge Python integers
        # overflowing a float or a Win32 size.
        height_px = max(minimum.Height, int(min(max(0, height), height_cap / scale) * scale))
        width_px = native.Width
        if width is not None:
            width_px = max(minimum.Width, int(min(max(0, width), area.Width / scale) * scale))
        top = min(native.Top, area.Bottom - height_px)
        native.SetBounds(native.Left, top, width_px, height_px)
        applied = round(native.Width / scale), round(native.Height / scale)

    invoke_window(window, resize)
    return applied


def serve_desktop(service, app, listener, desktop):
    import pystray
    import webview
    from PIL import Image, ImageDraw

    # Browser background networking is unnecessary for this local host.
    os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
        "--disable-background-networking --disable-component-update --disable-sync "
        '--no-first-run --no-proxy-server --host-resolver-rules="MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"'
    )
    webview.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = False
    port = listener.getsockname()[1]
    url = f"http://{HOST}:{port}"
    query = urlencode({"api": url})
    server = uvicorn.Server(uvicorn.Config(app, host=HOST, port=port, timeout_graceful_shutdown=2,
                                          log_config=None))
    server_thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)

    hotkey = Hotkey(service.settings.snapshot, service.press, service.release, desktop.key_down,
                    cancel=service.cancel, max_recording_secs=service.max_recording_secs,
                    is_recording=service.hotkey_recording)
    pill = FloatingPillController()
    inline = InlinePreviewController()
    service.inline_preview = inline
    shutdown_requested = threading.Event()
    tray_ready = threading.Event()
    hwnd = None
    icon_path = resolve_app_icon(Path(__file__).resolve().parents[1])
    initial_topmost = service.settings.snapshot().always_on_top
    width, height = WINDOW_SIZES["compact"]
    window = webview.create_window("Voice2Text_2", f"{url}/settings.html?{query}", width=width, height=height,
                                   min_size=MIN_WINDOW_SIZE, resizable=True, on_top=initial_topmost)
    service.resize_window = lambda mode: set_window_mode(window, mode)
    service.resize_window_content = lambda height, width: resize_window_content(window, height, width)

    def local_navigation(sender, args):
        uri = str(args.Uri)
        if uri != "about:blank" and not uri.startswith(url + "/"):
            args.Cancel = True

    def prepare_window():
        nonlocal hwnd
        if hasattr(window.native, "webview"):
            window.native.webview.NavigationStarting += local_navigation
        hwnd = int(window.native.Handle.ToInt64())
        if icon_path is not None:
            try:
                from System.Drawing import Icon
                window.native.Icon = Icon(str(icon_path))
            except Exception:  # A missing .ico must never block the window.
                log.exception("Could not apply the window icon")

    def monitor_desktop():
        previous = initial_topmost
        while not shutdown_requested.wait(0.10):
            main_hwnd = hwnd
            snapshot = service.state.snapshot()
            pill.update(snapshot["status"], snapshot["level"], is_main_minimized_or_hidden(main_hwnd, desktop.gui))
            service.track_external_target()
            if main_hwnd is None or not desktop.gui.IsWindow(main_hwnd):
                continue
            current = service.settings.snapshot().always_on_top
            if current != previous:
                try:
                    set_always_on_top(main_hwnd, current)
                except OSError:
                    if desktop.gui.IsWindow(main_hwnd):
                        log.exception("Could not apply the window topmost setting")
                else:
                    previous = current

    def show_window(icon, item):
        if not shutdown_requested.is_set():
            window.show()

    def reload_glossary(icon, item):
        try:
            service.glossary.reload()
        except Exception:
            log.exception("Glossary reload failed")
            icon.notify("词典格式无效或文件不可读取，请检查 glossary.yaml 和 builtin_vocab.yaml。")
        else:
            icon.notify("专业术语词典已重新加载。")

    def open_glossary(icon, item):
        path = service.glossary.path
        try:
            try:
                os.startfile(path)
            except OSError as exc:
                if getattr(exc, "winerror", None) != 1155:
                    raise
                subprocess.Popen(["notepad.exe", str(path)])
        except OSError:
            log.exception("Could not open glossary file")
            icon.notify("无法打开 glossary.yaml。")

    def open_logs(icon, item):
        try:
            service.logs_dir.mkdir(parents=True, exist_ok=True)
            os.startfile(service.logs_dir)
        except OSError:
            log.exception("Could not open log directory")
            icon.notify("无法打开日志目录。")

    def quit_app(icon, item):
        # Queue the close so the tray callback can return before teardown.
        if not shutdown_requested.is_set() and hwnd is not None:
            desktop.gui.PostMessage(hwnd, 0x0010, 0, 0)  # WM_CLOSE

    window.events.before_show += prepare_window
    window.events.closing += service.request_shutdown
    window.events.closed += shutdown_requested.set
    image = None
    if icon_path is not None:
        try:
            with Image.open(icon_path) as icon_image:
                image = icon_image.convert("RGBA")
        except Exception:  # Fall back to the drawn glyph rather than fail the tray.
            log.exception("Could not load the tray icon")
    if image is None:
        image = Image.new("RGBA", (64, 64), "#172027")
        drawing = ImageDraw.Draw(image)
        drawing.rounded_rectangle((24, 10, 40, 40), radius=8, fill="#8be3c0")
        drawing.arc((18, 20, 46, 48), 0, 180, fill="#8be3c0", width=3)
        drawing.line((32, 48, 32, 55), fill="#8be3c0", width=3)
    tray = pystray.Icon("voice2text_2", image, "Voice2Text_2", pystray.Menu(
        pystray.MenuItem("词典与设置", show_window, default=True),
        pystray.MenuItem("打开词典文件（glossary.yaml）", open_glossary),
        pystray.MenuItem("重新加载词典", reload_glossary),
        pystray.MenuItem("打开日志目录", open_logs),
        pystray.MenuItem("退出", quit_app),
    ))

    def setup_tray(icon):
        try:
            if not shutdown_requested.is_set():
                icon.visible = True
        finally:
            tray_ready.set()
        if shutdown_requested.is_set():
            icon.stop()

    tray_thread = threading.Thread(target=tray.run, kwargs={"setup": setup_tray}, name="system-tray", daemon=True)
    monitor_thread = threading.Thread(target=monitor_desktop, name="desktop-monitor", daemon=True)

    server_thread.start()
    try:
        while not server.started and server_thread.is_alive():
            time.sleep(0.02)
        if not server.started:
            raise RuntimeError("本地 HTTP 服务启动失败。")
        # Capture the current external foreground before showing our own window.
        service.track_external_target()
        pill.start()
        inline.start()
        monitor_thread.start()
        hotkey.start()
        window.events.shown += tray_thread.start
        webview.start(gui="edgechromium", private_mode=True)
    finally:
        service.resize_window = None
        service.resize_window_content = None
        shutdown_requested.set()
        service.request_shutdown()
        server.should_exit = True
        try:
            if hotkey.thread.ident is not None:
                hotkey.stop()
            if monitor_thread.ident is not None:
                monitor_thread.join()
            if tray_thread.ident is not None:
                tray_ready.wait(timeout=2)
                tray.stop()
                tray_thread.join(timeout=2)
        finally:
            inline.stop()
            service.inline_preview = None
            pill.stop()
            server_thread.join()
