"""Loopback HTTP, SSE, and static frontend entry points."""
from contextlib import aclosing
from email import policy
from email.parser import BytesParser
import json
import os
import re
from pathlib import Path

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .audio import list_input_devices
from .downloader import DownloadConflict, DownloadError
from .startup import StartupError

HOST = "127.0.0.1"
ORIGIN = r"http://(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?"
CLOUD_FIELDS = {"cloud_enabled", "cloud_mode", "cloud_api_base", "cloud_api_key", "cloud_model"}
CAPTURE_PATH = "/api/hotkey/capture"
EXTRACT_FILES_PATH = "/api/glossary/extract-files"
MODEL_DOWNLOAD_PATH = "/api/models/download"
MAX_UPLOAD_FILES = 20
MAX_UPLOAD_FILE_BYTES = 25 * 1024 * 1024
MAX_UPLOAD_BODY_BYTES = MAX_UPLOAD_FILES * MAX_UPLOAD_FILE_BYTES + 64 * 1024
CSP = ("default-src 'self'; connect-src 'self' http://127.0.0.1:* http://localhost:*; "
       "style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'self'")


def port():
    value = os.environ.get("VOICE2TEXT2_PORT", "17891")
    try:
        result = int(value)
        if 1 <= result <= 65535:
            return result
    except ValueError:
        pass
    raise ValueError("VOICE2TEXT2_PORT 必须在 1 到 65535 之间。")


class BrowserBoundary:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        origin = request.headers.get("origin")
        local_post = request.method == "POST" and request.url.path in (CAPTURE_PATH, EXTRACT_FILES_PATH)
        local_download = request.method in ("POST", "DELETE") and request.url.path == MODEL_DOWNLOAD_PATH
        if (local_post or local_download) and not same_origin(request):
            return await JSONResponse({"detail": "请在 Voice2Text 托管的设置页操作。"},
                                      status_code=403)(scope, receive, send)
        if origin is not None and request.method not in ("GET", "HEAD", "OPTIONS"):
            if origin != "null" and not re.fullmatch(ORIGIN, origin):
                return await JSONResponse({"detail": "不允许此来源。"}, status_code=403)(scope, receive, send)
        if request.method in ("PUT", "POST"):
            media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            allowed_types = ("application/json",)
            if local_post:
                allowed_types = (("multipart/form-data",) if request.url.path == EXTRACT_FILES_PATH
                                 else ("application/json", ""))
            if media_type not in allowed_types:
                return await JSONResponse({"detail": f"请求体必须使用 {allowed_types[0]}。"},
                                          status_code=415)(scope, receive, send)

        async def add_headers(message):
            if message["type"] == "http.response.start":
                message["headers"] = list(message["headers"]) + [(b"content-security-policy", CSP.encode("ascii"))]
            await send(message)

        await self.app(scope, receive, add_headers)


def same_origin(request):
    origin = request.headers.get("origin")
    return origin is None or origin == f"{request.url.scheme}://{request.url.netloc}"


class UploadLimitError(ValueError):
    pass


def parse_uploaded_files(content_type, body):
    if "\r" in content_type or "\n" in content_type:
        raise ValueError
    # Decode the browser's multipart envelope using the standard library.
    envelope = b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n"
    message = BytesParser(policy=policy.default).parsebytes(envelope + body)
    if message.defects or not message.is_multipart():
        raise ValueError
    parts = message.get_payload()
    if len(parts) > MAX_UPLOAD_FILES:
        raise UploadLimitError("一次最多上传 20 个文件。")
    files = []
    for part in parts:
        filename = part.get_filename()
        if (part.get_content_disposition() != "form-data"
                or part.get_param("name", header="Content-Disposition") != "files"
                or not filename):
            raise ValueError
        payload = part.get_payload(decode=True)
        if payload is not None and len(payload) > MAX_UPLOAD_FILE_BYTES:
            raise UploadLimitError("单文件大小不能超过 25 MiB。")
        files.append((filename, payload))
    if not files:
        raise ValueError
    return files


