import ctypes
from ctypes import wintypes
import sys
import time
from types import SimpleNamespace

from PIL import Image
import pytest

from backend import inline_preview as preview
from backend.floating_pill import NEON_GRADIENTS, _Win32


PALETTE_NAMES = ("base", "warm", "hot")


def _palette_class(pixel, palette, tolerance=95):
    """Classify a border pixel after 2x supersampling and glow/tube/core blending."""
    distances = {
        name: sum((pixel[i] - palette[name][i]) ** 2 for i in range(3))
        for name in PALETTE_NAMES
    }
    nearest = min(PALETTE_NAMES, key=distances.get)
    return nearest if distances[nearest] <= tolerance ** 2 else None


@pytest.mark.parametrize("status", ["recording", "transcribing"])
def test_wrapped_rows_only_tint_the_latest_line(status):
    geometry = preview.InputGeometry((100, 200, 258, 328), (190, 204, 24))
    text = "中英混合预览 RTX 4070 多行测试第二行结束"
    rows = preview.layout_rows(text, geometry)
    assert len(rows) >= 3 and rows[-1].end == len(text)
    assert (rows[0].x, rows[0].y) == (190, 204)
    assert all(row.x == 100 for row in rows[1:])
    assert all(row.x + row.width <= 258 and row.y + row.height <= 328 for row in rows)
    (left, top), frame = preview.render_preview(text, geometry, status, cursor=False)
    assert frame.getpixel((0, 0))[3] == 0
    palette = NEON_GRADIENTS[status]
    # 2x supersampling and the glow/tube/core stack blend the 1px border into softer
    # shades, so verify the palette hue rather than the raw pixel.
    for row in rows[:-1]:
        edge = row.x + row.width - left - 1, row.y + row.height // 2 - top
        assert _palette_class(frame.getpixel(edge), palette) == "base"
    row = rows[-1]
    edge = row.x + row.width - left - 1, row.y + row.height // 2 - top
    assert _palette_class(frame.getpixel(edge), palette) == "hot"
    # The flow lives only on the latest row: base at mid-width, warm at the tail.
    bottom = row.y + row.height + preview.BORDER_PAD_Y - 1 - top
    middle = row.x - left + (row.width - 1) // 2
    tail = row.x - left + round((row.width - 1) * 0.87)
    assert _palette_class(frame.getpixel((middle, bottom)), palette) == "base"
    assert _palette_class(frame.getpixel((tail, bottom)), palette) == "warm"


def test_layout_anchors_inside_input_and_truncates_at_its_bottom():
    text = "预览" * 80
    location = preview.InputGeometry((-50, -100, 30, -42), (-40, -92, 22))
    first, *other = preview.layout_rows(text, location)
    assert (first.x, first.y) == (-40, -92)
    assert all(row.x == -50 for row in other)
    # The text rows stay strictly inside the input; only the border/glow pads spill out.
    for row in (first, *other):
        assert -50 <= row.x and row.x + row.width <= 30
        assert -100 <= row.y and row.y + row.height <= -42
    assert other[-1].end < len(text)
    (left, top), frame = preview.render_preview(text, location, "recording")
    xs = [row.x for row in (first, *other)]
    rights = [row.x + row.width for row in (first, *other)]
    assert left == min(xs) - preview.GLOW_PAD
    assert top == first.y - preview.BORDER_PAD_Y - preview.GLOW_PAD
    assert left + frame.width == max(rights) + preview.GLOW_PAD
    assert top + frame.height == other[-1].y + other[-1].height + preview.BORDER_PAD_Y + preview.GLOW_PAD
    assert (*NEON_GRADIENTS["recording"]["hot"], 255) not in {color for _, color in frame.getcolors(frame.width * frame.height)}


@pytest.mark.parametrize("caret", [None, (30, 40, 0), (401, 40, 22)])
def test_missing_or_invalid_caret_hides_preview(caret):
    geometry = preview.InputGeometry((0, 0, 400, 60), caret)
    assert preview.layout_rows("预览", geometry) == []
    assert preview.render_preview("预览", geometry, "recording") is None


