from io import BytesIO
import json
import shutil
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import numpy as np
import pytest
import uvicorn
from starlette.testclient import TestClient

from backend import stt
from backend.audio import Microphone, SAMPLE_RATE
from backend.server import MAX_UPLOAD_FILE_BYTES, create_app, port
from backend.service import Service
from backend.storage import SettingsStore

STATE_FIELDS = {"status", "level", "duration_ms", "text", "raw_text", "corrections_applied",
                "error_code", "error_message", "source", "timestamp"}
SETTINGS_FIELDS = {"hotkey", "hotkey_mode", "stt_engine", "model_ready",
                   "input_device", "mic_warm_standby", "launch_on_startup", "auto_enter",
                   "overlay_position", "always_on_top",
                   "streaming_paste", "cloud_enabled", "cloud_mode", "cloud_api_base", "cloud_api_key",
                   "cloud_model", "theme"}


@pytest.fixture
def service(tmp_path):
    (tmp_path / "config").mkdir()
    seed = Path(__file__).resolve().parents[1] / "tests/seed_glossary.yaml"
    shutil.copyfile(seed, tmp_path / "config/glossary.yaml")
    engine = Service(tmp_path)
    yield engine
    engine.stop()


def test_runtime_status_and_combined_catalog(service, tmp_path):
    with TestClient(create_app(service, tmp_path / "frontend"), base_url="http://127.0.0.1:17891") as client:
        runtime = client.get("/api/runtime").json()
        assert runtime["active_device"] == "cpu"
        assert runtime["stt_engine"] == "paraformer_zh"
        assert list(runtime["engines"]) == ["paraformer_zh"]
        assert not runtime["engines"]["paraformer_zh"]["ready"]
        assert not runtime["engines"]["paraformer_zh"]["punct_ready"]
        assert runtime["engines"]["paraformer_zh"]["label"] == stt.LABEL
        directory = service.models_dir / stt.PARAFORMER_DIR
        directory.mkdir(parents=True)
        for filename in stt.PARAFORMER_FILES:
            (directory / filename).write_bytes(b"fixture")
        runtime = client.get("/api/runtime").json()
        assert runtime["model_ready"] and runtime["engines"]["paraformer_zh"]["ready"]
        model, = client.get("/api/models").json()["models"]
        assert model["asr_ready"] and not model["ready"] and not model["punct_ready"]
        directory = service.models_dir / stt.PUNCT_DIR
        directory.mkdir()
        (directory / "model.onnx").write_bytes(b"fixture")
        assert client.get("/api/runtime").json()["engines"]["paraformer_zh"]["punct_ready"]
        assert client.get("/api/models").json()["models"][0]["ready"]


def test_v7_endpoints_enforce_same_origin_and_content_type(service, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "capture_hotkey", lambda: {
        "status": "captured", "hotkey": "mouse_x1", "label": "鼠标侧键 1 (XButton1)",
    })
    origin = "http://127.0.0.1:17890"
    capture, extract = "/api/hotkey/capture", "/api/glossary/extract-files"
    with TestClient(create_app(service, tmp_path / "frontend"), base_url=origin) as client:
        for different_origin in ("null", "http://localhost:17890", "http://127.0.0.1:17891",
                                 "https://example.org"):
            for path in (capture, extract):
                assert client.post(path, headers={"Origin": different_origin}).status_code == 403
        assert client.post(capture, headers={"Origin": origin}).json() == service.capture_hotkey()
        assert client.post(capture, json={}).status_code == 200
        assert client.post(extract, json={}).status_code == 415
        assert client.post(extract, headers={"Content-Type": "multipart/form-data"}).status_code == 422
        assert client.put("/api/settings", json={"hotkey": "mouse_x1"}).json()["hotkey"] == "mouse_x1"
        assert service.settings.snapshot().hotkey == "mouse_x1"
        for forbidden in ("mouse_left", "mouse_right"):
            assert client.put("/api/settings", json={"hotkey": forbidden}).status_code == 422


