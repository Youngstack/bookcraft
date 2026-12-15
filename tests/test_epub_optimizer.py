"""Tests for dual-mode EPUB optimizer (lossless & deep Chinese typography)."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

from lxml import etree
from PIL import Image

from bookcraft.config import OptimizerConfig
from bookcraft.epub_optimizer import (
    EPUB_NS,
    OPF_NS,
    EpubOptimizer,
    read_epub_metadata,
)
from bookcraft.models import BookMetadata, CoverCandidate


def _make_sample_epub(epub_path: Path) -> None:
    """Create a minimal EPUB with typical Kindle & dirty-HTML issues."""
    container_xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
        "<rootfiles>"
        '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
        "</rootfiles>"
        "</container>"
    )
    content_opf = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        "<dc:title>测试书籍</dc:title>"
        "</metadata>"
        "<manifest>"
        '<item id="ch1" href="Text/ch1.xhtml" media-type="application/xhtml+xml"/>'
        "</manifest>"
        '<spine><itemref idref="ch1"/></spine>'
        "</package>"
    )
    ch1_xhtml = (
        '<html xmlns="http://www.w3.org/1999/xhtml">'
        "<head><title>第一章</title></head>"
        "<body>"
        "<h1>第一章</h1>"
        '<p style="font-size: 9px; color: #333; mso-line-height-rule: exactly; margin-top: 1em;">'
        "\u3000\u3000<span>正文内容</span>---这里有\"直引号\"和省略号......"
        '<sup><a href="#fn1">1</a></sup></p>'
        "<p>   </p>"
        "<p><br/></p>"
        '<p id="fn1">这是第一条注释内容。</p>'
        "</body>"
        "</html>"
    )
    with zipfile.ZipFile(epub_path, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", container_xml)
        zf.writestr("OEBPS/content.opf", content_opf)
        zf.writestr("OEBPS/Text/ch1.xhtml", ch1_xhtml)


def _make_jpeg_bytes(width: int = 1200, height: int = 1800) -> bytes:
    img = Image.new("RGB", (width, height), (40, 80, 120))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def test_lossless_mode_enriches_metadata_svg_cover_and_fixes_kindle_compat(tmp_path: Path) -> None:
    src = tmp_path / "raw.epub"
    out = tmp_path / "lossless.epub"
    _make_sample_epub(src)

    meta = BookMetadata(
        title="置身事内",
        authors=["兰小欢"],
        publisher="上海人民出版社",
        isbn="9787208171336",
        description="中国政府与经济发展",
        tags=["经济", "中国"],
    )
    cover = CoverCandidate(
        source="apple",
        url="https://example.com/cover.jpg",
        width=1200,
        height=1800,
        image_bytes=_make_jpeg_bytes(1200, 1800),
    )

    opt = EpubOptimizer(OptimizerConfig(use_calibre_polish=False))
    report = opt.optimize(src, out, mode="lossless", metadata=meta, cover=cover)

    assert out.is_file()
    assert report.mode == "lossless"
    assert report.cover_updated is True
    assert report.cover_resolution == "1200x1800"
    assert report.css_injected is False

    # Verify EPUB structure & metadata
    extracted_meta = read_epub_metadata(out)
    assert extracted_meta.title == "置身事内"
    assert extracted_meta.authors == ["兰小欢"]
    assert extracted_meta.publisher == "上海人民出版社"
    assert extracted_meta.language == "zh-CN"
    assert extracted_meta.isbn == "9787208171336"

    with zipfile.ZipFile(out, "r") as zf:
        infos = zf.infolist()
        assert infos[0].filename == "mimetype"
        assert infos[0].compress_type == zipfile.ZIP_STORED

        opf_root = etree.fromstring(zf.read("OEBPS/content.opf"))
        cover_meta = opf_root.find(f".//{{{OPF_NS}}}meta[@name='cover']")
        assert cover_meta is not None
        assert cover_meta.get("content") == "bookcraft-cover-image"

        cover_item = opf_root.find(f".//{{{OPF_NS}}}item[@id='bookcraft-cover-image']")
        assert cover_item is not None
        assert "cover-image" in (cover_item.get("properties") or "")
        assert "OEBPS/images/bookcraft_cover.jpg" in zf.namelist()

        # Verify SVG fullscreen cover page is generated and placed first in spine
        assert "OEBPS/bookcraft_cover.xhtml" in zf.namelist()
        cover_page = zf.read("OEBPS/bookcraft_cover.xhtml").decode("utf-8")
        assert 'viewBox="0 0 1200 1800"' in cover_page
        spine_refs = opf_root.findall(f".//{{{OPF_NS}}}spine/{{{OPF_NS}}}itemref")
        assert spine_refs[0].get("idref") == "bookcraft-cover-page"

        # Lossless mode fixes XML declaration but does NOT inject CSS or strip inline styles
        ch1 = zf.read("OEBPS/Text/ch1.xhtml").decode("utf-8")
        assert ch1.startswith('<?xml version="1.0" encoding="utf-8"?>')
        assert "bookcraft_fine.css" not in ch1
        assert "font-size: 9px" in ch1


def test_deep_mode_cleans_text_punctuation_styles_and_upgrades_popup_footnotes(tmp_path: Path) -> None:
    src = tmp_path / "raw.epub"
    out = tmp_path / "deep.epub"
    _make_sample_epub(src)

    opt = EpubOptimizer(OptimizerConfig(use_calibre_polish=False))
    report = opt.optimize(src, out, mode="deep")

    assert report.mode == "deep"
    assert report.css_injected is True

    with zipfile.ZipFile(out, "r") as zf:
        assert "OEBPS/styles/bookcraft_fine.css" in zf.namelist()
        css_text = zf.read("OEBPS/styles/bookcraft_fine.css").decode("utf-8")
        assert "Heiti SC" in css_text
        assert "Kaiti SC" in css_text

        ch1_bytes = zf.read("OEBPS/Text/ch1.xhtml")
        ch1 = ch1_bytes.decode("utf-8")
        assert "../styles/bookcraft_fine.css" in ch1
        # Conflicting inline styles & Word mso-* junk removed, safe margin preserved
        assert "font-size: 9px" not in ch1
        assert "color: #333" not in ch1
        assert "mso-line-height-rule" not in ch1
        assert "margin-top: 1em" in ch1

        # Leading full-width spaces stripped & punctuation normalized
        assert "\u3000\u3000" not in ch1
        assert "——" in ch1
        assert "“直引号”" in ch1
        assert "……" in ch1
        # Redundant empty <span> unwrapped and empty spacer <p> removed
        assert "<span>正文内容</span>" not in ch1
        assert "<p><br" not in ch1

        # EPUB3 Kindle native popup footnotes annotated
        root = etree.fromstring(ch1_bytes)
        epub_type_attr = f"{{{EPUB_NS}}}type"
        noterefs = [el for el in root.iter() if el.get(epub_type_attr) == "noteref"]
        footnotes = [el for el in root.iter() if el.get(epub_type_attr) == "footnote"]
        assert len(noterefs) == 1
        assert len(footnotes) == 1
        assert footnotes[0].get("id") == "fn1"