@pytest.mark.parametrize("x,y", [(400, 20), (397, 20), (400, 42)])
def test_caret_at_right_edge_keeps_first_glyph_on_same_line(x, y):
    geometry = preview.InputGeometry((0, 20, 400, 42), (x, y, 22))
    row, = preview.layout_rows("预览", geometry)
    assert row.y == 20 and row.start == 0 and row.end >= 1
    assert x - 60 < row.x < x and row.x + row.width <= 400


def test_glossary_capsule_is_translucent_and_inside_intact_neon(monkeypatch):
    text = "RTX 4070 冰蓝显示"
    geometry = preview.InputGeometry((0, 0, 260, 40), (0, 0, 24))
    spans = [(0, 8)]
    _, plain = preview.render_preview(text, geometry, "recording", cursor=False)
    _, marked = preview.render_preview(text, geometry, "recording", spans, cursor=False)
    assert plain.size == marked.size
    assert plain.crop((0, 0, plain.width, 1)).tobytes() == marked.crop((0, 0, marked.width, 1)).tobytes()
    # The capsule is clamped inside the border. Check the bottom neon band (tube plus
    # glow halo, now above GLOW_PAD padding) instead of a fixed y=23 border row.
    band = plain.height - preview.GLOW_PAD - 2
    plain_band = plain.crop((0, band, plain.width, plain.height))
    assert plain_band.tobytes() == marked.crop((0, band, marked.width, marked.height)).tobytes()
    band_colors = {color for _, color in plain_band.getcolors(plain_band.width * plain_band.height)}
    assert any(color[3] > 0 and color[1] > color[0] and color[1] > color[2] for color in band_colors)
    colors = {color for _, color in marked.getcolors(marked.width * marked.height)}
    blended = Image.alpha_composite(Image.new("RGBA", (1, 1), preview.ROW_BG["recording"]),
                                    Image.new("RGBA", (1, 1), (59, 130, 246, 87))).getpixel((0, 0))
    assert blended in colors and (219, 234, 254, 255) in colors
    module = type("ITN", (), {"find_glossary_spans": staticmethod(lambda text, terms: spans)})
    monkeypatch.setitem(sys.modules, "backend.itn", module)
    assert preview.glossary_spans(text, ("RTX 4070",)) == spans


@pytest.mark.parametrize(("kind", "read_only", "expected"), [
    ("edit", False, True), ("document", False, True), ("document", True, False), ("document", None, False),
])
def test_uia_uses_bounds_only_for_focused_writable_inputs(monkeypatch, kind, read_only, expected):
    rect = SimpleNamespace(IsEmpty=False, Left=10, Top=30, Right=210, Bottom=90)
    current = SimpleNamespace(IsEnabled=True, IsOffscreen=False, IsPassword=False,
                              HasKeyboardFocus=True, ProcessId=12, ControlType=kind,
                              BoundingRectangle=rect)
    selection = SimpleNamespace(GetAttributeValue=lambda _: read_only)
    pattern = SimpleNamespace(GetSelection=lambda: [selection])
    element = SimpleNamespace(Current=current, GetRuntimeId=lambda: (1, 2),
                              TryGetCurrentPattern=lambda name: (True, pattern) if name == "text" else (False, None))
    client = preview._UiaInput.__new__(preview._UiaInput)
    client.element = SimpleNamespace(FocusedElement=element)
    client.control = SimpleNamespace(Edit="edit", Document="document", Custom="custom")
    client.text = SimpleNamespace(Pattern="text", IsReadOnlyAttribute="read-only")
    client.value = SimpleNamespace(Pattern="value")
    client._insertion_point = lambda *_: None
    monkeypatch.setitem(sys.modules, "win32gui", SimpleNamespace(GetForegroundWindow=lambda: 100))
    geometry = client.inspect((100, 12))
    assert geometry == (preview.InputGeometry((10, 30, 210, 90), runtime_id=(1, 2)) if expected else None)