def test_hotkey_mode_is_validated_and_persisted(service, tmp_path):
    with TestClient(create_app(service, tmp_path / "frontend"), base_url="http://localhost") as client:
        assert client.get("/api/settings").json()["hotkey_mode"] == "hold"
        response = client.put("/api/settings", json={"hotkey_mode": "toggle", "hotkey": "left_ctrl+f9"})
        assert response.status_code == 200
        assert response.json()["hotkey_mode"] == "toggle"
        assert service.settings.snapshot().hotkey_mode == "toggle"
        saved = SettingsStore(service.settings.path).snapshot()
        assert (saved.hotkey, saved.hotkey_mode) == ("left_ctrl+f9", "toggle")
        for invalid in ("other", "Toggle", True, None):
            assert client.put("/api/settings", json={"hotkey_mode": invalid}).status_code == 422
        assert client.get("/api/settings").json()["hotkey_mode"] == "toggle"
        assert client.put("/api/settings", json={"hotkey_mode": "hold"}).json()["hotkey_mode"] == "hold"


def test_v7_extract_files_decodes_formats_skips_bad_files_and_merges_terms(service, tmp_path):
    docx = BytesIO()
    with ZipFile(docx, "w") as archive:
        archive.writestr("word/document.xml", """
            <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
              <w:body><w:p><w:r><w:t>Sys</w:t></w:r><w:r><w:t>tematic</w:t></w:r></w:p>
              <w:p><w:r><w:t>LD600-I</w:t></w:r></w:p></w:body>
            </w:document>
        """)
    files = [
        ("files", ("paper.docx", docx.getvalue())),
        ("files", ("笔记.md", "Systematic Orca".encode("utf-8-sig"))),
        ("files", ("实验.TXT", "「卡尔曼滤波」 UWB".encode("gb18030"))),
        ("files", ("broken.docx", b"invalid archive")),
        ("files", ("broken.pdf", b"%PDF-1.7\nbroken")),
        ("files", ("data.txt", b"\x00\xff")),
        ("files", ("image.png", b"PNG")),
    ]
    with TestClient(create_app(service, tmp_path / "frontend"), base_url="http://localhost") as client:
        assert client.put("/api/glossary", json={
            "hotwords": ["Orca", "UWB"], "replacements": [],
        }).status_code == 200
        response = client.post("/api/glossary/extract-files", files=files, headers={"Origin": "http://localhost"})
    assert response.status_code == 200
    result = response.json()
    assert result["processed_files"] == ["paper.docx", "笔记.md", "实验.TXT"]
    assert result["skipped_files"] == ["broken.docx", "broken.pdf", "data.txt", "image.png"]
    assert set(result["candidates"]) == {"Systematic", "LD600-I", "卡尔曼滤波"}
    assert set(result["existing_skipped"]) == {"Orca", "UWB"}


def test_extract_files_limits(service, tmp_path):
    assert MAX_UPLOAD_FILE_BYTES == 25 * 1024 * 1024
    with TestClient(create_app(service, tmp_path / "frontend"), base_url="http://localhost") as client:
        url = "/api/glossary/extract-files"
        file = ("files", ("notes.txt", b""))
        assert client.post(url, files=[file] * 20).status_code == 200
        assert client.post(url, files=[file] * 21).status_code == 413
        # Binary content skips term extraction while still exercising the exact upload limit.
        at_limit = b"\x00" * MAX_UPLOAD_FILE_BYTES
        response = client.post(url, files=[("files", ("limit.bin", at_limit))])
        assert response.json()["skipped_files"] == ["limit.bin"]
        assert client.post(url, files=[("files", ("limit.bin", at_limit + b"x"))]).status_code == 413


