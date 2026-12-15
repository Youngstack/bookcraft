"""Core Pydantic data models for BookCraft."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field


class BookCandidate(BaseModel):
    """A book search result from Z-Library."""

    id: str
    hash: str = ""
    title: str
    authors: list[str] = Field(default_factory=list)
    year: str = ""
    language: str = ""
    extension: str = ""
    filesize: str = ""
    publisher: str = ""
    cover_url: str = ""

    @property
    def download_ref(self) -> str:
        return f"{self.id}:{self.hash}" if self.hash else self.id

    @property
    def author_display(self) -> str:
        return ", ".join(self.authors) if self.authors else "Unknown"


class CoverCandidate(BaseModel):
    """A candidate cover image fetched from an online source."""

    source: str
    url: str
    width: int = 0
    height: int = 0
    image_bytes: bytes = Field(default=b"", exclude=True, repr=False)

    @property
    def resolution(self) -> int:
        return self.width * self.height


class BookMetadata(BaseModel):
    """Normalized book metadata used to enrich EPUB files."""

    title: str = ""
    authors: list[str] = Field(default_factory=list)
    publisher: str = ""
    published_date: str = ""
    language: str = ""
    isbn: str = ""
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    cover_url: str = ""
    source: str = ""

    @property
    def author_display(self) -> str:
        return ", ".join(self.authors) if self.authors else ""


class OptimizeReport(BaseModel):
    """Summary of optimizations performed on an EPUB file."""

    input_path: Path
    output_path: Path
    mode: Literal["lossless", "deep"]
    metadata_updated: bool = False
    cover_updated: bool = False
    cover_resolution: str = ""
    cover_source: str = ""
    kindle_fixes: list[str] = Field(default_factory=list)
    css_injected: bool = False
    calibre_polished: bool = False


class KindleDevice(BaseModel):
    """A registered Kindle device or app on the user's Amazon account."""

    name: str
    serial_number: str
    capabilities: dict[str, bool] = Field(default_factory=dict)


class SendResult(BaseModel):
    """Result of a native Send to Kindle upload."""

    file_path: Path
    title: str
    author: str
    format: str
    target_devices: list[str]
    sku: str
