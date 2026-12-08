"""Non-activating, per-pixel transcript highlight at the focused input caret."""
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from functools import lru_cache
import logging
from math import ceil, floor
import os
from pathlib import Path
import threading
import time

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .floating_pill import NEON_GRADIENTS, _Win32

log = logging.getLogger(__name__)
ROW_BG = {"recording": (22, 32, 34, 250), "transcribing": (20, 28, 38, 250)}
TERM_BG = (59, 130, 246, 87)
TERM_BORDER = (147, 197, 253, 112)
TERM_TEXT = "#dbeafe"
TEXT = "#e2e8f0"
FONT_SCALE = 0.78
BORDER_PAD_Y = 4
BORDER_RADIUS = 8
GLOW_PAD = 6
SUPERSAMPLE = 2
UIA_CACHE_SECS = 0.15
HIDE_TIMEOUT_SECS = 0.08


@dataclass(frozen=True)
class InputGeometry:
    bounds: tuple[int, int, int, int]
    caret: tuple[int, int, int] | None = None  # x, y, height in physical pixels
    runtime_id: tuple[int, ...] | None = None  # UIA identity within the target


@dataclass(frozen=True)
class Row:
    x: int
    y: int
    width: int
    height: int
    start: int
    end: int


@lru_cache(maxsize=64)
def _font(height, scale=1):
    size = max(5, round(height * FONT_SCALE)) * scale
    fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    for name in ("msyh.ttc", "seguiemj.ttf", "segoeui.ttf"):
        try:
            return ImageFont.truetype(str(fonts / name), size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _pad_x(height):
    return max(8, round(height * 0.42))


def _intersection(a, b):
    rect = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    return rect if rect[0] < rect[2] and rect[1] < rect[3] else None


def _inside(point, rect):
    return rect[0] <= point[0] <= rect[2] and rect[1] <= point[1] <= rect[3]


def layout_rows(text, geometry):
    left, top, right, bottom = geometry.bounds
    caret = geometry.caret
    if not caret or not _inside(caret, geometry.bounds) or caret[2] <= 0:
        return []
    x, y, height = caret
    height = min(height, bottom - top)
    y = min(y, bottom - height)
    if height < 7 or right - left <= 8:
        return []
    font = _font(height, SUPERSAMPLE)
    pad = _pad_x(height)
    rows = []
    start = 0
    while start < len(text) and y + height <= bottom:
        stop = text.find("\n", start)
        if stop < 0:
            stop = len(text)
        if start < stop:
            first_width = ceil(font.getlength(text[start:start + 1]) / SUPERSAMPLE) + 2 * pad + 2
            if first_width > right - left:
                break
            x = min(x, right - first_width)
        available = right - x - 2 * pad - 2
        lo, hi = start, stop
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if font.getlength(text[start:mid]) / SUPERSAMPLE <= available:
                lo = mid
            else:
                hi = mid - 1
        if lo > start:
            width = ceil(font.getlength(text[start:lo]) / SUPERSAMPLE) + 2 * pad + 2
            rows.append(Row(x, y, width, height, start, lo))
        if lo == stop:
            start = stop + 1
        else:
            start = lo
        x, y = left, y + height
    return rows


@lru_cache(maxsize=64)
def _row_gradients(width, status):
    palette = NEON_GRADIENTS[status]
    glow_pixels, tube_pixels, core_pixels = [], [], []
    last = max(1, width - 1)
    base_stop = round(last * 0.60)
    warm_stop = min(last, max(base_stop + 1, round(last * 0.82)))
    for x in range(width):
        if x <= base_stop:
            glow_color = palette["glow"]
            tube_color = palette["base"]
        elif x <= warm_stop:
            fraction = (x - base_stop) / max(1, warm_stop - base_stop)
            glow_color = tuple(round(a + (b - a) * fraction) for a, b in zip(palette["glow"], palette["warm"]))
            tube_color = tuple(round(a + (b - a) * fraction) for a, b in zip(palette["base"], palette["warm"]))
        else:
            fraction = (x - warm_stop) / max(1, last - warm_stop)
            glow_color = tuple(round(a + (b - a) * fraction) for a, b in zip(palette["warm"], palette["hot"]))
            tube_color = tuple(round(a + (b - a) * fraction) for a, b in zip(palette["warm"], palette["hot"]))
        glow_pixels.append(glow_color)
        tube_pixels.append(tube_color)
        core_pixels.append(tuple(round(c + (255 - c) * 0.5) for c in tube_color))
    glow_band = Image.new("RGB", (width, 1))
    tube_band = Image.new("RGB", (width, 1))
    core_band = Image.new("RGB", (width, 1))
    glow_band.putdata(glow_pixels)
    tube_band.putdata(tube_pixels)
    core_band.putdata(core_pixels)
    return glow_band, tube_band, core_band


def _tinted(gradient, mask):
    layer = gradient.convert("RGBA")
    layer.putalpha(mask)
    return layer


def glossary_spans(text, terms):
    try:
        from .itn import find_glossary_spans
    except ImportError:
        return []
    return find_glossary_spans(text, terms)


def _render_row(text, row, status, spans, *, last, cursor, pad_top=BORDER_PAD_Y, pad_bottom=BORDER_PAD_Y):
    scale = SUPERSAMPLE
    box_w = row.width
    box_h = row.height + pad_top + pad_bottom
    out_w = box_w + 2 * GLOW_PAD
    out_h = box_h + 2 * GLOW_PAD
    canvas_size = (out_w * scale, out_h * scale)

    bx1 = GLOW_PAD * scale
    by1 = GLOW_PAD * scale
    bx2 = (GLOW_PAD + box_w) * scale - 1
    by2 = (GLOW_PAD + box_h) * scale - 1
    box = (bx1, by1, bx2, by2)
    radius = min(BORDER_RADIUS, box_h // 2) * scale

    frame = Image.new("RGBA", canvas_size)
    ImageDraw.Draw(frame).rounded_rectangle(box, radius, fill=ROW_BG[status])

    palette = NEON_GRADIENTS[status]
    core_inset = max(1, round(0.5 * scale))
    core_box = (bx1 + core_inset, by1 + core_inset, bx2 - core_inset, by2 - core_inset)
    core_radius = max(0, radius - core_inset)

    if last:
        glow_band, tube_band, core_band = _row_gradients(canvas_size[0], status)
        glow_alpha = Image.new("L", canvas_size)
        ImageDraw.Draw(glow_alpha).rounded_rectangle(
            box, radius, outline=155, width=max(1, round(3.2 * scale)))
        frame = Image.alpha_composite(
            frame,
            _tinted(glow_band.resize(canvas_size), glow_alpha.filter(ImageFilter.GaussianBlur(2.2 * scale))),
        )

        tube_alpha = Image.new("L", canvas_size)
        ImageDraw.Draw(tube_alpha).rounded_rectangle(
            box, radius, outline=248, width=max(1, round(1.6 * scale)))
        frame = Image.alpha_composite(frame, _tinted(tube_band.resize(canvas_size), tube_alpha))

        core_alpha = Image.new("L", canvas_size)
        ImageDraw.Draw(core_alpha).rounded_rectangle(
            core_box, core_radius, outline=190, width=max(1, round(0.8 * scale)))
        frame = Image.alpha_composite(frame, _tinted(core_band.resize(canvas_size), core_alpha))
    else:
        glow_alpha = Image.new("L", canvas_size)
        ImageDraw.Draw(glow_alpha).rounded_rectangle(
            box, radius, outline=105, width=max(1, round(2.8 * scale)))
        glow_layer = Image.new("RGBA", canvas_size, (*palette["glow"], 255))
        glow_layer.putalpha(glow_alpha.filter(ImageFilter.GaussianBlur(2.0 * scale)))
        frame = Image.alpha_composite(frame, glow_layer)

        tube_layer = Image.new("RGBA", canvas_size)
        ImageDraw.Draw(tube_layer).rounded_rectangle(
            box, radius, outline=(*palette["base"], 230), width=max(1, round(1.5 * scale)))
        frame = Image.alpha_composite(frame, tube_layer)

        core_rgb = tuple(round(c + (255 - c) * 0.5) for c in palette["base"])
        core_layer = Image.new("RGBA", canvas_size)
        ImageDraw.Draw(core_layer).rounded_rectangle(
            core_box, core_radius, outline=(*core_rgb, 145), width=max(1, round(0.75 * scale)))
        frame = Image.alpha_composite(frame, core_layer)

    font = _font(row.height, scale)
    content = text[row.start:row.end]
    pad = _pad_x(row.height) * scale
    text_x = bx1 + pad
    middle = by1 + (pad_top + row.height / 2) * scale
    inner_pad = max(2, round(2 * scale))
    cap_top = max(by1 + inner_pad, round(middle - row.height * 0.46 * scale))
    cap_bottom = min(by2 - inner_pad, round(middle + row.height * 0.46 * scale))

    for start, end in spans:
        start, end = max(start, row.start), min(end, row.end)
        if start >= end:
            continue
        x1 = text_x + round(font.getlength(text[row.start:start]))
        x2 = text_x + round(font.getlength(text[row.start:end]))
        # Composite the translucent capsule inside the border, including on wrapped terms.
        capsule = Image.new("RGBA", canvas_size)
        if x2 > x1:
            ImageDraw.Draw(capsule).rounded_rectangle(
                (max(bx1 + inner_pad, x1 - 2 * scale), cap_top,
                 min(bx2 - inner_pad, x2 + 2 * scale), cap_bottom),
                radius=4 * scale, fill=TERM_BG, outline=TERM_BORDER, width=scale,
            )
            frame = Image.alpha_composite(frame, capsule)

    draw = ImageDraw.Draw(frame)
    draw.text((text_x, middle), content, fill=TEXT, font=font, anchor="lm")
    for start, end in spans:
        start, end = max(start, row.start), min(end, row.end)
        if start < end:
            x = text_x + font.getlength(text[row.start:start])
            draw.text((x, middle), text[start:end], fill=TERM_TEXT, font=font, anchor="lm")

    if last and cursor:
        cx = min(bx2 - 2 * scale, text_x + ceil(font.getlength(content)) + scale)
        cy1 = max(by1 + 2 * scale, round(middle - row.height * 0.40 * scale))
        cy2 = min(by2 - 2 * scale, round(middle + row.height * 0.40 * scale))
        draw.line((cx, cy1, cx, cy2), fill=TEXT, width=max(1, round(1.25 * scale)))

    return frame.resize((out_w, out_h), Image.Resampling.LANCZOS)


def render_preview(text, geometry, status, spans=(), *, cursor=True):
    rows = layout_rows(text, geometry)
    if not rows:
        return None
    canvas_left = min(row.x for row in rows) - GLOW_PAD
    canvas_top = rows[0].y - BORDER_PAD_Y - GLOW_PAD
    canvas_right = max(row.x + row.width for row in rows) + GLOW_PAD
    canvas_bottom = rows[-1].y + rows[-1].height + BORDER_PAD_Y + GLOW_PAD
    frame = Image.new("RGBA", (canvas_right - canvas_left, canvas_bottom - canvas_top))
    for index, row in enumerate(rows):
        last = index == len(rows) - 1 and row.end == len(text)
        pad_top = BORDER_PAD_Y if index == 0 else 0
        pad_bottom = BORDER_PAD_Y if index == len(rows) - 1 else 0
        artwork = _render_row(
            text, row, status, spans, last=last, cursor=cursor,
            pad_top=pad_top, pad_bottom=pad_bottom,
        )
        dest = (row.x - GLOW_PAD - canvas_left, row.y - pad_top - GLOW_PAD - canvas_top)
        frame.alpha_composite(artwork, dest)
    return (canvas_left, canvas_top), frame


class _GUIThreadInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD), ("flags", wintypes.DWORD),
        *((name, wintypes.HWND) for name in ("active", "focus", "capture", "menu", "move", "caret")),
        ("caret_rect", wintypes.RECT),
    ]


