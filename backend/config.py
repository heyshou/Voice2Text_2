"""Settings schema for the desktop and loopback API."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

from .hotkey import parse_hotkey
from .stt import ENGINE


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    hotkey: str = "f9"
    hotkey_mode: Literal["hold", "toggle"] = "hold"
    stt_engine: Literal["paraformer_zh"] = ENGINE
    input_device: Annotated[str, StringConstraints(min_length=1)] | None = None
    mic_warm_standby: bool = True
    launch_on_startup: bool = False
    auto_enter: Literal[False] = False
    always_on_top: bool = True
    streaming_paste: bool = True
    cloud_enabled: bool = False
    cloud_mode: Literal["llm_polish", "stt"] = "llm_polish"
    cloud_api_base: str = ""
    cloud_api_key: str = ""
    cloud_model: str = ""
    overlay_position: Literal["bottom_center", "top_center", "bottom_right", "top_right"] = "bottom_center"
    theme: Literal["auto", "light", "dark"] = "auto"

    @field_validator("hotkey")
    @classmethod
    def supported_hotkey(cls, value: str) -> str:
        return "+".join(parse_hotkey(value))
