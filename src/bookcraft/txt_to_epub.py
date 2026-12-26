"""Smart TXT-to-EPUB3/EPUB2 converter with automatic Chinese/English chapter splitting."""

from __future__ import annotations

import html
import re
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path

from bookcraft.epub_optimizer import _decode_bytes_to_utf8

CHAPTER_PATTERNS = [
    # 第1章 / 第一百二十三章 标题 / 第3卷 / 第5回 / 第2节
    re.compile(
        r"^\s*第[零一二三四五六七八九十百千万两〇0-9]+[章卷节回部集篇](?:[\s:：、.\-—·].*)?$"
    ),
    # 常见特殊章节名
    re.compile(
        r"^\s*(?:序言|序章|前言|楔子|引子|尾声|后记|番外|完本感言|大结局)(?:[\s:：、.\-—·].*)?$"
    ),
    # Chapter 1 / CHAPTER IV / Part 2
    re.compile(
        r"^\s*(?:Chapter|CHAPTER|Part|PART)\s+[0-9IVXLC]+(?:[\s:：.\-—·].*)?$"
    ),
]


@dataclass
class TxtChapter:
    title: str
    paragraphs: list[str]


@dataclass
class TxtConvertResult:
    epub_path: Path
    title: str
    chapter_count: int


def _is_chapter_heading(line: str) -> bool:
    stripped = line.strip()
    if not stripped or len(stripped) > 60:
        return False
    return any(pat.match(stripped) for pat in CHAPTER_PATTERNS)


def split_txt_into_chapters(raw_text: str, default_title: str = "正文") -> list[TxtChapter]:
    """Split raw TXT content into structured chapters with clean paragraphs."""
    chapters: list[TxtChapter] = []
    current_title: str | None = None
    current_paras: list[str] = []

    for raw_line in raw_text.splitlines():
        line = raw_line.strip(" \t\r\u3000\u00a0")
        if not line:
            continue

        if _is_chapter_heading(line):
            if current_paras:
                chapters.append(
                    TxtChapter(
                        title=current_title or "序",
                        paragraphs=current_paras,
                    )
                )
            current_title = line
            current_paras = []
        else:
            current_paras.append(line)

    if current_paras or current_title:
        chapters.append(
            TxtChapter(
                title=current_title or default_title,
                paragraphs=current_paras,
            )
        )

    if not chapters:
        chapters.append(TxtChapter(title=default_title, paragraphs=[""]))
    return chapters


