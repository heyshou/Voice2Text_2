"""Per-pixel artwork and a native, non-activating voice activity window."""
import ctypes
from ctypes import wintypes
from functools import lru_cache
import logging
import math
import threading
import time

from PIL import Image, ImageDraw, ImageFilter, ImageOps

try:  # numpy turns the per-pixel gradient into two cheap array operations.
    import numpy as np
except ImportError:  # pragma: no cover - numpy is a declared dependency
    np = None

ACTIVE_STATUSES = ("recording", "transcribing")
CANVAS_SIZE = (176, 66)
log = logging.getLogger(__name__)

# V12.4 neon frames: a pure main colour for the left/top/bottom-left side and a
# soft accent that warms up towards the bottom-right corner.
ACCENT_START = 0.35
NEON_GRADIENTS = {
    "recording": {"base": (46, 232, 138), "glow": (34, 197, 94),
                  "warm": (245, 158, 11), "hot": (244, 63, 94), "split": 0.72},
    "transcribing": {"base": (78, 218, 255), "glow": (56, 189, 248),
                     "warm": (52, 211, 153), "hot": (168, 85, 247), "split": 0.68},
}


def should_show_pill(status, main_minimized_or_hidden):
    return main_minimized_or_hidden and status in ACTIVE_STATUSES


def is_main_minimized_or_hidden(main_hwnd, gui):
    return not main_hwnd or not gui.IsWindowVisible(main_hwnd) or bool(gui.IsIconic(main_hwnd))


def pill_size(dpi_scale):
    return tuple(round(dimension * dpi_scale) for dimension in CANVAS_SIZE)


def default_position(work_area, size, dpi_scale=1.0):
    left, _, right, bottom = work_area
    width, height = size
    return (left + right - width) // 2, bottom - height - round(24 * dpi_scale)


def clamp_position(position, size, desktop_bounds):
    x, y = position
    width, height = size
    left, top, right, bottom = desktop_bounds
    return max(left, min(x, right - width)), max(top, min(y, bottom - height))


def drag_position(start_position, start_cursor, cursor, size, desktop_bounds):
    x, y = start_position
    start_x, start_y = start_cursor
    cursor_x, cursor_y = cursor
    return clamp_position((x + cursor_x - start_x, y + cursor_y - start_y), size, desktop_bounds)


def _corner_weight(u, v):
    """Focus the accent on the bottom-right: nothing on the left, most in the corner."""
    return min(1.0, max(0.0, ((u - 0.52) / 0.48) * 0.68 + ((v - 0.30) / 0.70) * 0.32))


@lru_cache(maxsize=1)
def _border_corner_peak():
    """Largest corner weight the neon stroke itself reaches (the bottom-right arc).

    The stroke sits well inside the canvas, so the raw 0..1 weight never reaches 1
    on the visible frame; the accent band is scaled to this peak so the warm tip is
    actually visible on the border instead of disappearing in transparent pixels.
    """
    width, height = CANVAS_SIZE
    left, top, right, bottom, radius = 10.0, 10.0, 166.0, 56.0, 23.0
    peak = 0.0

    def sample(x, y):
        nonlocal peak
        peak = max(peak, _corner_weight(x / (width - 1), y / (height - 1)))

    steps = 64
    for index in range(steps + 1):
        along = index / steps
        x = left + radius + (right - left - 2 * radius) * along
        sample(x, top)
        sample(x, bottom)
        y = top + radius + (bottom - top - 2 * radius) * along
        sample(left, y)
        sample(right, y)
    for center_x, center_y, first, last in ((left + radius, top + radius, 180, 270),
                                            (right - radius, top + radius, 270, 360),
                                            (right - radius, bottom - radius, 0, 90),
                                            (left + radius, bottom - radius, 90, 180)):
        for index in range(steps + 1):
            angle = math.radians(first + (last - first) * index / steps)
            sample(center_x + radius * math.cos(angle), center_y + radius * math.sin(angle))
    return peak


