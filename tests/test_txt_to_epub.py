"""Tests for smart TXT-to-EPUB converter."""

from __future__ import annotations

import zipfile
from pathlib import Path

from bookcraft.epub_optimizer import read_epub_metadata
from bookcraft.txt_to_epub import convert_txt_to_epub, split_txt_into_chapters


def test_split_chinese_chapters_and_convert_to_epub(tmp_path: Path) -> None:
    txt_file = tmp_path / "缔造美利坚我竞选经理是罗斯福.txt"
    txt_file.write_text(
        "简介：重生美利坚的故事。\n\n"
        "第一章 初到纽约\n"
        "　　这是第一章第一段。\n"
        "　　这是第一章第二段。\n\n"
        "第2章 遇见罗斯福\n"
        "　　这是第二章的内容。\n",
        encoding="utf-8",
    )

    chapters = split_txt_into_chapters(txt_file.read_text(encoding="utf-8"))
    assert len(chapters) == 3
    assert chapters[0].title == "序"
    assert chapters[1].title == "第一章 初到纽约"
    assert chapters[2].title == "第2章 遇见罗斯福"

    out_epub = tmp_path / "out.epub"
    res = convert_txt_to_epub(txt_file, out_epub, author="测试作者")
    assert res.chapter_count == 3
    assert out_epub.is_file()

    meta = read_epub_metadata(out_epub)
    assert meta.title == "缔造美利坚我竞选经理是罗斯福"
    assert meta.authors == ["测试作者"]
    assert meta.language == "zh-CN"

    with zipfile.ZipFile(out_epub, "r") as zf:
        assert "OEBPS/nav.xhtml" in zf.namelist()
        assert "OEBPS/toc.ncx" in zf.namelist()
        assert "OEBPS/Text/chapter_0002.xhtml" in zf.namelist()
        ch2 = zf.read("OEBPS/Text/chapter_0002.xhtml").decode("utf-8")
        assert "第一章 初到纽约" in ch2
        assert "<p>这是第一章第一段。</p>" in ch2
