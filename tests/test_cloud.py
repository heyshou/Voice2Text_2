import asyncio
import builtins
import io
import json
import socket
import time
import wave
from email import policy
from email.parser import BytesParser

import httpx
import numpy as np
import pytest

from backend.storage import Settings
from test_service import live_service


OPTIONS = {"cloud_enabled": True, "cloud_api_base": "https://configured.example/v1/",
           "cloud_api_key": "test-key", "cloud_model": "test-model"}


def stop_and_paste(service, mic):
    mic.feed(0.3, 8192)
    assert service.recording_control("stop")["status"] == "transcribing"
    service.worker.submit(lambda: None).result(7)
    assert service.state.snapshot()["status"] == "pasted"
    return service.state.snapshot()["text"]


def test_disabled_cloud_does_not_even_import_client(tmp_path, monkeypatch):
    original_import = builtins.__import__

    def checked_import(name, *args, **kwargs):
        if name in {"cloud", "backend.cloud"}:
            pytest.fail("Disabled cloud attempted to import the client")
        return original_import(name, *args, **kwargs)

    def deny_network(*args, **kwargs):
        pytest.fail("Disabled cloud attempted to open a connection")

    monkeypatch.setattr(builtins, "__import__", checked_import)
    monkeypatch.setattr(socket.socket, "connect", deny_network)
    service, mic, _, _ = live_service(tmp_path, lambda *_, punctuate: "codedex",
                                      settings=OPTIONS | {"cloud_enabled": False, "cloud_mode": "stt"})
    try:
        service.glossary.save({"hotwords": ["Codex"], "replacements": []})
        assert stop_and_paste(service, mic) == "Codex"
        assert service.paster.calls == [("Codex", (10, 20))]
    finally:
        service.stop()


def mock_transport(monkeypatch, handler):
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(handler),
    ))


@pytest.mark.parametrize("mode", ["llm_polish", "stt"])
def test_openai_wire_format_and_correction_order(tmp_path, monkeypatch, mode):
    seen = []

    def respond(request):
        seen.append(request)
        if mode == "llm_polish":
            return httpx.Response(200, json={"choices": [{"message": {"content": "Codex。"}}]})
        return httpx.Response(200, json={"text": "codedex"})

    mock_transport(monkeypatch, respond)
    local_calls = []

    def local(audio, hotwords, *, punctuate):
        local_calls.append(hotwords)
        return "codedex"

    service, mic, _, _ = live_service(tmp_path, local, settings=OPTIONS | {"cloud_mode": mode})
    try:
        service.glossary.save({"hotwords": ["Codex"], "replacements": []})
        assert stop_and_paste(service, mic) == ("Codex。" if mode == "llm_polish" else "Codex")
        source = "cloud_polish" if mode == "llm_polish" else "cloud_stt"
        assert service.state.snapshot()["source"] == source
        assert service.history.recent(1)[0]["source"] == source
        request, = seen
        assert request.headers["Authorization"] == "Bearer test-key"
        assert service.history.recent(1)[0]["corrections_applied"] == [{"from": "codedex", "to": "Codex"}]
        if mode == "llm_polish":
            assert local_calls == [["Codex"]]
            assert str(request.url) == "https://configured.example/v1/chat/completions"
            body = json.loads(request.content)
            assert body["model"] == "test-model"
            assert body["messages"][1] == {"role": "user", "content": "Codex"}
            assert "严禁增删信息或改写原意" in body["messages"][0]["content"]
            assert "Codex" in body["messages"][0]["content"]
        else:
            assert local_calls == []
            assert str(request.url) == "https://configured.example/v1/audio/transcriptions"
            header = f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode()
            parts = BytesParser(policy=policy.default).parsebytes(header + request.content)
            form = {part.get_param("name", header="content-disposition"): part for part in parts.iter_parts()}
            assert form["model"].get_payload(decode=True) == b"test-model"
            assert form["prompt"].get_payload(decode=True) == b"Codex"
            assert form["file"].get_content_type() == "audio/wav"
            with wave.open(io.BytesIO(form["file"].get_payload(decode=True))) as audio:
                assert (audio.getframerate(), audio.getnchannels(), audio.getsampwidth(), audio.getnframes()) == (
                    16000, 1, 2, 4800,
                )
                np.testing.assert_array_equal(np.frombuffer(audio.readframes(4800), dtype="<i2"), np.full(4800, 8192))
    finally:
        service.stop()


@pytest.mark.parametrize("mode", ["llm_polish", "stt"])
@pytest.mark.parametrize("failure", ["offline", "timeout", "http_status", "malformed", "empty", "unconfigured"])
def test_cloud_failure_pastes_local_l1_result(tmp_path, monkeypatch, caplog, mode, failure):
    seen = []

    def respond(request):
        seen.append(request)
        if failure == "offline":
            raise httpx.ConnectError("private endpoint", request=request)
        if failure == "timeout":
            raise httpx.ReadTimeout("private endpoint", request=request)
        if failure == "http_status":
            return httpx.Response(201, json={"text": "wrong"})
        if failure == "empty":
            body = {"text": "  "} if mode == "stt" else {"choices": [{"message": {"content": "  "}}]}
            return httpx.Response(200, json=body)
        return httpx.Response(200, json={})

    options = OPTIONS | {"cloud_mode": mode}
    if failure == "unconfigured":
        options["cloud_model"] = ""
    mock_transport(monkeypatch, respond)
    service, mic, _, _ = live_service(tmp_path, lambda *_, punctuate: "codedex", settings=options)
    try:
        service.glossary.save({"hotwords": ["Codex"], "replacements": []})
        assert stop_and_paste(service, mic) == "Codex"
        assert service.paster.calls == [("Codex", (10, 20))]
        assert service.state.snapshot()["source"] == "fallback_offline"
        assert service.history.recent(1)[0]["source"] == "fallback_offline"
        assert len(seen) == (0 if failure == "unconfigured" else 1)
        assert f"Cloud {mode} unavailable" in caplog.text
        assert "private endpoint" not in caplog.text and "test-key" not in caplog.text
    finally:
        service.stop()


def test_cloud_has_total_four_second_deadline(monkeypatch):
    from backend.cloud import enhance

    async def slow_response(request):
        await asyncio.sleep(20)
        return httpx.Response(200, json={"text": "late"})

    mock_transport(monkeypatch, slow_response)
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        enhance(Settings(**OPTIONS), [], text="hello")
    assert 3.9 <= time.monotonic() - start < 5