@lru_cache(maxsize=8)
def _neon_gradients(canvas_size, status):
    """Cached RGB gradients for one status: (glow, tube, core) at `canvas_size`.

    Caching by (size, status) keeps the per-pixel maths out of the 25 fps repaint.
    """
    style = NEON_GRADIENTS[status]
    width, height = canvas_size
    split = style["split"]
    # The hot accent completes where the stroke peaks, so its tip stays visible.
    hot_end = max(split + 0.01, min(1.0, _border_corner_peak()))

    if np is not None:
        warm = np.array(style["warm"], dtype=np.float32)
        hot = np.array(style["hot"], dtype=np.float32)
        u = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]
        v = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
        corner = np.clip(((u - 0.52) / 0.48) * 0.68 + ((v - 0.30) / 0.70) * 0.32, 0.0, 1.0)
        warm_mix = np.clip((corner - ACCENT_START) / (split - ACCENT_START), 0.0, 1.0)[..., None]
        hot_mix = np.clip((corner - split) / (hot_end - split), 0.0, 1.0)[..., None]

        def tint(start):
            color = np.array(start, dtype=np.float32) + (warm - start) * warm_mix
            return np.clip(color + (hot - color) * hot_mix, 0.0, 255.0)

        glow, tube = tint(style["glow"]), tint(style["base"])
        core = tube + (255.0 - tube) * 0.5
        return tuple(Image.fromarray(np.round(channel).astype(np.uint8), "RGB")
                     for channel in (glow, tube, core))

    def blend(start, corner):
        warm_mix = min(1.0, max(0.0, (corner - ACCENT_START) / (split - ACCENT_START)))
        hot_mix = min(1.0, max(0.0, (corner - split) / (hot_end - split)))
        color = tuple(round(s + (w - s) * warm_mix) for s, w in zip(start, style["warm"]))
        return tuple(round(c + (h - c) * hot_mix) for c, h in zip(color, style["hot"]))

    glow, tube, core = Image.new("RGB", canvas_size), Image.new("RGB", canvas_size), \
        Image.new("RGB", canvas_size)
    glow_pixels, tube_pixels, core_pixels = [], [], []
    for y in range(height):
        v = y / max(1, height - 1)
        for x in range(width):
            corner = _corner_weight(x / max(1, width - 1), v)
            glow_pixels.append(blend(style["glow"], corner))
            tube_pixel = blend(style["base"], corner)
            tube_pixels.append(tube_pixel)
            core_pixels.append(tuple(round(c + (255 - c) * 0.5) for c in tube_pixel))
    glow.putdata(glow_pixels)
    tube.putdata(tube_pixels)
    core.putdata(core_pixels)
    return glow, tube, core


def _tinted(gradient, mask):
    layer = gradient.convert("RGBA")
    layer.putalpha(mask)
    return layer


