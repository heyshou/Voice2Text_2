import ctypes
import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from backend import floating_pill as pill


@pytest.mark.parametrize("main_hidden", [False, True])
@pytest.mark.parametrize("status", ["idle", "recording", "transcribing", "pasted", "error", "unknown"])
def test_visibility_depends_on_main_window_and_voice_state(status, main_hidden):
    expected = main_hidden and status in {"recording", "transcribing"}
    assert pill.should_show_pill(status, main_hidden) is expected


@pytest.mark.parametrize("hwnd, visible, minimized, expected", [
    (None, False, False, True), (123, False, False, True),
    (123, True, True, True), (123, True, False, False),
])
def test_main_window_visibility(hwnd, visible, minimized, expected):
    gui = SimpleNamespace(IsWindowVisible=lambda handle: visible, IsIconic=lambda handle: minimized)
    assert pill.is_main_minimized_or_hidden(hwnd, gui) is expected


def test_canvas_is_the_compact_icon_capsule():
    # V12.3: the pill is a pure icon capsule again, with no text badge or font machinery.
    assert pill.CANVAS_SIZE == (176, 66)
    assert pill.pill_size(1.0) == (176, 66)
    assert pill.pill_size(2.0) == (352, 132)
    assert not hasattr(pill, "format_pill_badge")
    assert not hasattr(pill, "BADGE_CENTER")
    assert tuple(inspect.signature(pill.render_frame).parameters) == ("status", "level", "elapsed", "dpi_scale")
    assert tuple(inspect.signature(pill.FloatingPillController.update).parameters) == (
        "self", "status", "level", "main_minimized_or_hidden")


def test_default_position_uses_dpi_scaled_bottom_margin():
    size = pill.pill_size(1.5)
    assert size == (264, 99)
    assert pill.default_position((48, 32, 1968, 1040), size, 1.5) == (876, 905)


@pytest.mark.parametrize("cursor, bounds, expected", [
    ((320, 430), (0, 0, 1920, 1080), (300, 400)),
    ((-120, 1200), (0, 0, 1920, 1080), (0, 1014)),
    ((-2100, -400), (-1920, -300, 1920, 1080), (-1920, -300)),
    ((3100, 900), (-1920, -300, 1920, 1080), (1744, 870)),
    ((500, 500), (0, 0, 100, 55), (0, 0)),
])
def test_drag_preserves_grab_offset_and_clamps_to_virtual_desktop(cursor, bounds, expected):
    assert pill.drag_position((200, 300), (220, 330), cursor, (176, 66), bounds) == expected


def test_position_is_remembered_only_by_the_controller_and_reclamped_on_show():
    controller = pill.FloatingPillController()
    work_area = (0, 0, 1920, 1040)
    dual_monitor = (-1920, 0, 1920, 1080)
    primary = (0, 0, 1920, 1080)
    size = (176, 66)
    assert controller.position_for_show(work_area, size, dual_monitor, 1.0) == (872, 950)
    controller.set_custom_position((-450, 400))
    assert controller.position_for_show(work_area, size, dual_monitor, 1.0) == (-450, 400)
    assert controller.position_for_show(work_area, size, primary, 1.0) == (0, 400)
    assert pill.FloatingPillController().position_for_show(work_area, size, dual_monitor, 1.0) == (872, 950)


@pytest.mark.parametrize("status", ["recording", "transcribing", "pasted"])
def test_rgba_frames_are_transparent_and_never_clipped(status):
    frame = pill.render_frame(status, 0.5, 0.25, dpi_scale=1.5)
    assert frame.mode == "RGBA"
    assert frame.size == (264, 99)
    assert frame.getpixel((0, 0)) == (0, 0, 0, 0)
    assert frame.getpixel((132, 49))[3] > 200
    bgra = pill.premultiplied_bgra(frame)
    assert len(bgra) == 264 * 99 * 4
    assert all(max(b, g, r) <= a for b, g, r, a in zip(bgra[0::4], bgra[1::4], bgra[2::4], bgra[3::4]))

    alpha = frame.getchannel("A")
    width, height = frame.size
    edges = ((0, 0, width, 1), (0, height - 1, width, height),
             (0, 0, 1, height), (width - 1, 0, width, height))
    assert all(alpha.crop(edge).getextrema()[1] <= 5 for edge in edges)


def test_recording_frame_keeps_the_microphone_beside_the_waveform():
    frame = pill.render_frame("recording", 0.5, 0.25)
    assert frame.crop((127, 21, 145, 45)).getchannel("G").getextrema()[1] > 200


