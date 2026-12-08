"""Atomic local configuration and transcript history."""
from contextlib import nullcontext
import json
import os
import tempfile
import threading
from pathlib import Path

import yaml
from .config import Settings
from .stt import ENGINE


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class SettingsStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.value = Settings()
        if path.is_file():
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data = {key: value for key, value in data.items() if key not in ("model_size", "device")}
                data["stt_engine"] = ENGINE
            self.value = self.validate(data)

    @staticmethod
    def validate(data) -> Settings:
        if not isinstance(data, dict):
            raise ValueError("设置必须是 JSON 对象。")
        if "auto_enter" in data and data["auto_enter"] is not False:
            raise ValueError("auto_enter 必须为 false。")
        return Settings.model_validate(data)

    def snapshot(self) -> Settings:
        with self.lock:
            return self.value

    def update(self, patch, *, apply_startup=None) -> Settings:
        with self.lock:
            if not isinstance(patch, dict):
                raise ValueError("设置必须是 JSON 对象。")
            patch = dict(patch)
            if "model_ready" in patch:
                if not isinstance(patch.pop("model_ready"), bool):
                    raise ValueError("model_ready 必须为布尔值。")
            result = self.validate(self.value.model_dump() | patch)
            startup = (apply_startup(result.launch_on_startup)
                       if apply_startup is not None and "launch_on_startup" in patch else nullcontext())
            with startup:
                atomic_write(self.path, yaml.safe_dump(result.model_dump()))
            self.value = result
            return result


class History:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.records = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []

    def recent(self, limit: int) -> list:
        with self.lock:
            return self.records[:limit]

    def add(self, record: dict):
        with self.lock:
            records = [record, *self.records[:999]]
            atomic_write(self.path, json.dumps(records, ensure_ascii=False, indent=2))
            self.records = records