def test_builtin_l1_api_isolation_and_put_reload(service, tmp_path):
    builtin = tmp_path / "config/builtin_vocab.yaml"
    shutil.copyfile(Path(__file__).resolve().parents[1] / "config" / builtin.name, builtin)
    original = builtin.read_bytes()
    url = "/api/glossary"
    with TestClient(create_app(service, tmp_path / "frontend"), base_url="http://127.0.0.1:17890") as client:
        def test_text(text):
            response = client.post(f"{url}/test", json={"text": text})
            assert response.status_code == 200
            return response.json()["corrected_text"]

        user = client.get(url).json()
        assert "DeepSeek" not in user["hotwords"]
        assert test_text("deep seek、向量数据酷") == "DeepSeek、向量数据库"
        updated = {"hotwords": ["克劳德"], "replacements": [
            {"wrong": ["deep seek"], "right": "自定义", "case_insensitive": True},
        ]}
        assert client.put(url, json=updated).json() == {"ok": True, "hotword_count": 1, "rule_count": 1}
        assert client.get(url).json() == updated
        assert test_text("deep seek、克劳德、post gresql") == "自定义、克劳德、PostgreSQL"
        assert client.put(url, json={"hotwords": [], "replacements": []}).status_code == 200
        assert test_text("deep seek、克劳德") == "DeepSeek、Claude"
        assert builtin.read_bytes() == original
        assert client.get("/config/builtin_vocab.yaml").status_code == 404
        builtin.write_text("hotwords: [", encoding="utf-8")
        assert test_text("deep seek") == "DeepSeek"
        builtin.write_text("hotwords: [SolarPanel]\nreplacements: []\n", encoding="utf-8")
        assert test_text("solar panel、deep seek") == "SolarPanel、deep seek"
        assert client.get(url).json() == {"hotwords": [], "replacements": []}


def test_port_is_independent_of_other_voice2text_installations(monkeypatch):
    monkeypatch.delenv("VOICE2TEXT2_PORT", raising=False)
    monkeypatch.setenv("VOICE2TEXT_PORT", "17890")
    monkeypatch.setenv("VOICE2ORCA_PORT", "17892")
    assert port() == 17891
    monkeypatch.setenv("VOICE2TEXT2_PORT", "17893")
    assert port() == 17893
    for invalid in ("0", "65536", "", "invalid"):
        monkeypatch.setenv("VOICE2TEXT2_PORT", invalid)
        with pytest.raises(ValueError, match="VOICE2TEXT2_PORT"):
            port()


def test_http_contract_and_persistence(service, tmp_path):
    app = create_app(service, tmp_path / "frontend")
    with TestClient(app, base_url="http://127.0.0.1:17890") as client:
        state = client.get("/api/state").json()
        assert state.keys() == STATE_FIELDS
        assert state["status"] == "idle"
        assert state["source"] is None
        assert isinstance(state["timestamp"], int)

        glossary = client.get("/api/glossary").json()
        assert glossary.keys() == {"hotwords", "replacements"}
        initial_hotword_count = len(glossary["hotwords"])
        assert initial_hotword_count >= 50
        assert "Antigravity" in glossary["hotwords"] and "Faster-Whisper" in glossary["hotwords"]
        assert len(glossary["replacements"]) == 8
        raw = "帮我用奥卡叫科德克斯查一下优大步留比"
        assert client.post("/api/glossary/test", json={"text": raw}).json() == {
            "raw_text": raw,
            "corrected_text": "帮我用Orca叫Codex查一下UWB",
            "corrections_applied": [{"from": "奥卡", "to": "Orca"},
                                    {"from": "科德克斯", "to": "Codex"},
                                    {"from": "优大步留比", "to": "UWB"}],
        }
        glossary["hotwords"].append("Rust")
        assert client.put("/api/glossary", json=glossary).json() == {
            "ok": True, "hotword_count": initial_hotword_count + 1, "rule_count": 8,
        }
        assert client.put("/api/glossary", json={"replacements": []}).status_code == 422
        assert client.get("/api/glossary").json() == glossary
        assert client.post("/api/glossary/test", json={"text": 1}).status_code == 422

        settings = client.get("/api/settings").json()
        assert settings.keys() == SETTINGS_FIELDS
        assert settings["always_on_top"] is True
        assert client.put("/api/settings", json={"always_on_top": 1}).status_code == 422
        assert settings["auto_enter"] is settings["model_ready"] is False
        assert client.put("/api/settings", json={"auto_enter": True}).status_code == 422
        assert client.put("/api/settings", json={"model_size": "../escaping"}).status_code == 422
        result = client.put("/api/settings", json={"hotkey": "caps_lock", "overlay_position": "top_center",
                                                   "always_on_top": False}).json()
        assert result == settings | {"hotkey": "caps_lock", "overlay_position": "top_center",
                                     "always_on_top": False}
        assert service.settings.path.read_text(encoding="utf-8").count("always_on_top: false") == 1
        for i in range(2):
            service.history.add({"id": str(i), "timestamp": i, "text": "Orca", "raw_text": "奥卡",
                                 "corrections_applied": [{"from": "奥卡", "to": "Orca"}], "duration_ms": 300})
        rows = client.get("/api/history?limit=1").json()
        assert len(rows) == 1 and rows[0]["id"] == "1"
        assert rows[0].keys() == {"id", "timestamp", "text", "raw_text", "corrections_applied", "duration_ms"}
        assert client.get("/api/history?limit=-1").status_code == 422
        assert "前端页面尚未就绪" in client.get("/").text


