"""Configuration management for BookCraft (YAML + environment variables)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field


class ZlibConfig(BaseModel):
    binary: str = "zlib"
    default_format: str = "epub"
    default_count: int = 10


class MetadataConfig(BaseModel):
    sources: list[str] = Field(
        default_factory=lambda: ["douban", "apple", "google", "openlibrary"]
    )
    min_cover_width: int = 600
    timeout_seconds: float = 15.0
    douban_cookie: str = ""


class OptimizerConfig(BaseModel):
    default_mode: Literal["lossless", "deep"] = "lossless"
    use_calibre_polish: bool = True
    default_language: str = "zh-CN"


class KindleConfig(BaseModel):
    token_path: str = "~/.bookcraft/stk_client.json"
    default_devices: list[str] = Field(default_factory=list)


class BookCraftConfig(BaseModel):
    data_dir: str = "~/.bookcraft"
    download_dir: str = "~/.bookcraft/downloads"
    output_dir: str = "~/.bookcraft/library"
    zlib: ZlibConfig = Field(default_factory=ZlibConfig)
    metadata: MetadataConfig = Field(default_factory=MetadataConfig)
    optimizer: OptimizerConfig = Field(default_factory=OptimizerConfig)
    kindle: KindleConfig = Field(default_factory=KindleConfig)

    def resolved_data_dir(self) -> Path:
        return Path(self.data_dir).expanduser().resolve()

    def resolved_download_dir(self) -> Path:
        return Path(self.download_dir).expanduser().resolve()

    def resolved_output_dir(self) -> Path:
        return Path(self.output_dir).expanduser().resolve()

    def resolved_kindle_token_path(self) -> Path:
        return Path(self.kindle.token_path).expanduser().resolve()

    def ensure_dirs(self) -> None:
        self.resolved_data_dir().mkdir(parents=True, exist_ok=True)
        self.resolved_download_dir().mkdir(parents=True, exist_ok=True)
        self.resolved_output_dir().mkdir(parents=True, exist_ok=True)
        self.resolved_kindle_token_path().parent.mkdir(parents=True, exist_ok=True)


def load_config(config_path: Path | None = None) -> BookCraftConfig:
    """Load BookCraftConfig from explicit path, ./config.yaml, or ~/.config/bookcraft/config.yaml."""
    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(config_path)
    env_cfg = os.environ.get("BOOKCRAFT_CONFIG")
    if env_cfg:
        candidates.append(Path(env_cfg).expanduser())
    candidates.extend(
        [
            Path.cwd() / "config.yaml",
            Path("~/.config/bookcraft/config.yaml").expanduser(),
            Path("~/.bookcraft/config.yaml").expanduser(),
        ]
    )

    raw_data: dict = {}
    for candidate in candidates:
        if candidate.is_file():
            with open(candidate, "r", encoding="utf-8") as fp:
                loaded = yaml.safe_load(fp)
                if isinstance(loaded, dict):
                    raw_data = loaded
            break

    cfg = BookCraftConfig.model_validate(raw_data)

    # Environment variable overrides (useful for future NAS Docker deployment)
    if env_data := os.environ.get("BOOKCRAFT_DATA_DIR"):
        cfg.data_dir = env_data
    if env_dl := os.environ.get("BOOKCRAFT_DOWNLOAD_DIR"):
        cfg.download_dir = env_dl
    if env_out := os.environ.get("BOOKCRAFT_OUTPUT_DIR"):
        cfg.output_dir = env_out
    if env_token := os.environ.get("BOOKCRAFT_KINDLE_TOKEN"):
        cfg.kindle.token_path = env_token
    if env_cookie := os.environ.get("BOOKCRAFT_DOUBAN_COOKIE"):
        cfg.metadata.douban_cookie = env_cookie

    return cfg