def render_frame(status, level, elapsed, dpi_scale=1.0):
    size = pill_size(dpi_scale)
    canvas_size = size[0] * 2, size[1] * 2
    scale = dpi_scale * 2

    def box(*coordinates):
        return tuple(round(coordinate * scale) for coordinate in coordinates)

    def pixels(value):
        return max(1, round(value * scale))

    shadow = Image.new("RGBA", canvas_size)
    ImageDraw.Draw(shadow).rounded_rectangle(box(11, 13, 165, 58), pixels(22), fill=(0, 0, 0, 125))
    shadow = shadow.filter(ImageFilter.GaussianBlur(3.5 * scale))
    body = Image.new("RGBA", canvas_size)
    outline = box(10, 10, 166, 56)
    corner_radius = pixels(23)
    ImageDraw.Draw(body).rounded_rectangle(outline, corner_radius, fill=(20, 22, 27, 236))
    body = Image.alpha_composite(shadow, body)

    glow_color = None
    if status == "recording":
        phase = elapsed * math.tau
        pulse = (math.sin(phase / 1.4) + 1) / 2
        level = max(0.0, min(float(level), 1.0))
        glow_color = (34, 197, 94, round(150 + 55 * pulse + 15 * level))
        tube_color = (62, 238, 148, 250)
        core_color = (196, 255, 226, 215)
    elif status == "transcribing":
        pulse = (math.sin(elapsed * math.tau / 1.6) + 1) / 2
        glow_color = (56, 189, 248, round(155 + 60 * pulse))
        tube_color = (92, 225, 255, 252)
        core_color = (214, 250, 255, 220)
    elif status == "pasted":
        glow_color = (74, 222, 128, 190)
        tube_color = (74, 222, 128, 248)
        core_color = None

    if glow_color is not None:
        if status in NEON_GRADIENTS:
            # The three neon strokes share one gradient, so the bottom-right accent
            # travels from the blurred glow through the tube into the bright core.
            glow_gradient, tube_gradient, core_gradient = _neon_gradients(canvas_size, status)
            glow_alpha = Image.new("L", canvas_size)
            ImageDraw.Draw(glow_alpha).rounded_rectangle(
                outline, corner_radius, outline=glow_color[3], width=pixels(3.6))
            body = Image.alpha_composite(
                body, _tinted(glow_gradient, glow_alpha.filter(ImageFilter.GaussianBlur(2.6 * scale))))

            tube_alpha = Image.new("L", canvas_size)
            ImageDraw.Draw(tube_alpha).rounded_rectangle(
                outline, corner_radius, outline=tube_color[3], width=pixels(2))
            body = Image.alpha_composite(body, _tinted(tube_gradient, tube_alpha))

            core_alpha = Image.new("L", canvas_size)
            ImageDraw.Draw(core_alpha).rounded_rectangle(
                box(10.5, 10.5, 165.5, 55.5), pixels(22.5), outline=core_color[3], width=pixels(0.9))
            body = Image.alpha_composite(body, _tinted(core_gradient, core_alpha))
        else:
            glow = Image.new("RGBA", canvas_size, glow_color[:3])
            glow_alpha = Image.new("L", canvas_size)
            ImageDraw.Draw(glow_alpha).rounded_rectangle(
                outline, corner_radius, outline=glow_color[3], width=pixels(3.6))
            glow.putalpha(glow_alpha.filter(ImageFilter.GaussianBlur(2.6 * scale)))
            body = Image.alpha_composite(body, glow)

            tube = Image.new("RGBA", canvas_size)
            ImageDraw.Draw(tube).rounded_rectangle(
                outline, corner_radius, outline=tube_color, width=pixels(2))
            body = Image.alpha_composite(body, tube)
            if core_color is not None:
                core = Image.new("RGBA", canvas_size)
                ImageDraw.Draw(core).rounded_rectangle(
                    box(10.5, 10.5, 165.5, 55.5), pixels(22.5), outline=core_color, width=pixels(0.9))
                body = Image.alpha_composite(body, core)

    details = Image.new("RGBA", canvas_size)
    drawing = ImageDraw.Draw(details)
    if status == "recording":
        radius = 8 + pulse * 3
        drawing.ellipse(box(34 - radius, 33 - radius, 34 + radius, 33 + radius),
                        fill=(34, 197, 94, round(70 - pulse * 34)))
        drawing.ellipse(box(29, 28, 39, 38), fill="#22c55e")
        mask = Image.new("L", canvas_size)
        bars = ImageDraw.Draw(mask)
        for index, center in enumerate((66, 76, 86, 96, 106)):
            wave = (1 + math.sin(phase * 1.35 - index * 0.9)) / 2
            height = 5 + 4 * wave + level * (8 + 10 * wave)
            bars.rounded_rectangle(box(center - 2, 33 - height / 2, center + 2, 33 + height / 2),
                                   pixels(2), fill=255)
        left, top, right, bottom = box(63, 19, 110, 47)
        gradient = Image.linear_gradient("L").resize((right - left, bottom - top))
        gradient = ImageOps.colorize(gradient, "#73f6d1", "#18b779")
        details.paste(gradient, (left, top), mask.crop((left, top, right, bottom)))
        # A microphone glyph keeps the status legible on systems without CJK fonts.
        drawing.rounded_rectangle(box(132, 24, 138, 34), pixels(3), fill="#b7f3da")
        drawing.arc(box(129, 26, 141, 38), 0, 180, fill="#b7f3da", width=pixels(1.5))
        drawing.line(box(135, 38, 135, 42), fill="#b7f3da", width=pixels(1.5))
        drawing.line(box(132, 42, 138, 42), fill="#b7f3da", width=pixels(1.5))
    elif status == "transcribing":
        angle = elapsed * 270 % 360
        drawing.arc(box(25, 24, 43, 42), angle, angle + 270, fill="#67e8f9", width=pixels(2.5))
        for index, center in enumerate((73, 88, 103)):
            pulse = (1 + math.sin(elapsed * math.tau * 1.5 - index * 1.25)) / 2
            radius = 2 + 1.5 * pulse
            drawing.ellipse(box(center - radius, 33 - radius, center + radius, 33 + radius),
                            fill=(103, 232, 249, round(95 + 160 * pulse)))
    elif status == "pasted":
        drawing.line(box(78, 33, 85, 40, 99, 26), fill="#4ade80", width=pixels(3), joint="curve")

    return Image.alpha_composite(body, details).resize(size, Image.Resampling.LANCZOS)