@pytest.mark.parametrize("status", ["recording", "transcribing", "pasted"])
def test_no_text_column_is_drawn_beside_the_icons(status):
    # V12.3: the pill is icon-only again, so the body right of the artwork stays untouched.
    frame = pill.render_frame(status, 0.5, 0.25)
    assert frame.size == (176, 66)
    assert frame.crop((142, 22, 153, 44)).getchannel("G").getextrema()[1] < 60


@pytest.mark.parametrize(("status", "dominant_channel"), [("recording", 1), ("transcribing", 2)])
def test_neon_border_and_glow_follow_status(status, dominant_channel):
    frame = pill.render_frame(status, 0.5, 0.25)
    border = frame.getpixel((88, 11))
    glow = frame.getpixel((88, 8))
    for pixel in (border, glow):
        assert pixel[dominant_channel] > max(channel for index, channel in enumerate(pixel[:3])
                                            if index != dominant_channel)
    assert 0 < glow[3] < border[3]

    alpha = frame.getchannel("A")
    width, height = frame.size
    edges = ((0, 0, width, 1), (0, height - 1, width, height),
             (0, 0, 1, height), (width - 1, 0, width, height))
    assert all(alpha.crop(edge).getextrema()[1] <= 5 for edge in edges)


def _brightest(frame, region):
    """Most opaque pixel of a region: the neon stroke where the blur fades away."""
    crop = frame.crop(region)
    best = None
    for y in range(crop.height):
        for x in range(crop.width):
            pixel = crop.getpixel((x, y))
            if best is None or pixel[3] > best[3]:
                best = pixel
    return best


def _reddest(frame, region):
    """Visible pixel with the strongest red channel, i.e. the accent's warm tip."""
    crop = frame.crop(region)
    best = None
    for y in range(crop.height):
        for x in range(crop.width):
            pixel = crop.getpixel((x, y))
            if pixel[3] >= 140 and (best is None or pixel[0] > best[0]):
                best = pixel
    return best


def test_recording_border_is_emerald_with_a_warm_bottom_right_tip():
    # V12.4: the emerald tube stays pure on the left, then warms to amber/rose at the
    # bottom-right of the frame instead of staying one flat colour.
    frame = pill.render_frame("recording", 0.5, 0.25)
    left = _brightest(frame, (8, 26, 14, 40))
    right = _reddest(frame, (148, 38, 172, 62))
    assert left[1] > left[0] and left[1] > left[2]
    assert right[0] > left[0] + 60
    assert right[0] >= 180 and right[0] > right[1]


def test_transcribing_border_is_cyan_with_a_violet_bottom_right_tip():
    # V12.4: electric cyan on the left; green and violet blend in at the bottom-right,
    # which shows up as a much stronger red channel than the pure cyan border.
    frame = pill.render_frame("transcribing", 0.5, 0.25)
    left = _brightest(frame, (8, 26, 14, 40))
    right = _reddest(frame, (148, 38, 172, 62))
    assert left[2] > left[0] + 60 and left[1] > left[0] + 60
    assert right[0] > left[0] + 40
    assert right[0] >= 150 and right[2] > right[0] and right[1] < left[1]


@pytest.mark.parametrize("dpi_scale", [1.0, 1.5, 2.0])
@pytest.mark.parametrize("status", ["recording", "transcribing"])
def test_gradient_frames_keep_the_outer_ring_fully_transparent(status, dpi_scale):
    frame = pill.render_frame(status, 0.5, 0.25, dpi_scale=dpi_scale)
    assert frame.mode == "RGBA"
    assert frame.size == pill.pill_size(dpi_scale)
    alpha = frame.getchannel("A")
    width, height = frame.size
    edges = ((0, 0, width, 1), (0, height - 1, width, height),
             (0, 0, 1, height), (width - 1, 0, width, height))
    assert all(alpha.crop(edge).getextrema()[1] <= 5 for edge in edges)



def test_recording_frame_animates_in_silence_and_responds_to_volume():
    quiet_frame = pill.render_frame("recording", 0, 0).tobytes()
    assert quiet_frame != pill.render_frame("recording", 0, 0.15).tobytes()
    assert quiet_frame != pill.render_frame("recording", 1, 0).tobytes()
    assert pill.render_frame("transcribing", 0, 0).tobytes() != pill.render_frame("transcribing", 0, 0.15).tobytes()