def test_static_and_cors(service, tmp_path, monkeypatch):
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "settings.html").write_text("settings", encoding="utf-8")
    (frontend / "style.css").write_text("body {}", encoding="utf-8")
    app = create_app(service, frontend)
    with TestClient(app, base_url="http://127.0.0.1:17890") as client:
        assert client.get("/").text == "settings"
        assert client.get("/style.css").text == "body {}"
        assert client.get("/config/glossary.yaml").status_code == 404
        assert "connect-src 'self'" in client.get("/").headers["content-security-policy"]
        for origin in ("null", "http://localhost:8000", "http://127.0.0.1:3000"):
            response = client.options("/api/settings", headers={
                "Origin": origin, "Access-Control-Request-Method": "PUT",
                "Access-Control-Request-Headers": "Content-Type",
            })
            assert response.status_code == 200
            assert response.headers["access-control-allow-origin"] == origin

        evil = {"Origin": "http://localhost.attacker.invalid"}
        assert "access-control-allow-origin" not in client.get("/api/settings", headers=evil).headers
        assert client.put("/api/settings", json={"always_on_top": False}, headers=evil).status_code == 403
        assert client.get("/api/state", headers={"Host": "unexpected.invalid"}).status_code == 400
        assert service.settings.snapshot().always_on_top is True



def test_hosted_settings_csp_allows_loopback_api_override(service, tmp_path):
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "settings.html").write_text("<title>Settings</title>", encoding="utf-8")
    with TestClient(create_app(service, frontend), base_url="http://127.0.0.1:17890") as client:
        response = client.get("/settings.html", params={"api": "http://localhost:19345"})
        assert response.status_code == 200
        directives = dict(part.strip().split(maxsplit=1)
                          for part in response.headers["content-security-policy"].split(";"))
        assert directives["connect-src"].split() == ["'self'", "http://127.0.0.1:*", "http://localhost:*"]