def _client_rect(gui, hwnd):
    left, top, right, bottom = gui.GetClientRect(hwnd)
    x1, y1 = gui.ClientToScreen(hwnd, (left, top))
    x2, y2 = gui.ClientToScreen(hwnd, (right, bottom))
    return x1, y1, x2, y2


class _Win32Input:
    def __init__(self, win):
        self.win = win
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.get_info = user32.GetGUIThreadInfo
        self.get_info.argtypes = (wintypes.DWORD, ctypes.POINTER(_GUIThreadInfo))
        self.get_info.restype = wintypes.BOOL
        self.window_dpi_context = user32.GetWindowDpiAwarenessContext
        self.window_dpi_context.argtypes = (wintypes.HWND,)
        self.window_dpi_context.restype = ctypes.c_void_p
        self.set_dpi_context = user32.SetThreadDpiAwarenessContext
        self.set_dpi_context.argtypes = (ctypes.c_void_p,)
        self.set_dpi_context.restype = ctypes.c_void_p

    def _physical_caret(self, hwnd, rect):
        # GUITHREADINFO reports coordinates in the caret owner's DPI space.
        left, top, right, bottom = _client_rect(self.win.gui, hwnd)
        scale_x = scale_y = 1.0
        previous = self.set_dpi_context(self.window_dpi_context(hwnd))
        if previous:
            try:
                _, _, logical_width, logical_height = self.win.gui.GetClientRect(hwnd)
            finally:
                self.set_dpi_context(previous)
            if logical_width and logical_height:
                scale_x = (right - left) / logical_width
                scale_y = (bottom - top) / logical_height
        x = left + round(rect.left * scale_x)
        y = top + round(rect.top * scale_y)
        return x, y, round((rect.bottom - rect.top) * scale_y)

    def inspect(self, target):
        import win32process

        gui = self.win.gui
        hwnd, pid = target
        if not hwnd or gui.GetForegroundWindow() != hwnd or gui.IsIconic(hwnd):
            return None, None
        thread, owner = win32process.GetWindowThreadProcessId(hwnd)
        if not thread or owner != pid:
            return None, None
        limits = _intersection(_client_rect(gui, hwnd), self.win.desktop_bounds())
        info = _GUIThreadInfo(size=ctypes.sizeof(_GUIThreadInfo))
        if limits is None or not self.get_info(thread, ctypes.byref(info)):
            return limits, None
        focus = info.focus
        caret = None
        if info.caret and (info.caret == hwnd or gui.IsChild(hwnd, info.caret)):
            rect = info.caret_rect
            if rect.bottom > rect.top:
                caret = self._physical_caret(info.caret, rect)
        if not focus or (focus != hwnd and not gui.IsChild(hwnd, focus)):
            return limits, None
        style = gui.GetWindowLong(focus, self.win.con.GWL_STYLE)
        edit = gui.GetClassName(focus).lower()
        is_edit = edit == "edit" or "richedit" in edit or edit.endswith(".edit")
        if is_edit and style & (0x20 | 0x800):  # ES_PASSWORD | ES_READONLY
            return limits, None
        if not is_edit and (focus == hwnd or info.caret != focus or caret is None):
            return limits, None
        bounds = _intersection(_client_rect(gui, focus), limits)
        return limits, InputGeometry(bounds, caret) if bounds else None