@pytest.mark.parametrize("successor", ["\n", "x"])
def test_uia_uses_previous_character_when_successor_has_no_bounds(successor):
    class Range:
        def __init__(self):
            self.step = 0

        def Clone(self):
            return Range()

        def MoveEndpointByRange(self, *_):
            pass

        def MoveEndpointByUnit(self, _, unit, step):
            self.step = step
            return step

        def GetText(self, _):
            return successor if self.step == 1 else "末"

        def GetBoundingRectangles(self):
            return [SimpleNamespace(Left=190, Right=210, Top=30, Width=20, Height=20)] if self.step < 0 else []

    client = preview._UiaInput.__new__(preview._UiaInput)
    client.endpoint = SimpleNamespace(Start=0, End=1)
    client.unit = SimpleNamespace(Character=0)
    assert client._insertion_point(Range(), (10, 30, 210, 90)) == (210, 30, 20)


def test_uia_probe_expires_and_refreshes_on_target_change(monkeypatch):
    now = [1.0]
    monkeypatch.setattr(preview.time, "monotonic", lambda: now[0])
    probe = preview._UiaProbe()
    key = ((100, 10), 1)
    geometry = preview.InputGeometry((0, 0, 50, 30), (10, 10, 20))
    probe.result = key, now[0], geometry
    assert probe.lookup(key) == geometry
    assert probe.lookup((key[0], 2)) is None
    assert probe.request == (key[0], 2)
    now[0] += 0.151
    assert probe.lookup(key) is None


def test_uia_probe_reuses_only_recent_caret_for_same_input(monkeypatch):
    now = [1.0]
    monkeypatch.setattr(preview.time, "monotonic", lambda: now[0])
    probe = preview._UiaProbe()
    key = ((100, 10), 1)
    bounds = (0, 0, 50, 30)
    geometry = preview.InputGeometry(bounds, (10, 10, 20), (1, 2))
    probe.last_valid = key, 0.9, geometry
    missing = preview.InputGeometry(bounds, runtime_id=(1, 2))
    probe.result = key, 1.0, missing
    assert probe.lookup(key) == geometry
    different = preview.InputGeometry(bounds, runtime_id=(2, 3))
    probe.result = key, 1.0, different
    assert probe.lookup(key) == different
    now[0] = 1.051
    probe.result = key, 1.0, missing
    assert probe.lookup(key) == missing


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Win32 GDI")
def test_native_layered_window_styles_hit_test_and_gdi_balance():
    import win32gui

    controller = preview.InlinePreviewController()
    hwnd = None
    controller.start()
    try:
        deadline = time.monotonic() + 4
        while controller._hwnd is None and time.monotonic() < deadline:
            time.sleep(0.01)
        hwnd = controller._hwnd
        assert hwnd
        con = controller._win.con
        styles = (con.WS_EX_NOACTIVATE | con.WS_EX_TOPMOST | con.WS_EX_TOOLWINDOW
                  | con.WS_EX_TRANSPARENT | con.WS_EX_LAYERED)
        assert win32gui.GetWindowLong(hwnd, con.GWL_EXSTYLE) & styles == styles
        assert win32gui.SendMessage(hwnd, con.WM_MOUSEACTIVATE, 0, 0) == con.MA_NOACTIVATE
        assert win32gui.SendMessage(hwnd, con.WM_NCHITTEST, 0, 0) == con.HTTRANSPARENT
        assert not win32gui.IsWindowVisible(hwnd)

        resources = ctypes.WinDLL("user32").GetGuiResources
        resources.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        resources.restype = wintypes.DWORD
        pid = controller._win.api.GetCurrentProcess()
        # Present repeatedly to the hidden native window, using the production DIB path.
        win = _Win32()
        frame = preview.render_preview("GPU 术语", preview.InputGeometry((0, 0, 300, 40), (5, 5, 22)),
                                       "recording", [(0, 3)])[1]
        win.present(hwnd, (0, 0), frame)
        before = resources(pid, 0)
        for _ in range(72):
            win.present(hwnd, (0, 0), frame)
        assert resources(pid, 0) == before
        # Seed a visible surface and let the native message loop acknowledge hiding it.
        controller._render_key = object()
        win32gui.ShowWindow(hwnd, con.SW_SHOWNOACTIVATE)
        assert win32gui.IsWindowVisible(hwnd)
        assert controller.hide()
        assert not win32gui.IsWindowVisible(hwnd)
        assert controller._render_key is None
    finally:
        controller.stop()
    assert hwnd is not None and not win32gui.IsWindow(hwnd)