def attach_recording_devices(service, monkeypatch):
    calls = []
    opened = threading.Event()
    microphones = []
    target = (10, 42)

    class Capture(Microphone):
        def start(self):
            self.feed(0.3, 8192)
            opened.set()

        def close(self):
            calls.append(("close",))

        def feed(self, seconds, amplitude):
            samples = np.full((round(seconds * SAMPLE_RATE), 1), amplitude, dtype=np.int16)
            self._callback(samples, len(samples), None, SimpleNamespace(input_overflow=False))

    def microphone(*args):
        capture = Capture(*args)
        microphones.append(capture)
        return capture

    service.desktop = SimpleNamespace(external_target=lambda: target, target=lambda: target,
                                      activate_target=lambda target: calls.append(("activate", target)))
    service.paster = SimpleNamespace(paste=lambda text, target: calls.append(("paste", text, target)))
    service.microphone = microphone
    service.display_secs = 60
    service.track_external_target()
    monkeypatch.setattr(service, "engine", lambda: SimpleNamespace(transcribe=lambda *_, punctuate: "codedex." if punctuate else "codedex"))
    return calls, opened, microphones


def test_live_sse_delivers_snapshot_and_updates(service, tmp_path, monkeypatch):
    calls, opened, microphones = attach_recording_devices(service, monkeypatch)
    app = create_app(service, tmp_path / "frontend")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            until = time.monotonic() + 5
            while not server.started and time.monotonic() < until:
                time.sleep(0.01)
            assert server.started
            address = f"http://127.0.0.1:{listener.getsockname()[1]}"
            with httpx.Client(timeout=3, trust_env=False) as client:
                with client.stream("GET", f"{address}/api/events") as response:
                    assert response.headers["content-type"].startswith("text/event-stream")
                    lines = response.iter_lines()
                    assert json.loads(next(lines).removeprefix("data: ")) == service.state.snapshot()
                    assert next(lines) == ""
                    def control(action):
                        return client.post(f"{address}/api/recording/{action}", json={},
                                           headers={"Origin": address}).json()

                    assert control("start")["status"] == "recording"
                    assert opened.wait(2)
                    event = json.loads(next(lines).removeprefix("data: "))
                    assert event.keys() == STATE_FIELDS
                    assert event["status"] == "recording"
                    assert event["source"] is None
                    assert next(lines) == ""
                    event = json.loads(next(lines).removeprefix("data: "))
                    assert event["level"] == 0.25
                    assert next(lines) == ""
                    microphones[0].feed(1.2, 0)
                    event = json.loads(next(lines).removeprefix("data: "))
                    assert event["text"] == ""
                    assert next(lines) == ""
                    event = json.loads(next(lines).removeprefix("data: "))
                    assert event["status"] == "recording" and event["text"] == "Codex"
                    assert event["source"] == "offline_paraformer"
                    assert calls == [("activate", (10, 42))]
                    assert next(lines) == ""
                    assert control("stop")["status"] == "transcribing"
                    assert json.loads(next(lines).removeprefix("data: "))["status"] == "transcribing"
                    assert next(lines) == ""
                    event = json.loads(next(lines).removeprefix("data: "))
                    assert event["status"] == "pasted" and event["source"] == "offline_paraformer"
                    assert event["corrections_applied"] == [{"from": "codedex", "to": "Codex"}]
                    assert calls == [("activate", (10, 42)), ("close",), ("paste", "Codex.", (10, 42))]
        finally:
            server.should_exit = True
            worker.join(5)
            assert not worker.is_alive()