class _UiaInput:
    """Managed UIA client from Windows .NET. Construct and use on the probe thread."""

    def __init__(self):
        import clr

        suffix = ", Version=4.0.0.0, Culture=neutral, PublicKeyToken=31bf3856ad364e35"
        for name in ("WindowsBase", "UIAutomationTypes", "UIAutomationClient"):
            clr.AddReference(name + suffix)
        from System.Windows.Automation import AutomationElement, ControlType, TextPattern, ValuePattern
        from System.Windows.Automation.Text import TextPatternRangeEndpoint, TextUnit

        self.element = AutomationElement
        self.control = ControlType
        self.text = TextPattern
        self.value = ValuePattern
        self.endpoint = TextPatternRangeEndpoint
        self.unit = TextUnit

    def inspect(self, target):
        import win32gui

        if win32gui.GetForegroundWindow() != target[0]:
            return None
        element = self.element.FocusedElement
        if element is None:
            return None
        current = element.Current
        if (not current.IsEnabled or current.IsOffscreen or current.IsPassword
                or not current.HasKeyboardFocus or current.ProcessId != target[1]):
            return None
        has_text, pattern = element.TryGetCurrentPattern(self.text.Pattern)
        has_value, value = element.TryGetCurrentPattern(self.value.Pattern)
        if has_value and value.Current.IsReadOnly:
            return None
        if current.ControlType not in (self.control.Edit, self.control.Document, self.control.Custom):
            return None
        editable = has_value or current.ControlType == self.control.Edit
        rect = current.BoundingRectangle
        if rect.IsEmpty:
            return None
        bounds = floor(rect.Left), floor(rect.Top), ceil(rect.Right), ceil(rect.Bottom)
        caret = None
        if has_text:
            try:
                visible = pattern.GetSelection()
                if len(visible):
                    selection = visible[0]
                    read_only = selection.GetAttributeValue(self.text.IsReadOnlyAttribute)
                    if isinstance(read_only, bool):
                        if read_only:
                            return None
                        editable = True
                    caret = self._insertion_point(selection, bounds)
            except Exception:
                log.debug("UI Automation caret unavailable; keeping focused input bounds", exc_info=True)
        if editable and win32gui.GetForegroundWindow() == target[0]:
            return InputGeometry(bounds, caret, tuple(element.GetRuntimeId()))
        return None

    def _insertion_point(self, selection, bounds):
        start, end = self.endpoint.Start, self.endpoint.End
        point = selection.Clone()
        point.MoveEndpointByRange(start, point, end)
        for rect in point.GetBoundingRectangles():
            caret = round(rect.Left), round(rect.Top), round(rect.Height)
            if caret[2] > 0 and _inside(caret, bounds):
                return caret
        # Chromium can move the endpoint over a trailing newline or an invisible
        # character and still return no usable rectangle. Probe both directions.
        for endpoint, step in ((end, 1), (start, -1)):
            character = point.Clone()
            if not character.MoveEndpointByUnit(endpoint, self.unit.Character, step):
                continue
            if character.GetText(2) in ("", "\n", "\r", "\r\n"):
                continue
            rectangles = list(character.GetBoundingRectangles())
            if step < 0:
                rectangles.reverse()
            for rect in rectangles:
                x = rect.Left if step > 0 else rect.Right
                caret = round(x), round(rect.Top), round(rect.Height)
                if rect.Width > 0 and caret[2] > 0 and _inside(caret, bounds):
                    return caret
        return None


