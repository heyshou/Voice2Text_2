from types import SimpleNamespace

import pytest

from backend import hotkey as module
from backend.hotkey import HOTKEYS, HOTKEY_LABELS, Hotkey, capture_hotkey
from backend.storage import Settings, SettingsStore


class Steps:
    def __init__(self, sequence):
        self.sequence = iter(sequence)
        self.hotkey = "right_alt"
        self.down = set()

    def wait(self, seconds):
        try:
            self.hotkey, self.down = next(self.sequence)
        except StopIteration:
            return True
        return False


def test_push_to_talk_edges_survive_repeats_and_reconfiguration():
    alt, side_button = HOTKEYS["right_alt"], HOTKEYS["mouse_x2"]
    steps = Steps([
        ("right_alt", {alt}),  # A key held at launch must release before arming.
        ("right_alt", set()),
        ("right_alt", {alt}),
        ("right_alt", {alt}),
        ("mouse_x2", {alt, side_button}),  # Keep tracking the original key until it is released.
        ("mouse_x2", {side_button}),
        ("mouse_x2", {side_button}),
        ("mouse_x2", set()),
        ("mouse_x2", {side_button}),
        ("mouse_x2", set()),
    ])
    actions = []
    hotkey = Hotkey(lambda: Settings(hotkey=steps.hotkey),
                    lambda: actions.append("press"), lambda: actions.append("release"),
                    lambda key: key in steps.down, cancel=lambda: actions.append("cancel"),
                    max_recording_secs=120)
    hotkey.stop_event = steps
    hotkey._run()
    assert actions == ["press", "release", "press", "release"]


def capture_steps(monkeypatch, sequence):
    clock = [0.0]
    sequence = iter(sequence)
    down = [next(sequence)]

    def sleep(seconds):
        clock[0] += seconds
        down[0] = next(sequence, set())

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    return lambda key: key in down[0]


@pytest.mark.parametrize("name", HOTKEYS)
def test_capture_waits_for_initial_release_and_ignores_mouse_clicks(monkeypatch, name):
    key_down = capture_steps(monkeypatch, [{1, HOTKEYS[name]}, set(), {1}, {2}, {HOTKEYS[name]}])
    assert capture_hotkey(key_down) == {"status": "captured", "hotkey": name, "label": HOTKEY_LABELS[name]}


@pytest.mark.parametrize(("sequence", "status"), [
    ([set(), {module.ESC, HOTKEYS["f9"]}], "cancelled"),
    ([{module.ESC, 1}], "cancelled"),
    ([set(), {1}, {2}], "timeout"),
    ([{1}] * 20, "timeout"),
])
def test_capture_cancellation_and_timeout(monkeypatch, sequence, status):
    assert capture_hotkey(capture_steps(monkeypatch, sequence), 0.05) == {
        "status": status, "hotkey": None, "label": None,
    }


def test_settings_accept_all_registered_keys_and_load_legacy_key(tmp_path):
    assert HOTKEYS.keys() == HOTKEY_LABELS.keys()
    assert len(set(HOTKEYS.values())) == len(HOTKEYS)
    assert Settings().hotkey == "f9"
    for key in HOTKEYS:
        assert Settings(hotkey=key).hotkey == key
    for key in ("mouse_left", "mouse_right", "esc"):
        with pytest.raises(ValueError):
            Settings(hotkey=key)
    path = tmp_path / "settings.local.yaml"
    path.write_text("hotkey: f24\n", encoding="utf-8")
    loaded = SettingsStore(path).snapshot()
    assert (loaded.hotkey, loaded.hotkey_mode) == ("f24", "hold")
    assert Settings(hotkey="left_shift+left_ctrl+f9").hotkey == "left_ctrl+left_shift+f9"
    for invalid in ("f9+f10", "left_ctrl+left_ctrl", "left_ctrl+", "left_ctrl+mouse_left"):
        with pytest.raises(ValueError):
            Settings(hotkey=invalid)