def test_recording_endpoints(service, tmp_path, monkeypatch):
    calls, opened, _ = attach_recording_devices(service, monkeypatch)
    monkeypatch.setattr(service, "engine", lambda: SimpleNamespace(transcribe=lambda *_, punctuate: "ant gravityv."))

    def drain():
        service.capture_worker.submit(lambda: None).result(timeout=3)
        service.worker.submit(lambda: None).result(timeout=3)

    with TestClient(create_app(service, tmp_path / "frontend"), base_url="http://127.0.0.1:17890") as client:
        def control(action):
            response = client.post(f"/api/recording/{action}", json={},
                                   headers={"Origin": "http://127.0.0.1:17890"})
            assert response.status_code == 200
            assert response.json().keys() == STATE_FIELDS
            return response.json()

        assert control("stop")["status"] == "idle"
        recording = control("start")
        assert recording["status"] == "recording"
        assert control("start")["status"] == "recording"
        assert opened.wait(2)
        assert control("stop")["status"] == "transcribing"
        drain()
        pasted = control("stop")
        assert pasted["status"] == "pasted"
        assert pasted["source"] == "offline_paraformer"
        assert client.get("/api/history?limit=1").json()[0]["source"] == "offline_paraformer"
        assert pasted["corrections_applied"] == [{"from": "ant gravityv", "to": "Antigravity"}]
        assert calls == [("activate", (10, 42)), ("close",), ("paste", "Antigravity.", (10, 42))]

        opened.clear()
        recording = control("toggle")
        assert recording["status"] == "recording" and recording["source"] is None
        assert opened.wait(2)
        assert control("cancel")["status"] == "idle"
        drain()
        assert calls[-1] == ("close",)
        opened.clear()
        assert control("toggle")["status"] == "recording"
        assert opened.wait(2)
        assert control("toggle")["status"] == "transcribing"
        drain()
        assert control("cancel")["status"] == "pasted"
        assert client.post("/api/recording/start", json={},
                           headers={"Origin": "https://example.com"}).status_code == 403
        assert client.post("/api/recording/start", json={}, headers={"Origin": "null"}).status_code == 403
        assert client.post("/api/recording/start").status_code == 415
        assert client.post("/api/recording/unknown", json={}).status_code == 404


def test_window_mode_origin_and_payload(service, tmp_path):
    origin = "http://127.0.0.1:17890"
    calls = []
    sizes = {"compact": (560, 230), "expanded": (760, 600)}

    def resize(mode):
        calls.append(mode)
        return sizes[mode]

    with TestClient(create_app(service, tmp_path / "frontend"), base_url=origin) as client:
        path = "/api/window/mode"
        assert client.post(path, json={"mode": "compact"}).status_code == 503
        service.resize_window = resize
        for rejected in ("null", "http://localhost:17890", "http://127.0.0.1:18890", "https://example.com"):
            assert client.post(path, json={"mode": "expanded"}, headers={"Origin": rejected}).status_code == 403
        for payload in ({}, {"mode": "small"}, {"mode": []}, []):
            assert client.post(path, json=payload).status_code == 422
        assert client.post(path).status_code == 415
        for mode in ("expanded", "compact"):
            result = client.post(path, json={"mode": mode}, headers={"Origin": origin})
            assert result.status_code == 200
            assert result.json() == dict(zip(("mode", "width", "height"), (mode, *sizes[mode])))
        assert calls == ["expanded", "compact"]


def test_window_resize_origin_dimensions_and_unavailable(service, tmp_path):
    origin = "http://127.0.0.1:17890"
    path = "/api/window/resize"
    calls = []

    def resize(height, width):
        calls.append((height, width))
        return width or 621, height

    with TestClient(create_app(service, tmp_path / "frontend"), base_url=origin) as client:
        assert client.post(path, json={"height": 220}).status_code == 503
        service.resize_window_content = resize
        for rejected in ("null", "http://localhost:17890", "http://127.0.0.1:18890", "https://example.com"):
            assert client.post(path, json={"height": 220}, headers={"Origin": rejected}).status_code == 403
        for payload in ({}, [], {"height": 1.5}, {"height": True}, {"height": "220"},
                        {"height": 220, "width": None}, {"height": 220, "extra": 1}):
            assert client.post(path, json=payload).status_code == 422
        assert client.post(path).status_code == 415
        assert client.post(path, json={"height": 220}).json() == {"width": 621, "height": 220}
        assert client.post(path, json={"height": 220, "width": 560}, headers={"Origin": origin}).json() == {
            "width": 560, "height": 220,
        }
        assert calls == [(220, None), (220, 560)]


