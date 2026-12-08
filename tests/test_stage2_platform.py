import errno
import socket
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from starlette.testclient import TestClient

from backend import app, audio, service, startup, storage, stt
from backend.server import create_app
from scripts import build_release


def test_migrates_old_settings_and_applies_startup(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    path = config / "settings.local.yaml"
    path.write_text("stt_engine: faster_whisper\nmodel_size: tiny\ndevice: cuda\n", encoding="utf-8")
    changes = []

    def record_startup(enabled, root):
        changes.append((enabled, root))
        return nullcontext()

    monkeypatch.setattr(service, "launch_on_startup", record_startup)
    instance = service.Service(tmp_path)
    try:
        with TestClient(create_app(instance, tmp_path / "frontend"),
                        base_url="http://127.0.0.1:17890") as client:
            original = client.get("/api/settings").json()
            assert client.head("/api/settings").status_code == 200
            assert original == {
                "hotkey": "f9", "hotkey_mode": "hold", "stt_engine": "paraformer_zh", "input_device": None,
                "mic_warm_standby": True, "launch_on_startup": False,
                "auto_enter": False, "overlay_position": "bottom_center", "model_ready": False,
                "always_on_top": True, "streaming_paste": True,
                "cloud_enabled": False, "cloud_mode": "llm_polish",
                "cloud_api_base": "", "cloud_api_key": "", "cloud_model": "",
                "theme": "auto",
            }
            for patch in ({"auto_enter": True}, {"input_device": 1}, {"input_device": ""},
                          {"mic_warm_standby": "false"},
                          {"launch_on_startup": "true"}):
                assert client.put("/api/settings", json=patch).status_code == 422
            assert client.put("/api/settings", json={"launch_on_startup": True},
                              headers={"Origin": "null"}).status_code == 403
            assert client.put("/api/settings", json={"launch_on_startup": True},
                              headers={"Origin": "http://127.0.0.1:19000"}).status_code == 403
            assert not changes

            patch = {"input_device": "3", "mic_warm_standby": False,
                     "launch_on_startup": True, "always_on_top": False}
            assert client.put("/api/settings", json=patch,
                              headers={"Origin": "http://127.0.0.1:17890"}).json() == original | patch
            saved = storage.SettingsStore(path).snapshot()
            assert saved.input_device == "3"
            assert saved.mic_warm_standby is False
            assert saved.launch_on_startup is True
            assert saved.always_on_top is False
            assert client.put("/api/settings", json={"input_device": None}).json()["input_device"] is None
            assert changes == [(True, tmp_path)]
            assert client.put("/api/settings", json={"launch_on_startup": False}).is_success
            assert changes == [(True, tmp_path), (False, tmp_path)]
    finally:
        instance.stop()


def test_service_reuses_paraformer_across_settings_updates(tmp_path, monkeypatch):
    engine = object()
    factory = MagicMock(return_value=engine)
    monkeypatch.setattr(stt, "create_stt_engine", factory)
    instance = service.Service(tmp_path)
    try:
        assert instance.engine() is engine
        instance.update_settings({"theme": "dark"})
        assert instance.engine() is engine
        factory.assert_called_once_with(tmp_path / "models")
    finally:
        instance.stop()


def test_devices_skip_outputs_and_degrade_on_failure(tmp_path, monkeypatch):
    devices = [
        {"name": "Speaker", "max_input_channels": 0},
        {"name": "麦克风", "max_input_channels": 2, "default_samplerate": 48000.0},
    ]
    portaudio = SimpleNamespace(default=SimpleNamespace(device=[1, 0]),
                               query_devices=MagicMock(return_value=devices))
    monkeypatch.setitem(sys.modules, "sounddevice", portaudio)
    instance = service.Service(tmp_path)
    try:
        with TestClient(create_app(instance, tmp_path / "frontend"),
                        base_url="http://127.0.0.1:17890") as client:
            assert client.get("/api/devices").json() == {
                "default_id": "1",
                "devices": [{"id": "1", "name": "麦克风", "is_default": True, "sample_rate": 48000}],
            }
            portaudio.default.device[0] = -1
            unselected = client.get("/api/devices").json()
            assert unselected["default_id"] is None and unselected["devices"][0]["is_default"] is False
            portaudio.query_devices.return_value = devices[:1]
            assert client.get("/api/devices").json() == {"default_id": None, "devices": []}
            portaudio.query_devices.side_effect = OSError("driver unavailable")
            response = client.get("/api/devices")
            assert response.is_success and response.json() == {"default_id": None, "devices": []}
    finally:
        instance.stop()


def test_recording_uses_saved_mic_and_recovers_from_disconnection(tmp_path, monkeypatch):
    class PortAudioError(Exception):
        pass

    disconnected = MagicMock()
    disconnected.start.side_effect = PortAudioError("device disconnected")
    default = MagicMock()
    selected = MagicMock()
    factory = MagicMock(side_effect=[disconnected, default, selected])
    monkeypatch.setitem(sys.modules, "sounddevice",
                        SimpleNamespace(InputStream=factory, PortAudioError=PortAudioError))
    instance = service.Service(tmp_path)
    try:
        instance.update_settings({"input_device": "5"})
        instance.press().result(3)
        instance.release().result(3)
        assert [call.kwargs["device"] for call in factory.call_args_list] == [5, None]
        assert all(call.kwargs["samplerate"] == audio.SAMPLE_RATE for call in factory.call_args_list)
        disconnected.close.assert_called_once()
        default.close.assert_called_once()
        instance.press().result(3)
        instance.release().result(3)
        assert factory.call_args.kwargs["device"] == 5
        selected.close.assert_called_once()
    finally:
        instance.stop()


@pytest.fixture
def registry(monkeypatch):
    values = {}
    handle = nullcontext()
    winreg = SimpleNamespace(KEY_QUERY_VALUE=1, KEY_SET_VALUE=2, HKEY_CURRENT_USER=3, REG_SZ=4)

    def query(key, name):
        assert key is handle and name in {startup.RUN_VALUE}
        if name not in values:
            raise FileNotFoundError
        return values[name]

    winreg.OpenKey = MagicMock(return_value=handle)
    winreg.CreateKeyEx = MagicMock(return_value=handle)
    winreg.QueryValueEx = query
    winreg.SetValueEx = MagicMock(side_effect=lambda key, name, reserved, kind, value:
                                 values.update({name: (value, kind)}))
    winreg.DeleteValue = MagicMock(side_effect=lambda key, name: values.pop(name))
    monkeypatch.setitem(sys.modules, "winreg", winreg)
    monkeypatch.setattr(startup, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(startup, "startup_command", lambda root: "Voice2Text_2.exe")
    return winreg, values


def test_registry_toggle_updates_current_user(registry, tmp_path):
    winreg, values = registry
    winreg.OpenKey.side_effect = FileNotFoundError
    with startup.launch_on_startup(False, tmp_path):
        pass
    winreg.CreateKeyEx.assert_not_called()
    with startup.launch_on_startup(True, tmp_path):
        assert values == {startup.RUN_VALUE: ("Voice2Text_2.exe", winreg.REG_SZ)}
    winreg.CreateKeyEx.assert_called_once_with(winreg.HKEY_CURRENT_USER,
                                              r"Software\Microsoft\Windows\CurrentVersion\Run", 0, 3)
    winreg.OpenKey.side_effect = None
    with startup.launch_on_startup(False, tmp_path):
        assert not values
    with startup.launch_on_startup(False, tmp_path):
        assert not values
    winreg.DeleteValue.assert_called_once()


def test_release_installs_builtin_vocab_and_preserves_user_dictionary(tmp_path):
    root = Path(__file__).resolve().parents[1]
    release = tmp_path / "dist/Voice2Text"
    bundle = tmp_path / "bundle"

    def install(payload):
        (bundle / "_internal").mkdir(parents=True)
        (bundle / "Voice2Text_2.exe").write_bytes(payload)
        build_release.install_release(bundle, release)

    install(b"build one")
    user = release / "config/glossary.yaml"
    builtin = release / "config/builtin_vocab.yaml"
    assert user.read_bytes() == (root / "config/glossary.yaml").read_bytes()
    assert builtin.read_bytes() == (root / "config/builtin_vocab.yaml").read_bytes()
    user.write_bytes(b"hotwords: [Custom]\nreplacements: []\n")
    builtin.write_bytes(b"old builtin")
    install(b"build two")
    assert user.read_bytes() == b"hotwords: [Custom]\nreplacements: []\n"
    assert builtin.read_bytes() == (root / "config/builtin_vocab.yaml").read_bytes()
    assert (release / "Voice2Text_2.exe").read_bytes() == b"build two"


@pytest.mark.parametrize("enabled", [False, True])
def test_registry_toggle_keeps_other_installations(registry, tmp_path, enabled):
    winreg, values = registry
    values.update({"Voice2Orca": ("old.exe", winreg.REG_SZ), "Voice2Text": ("other.exe", winreg.REG_SZ)})
    with startup.launch_on_startup(enabled, tmp_path):
        assert values["Voice2Orca"] == ("old.exe", winreg.REG_SZ)
        assert values["Voice2Text"] == ("other.exe", winreg.REG_SZ)
        assert values.get(startup.RUN_VALUE) == (("Voice2Text_2.exe", winreg.REG_SZ) if enabled else None)


def test_registry_and_settings_stay_consistent_on_failure(registry, tmp_path, monkeypatch):
    winreg, values = registry
    values["Voice2Orca"] = ("existing.exe", winreg.REG_SZ)
    values[startup.RUN_VALUE] = ("previous.exe", winreg.REG_SZ)
    instance = service.Service(tmp_path)
    try:
        with TestClient(create_app(instance, tmp_path / "frontend"),
                        base_url="http://127.0.0.1:17890") as client:
            with monkeypatch.context() as patch:
                patch.setattr(storage, "atomic_write", MagicMock(side_effect=OSError("disk full")))
                assert client.put("/api/settings", json={"launch_on_startup": True}).status_code == 500
            assert values["Voice2Orca"] == ("existing.exe", winreg.REG_SZ)
            assert values[startup.RUN_VALUE] == ("previous.exe", winreg.REG_SZ)
            assert not instance.settings.snapshot().launch_on_startup
            assert not instance.settings.path.exists()
            winreg.OpenKey.side_effect = PermissionError
            response = client.put("/api/settings", json={"launch_on_startup": True})
            assert response.status_code == 500 and "Windows 开机启动项" in response.json()["detail"]
            assert not instance.settings.path.exists()
    finally:
        instance.stop()


def test_startup_command_uses_windowed_entry_point(monkeypatch):
    directory = Path(Path.cwd().anchor) / "With Spaces"
    pythonw = directory / "pythonw.exe"
    test_sys = SimpleNamespace(executable=str(directory / "python.exe"))
    monkeypatch.setattr(startup, "sys", test_sys)
    monkeypatch.setattr(startup, "__file__", str(directory / "backend/startup.py"))
    monkeypatch.setattr(Path, "is_file", lambda path: path == pythonw)
    assert startup.startup_command(directory) == f'"{pythonw}" "{directory / "backend/app.py"}"'
    custom = directory / "Custom Preferences"
    assert startup.startup_command(custom).endswith(f' --root "{custom}"')
    test_sys.frozen = True
    test_sys.executable = str(directory / "Voice2Text_2.exe")
    assert startup.startup_command(directory) == f'"{test_sys.executable}"'


@pytest.fixture
def desktop_entry(monkeypatch, tmp_path):
    message_box = MagicMock()
    no_service = MagicMock()
    no_desktop = MagicMock()
    monkeypatch.setattr(app, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(app, "ctypes", SimpleNamespace(windll=SimpleNamespace(
        user32=SimpleNamespace(MessageBoxW=message_box))))
    monkeypatch.setattr(app, "Service", no_service)
    monkeypatch.setattr(app, "WindowsDesktop", no_desktop)
    monkeypatch.setattr(sys, "argv", ["Voice2Text", "--root", str(tmp_path)])
    yield message_box
    no_service.assert_not_called()
    no_desktop.assert_not_called()


@pytest.mark.parametrize("server_only", [False, True])
def test_occupied_loopback_port_only_notifies_windows_desktop(monkeypatch, desktop_entry, server_only):
    with socket.socket() as first:
        first.bind((app.HOST, 0))
        first.listen()
        monkeypatch.setattr(app, "port", lambda: first.getsockname()[1])
        if server_only:
            sys.argv.append("--server-only")
            with pytest.raises(OSError):
                app.main()
            desktop_entry.assert_not_called()
        else:
            assert app.main() is None
            desktop_entry.assert_called_once_with(
                None, "Voice2Text_2 已在运行中，请查看已打开的窗口。", "Voice2Text_2", 0x40)


@pytest.mark.parametrize(("error_code", "winerror", "address_in_use"), [
    (errno.EADDRINUSE, None, True),
    (10048, None, True),
    (None, 10048, True),
    (errno.EACCES, 10013, False),
])
def test_windows_desktop_only_handles_address_in_use(monkeypatch, desktop_entry, error_code, winerror, address_in_use):
    error = OSError(error_code, "bind failed")
    error.winerror = winerror
    listener = MagicMock()
    listener.bind.side_effect = error
    monkeypatch.setattr(app, "socket", SimpleNamespace(socket=lambda: nullcontext(listener)))
    if address_in_use:
        assert app.main() is None
        desktop_entry.assert_called_once()
    else:
        with pytest.raises(OSError) as raised:
            app.main()
        assert raised.value is error
        desktop_entry.assert_not_called()
    listener.listen.assert_not_called()
