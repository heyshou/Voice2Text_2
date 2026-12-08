"""Download the two offline models with resumable, verified publication."""
import asyncio
from collections import deque
from dataclasses import dataclass
import hashlib
import logging
from pathlib import Path
import re
import shutil
from threading import Event, Lock, Thread
from time import monotonic
from urllib.parse import quote

import httpx

from .stt import ENGINE, LABEL, PARAFORMER_DIR, PARAFORMER_FILES, PUNCT_DIR, PUNCT_FILES, has_model_file

log = logging.getLogger(__name__)
CHUNK_SIZE = 256 * 1024
HUBS = ("https://hf-mirror.com", "https://huggingface.co")


@dataclass(frozen=True)
class Model:
    directory: str
    repository: str
    files: tuple[str, ...]
    size: int


PARAFORMER = Model(PARAFORMER_DIR, "csukuangfj/sherpa-onnx-paraformer-zh-2024-03-09",
                  PARAFORMER_FILES, 227_405_559)
PUNCTUATION = Model(PUNCT_DIR, "csukuangfj/sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12",
                    PUNCT_FILES, 294_372_519)
COMPONENTS = {ENGINE: (PARAFORMER, PUNCTUATION), PARAFORMER_DIR: (PARAFORMER,), PUNCT_DIR: (PUNCTUATION,)}


def component_ready(models_dir, model):
    return all(has_model_file(models_dir / model.directory / name) for name in model.files)


@dataclass(frozen=True)
class Asset:
    name: str
    size: int | None = None
    sha256: str | None = None


class DownloadConflict(RuntimeError):
    pass


class DownloadError(RuntimeError):
    pass