def test_capture_combination_waits_for_primary_key(monkeypatch):
    ctrl, f9 = HOTKEYS["left_ctrl"], HOTKEYS["f9"]
    key_down = capture_steps(monkeypatch, [set(), {ctrl}, {ctrl}, {ctrl, f9}])
    assert capture_hotkey(key_down) == {
        "status": "captured", "hotkey": "left_ctrl+f9",
        "label": f'{HOTKEY_LABELS["left_ctrl"]} + {HOTKEY_LABELS["f9"]}',
    }


@pytest.mark.parametrize("binding", ["f9", "left_ctrl+f9", "mouse_middle", "mouse_x2"])
def test_toggle_responds_only_to_chord_rising_edges(binding):
    keys = {HOTKEYS[key] for key in binding.split("+")}
    actions = []
    inputs = iter(enumerate([keys, set(), keys, keys, keys, set(), set(), keys, keys, set()]))
    tick, down = 0, set()

    def wait(_):
        nonlocal tick, down
        tick, down = next(inputs, (None, set()))
        return tick is None

    hotkey = Hotkey(lambda: Settings(hotkey=binding, hotkey_mode="toggle"),
                    lambda: actions.append(("press", tick)), lambda: actions.append(("release", tick)),
                    lambda key: key in down, cancel=lambda: actions.append(("cancel", tick)),
                    max_recording_secs=120)
    hotkey.stop_event = SimpleNamespace(wait=wait)
    hotkey._run()
    assert actions == [("press", 2), ("release", 7)]


@pytest.mark.parametrize("reset", ["switch", "capture", "external-stop", "timeout"])
def test_active_toggle_resets_without_treating_held_key_as_a_new_press(reset):
    args = {"hotkey": "mouse_x1", "hotkey_mode": "toggle"}
    actions = []
    down, recording, now = False, False, 0

    def press():
        nonlocal recording
        recording = True
        actions.append("press")

    def finish(action):
        nonlocal recording
        recording = False
        actions.append(action)

    def inputs():
        nonlocal down, recording, now
        yield
        down = True
        yield
        if reset == "switch":
            args["hotkey_mode"] = "hold"
        elif reset == "capture":
            with module._capture_session():
                pass
        elif reset == "external-stop":
            recording = False
        else:
            now = 120
        yield
        yield
        down = False
        yield
        down = True
        yield
        down = False
        yield
        if args["hotkey_mode"] == "toggle":
            down = True
            yield

    schedule = inputs()
    hotkey = Hotkey(lambda: Settings(**args), press, lambda: finish("release"),
                    lambda key: down, cancel=lambda: finish("cancel"), max_recording_secs=120,
                    is_recording=lambda: recording, clock=lambda: now)
    hotkey.stop_event = SimpleNamespace(wait=lambda _: next(schedule, True))
    hotkey._run()
    interruption = {"switch": ["release"], "capture": ["release"], "external-stop": [], "timeout": ["cancel"]}
    assert actions == ["press", *interruption[reset], "press", "release"]


@pytest.mark.parametrize("poll_during_capture", [False, True])
def test_capture_suppresses_previous_binding_until_release(poll_during_capture):
    key = HOTKEYS["mouse_x1"]
    state = {"down": False}
    actions = []

    def wait_steps():
        yield
        state["down"] = True
        if poll_during_capture:
            with module._capture_session():
                yield
        else:
            # Simulate a completed capture between consecutive push-to-talk polls.
            with module._capture_session():
                pass
        yield
        state["down"] = False
        yield
        state["down"] = True
        yield
        state["down"] = False
        yield

    steps = wait_steps()
    hotkey = Hotkey(lambda: Settings(hotkey="mouse_x1"), lambda: actions.append("press"),
                    lambda: actions.append("release"), lambda code: code == key and state["down"],
                    cancel=lambda: actions.append("cancel"), max_recording_secs=120)
    hotkey.stop_event = SimpleNamespace(wait=lambda _: next(steps, True))
    hotkey._run()
    assert actions == ["press", "release"]