def create_app(service, frontend: Path):
    def state(request):
        return JSONResponse(service.state.snapshot())

    def recording(request):
        action = request.path_params["action"]
        if action not in ("start", "stop", "toggle", "cancel"):
            return JSONResponse({"detail": "未知的录音操作。"}, status_code=404)
        if not same_origin(request):
            return JSONResponse({"detail": "请在 Voice2Text 托管的设置页控制录音。"}, status_code=403)
        return JSONResponse(service.recording_control(action))

    async def window_mode(request):
        if not same_origin(request):
            return JSONResponse({"detail": "请在 Voice2Text 托管的设置页切换窗口模式。"}, status_code=403)
        try:
            data = await request.json()
            mode = data.get("mode") if isinstance(data, dict) else None
            return JSONResponse(await run_in_threadpool(service.set_window_mode, mode))
        except (ValueError, RecursionError):
            return invalid("窗口模式必须为 compact 或 expanded。")
        except RuntimeError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=503)

    async def window_resize(request):
        if not same_origin(request):
            return JSONResponse({"detail": "请在 Voice2Text 托管的设置页调整窗口。"}, status_code=403)
        try:
            data = await request.json()
            if (not isinstance(data, dict) or not data.keys() <= {"width", "height"}
                    or type(data.get("height")) is not int
                    or ("width" in data and type(data["width"]) is not int)):
                raise ValueError
            return JSONResponse(await run_in_threadpool(service.set_window_size, data["height"], data.get("width")))
        except (ValueError, RecursionError):
            return invalid("height 与可选的 width 必须为整数。")
        except RuntimeError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=503)

    def events(request):
        async def stream():
            async with aclosing(service.state.events()) as snapshots:
                async for snapshot in snapshots:
                    if snapshot is None:
                        yield ": heartbeat\n\n"
                    else:
                        yield "data: " + json.dumps(snapshot, ensure_ascii=False) + "\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    async def glossary(request):
        if request.method == "GET":
            data, _ = await run_in_threadpool(service.glossary.snapshot)
            return JSONResponse(data.model_dump())
        try:
            data = await run_in_threadpool(service.glossary.save, await request.json())
        except (ValueError, RecursionError):
            return invalid("词典格式无效。")
        except OSError:
            return write_error()
        return JSONResponse({"ok": True, "hotword_count": len(data.hotwords), "rule_count": len(data.replacements)})

    async def read_text(request):
        data = await request.json()
        if not isinstance(data, dict) or not isinstance(data.get("text"), str):
            raise ValueError("需要提供文本。")
        return data["text"]

    async def extract_glossary(request):
        try:
            text = await read_text(request)
        except (ValueError, RecursionError):
            return invalid("需要提供文本。")
        return JSONResponse(await run_in_threadpool(service.extract_glossary, text))

    async def extract_files(request):
        try:
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > MAX_UPLOAD_BODY_BYTES:
                    raise UploadLimitError("上传总大小超过限制。")
                body.extend(chunk)
            files = await run_in_threadpool(parse_uploaded_files, request.headers["content-type"], body)
        except UploadLimitError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=413)
        except (ValueError, RecursionError):
            return invalid("请通过 files 字段上传文件。")
        return JSONResponse(await run_in_threadpool(service.extract_glossary_files, files))

    def capture(request):
        try:
            return JSONResponse(service.capture_hotkey())
        except RuntimeError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=503)

    async def test_glossary(request):
        try:
            text = await read_text(request)
        except (ValueError, RecursionError):
            return invalid("需要提供文本。")

        corrected, corrections = await run_in_threadpool(service.glossary.correct, text)
        return JSONResponse({"raw_text": text, "corrected_text": corrected,
                             "corrections_applied": corrections})

    async def settings(request):
        def respond(data):
            if not same_origin(request):
                data["cloud_api_key"] = ""
            return JSONResponse(data, headers={"Cache-Control": "no-store"})

        if request.method != "PUT":
            return respond(await run_in_threadpool(service.settings_payload))
        try:
            patch = await request.json()
            if (isinstance(patch, dict) and patch.keys() & (CLOUD_FIELDS | {"launch_on_startup"})
                    and not same_origin(request)):
                return JSONResponse({"detail": "请在 Voice2Text 托管的设置页修改开机启动或云端配置。"}, status_code=403)
            return respond(await run_in_threadpool(service.update_settings, patch))
        except (ValueError, RecursionError):
            return invalid("设置格式无效，auto_enter 必须为 false。")
        except StartupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=500)
        except OSError:
            return write_error()

    def devices(request):
        return JSONResponse(list_input_devices())

    def runtime(request):
        return JSONResponse(service.runtime_payload(), headers={"Cache-Control": "no-store"})

    def models(request):
        return JSONResponse(service.models_payload(), headers={"Cache-Control": "no-store"})

    async def model_download(request):
        downloader = service.downloader
        headers = {"Cache-Control": "no-store"}
        if request.method in ("GET", "HEAD"):
            return JSONResponse(downloader.snapshot(), headers=headers)
        if not same_origin(request):
            return JSONResponse({"detail": "请在 Voice2Text 托管的设置页管理模型下载。"}, status_code=403)
        if request.method == "DELETE":
            download = await run_in_threadpool(downloader.cancel)
            return JSONResponse({"ok": True, "download": download}, headers=headers)
        try:
            # The engine identifier provisions both models in one download job.
            data = await request.json()
            already_ready, download = await run_in_threadpool(
                downloader.start, data.get("engine") if isinstance(data, dict) else None,
            )
        except (ValueError, RecursionError):
            return invalid("请选择有效的离线模型。")
        except DownloadConflict as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)
        except DownloadError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=500)
        result = {"ok": True, "download": download}
        if already_ready:
            return JSONResponse(result | {"already_ready": True}, headers=headers)
        return JSONResponse(result, status_code=202, headers=headers)

    def history(request):
        try:
            limit = int(request.query_params.get("limit", "30"))
            if limit < 0:
                raise ValueError
        except ValueError:
            return invalid("limit 必须为非负整数。")
        return JSONResponse(service.history.recent(min(limit, 1000)))

    def entry(request):
        candidates = {
            "/": ("index.html", "settings.html", "overlay.html"),
            "/settings.html": ("settings.html",),
            "/overlay.html": ("overlay.html",),
        }
        for name in candidates[request.url.path]:
            path = frontend / name
            if path.is_file() and path.resolve().is_relative_to(frontend.resolve()):
                return FileResponse(path)
        return HTMLResponse('<meta charset="utf-8"><title>Voice2Text</title>'
                            '<p>Voice2Text 后端已启动，前端页面尚未就绪。</p>')

    routes = [
        Route("/api/events", events), Route("/api/state", state),
        Route("/api/recording/{action}", recording, methods=["POST"]),
        Route("/api/window/mode", window_mode, methods=["POST"]),
        Route("/api/window/resize", window_resize, methods=["POST"]),
        Route("/api/glossary", glossary, methods=["GET", "PUT"]),
        Route("/api/glossary/test", test_glossary, methods=["POST"]),
        Route("/api/glossary/extract", extract_glossary, methods=["POST"]),
        Route(EXTRACT_FILES_PATH, extract_files, methods=["POST"]),
        Route(CAPTURE_PATH, capture, methods=["POST"]),
        Route("/api/settings", settings, methods=["GET", "PUT"]),
        Route("/api/devices", devices), Route("/api/runtime", runtime),
        Route("/api/models", models),
        Route(MODEL_DOWNLOAD_PATH, model_download, methods=["GET", "POST", "DELETE"]),
        Route("/api/history", history),
        Route("/", entry), Route("/overlay.html", entry), Route("/settings.html", entry),
        Mount("/", app=StaticFiles(directory=frontend, check_dir=False)
              if frontend.is_dir() else Starlette()),
    ]
    return Starlette(routes=routes, middleware=[
        Middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"]),
        Middleware(CORSMiddleware, allow_origins=["null"], allow_origin_regex=ORIGIN,
                   allow_methods=["GET", "PUT", "POST"], allow_headers=["Content-Type"]),
        Middleware(BrowserBoundary),
    ])


def invalid(message):
    return JSONResponse({"detail": message}, status_code=422)


def write_error():
    return JSONResponse({"detail": "无法保存本地文件，请检查目录的写入权限。"}, status_code=500)