class _UiaProbe:
    """Coalesce provider calls off the native window thread; a slow provider can't block hiding."""

    def __init__(self):
        self.condition = threading.Condition()
        self.request = None
        self.result = None
        self.last_valid = None
        self.next_request = 0.0
        self.last_key = None
        self.closed = False
        self.thread = threading.Thread(target=self._run, name="inline-uia", daemon=True)

    def lookup(self, key):
        now = time.monotonic()
        with self.condition:
            if key != self.last_key or now >= self.next_request:
                self.request = key
                self.last_key = key
                self.next_request = now + 0.10
                self.condition.notify()
            if self.result and self.result[0] == key and now - self.result[1] < UIA_CACHE_SECS:
                geometry = self.result[2]
                if geometry and geometry.caret is None and geometry.runtime_id and self.last_valid:
                    cached_key, measured_at, cached = self.last_valid
                    if (cached_key == key and now - measured_at < UIA_CACHE_SECS
                            and cached.runtime_id == geometry.runtime_id and cached.bounds == geometry.bounds):
                        return cached
                return geometry
            return None

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()

    def _run(self):
        import pythoncom

        try:
            pythoncom.CoInitializeEx(pythoncom.COINIT_MULTITHREADED)
        except Exception:
            log.debug("UI Automation apartment unavailable", exc_info=True)
            return
        try:
            client = _UiaInput()
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.closed or self.request is not None)
                    if self.closed:
                        return
                    key, self.request = self.request, None
                    started_at = time.monotonic()
                try:
                    geometry = client.inspect(key[0])
                except Exception:
                    # Providers can disappear between the focus query and the range query.
                    log.debug("UI Automation geometry unavailable", exc_info=True)
                    geometry = None
                with self.condition:
                    self.result = key, started_at, geometry
                    if geometry and geometry.caret:
                        self.last_valid = self.result
        except Exception:
            log.debug("UI Automation unavailable; using Win32 input geometry", exc_info=True)
        finally:
            pythoncom.CoUninitialize()


