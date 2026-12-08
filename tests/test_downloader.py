import asyncio
import hashlib
from pathlib import Path
from threading import Event
from time import monotonic, sleep

import httpx
import pytest
from starlette.testclient import TestClient

from backend import downloader
from backend.server import create_app
from backend.service import Service

ENGINE = "paraformer_zh"
ASR = "paraformer-zh"
PUNCT = "punct-ct-transformer"
REVISION = "a" * 40
DOWNLOAD_PATH = "/api/models/download"
FILES = {"model.int8.onnx": b"weights", "tokens.txt": b"one 0"}
PUNCT_FILES = {"model.onnx": b"punctuation"}


class Stream(httpx.AsyncByteStream):
    def __init__(self, *chunks, gate=None, error=None):
        self.chunks = chunks
        self.gate = gate
        self.error = error
        self.closed = Event()

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk
            if self.gate is not None:
                while not self.gate.is_set():
                    await asyncio.sleep(0.005)
                self.gate = None
        if self.error is not None:
            raise self.error

    async def aclose(self):
        self.closed.set()


def mock_http(monkeypatch, handler):
    client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(downloader.httpx, "AsyncClient",
                        lambda **kwargs: client(transport=transport, **kwargs))


def manifest(*, lengths=True, files=FILES):
    return httpx.Response(200, json={
        "sha": REVISION,
        "siblings": [
            {"rfilename": name, "lfs": {"sha256": hashlib.sha256(data).hexdigest()}}
            | ({"size": len(data)} if lengths else {})
            for name, data in files.items()
        ],
    })


def wait_for(manager, predicate):
    deadline = monotonic() + 3
    while monotonic() < deadline:
        state = manager.snapshot()
        if predicate(state):
            return state
        if state["status"] == "error":
            pytest.fail(state["error"])
        sleep(0.005)
    pytest.fail(f"未等到预期状态，当前状态为 {manager.snapshot()}")


@pytest.fixture
def service(tmp_path):
    instance = Service(tmp_path)
    yield instance
    instance.stop()


def test_download_progress_and_atomic_directory_replacement(service, monkeypatch):
    manager = service.downloader
    target = service.models_dir / "paraformer-zh"
    target.mkdir(parents=True)
    (target / "old-file").write_bytes(b"keep until verified")
    release = Event()

    def handler(request):
        if request.url.path.startswith("/api/"):
            return manifest()
        assert f"/resolve/{REVISION}/" in request.url.path
        name = request.url.path.rsplit("/", 1)[-1]
        data = FILES[name]
        stream = Stream(data[:3], data[3:], gate=release) if name == "model.int8.onnx" else Stream(data)
        return httpx.Response(200, stream=stream)

    mock_http(monkeypatch, handler)
    ready, initial = manager.start(ASR)
    assert not ready and initial["status"] == "downloading"
    state = wait_for(manager, lambda state: state["downloaded_bytes"] == 3)
    assert state["total_bytes"] == sum(map(len, FILES.values()))
    assert state["percent"] > initial["percent"]
    assert state["speed_bps"] > initial["speed_bps"]
    assert state["current_file"] == "model.int8.onnx"
    assert {file.name for file in target.iterdir()} == {"old-file"}
    assert not manager.models()["models"][0]["asr_ready"]

    release.set()
    finished = wait_for(manager, lambda state: state["status"] == "completed")
    assert finished["downloaded_bytes"] > state["downloaded_bytes"]
    assert finished["downloaded_bytes"] == finished["total_bytes"]
    assert finished["percent"] == 100.0
    assert manager.models()["models"][0]["asr_ready"]
    assert {path.name: path.read_bytes() for path in target.iterdir()} == FILES
    assert manager.start(ASR) == (True, finished)


def test_cancel_interrupts_stalled_read_and_service_joins_thread(service, monkeypatch):
    stream = Stream(b"wei", b"ghts", gate=Event())

    def handler(request):
        if request.url.path.startswith("/api/"):
            return manifest()
        return httpx.Response(200, stream=stream)

    mock_http(monkeypatch, handler)
    manager = service.downloader
    manager.start(ASR)
    wait_for(manager, lambda state: state["downloaded_bytes"] == 3)
    before = monotonic()
    service.stop()
    assert monotonic() - before < 1
    assert stream.closed.is_set()
    assert manager.snapshot()["status"] == "cancelled"
    assert not (service.models_dir / "paraformer-zh").exists()
    assert not manager.models()["models"][0]["asr_ready"]
    assert (service.models_dir / ".downloading-paraformer-zh/assets/model.int8.onnx").read_bytes() == b"wei"


def test_failed_atomic_publish_restores_original_directory(service, monkeypatch):
    target = service.models_dir / "paraformer-zh"
    target.mkdir(parents=True)
    marker = target / "old-file"
    marker.write_bytes(b"original")
    rename = Path.rename

    def blocked_publish(source, destination):
        if source.name == "assets" and destination == target:
            raise PermissionError("model directory locked")
        return rename(source, destination)

    monkeypatch.setattr(Path, "rename", blocked_publish)
    mock_http(monkeypatch, lambda request: manifest() if request.url.path.startswith("/api/")
              else httpx.Response(200, stream=Stream(FILES[request.url.path.rsplit("/", 1)[-1]])))
    service.downloader.start(ASR)
    state = wait_for(service.downloader, lambda state: state["status"] == "error")
    assert "写入权限" in state["error"]
    assert marker.read_bytes() == b"original"
    assert {path.name for path in target.iterdir()} == {marker.name}