def convert_txt_to_epub(
    txt_path: Path,
    output_epub: Path,
    *,
    title: str | None = None,
    author: str = "",
    language: str = "zh-CN",
) -> TxtConvertResult:
    """Convert a plain TXT book into a clean EPUB3 (with EPUB2 NCX fallback) ready for optimization."""
    raw_bytes = txt_path.read_bytes()
    text = _decode_bytes_to_utf8(raw_bytes)
    book_title = (title or txt_path.stem).strip() or "Untitled"
    book_uid = f"urn:uuid:{uuid.uuid4()}"

    chapters = split_txt_into_chapters(text, default_title="正文")

    output_epub.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_epub, "w") as zf:
        # 1. mimetype (first & uncompressed per OCF spec)
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)

        # 2. META-INF/container.xml
        container_xml = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
            "  <rootfiles>\n"
            '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
            "  </rootfiles>\n"
            "</container>\n"
        )
        zf.writestr("META-INF/container.xml", container_xml, compress_type=zipfile.ZIP_DEFLATED)

        # 3. Chapter XHTML files
        manifest_items = [
            '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
            '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        ]
        spine_items: list[str] = []
        nav_lis: list[str] = []
        ncx_points: list[str] = []

        for idx, ch in enumerate(chapters, start=1):
            chap_id = f"ch{idx:04d}"
            chap_href = f"Text/chapter_{idx:04d}.xhtml"
            esc_title = html.escape(ch.title)
            body_paras = "\n".join(f"  <p>{html.escape(p)}</p>" for p in ch.paragraphs)

            chap_xhtml = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                "<!DOCTYPE html>\n"
                '<html xmlns="http://www.w3.org/1999/xhtml" '
                'xmlns:epub="http://www.idpf.org/2007/ops">\n'
                "<head>\n"
                f"  <title>{esc_title}</title>\n"
                "</head>\n"
                '<body epub:type="bodymatter chapter">\n'
                f"  <h1>{esc_title}</h1>\n"
                f"{body_paras}\n"
                "</body>\n"
                "</html>\n"
            )
            zf.writestr(f"OEBPS/{chap_href}", chap_xhtml, compress_type=zipfile.ZIP_DEFLATED)

            manifest_items.append(
                f'    <item id="{chap_id}" href="{chap_href}" media-type="application/xhtml+xml"/>'
            )
            spine_items.append(f'    <itemref idref="{chap_id}"/>')
            nav_lis.append(f'      <li><a href="{chap_href}">{esc_title}</a></li>')
            ncx_points.append(
                f'    <navPoint id="navPoint-{idx}" playOrder="{idx}">\n'
                f"      <navLabel><text>{esc_title}</text></navLabel>\n"
                f'      <content src="{chap_href}"/>\n'
                "    </navPoint>"
            )

        # 4. OEBPS/nav.xhtml (EPUB3 TOC)
        esc_book_title = html.escape(book_title)
        nav_xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            "<!DOCTYPE html>\n"
            '<html xmlns="http://www.w3.org/1999/xhtml" '
            'xmlns:epub="http://www.idpf.org/2007/ops">\n'
            "<head>\n"
            f"  <title>{esc_book_title} - 目录</title>\n"
            "</head>\n"
            "<body>\n"
            '  <nav epub:type="toc" id="toc">\n'
            "    <h1>目录</h1>\n"
            "    <ol>\n"
            + "\n".join(nav_lis)
            + "\n    </ol>\n"
            "  </nav>\n"
            "</body>\n"
            "</html>\n"
        )
        zf.writestr("OEBPS/nav.xhtml", nav_xhtml, compress_type=zipfile.ZIP_DEFLATED)

        # 5. OEBPS/toc.ncx (EPUB2 TOC fallback)
        toc_ncx = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
            "  <head>\n"
            f'    <meta name="dtb:uid" content="{book_uid}"/>\n'
            '    <meta name="dtb:depth" content="1"/>\n'
            '    <meta name="dtb:totalPageCount" content="0"/>\n'
            '    <meta name="dtb:maxPageNumber" content="0"/>\n'
            "  </head>\n"
            f"  <docTitle><text>{esc_book_title}</text></docTitle>\n"
            "  <navMap>\n"
            + "\n".join(ncx_points)
            + "\n  </navMap>\n"
            "</ncx>\n"
        )
        zf.writestr("OEBPS/toc.ncx", toc_ncx, compress_type=zipfile.ZIP_DEFLATED)

        # 6. OEBPS/content.opf
        creator_xml = f"    <dc:creator>{html.escape(author)}</dc:creator>\n" if author else ""
        content_opf = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">\n'
            '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
            f'    <dc:identifier id="bookid">{book_uid}</dc:identifier>\n'
            f"    <dc:title>{esc_book_title}</dc:title>\n"
            f"{creator_xml}"
            f"    <dc:language>{html.escape(language)}</dc:language>\n"
            "  </metadata>\n"
            "  <manifest>\n"
            + "\n".join(manifest_items)
            + "\n  </manifest>\n"
            '  <spine toc="ncx">\n'
            + "\n".join(spine_items)
            + "\n  </spine>\n"
            "</package>\n"
        )
        zf.writestr("OEBPS/content.opf", content_opf, compress_type=zipfile.ZIP_DEFLATED)

    return TxtConvertResult(
        epub_path=output_epub,
        title=book_title,
        chapter_count=len(chapters),
    )