def test_bgra_swizzles_and_premultiplies_in_top_down_order():
    frame = Image.new("RGBA", (1, 3))
    frame.putdata([(100, 50, 200, 128), (230, 70, 10, 255), (255, 255, 255, 0)])
    assert pill.premultiplied_bgra(frame) == bytes([100, 25, 50, 128, 10, 70, 230, 255, 0, 0, 0, 0])


def test_controller_repaints_only_when_the_visible_status_changes(monkeypatch):
    controller = pill.FloatingPillController()
    posted = []
    monkeypatch.setattr(controller, "_post", posted.append)
    controller.update("recording", 0.2, True)
    controller.update("recording", 0.4, True)  # level alone must not repaint
    assert posted == [pill.FloatingPillController._STATE_CHANGED]
    controller.update("transcribing", 0.4, True)
    assert len(posted) == 2
    controller.update("transcribing", 0.4, False)  # hidden main window: pill hides
    assert len(posted) == 3
    assert controller._status is None


@pytest.mark.parametrize("update_fails", [False, True])
def test_present_restores_and_releases_gdi_objects_even_on_update_failure(update_fails):
    calls = []
    frame = Image.new("RGBA", (10, 8), (45, 110, 200, 128))
    expected = pill.premultiplied_bgra(frame)
    bitmap_bits = ctypes.create_string_buffer(len(expected))
    win = object.__new__(pill._Win32)

    def create_dib(dc, info, usage, bits, section, offset):
        assert (info._obj.width, info._obj.height, info._obj.bit_count) == (10, -8, 32)
        bits._obj.value = ctypes.addressof(bitmap_bits)
        calls.append(("create_dib", dc))
        return 200

    def update(hwnd, screen_dc, position, size, dc, source, key, blend, flags):
        assert (hwnd, position, size, dc, source, blend, flags) == (1, (-50, 30), (10, 8), 100, (0, 0), (0, 0, 255, 1), 2)
        assert bitmap_bits.raw == expected
        calls.append(("update", hwnd))
        if update_fails:
            raise RuntimeError("window update failed")

    win.create_dib = create_dib
    win.gui = SimpleNamespace(
        CreateCompatibleDC=lambda dc: calls.append(("create_dc", dc)) or 100,
        SelectObject=lambda dc, bitmap: calls.append(("select", dc, bitmap)) or 201,
        UpdateLayeredWindow=update,
        DeleteDC=lambda dc: calls.append(("delete_dc", dc)),
        DeleteObject=lambda bitmap: calls.append(("delete_bitmap", bitmap)),
    )
    win.con = SimpleNamespace(AC_SRC_OVER=0, AC_SRC_ALPHA=1, ULW_ALPHA=2)
    if update_fails:
        with pytest.raises(RuntimeError, match="window update failed"):
            win.present(1, (-50, 30), frame)
    else:
        win.present(1, (-50, 30), frame)
    assert calls == [("create_dc", 0), ("create_dib", 100), ("select", 100, 200), ("update", 1),
                     ("select", 100, 201), ("delete_dc", 100), ("delete_bitmap", 200)]


def test_native_initialization_error_is_logged_and_does_not_escape(monkeypatch, caplog):
    def unavailable():
        raise OSError("no interactive desktop")

    monkeypatch.setattr(pill, "_Win32", unavailable)
    controller = pill.FloatingPillController()
    controller.start()
    controller.update("recording", 1.0, True)
    controller.stop()
    assert "Floating pill unavailable" in caplog.text
    assert not controller._thread.is_alive()


def test_resolve_app_icon_prefers_the_bundled_ico(tmp_path):
    from backend import overlay

    assert overlay.resolve_app_icon(tmp_path) is None

    bundled = tmp_path / "frontend" / "assets" / "voice2text.ico"
    bundled.parent.mkdir(parents=True)
    bundled.write_bytes(b"\x00")
    resolved = overlay.resolve_app_icon(tmp_path)
    assert resolved == bundled and resolved.suffix == ".ico"

    root_icon = tmp_path / "Voice2Text_2.ico"
    root_icon.write_bytes(b"\x00")
    assert overlay.resolve_app_icon(tmp_path) == root_icon  # root wins over the assets copy

    project_root = Path(overlay.__file__).resolve().parents[1]
    real_icon = overlay.resolve_app_icon(project_root)
    assert real_icon is not None and real_icon.is_file() and real_icon.suffix == ".ico"