class InlinePreviewController:
    _UPDATE = 0x8001  # WM_APP + 1
    _HIDE = 0x8002
    _TIMER = 1

    def __init__(self):
        self._lock = threading.Lock()
        self._request = None
        self._generation = 0
        self._hwnd = None
        self._stopping = False
        self._timer = False
        self._render_key = None
        self._hide_ack = None
        self._span_key = None
        self._spans = ()
        self._probe = _UiaProbe()
        self._thread = threading.Thread(target=self._run, name="inline-preview", daemon=True)

    def start(self):
        self._probe.thread.start()
        self._thread.start()

    def update(self, target, status, text, terms):
        external = target and target[0] and target[1] and target[1] != os.getpid()
        request = (target, status, text, terms) if external else None
        with self._lock:
            if self._stopping or request == self._request:
                return
            if self._request is None or request is None or self._request[0] != request[0]:
                self._generation += 1
            self._request = request
            self._post(self._UPDATE)

    def hide(self):
        with self._lock:
            if self._request is not None:
                self._request = None
                self._generation += 1
            if not self._hwnd:
                return True
            if self._hide_ack is None:
                self._hide_ack = threading.Event()
                self._post(self._HIDE)
            ack = self._hide_ack
        return ack.wait(HIDE_TIMEOUT_SECS)

    def stop(self):
        with self._lock:
            self._stopping = True
            if self._hwnd:
                self._post(self._win.con.WM_CLOSE)
        self._probe.close()
        if self._thread.ident is not None:
            self._thread.join(timeout=2)
        if self._probe.thread.ident is not None:
            self._probe.thread.join(timeout=1)

    def _post(self, message):
        if self._hwnd:
            try:
                self._win.gui.PostMessage(self._hwnd, message, 0, 0)
            except self._win.api.error:
                log.debug("Inline preview window already closing", exc_info=True)

    def _run(self):
        try:
            self._win = _Win32()
            self._input = _Win32Input(self._win)
            gui, con = self._win.gui, self._win.con
            cls = gui.WNDCLASS()
            cls.hInstance = self._win.api.GetModuleHandle(None)
            cls.lpszClassName = f"Voice2TextInlinePreview_{id(self):x}"
            cls.lpfnWndProc = self._window_proc
            atom = gui.RegisterClass(cls)
            try:
                styles = (con.WS_EX_NOACTIVATE | con.WS_EX_TOPMOST | con.WS_EX_TOOLWINDOW
                          | con.WS_EX_TRANSPARENT | con.WS_EX_LAYERED)
                hwnd = gui.CreateWindowEx(styles, atom, "Voice2Text Inline Preview", con.WS_POPUP,
                                          0, 0, 0, 0, 0, 0, cls.hInstance, None)
                try:
                    with self._lock:
                        if self._stopping:
                            return
                        self._hwnd = hwnd
                    self._refresh(hwnd)
                    gui.PumpMessages()
                finally:
                    gui.DestroyWindow(hwnd)
                    with self._lock:
                        self._hwnd = None
                        self._ack_hidden()
            finally:
                gui.UnregisterClass(atom, cls.hInstance)
        except Exception:
            log.exception("Inline preview unavailable; recording can continue")

    def _window_proc(self, hwnd, message, wparam, lparam):
        gui, con = self._win.gui, self._win.con
        if message == con.WM_MOUSEACTIVATE:
            return con.MA_NOACTIVATE
        if message == con.WM_NCHITTEST:
            return con.HTTRANSPARENT
        if message == con.WM_CLOSE:
            gui.PostQuitMessage(0)
            return 0
        if message == self._HIDE:
            self._hide_window(hwnd)
            with self._lock:
                self._ack_hidden()
            return 0
        if message == self._UPDATE or (message == con.WM_TIMER and wparam == self._TIMER):
            try:
                self._refresh(hwnd)
            except Exception:
                self._hide_window(hwnd)
                log.debug("Could not update the inline preview", exc_info=True)
            return 0
        return gui.DefWindowProc(hwnd, message, wparam, lparam)

    def _ack_hidden(self):
        if self._hide_ack is not None:
            self._hide_ack.set()
            self._hide_ack = None

    def _hide_window(self, hwnd):
        if self._render_key is not None:
            self._win.gui.ShowWindow(hwnd, self._win.con.SW_HIDE)
            self._render_key = None

    def _refresh(self, hwnd):
        with self._lock:
            request, generation = self._request, self._generation
        if bool(request) != self._timer:
            if request:
                if not self._win.set_timer(hwnd, self._TIMER, 100, None):
                    raise ctypes.WinError(ctypes.get_last_error())
            else:
                self._win.kill_timer(hwnd, self._TIMER)
            self._timer = bool(request)
        if request is None:
            self._hide_window(hwnd)
            return
        target, status, text, terms = request
        limits, native = self._input.inspect(target)
        geometry = None
        if limits:
            uia = self._probe.lookup((target, generation))
            if uia and (bounds := _intersection(uia.bounds, limits)):
                if uia.caret and _inside(uia.caret, bounds):
                    geometry = InputGeometry(bounds, uia.caret)
                elif native and native.caret and _inside(native.caret, bounds):
                    geometry = InputGeometry(bounds, native.caret)
            else:
                geometry = native
        if not geometry or not text:
            self._hide_window(hwnd)
            return
        cursor = bool(int(time.monotonic() * 2) % 2)
        key = request, geometry, cursor
        if key == self._render_key:
            return
        if (text, terms) != self._span_key:
            self._spans = glossary_spans(text, terms)
            self._span_key = text, terms
        result = render_preview(text, geometry, status, self._spans, cursor=cursor)
        if result is None:
            self._hide_window(hwnd)
            return
        position, frame = result
        with self._lock:
            if self._request != request or self._generation != generation or self._stopping:
                return
        self._win.present(hwnd, position, frame)
        if self._render_key is None:
            self._win.gui.ShowWindow(hwnd, self._win.con.SW_SHOWNOACTIVATE)
        self._render_key = key
