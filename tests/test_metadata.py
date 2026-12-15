"""Tests for metadata merging and high-resolution cover normalization/selection."""

from __future__ import annotations

import io
from pathlib import Path

from PIL import Image

from bookcraft.metadata import (
    MetadataFetcher,
    amazon_cover_urls_from_isbn,
    isbn13_to_isbn10,
    normalize_cover_to_jpeg,
)
from bookcraft.models import BookMetadata


def test_isbn13_to_isbn10_and_amazon_covers() -> None:
    assert isbn13_to_isbn10("978-7-208-17133-6") == "7208171335"
    urls = amazon_cover_urls_from_isbn("9787208171336")
    assert len(urls) == 2
    assert "7208171335" in urls[0]
    assert "amazon.com" in urls[0]


def test_normalize_rgba_png_cover_to_rgb_jpeg() -> None:
    img = Image.new("RGBA", (800, 1200), (20, 40, 60, 128))
    buf = io.BytesIO()
    img.save(buf, format="PNG")

    jpeg_bytes, w, h = normalize_cover_to_jpeg(buf.getvalue())
    assert (w, h) == (800, 1200)
    with Image.open(io.BytesIO(jpeg_bytes)) as out:
        assert out.format == "JPEG"
        assert out.mode == "RGB"


def test_merge_metadata_prefers_richest_fields() -> None:
    m1 = BookMetadata(title="三体", authors=["刘慈欣"], source="douban")
    m2 = BookMetadata(
        title="The Three-Body Problem",
        publisher="重庆出版社",
        isbn="9787536692930",
        description="文化大革命如火如荼进行的同时，军方探寻外星文明的绝秘计划“红岸工程”取得了突破性进展。",
        source="google",
    )
    merged = MetadataFetcher._merge_metadata([m1, m2])
    assert merged.title == "三体"
    assert merged.authors == ["刘慈欣"]
    assert merged.publisher == "重庆出版社"
    assert merged.isbn == "9787536692930"
    assert "红岸工程" in merged.description


def test_fetch_best_cover_from_local_file(tmp_path: Path) -> None:
    png_path = tmp_path / "cover.png"
    Image.new("RGB", (1000, 1500), (10, 20, 30)).save(png_path, format="PNG")

    fetcher = MetadataFetcher()
    best = fetcher.fetch_best_cover([], local_cover_path=png_path)
    assert best is not None
    assert best.source == "local"
    assert (best.width, best.height) == (1000, 1500)
    assert len(best.image_bytes) > 0