def test_cloud_settings_are_local_and_only_exposed_to_same_origin(service, tmp_path):
    origin = "http://127.0.0.1:17890"
    path = "/api/settings"
    with TestClient(create_app(service, tmp_path / "frontend"), base_url=origin) as client:
        defaults = client.get(path).json()
        assert defaults["streaming_paste"] is True and defaults["cloud_enabled"] is False
        assert defaults["cloud_mode"] == "llm_polish"
        assert defaults["cloud_api_base"] == defaults["cloud_api_key"] == defaults["cloud_model"] == ""
        updates = {"streaming_paste": False, "cloud_enabled": True, "cloud_mode": "stt",
                   "cloud_api_key": "test-key", "cloud_api_base": "http://localhost:8080/v1", "cloud_model": "whisper"}
        same = {"Origin": origin}
        other = {"Origin": "http://localhost:17890"}
        assert client.put(path, json=updates, headers=other).status_code == 403
        assert client.put(path, json=updates, headers=same).json() == defaults | updates
        for bad in ({"cloud_mode": "other"}, {"cloud_enabled": "yes"}, {"streaming_paste": 0}):
            assert client.put(path, json=bad, headers=same).status_code == 422
        assert client.get(path, headers=same).headers["Cache-Control"] == "no-store"
        assert client.get(path, headers=other).json()["cloud_api_key"] == ""
        assert client.put(path, json={"always_on_top": False}, headers=other).json()["cloud_api_key"] == ""
        assert type(service.settings)(service.settings.path).snapshot().cloud_api_key == "test-key"


def test_theme_setting_persists_and_validates(service, tmp_path):
    origin = "http://127.0.0.1:17890"
    path = "/api/settings"
    with TestClient(create_app(service, tmp_path / "frontend"), base_url=origin) as client:
        assert client.get(path).json()["theme"] == "auto"
        saved = client.put(path, json={"theme": "dark"})
        assert saved.status_code == 200
        assert saved.json()["theme"] == "dark"
        assert client.get(path).json()["theme"] == "dark"
        # 项目统一按 Pydantic 校验失败返回 422（backend.server.invalid 的既定契约），
        # 非法主题同样被严格拦截，不会被静默降级。
        for invalid in ("sepia", "", "DARK", "auto ", 1, True, None):
            assert client.put(path, json={"theme": invalid}).status_code == 422
        assert client.get(path).json()["theme"] == "dark"

    # 模拟重启：从磁盘重新加载 settings.local.yaml 仍为 dark
    assert "theme: dark" in service.settings.path.read_text(encoding="utf-8")
    assert type(service.settings)(service.settings.path).snapshot().theme == "dark"

    # 旧版 settings.local.yaml 没有 theme 字段时自动回落到 auto
    legacy = tmp_path / "legacy" / "settings.local.yaml"
    legacy.parent.mkdir()
    legacy.write_text("hotkey: caps_lock\n", encoding="utf-8")
    assert type(service.settings)(legacy).snapshot().theme == "auto"


def test_glossary_extract_and_hot_reload(service, tmp_path):
    with TestClient(create_app(service, tmp_path / "frontend"), base_url="http://localhost") as client:
        extract = "/api/glossary/extract"
        assert client.post(extract, json={"text": 1}).status_code == 422
        assert client.post(extract, json={"text": "Orca 《巴别塔》"}).json() == {
            "candidates": ["巴别塔"], "existing_skipped": ["Orca"],
        }
        assert client.put("/api/glossary", json={"hotwords": ["巴别塔", "Codex"], "replacements": []}).status_code == 200
        assert client.post(extract, json={"text": "《巴别塔》"}).json() == {
            "candidates": [], "existing_skipped": ["巴别塔"],
        }
        assert client.post("/api/glossary/test", json={"text": "巴别踏 co dex"}).json() == {
            "raw_text": "巴别踏 co dex", "corrected_text": "巴别塔 Codex",
            "corrections_applied": [{"from": "巴别踏", "to": "巴别塔"}, {"from": "co dex", "to": "Codex"}],
        }