def premultiplied_bgra(frame):
    return frame.convert("RGBa").tobytes("raw", "BGRa")


class _BitmapInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("width", wintypes.LONG), ("height", wintypes.LONG),
        ("planes", wintypes.WORD), ("bit_count", wintypes.WORD), ("compression", wintypes.DWORD),
        ("image_size", wintypes.DWORD), ("x_pixels_per_meter", wintypes.LONG),
        ("y_pixels_per_meter", wintypes.LONG), ("colors_used", wintypes.DWORD),
        ("colors_important", wintypes.DWORD),
    ]


class _Win32:
    def __init__(self):
        import win32api
        import win32con
        import win32gui

        self.api, self.con, self.gui = win32api, win32con, win32gui
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.set_timer = user32.SetTimer
        self.set_timer.argtypes = (wintypes.HWND, wintypes.WPARAM, wintypes.UINT, ctypes.c_void_p)
        self.set_timer.restype = wintypes.WPARAM
        self.kill_timer = user32.KillTimer
        self.kill_timer.argtypes = (wintypes.HWND, wintypes.WPARAM)
        self.kill_timer.restype = wintypes.BOOL
        self.key_state = user32.GetAsyncKeyState
        self.key_state.argtypes = (ctypes.c_int,)
        self.key_state.restype = ctypes.c_short
        self.system_dpi = user32.GetDpiForSystem
        self.system_dpi.argtypes = ()
        self.system_dpi.restype = wintypes.UINT
        dpi_context = user32.SetThreadDpiAwarenessContext
        dpi_context.argtypes = (ctypes.c_void_p,)
        dpi_context.restype = ctypes.c_void_p
        if not dpi_context(-4):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
            raise ctypes.WinError(ctypes.get_last_error())

        self.create_dib = ctypes.WinDLL("gdi32", use_last_error=True).CreateDIBSection
        self.create_dib.argtypes = (wintypes.HDC, ctypes.POINTER(_BitmapInfo), wintypes.UINT,
                                    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD)
        self.create_dib.restype = wintypes.HBITMAP

    def desktop_bounds(self):
        left = self.api.GetSystemMetrics(self.con.SM_XVIRTUALSCREEN)
        top = self.api.GetSystemMetrics(self.con.SM_YVIRTUALSCREEN)
        return (left, top, left + self.api.GetSystemMetrics(self.con.SM_CXVIRTUALSCREEN),
                top + self.api.GetSystemMetrics(self.con.SM_CYVIRTUALSCREEN))

    def present(self, hwnd, position, frame):
        pixels = premultiplied_bgra(frame)
        width, height = frame.size
        info = _BitmapInfo(size=ctypes.sizeof(_BitmapInfo), width=width, height=-height, planes=1, bit_count=32)
        bits = ctypes.c_void_p()
        bitmap = None
        dc = self.gui.CreateCompatibleDC(0)
        try:
            bitmap = self.create_dib(dc, ctypes.byref(info), 0, ctypes.byref(bits), None, 0)
            if not bitmap:
                raise ctypes.WinError(ctypes.get_last_error())
            previous = self.gui.SelectObject(dc, bitmap)
            try:
                ctypes.memmove(bits, pixels, len(pixels))
                blend = (self.con.AC_SRC_OVER, 0, 255, self.con.AC_SRC_ALPHA)
                self.gui.UpdateLayeredWindow(hwnd, 0, position, frame.size, dc, (0, 0), 0,
                                             blend, self.con.ULW_ALPHA)
            finally:
                self.gui.SelectObject(dc, previous)
        finally:
            try:
                self.gui.DeleteDC(dc)
            finally:
                if bitmap:
                    self.gui.DeleteObject(bitmap)


