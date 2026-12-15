"""Validated, immutable operational settings shared by the API and query workers."""

import hashlib
import math
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.conf.app_config import app_config, project_root, resolve_project_path

Level = Literal["TRACE", "DEBUG", "INFO", "SUCCESS", "WARNING", "ERROR", "CRITICAL"]

MAX_QUERY_TIMEOUT_SECONDS = 1800


def price(name: str) -> float | None:
    try:
        value = float(os.getenv(name, ""))
        return value if 0 <= value <= 1_000_000 and math.isfinite(value) else None
    except ValueError:
        return None


class Options(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, allow_inf_nan=False
    )


class LogOptions(Options):
    console_enabled: bool
    console_level: Level
    file_enabled: bool
    file_level: Level
    directory: str = Field(min_length=1, max_length=180)
    rotation: str = Field(min_length=1, max_length=60)
    retention: str = Field(min_length=1, max_length=60)

    @field_validator("directory")
    @classmethod
    def safe_directory(cls, value: str):
        # A remote admin can only choose a subdirectory of the project's log folder.
        # Existing trusted deployment paths can still be used without editing them.
        if value != app_config.logging.file.path:
            import re

            if not re.fullmatch(r"logs(?:/[\w-]+)*", value):
                raise ValueError("日志目录必须位于 logs 下")
            root = (project_root / "logs").resolve()
            target = (project_root / value / "app.log").resolve()
            if not target.is_relative_to(root):
                raise ValueError("日志目录无效")
        return value


class PoolOptions(Options):
    meta_size: int = Field(default=10, ge=1, le=100)
    dw_size: int = Field(default=10, ge=1, le=100)
    max_overflow: int = Field(default=10, ge=0, le=100)
    wait_seconds: int = Field(default=30, ge=1, le=300)


def default_logs() -> LogOptions:
    file, console = app_config.logging.file, app_config.logging.console
    return LogOptions(
        console_enabled=console.enable,
        console_level=console.level,
        file_enabled=file.enable,
        file_level=file.level,
        directory=file.path,
        rotation=file.rotation,
        retention=file.retention,
    )


class SystemSettings(Options):
    query_timeout: int = Field(default=120, ge=1, le=MAX_QUERY_TIMEOUT_SECONDS)
    sql_timeout: int = Field(default=30, ge=1, le=600)
    max_rows: int = Field(default=1000, ge=1, le=100000)
    sql_corrections: int = Field(default=2, ge=0, le=5)
    model_concurrency: int = Field(default=5, ge=1, le=20)
    model_timeout: int = Field(default=120, ge=1, le=1800)
    model_retries: int = Field(default=2, ge=0, le=5)
    retry_wait: int = Field(default=10, ge=0, le=120)
    input_price: float | None = Field(
        default_factory=lambda: price("SDQA_INPUT_CNY_PER_MILLION"), ge=0, le=1_000_000
    )
    output_price: float | None = Field(
        default_factory=lambda: price("SDQA_OUTPUT_CNY_PER_MILLION"), ge=0, le=1_000_000
    )
    pools: PoolOptions = Field(default_factory=PoolOptions)
    logs: LogOptions = Field(default_factory=default_logs)

    @property
    def revision(self):
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()


class SystemUpdate(Options):
    revision: str
    settings: SystemSettings

    @field_validator("settings")
    @classmethod
    def require_complete_settings(cls, settings: SystemSettings):
        # Defaults are for first startup and upgrades. A PUT must never silently
        # reset a setting omitted by an older client.
        for section in (settings, settings.pools, settings.logs):
            if section.model_fields_set != type(section).model_fields.keys():
                raise ValueError("请重新读取并提交完整的系统配置")
        return settings


class SystemConfig:
    def __init__(self, path: Path):
        self.path = path
        try:
            self.current = (
                SystemSettings.model_validate_json(path.read_bytes())
                if path.exists()
                else SystemSettings()
            )
        except OSError, ValueError:
            raise RuntimeError("系统配置无效，请检查 admin/system.json") from None

    def read(self):
        settings = self.current
        return {"revision": settings.revision, "settings": settings.model_dump()}


system_config = SystemConfig(
    resolve_project_path(app_config.local_data_dir) / "admin" / "system.json"
)