class ModelDownloadManager:
    def __init__(self, models_dir: Path):
        self.models_dir = models_dir.resolve()
        self._lock = Lock()
        self._thread = None
        self._closed = False
        self._cancel_event = Event()
        self._task = None
        self._samples = deque()
        self._state = dict(status="idle", engine=None, downloaded_bytes=0, total_bytes=0,
                           percent=0.0, speed_bps=0.0, current_file="", error=None)

    def snapshot(self):
        with self._lock:
            return self._state.copy()

    def models(self):
        with self._lock:
            ready = component_ready(self.models_dir, PARAFORMER)
            punct_ready = component_ready(self.models_dir, PUNCTUATION)
            model = dict(engine=ENGINE, name=LABEL, ready=ready and punct_ready,
                         asr_ready=ready, punct_ready=punct_ready, approx_size_label="~522 MB",
                         approx_bytes=PARAFORMER.size + PUNCTUATION.size,
                         preferred_device="cpu", effective_device="cpu")
            return {"models": [model], "download": self._state.copy()}

    def start(self, engine: str):
        if not isinstance(engine, str) or engine not in COMPONENTS:
            raise ValueError("请选择有效的离线模型。")
        with self._lock:
            if self._closed:
                raise DownloadConflict("软件正在关闭，无法开始下载。")
            pending = [model for model in COMPONENTS[engine] if not component_ready(self.models_dir, model)]
            if not pending:
                return True, self._state.copy()
            if self._thread is not None and self._thread.is_alive():
                raise DownloadConflict("已有模型下载正在处理，请等待当前任务结束。")
            self._cancel_event.clear()
            self._samples.clear()
            self._state.update(status="downloading", engine=engine, downloaded_bytes=0,
                               total_bytes=sum(model.size for model in pending), percent=0.0,
                               speed_bps=0.0, current_file="", error=None)
            self._thread = Thread(target=self._run, args=(engine, pending), name="model-download", daemon=True)
            try:
                self._thread.start()
            except RuntimeError as exc:
                self._state.update(status="error", error="无法启动模型下载线程。")
                raise DownloadError(self._state["error"]) from exc
            return False, self._state.copy()

    def cancel(self):
        with self._lock:
            if self._state["status"] in ("downloading", "verifying"):
                self._cancel_event.set()
                self._state.update(status="cancelled", speed_bps=0.0, current_file="")
                if self._task is not None:
                    # Interrupt waiting for network data as well as checking between reads.
                    self._task.get_loop().call_soon_threadsafe(self._task.cancel)
            return self._state.copy()

    def stop(self):
        with self._lock:
            self._closed = True
            thread = self._thread
        self.cancel()
        if thread is not None and thread.ident is not None:
            thread.join()

    def _check_cancel(self):
        if self._cancel_event.is_set():
            raise asyncio.CancelledError

    def _progress(self, name, downloaded, total):
        with self._lock:
            self._check_cancel()
            now = monotonic()
            samples = self._samples
            if not samples or downloaded < self._state["downloaded_bytes"]:
                samples.clear()
                samples.append((now, downloaded))
            while len(samples) > 1 and samples[1][0] <= now - 3:
                samples.popleft()
            then, previous = samples[0]
            speed = (downloaded - previous) / max(now - then, 0.001)
            if now - samples[-1][0] >= 0.1:
                samples.append((now, downloaded))
            self._state.update(current_file=name, downloaded_bytes=downloaded, total_bytes=total,
                               percent=min(99.0, downloaded * 100 / total), speed_bps=speed)

    def _verifying(self):
        with self._lock:
            self._check_cancel()
            self._state.update(status="verifying", current_file="", speed_bps=0.0)

    def _run(self, engine, pending):
        try:
            asyncio.run(self._download(pending))
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if isinstance(exc, DownloadError):
                message = str(exc)
            elif isinstance(exc, httpx.HTTPError):
                message = "无法从模型下载源获取文件，请检查网络后重试。"
            else:
                message = "无法保存模型，请检查软件目录的写入权限与剩余磁盘空间。"
            log.warning("Model download for %s failed (%s)", engine, type(exc).__name__)
            with self._lock:
                if not self._cancel_event.is_set():
                    self._state.update(status="error", error=message, speed_bps=0.0)

    async def _download(self, pending):
        with self._lock:
            self._check_cancel()
            self._task = asyncio.current_task()
        try:
            async with httpx.AsyncClient(follow_redirects=True, timeout=8.0,
                                         headers={"Accept-Encoding": "identity"}) as client:
                manifests = [await self._find_manifest(client, model) for model in pending]
                total = sum(asset.size for _, _, assets in manifests for asset in assets)
                downloaded = 0
                for model, (index, revision, files) in zip(pending, manifests):
                    downloaded = await self._download_component(
                        client, model, index, revision, files, downloaded, total,
                    )
            with self._lock:
                self._check_cancel()
                self._state.update(status="completed", percent=100.0, total_bytes=downloaded,
                                   current_file="", speed_bps=0.0)
        finally:
            with self._lock:
                self._task = None

    async def _download_component(self, client, model, index, revision, files, downloaded, total):
        stage = self.models_dir / f".downloading-{model.directory}"
        target = self.models_dir / model.directory
        backup, assets = stage / "previous", stage / "assets"
        if any(path.resolve() != path for path in (stage, assets, backup)):
            raise DownloadError("模型暂存目录不能指向其他位置。")
        stage.mkdir(parents=True, exist_ok=True)
        if backup.is_dir():
            if not target.exists() and not target.is_symlink():
                backup.rename(target)
            else:
                shutil.rmtree(backup)
        assets.mkdir(exist_ok=True)
        with self._lock:
            self._check_cancel()
            self._state.update(status="downloading")
        downloaded = await self._hub_model(client, model, index, revision, files, stage, assets, downloaded, total)
        if not all(has_model_file(assets / name) for name in model.files):
            raise DownloadError("模型校验失败，必需文件缺失或为空。")
        self._publish(assets, target, backup)
        shutil.rmtree(stage, ignore_errors=True)
        return downloaded

    async def _find_manifest(self, client, model):
        for index, host in enumerate(HUBS):
            self._check_cancel()
            try:
                revision, files = await self._manifest(client, host, model)
                return index, revision, files
            except (httpx.HTTPError, DownloadError):
                if index == len(HUBS) - 1:
                    raise

    def _publish(self, assets, target, backup):
        with self._lock:
            self._check_cancel()
            if target.exists() or target.is_symlink():
                target.rename(backup)
            try:
                assets.rename(target)
            except OSError:
                if backup.exists() or backup.is_symlink():
                    backup.rename(target)
                raise

    def _digest(self, path):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            while True:
                self._check_cancel()
                chunk = stream.read(CHUNK_SIZE)
                if not chunk:
                    return digest.hexdigest()
                digest.update(chunk)

    async def _manifest(self, client, host, model):
        response = await client.get(f"{host}/api/models/{model.repository}?blobs=true")
        response.raise_for_status()
        try:
            data = response.json()
            revision = data["sha"]
            if not re.fullmatch(r"[0-9a-f]{40}", revision):
                raise ValueError
            files = {}
            for entry in data["siblings"]:
                name = entry["rfilename"]
                if name not in model.files:
                    continue
                size = entry.get("size")
                if type(size) is not int or size <= 0:
                    raise ValueError
                digest = (entry.get("lfs") or {}).get("sha256")
                if (name.endswith(".onnx") or digest is not None) and not re.fullmatch(r"[0-9a-f]{64}", digest or ""):
                    raise ValueError
                files[name] = Asset(name, size, digest)
            if all(name in files for name in model.files):
                return revision, tuple(files[name] for name in model.files)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise DownloadError("模型下载源返回了无效的文件清单。") from exc
        raise DownloadError("模型下载源的文件清单缺少必需文件。")

    async def _hub_model(self, client, model, index, revision, files, stage, assets, downloaded, total):
        revision_file = stage / "revision"
        revision_bytes = revision.encode("ascii")
        if revision_file.resolve() != revision_file:
            raise DownloadError("模型暂存文件不能指向其他位置。")
        if (not revision_file.is_file() or revision_file.stat().st_size != len(revision_bytes)
                or revision_file.read_bytes() != revision_bytes):
            shutil.rmtree(assets)
            assets.mkdir()
            revision_file.write_bytes(revision_bytes)
        for asset in files:
            self._check_cancel()
            path = assets / asset.name
            if path.resolve() != path:
                raise DownloadError("模型暂存文件不能指向其他位置。")
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.is_file() or path.stat().st_size != asset.size:
                for source_index, source in enumerate(HUBS[index:], start=index):
                    url = f"{source}/{model.repository}/resolve/{revision}/{quote(asset.name)}"
                    try:
                        await self._stream(client, url, path, asset, downloaded, total)
                        break
                    except (httpx.HTTPError, DownloadError):
                        if source_index == len(HUBS) - 1:
                            raise
                        # Use the official source for remaining files after a mirror failure.
                        index = source_index + 1
            downloaded += path.stat().st_size
            self._progress(asset.name, downloaded, total)

        self._verifying()
        for asset in files:
            self._check_cancel()
            if asset.sha256 and self._digest(assets / asset.name) != asset.sha256:
                (assets / asset.name).unlink()
                raise DownloadError(f"模型文件 {asset.name} 的 SHA-256 校验失败，请重试。")
        return downloaded

    async def _stream(self, client, url, path, asset, previous, total, *, resume=True):
        offset = path.stat().st_size if resume and path.is_file() else 0
        if asset.size is not None and offset >= asset.size:
            offset = 0
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        self._progress(asset.name, previous + offset, total)
        async with client.stream("GET", url, headers=headers) as response:
            self._check_cancel()
            if response.status_code == 416 and offset:
                # The server rejected the stored offset. Retry from byte zero.
                path.unlink()
                await response.aclose()
                return await self._stream(client, url, path, asset, previous, total, resume=False)
            response.raise_for_status()
            length = response.headers.get("Content-Length", "")
            expected = int(length) if length.isascii() and length.isdecimal() else None
            if response.status_code == 206:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                if not offset or not match:
                    raise DownloadError("模型下载源返回了无效的续传范围。")
                start, end, size = map(int, match.groups())
                if (start != offset or end != size - 1 or start > end
                        or (asset.size is not None and size != asset.size)
                        or (expected is not None and expected != size - offset)):
                    raise DownloadError("模型下载源返回了无效的续传范围。")
                expected = size - offset
            elif response.status_code == 200:
                offset = 0
            else:
                raise DownloadError("模型下载源没有返回完整文件。")
            if asset.size is not None:
                if expected is not None and offset + expected != asset.size:
                    raise DownloadError("模型文件大小与下载清单不符。")
                expected = asset.size - offset
            if not resume and expected and asset.size is None:
                total = previous + expected
            written = 0
            self._progress(asset.name, previous + offset, total)
            oversized = False
            with path.open("ab" if offset else "wb") as output:
                async for chunk in response.aiter_raw():
                    self._check_cancel()
                    if expected is not None and written + len(chunk) > expected:
                        oversized = True
                        break
                    output.write(chunk)
                    written += len(chunk)
                    self._progress(asset.name, previous + offset + written, total)
            if oversized:
                path.unlink()
                raise DownloadError("模型文件大小与下载清单不符。")
            if not written or (expected is not None and written != expected):
                raise DownloadError("模型文件传输不完整，请重试。")