def test_mirror_stream_failure_resumes_on_official_same_revision(service, monkeypatch):
    manager = service.downloader
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.startswith("/api/"):
            return manifest()
        name = request.url.path.rsplit("/", 1)[-1]
        data = FILES[name]
        if request.url.host == "hf-mirror.com":
            return httpx.Response(200, stream=Stream(data[:3], error=httpx.ReadError("stalled")))
        if name == "model.int8.onnx":
            assert request.headers["Range"] == "bytes=3-"
            return httpx.Response(206, headers={"Content-Range": "bytes 3-6/7"}, stream=Stream(data[3:]))
        return httpx.Response(200, stream=Stream(data))

    mock_http(monkeypatch, handler)
    manager.start(ASR)
    wait_for(manager, lambda state: state["status"] == "completed")
    assert [request.url.host for request in requests[:3]] == [
        "hf-mirror.com", "hf-mirror.com", "huggingface.co",
    ]
    assert requests[1].url.path == requests[2].url.path
    target = service.models_dir / "paraformer-zh"
    assert (target / "model.int8.onnx").read_bytes() == FILES["model.int8.onnx"]


@pytest.mark.parametrize("cancel", [False, True])
def test_one_click_provisions_both_models_and_retains_verified_asr(service, monkeypatch, cancel):
    gate = Event()

    def handler(request):
        files = PUNCT_FILES if "ct-transformer" in request.url.path else FILES
        if request.url.path.startswith("/api/"):
            return manifest(files=files)
        filename = request.url.path.rsplit("/", 1)[-1]
        data = files[filename]
        if filename == "model.onnx":
            return httpx.Response(200, stream=Stream(data[:3], data[3:], gate=gate))
        return httpx.Response(200, stream=Stream(data))

    mock_http(monkeypatch, handler)
    with TestClient(create_app(service, service.root / "frontend"), base_url="http://127.0.0.1:17891") as client:
        assert client.post(DOWNLOAD_PATH, json={"engine": "../unsupported"}).status_code == 422
        response = client.post(DOWNLOAD_PATH, json={"engine": ENGINE})
        assert response.status_code == 202
        wait_for(service.downloader, lambda state: state["current_file"] == "model.onnx")
        engine = client.get("/api/runtime").json()["engines"][ENGINE]
        assert engine["ready"] is True and engine["punct_ready"] is False
        assert client.post(DOWNLOAD_PATH, json={"engine": PUNCT}).status_code == 409
        if cancel:
            assert client.delete(DOWNLOAD_PATH).json()["download"]["status"] == "cancelled"
            service.downloader._thread.join(2)
            assert not (service.models_dir / PUNCT).exists()
            # Retry only the missing component. This mock sends the full body to resume.
            assert client.post(DOWNLOAD_PATH, json={"engine": PUNCT}).status_code == 202
        gate.set()
        state = wait_for(service.downloader, lambda state: state["status"] == "completed")
        downloaded = sum(map(len, PUNCT_FILES.values()))
        if not cancel:
            downloaded += sum(map(len, FILES.values()))
        assert state["downloaded_bytes"] == state["total_bytes"] == downloaded
        assert (service.models_dir / ASR / "tokens.txt").read_bytes() == FILES["tokens.txt"]
        assert (service.models_dir / PUNCT / "model.onnx").read_bytes() == PUNCT_FILES["model.onnx"]
        assert client.post(DOWNLOAD_PATH, json={"engine": ENGINE}).json()["already_ready"]


def test_rejects_bad_digest_before_publication(service, monkeypatch):
    data = PUNCT_FILES["model.onnx"]

    def handler(request):
        if request.url.path.startswith("/api/"):
            return manifest(files=PUNCT_FILES)
        return httpx.Response(200, stream=Stream(b"x" * len(data)))

    mock_http(monkeypatch, handler)
    service.downloader.start(PUNCT)
    state = wait_for(service.downloader, lambda state: state["status"] == "error")
    assert "SHA-256" in state["error"]
    assert not (service.models_dir / PUNCT).exists()
    assert not (service.models_dir / ".downloading-punct-ct-transformer/assets/model.onnx").exists()


@pytest.mark.parametrize("origin", ["null", "http://localhost:17890",
                                    "http://127.0.0.1:17900", "https://example.com"])
def test_non_same_origin_cannot_mutate_download(service, origin):
    with TestClient(create_app(service, service.root / "frontend"), base_url="http://127.0.0.1:17890") as client:
        headers = {"Origin": origin}
        assert client.post(DOWNLOAD_PATH, json={"engine": ASR}, headers=headers).status_code == 403
        assert client.post(DOWNLOAD_PATH, headers=headers).status_code == 403
        assert client.delete(DOWNLOAD_PATH, headers=headers).status_code == 403
        assert client.get(DOWNLOAD_PATH).json()["status"] == "idle"