class FloatingPillController:
    """Receive desktop snapshots and own all native resources on one daemon thread."""

    _STATE_CHANGED = 0x8000  # WM_APP, private to the pill window.
    _FRAME_TIMER = 1

    def __init__(self):
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="floating-pill", daemon=True)
        self._hwnd = None
        self._stopping = False
        self._status = None
        self._level = 0.0
        # The window thread owns geometry, dragging and timer state.
        self._custom_position = None
        self._drag_start = None
        self._visible = False

    def start(self):
        try:
            self._thread.start()
        except RuntimeError:
            log.exception("Could not start the floating pill thread")

    def update(self, status, level, main_minimized_or_hidden):
        visible_status = status if should_show_pill(status, main_minimized_or_hidden) else None
        with self._lock:
            if self._stopping:
                return
            self._level = level
            if visible_status != self._status:
                self._status = visible_status
                self._post(self._STATE_CHANGED)

    def stop(self):
        with self._lock:
            self._stopping = True
            if self._hwnd is not None:
                self._post(self._win.con.WM_CLOSE)
        if self._thread.ident is not None:
            self._thread.join(timeout=2)
            if self._thread.is_alive():
                log.warning("The floating pill thread did not stop within two seconds")

    def _post(self, message):
        if self._hwnd is not None:
            try:
                self._win.gui.PostMessage(self._hwnd, message, 0, 0)
            except self._win.api.error:
                log.exception("Could not post a floating pill window message")

    def set_custom_position(self, position):
        self._custom_position = position

    def position_for_show(self, work_area, size, desktop_bounds, dpi_scale):
        position = self._custom_position
        if position is None:
            position = default_position(work_area, size, dpi_scale)
        return clamp_position(position, size, desktop_bounds)

    def _run(self):
        try:
            self._win = _Win32()
            gui, con = self._win.gui, self._win.con
            window_class = gui.WNDCLASS()
            window_class.hInstance = self._win.api.GetModuleHandle(None)
            window_class.lpszClassName = f"Voice2TextFloatingPill_{id(self):x}"
            window_class.hCursor = gui.LoadCursor(None, con.IDC_ARROW)
            window_class.lpfnWndProc = self._window_proc
            atom = gui.RegisterClass(window_class)
            try:
                styles = con.WS_EX_LAYERED | con.WS_EX_TOPMOST | con.WS_EX_NOACTIVATE | con.WS_EX_TOOLWINDOW
                hwnd = gui.CreateWindowEx(styles, atom, "Voice2Text Floating Pill", con.WS_POPUP,
                                          0, 0, 0, 0, 0, 0, window_class.hInstance, None)
                try:
                    with self._lock:
                        if self._stopping:
                            return
                        self._hwnd = hwnd
                    self._refresh(hwnd)
                    gui.PumpMessages()  # No timer or periodic wakeup while hidden.
                finally:
                    with self._lock:
                        self._hwnd = None
                    try:
                        self._hide(hwnd)
                    finally:
                        gui.DestroyWindow(hwnd)
            finally:
                gui.UnregisterClass(atom, window_class.hInstance)
        except Exception:
            log.exception("Floating pill unavailable; desktop recording can continue")

    def _window_proc(self, hwnd, message, wparam, lparam):
        gui, con = self._win.gui, self._win.con
        try:
            if message == con.WM_MOUSEACTIVATE:
                return con.MA_NOACTIVATE
            if message == con.WM_CLOSE:
                gui.PostQuitMessage(0)
                return 0
            if message == self._STATE_CHANGED:
                self._refresh(hwnd)
                return 0
            if message == con.WM_TIMER and wparam == self._FRAME_TIMER:
                if self._visible:
                    self._poll_drag(hwnd)
                    self._refresh(hwnd)
                return 0
            if message == con.WM_DISPLAYCHANGE and self._visible:
                self._finish_drag(hwnd)
                self._position_layout()
                self._refresh(hwnd)
                return 0
            if message == con.WM_LBUTTONDOWN and self._visible:
                self._drag_start = (self._position, gui.GetCursorPos())
                gui.SetCapture(hwnd)
                return 0
            if message == con.WM_MOUSEMOVE and self._drag_start is not None:
                self._move_drag(hwnd)
                return 0
            if message == con.WM_LBUTTONUP and self._drag_start is not None:
                self._move_drag(hwnd)
                self._finish_drag(hwnd)
                return 0
            if message in (con.WM_CAPTURECHANGED, con.WM_CANCELMODE):
                self._finish_drag(hwnd)
                return 0
            return gui.DefWindowProc(hwnd, message, wparam, lparam)
        except Exception:
            log.exception("Floating pill window failed; desktop recording can continue")
            gui.PostQuitMessage(0)
            return 0

    def _position_layout(self):
        win = self._win
        self._scale = (win.system_dpi() or 96) / 96
        self._size = pill_size(self._scale)
        work_area = win.api.GetMonitorInfo(win.api.MonitorFromPoint((0, 0)))["Work"]
        self._position = self.position_for_show(work_area, self._size, win.desktop_bounds(), self._scale)
        x, y = self._position
        width, height = self._size
        rect = x, y, x + width, y + height
        # A virtual desktop can have gaps when monitors are staggered.
        if not win.api.MonitorFromRect(rect, win.con.MONITOR_DEFAULTTONULL):
            nearest = win.api.MonitorFromRect(rect, win.con.MONITOR_DEFAULTTONEAREST)
            self._position = clamp_position(self._position, self._size, win.api.GetMonitorInfo(nearest)["Monitor"])

    def _refresh(self, hwnd):
        with self._lock:
            status, level = self._status if not self._stopping else None, self._level
        if status is None:
            self._hide(hwnd)
            return

        win = self._win
        if not self._visible:
            self._position_layout()
        frame = render_frame(status, level, time.monotonic(), self._scale)
        win.present(hwnd, self._position, frame)
        if not self._visible:
            if not win.set_timer(hwnd, self._FRAME_TIMER, 40, None):
                raise ctypes.WinError(ctypes.get_last_error())
            self._visible = True
            win.gui.ShowWindow(hwnd, win.con.SW_SHOWNOACTIVATE)

    def _hide(self, hwnd):
        if self._visible:
            self._visible = False
            self._win.kill_timer(hwnd, self._FRAME_TIMER)
            self._finish_drag(hwnd)
            self._win.gui.ShowWindow(hwnd, self._win.con.SW_HIDE)

    def _poll_drag(self, hwnd):
        if self._drag_start is not None:
            win = self._win
            self._move_drag(hwnd)
            # A background window's capture may not deliver events beyond its client area.
            swapped = win.api.GetSystemMetrics(win.con.SM_SWAPBUTTON)
            button = win.con.VK_RBUTTON if swapped else win.con.VK_LBUTTON
            if not win.key_state(button) & 0x8000:
                self._finish_drag(hwnd)

    def _move_drag(self, hwnd):
        win = self._win
        start_position, start_cursor = self._drag_start
        new_position = drag_position(start_position, start_cursor, win.gui.GetCursorPos(), self._size,
                                     win.desktop_bounds())
        if new_position != self._position:
            flags = win.con.SWP_NOSIZE | win.con.SWP_NOACTIVATE | win.con.SWP_NOZORDER
            win.gui.SetWindowPos(hwnd, 0, *new_position, 0, 0, flags)
            self._position = new_position

    def _finish_drag(self, hwnd):
        if self._drag_start is not None:
            self._drag_start = None
            self.set_custom_position(self._position)
            if self._win.gui.GetCapture() == hwnd:
                self._win.gui.ReleaseCapture()
