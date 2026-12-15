"""Dual-mode EPUB optimizer:
- lossless (default): enriches metadata, embeds high-res RGB JPEG cover + SVG fullscreen cover page,
  and fixes Kindle Send-to-Kindle compatibility issues.
- deep: additionally performs Standard Ebooks / 精益制作组 inspired refinements:
  * injects hierarchical Chinese fine-typography CSS (Heiti headings, Kaiti quotes, user-controlled body font)
  * strips conflicting inline styles & Word/WPS mso-* junk
  * cleans leading full-width spaces (prevents double-indent) and empty spacer paragraphs
  * normalizes punctuation (curly quotes, em-dashes, ellipses)
  * upgrades footnotes to Kindle native EPUB3 popup footnotes (epub:type="noteref" / "footnote")
"""

from __future__ import annotations

import posixpath
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from lxml import etree

from bookcraft.config import OptimizerConfig
from bookcraft.models import BookMetadata, CoverCandidate, OptimizeReport

CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"
OPF_NS = "http://www.idpf.org/2007/opf"
DC_NS = "http://purl.org/dc/elements/1.1/"
XHTML_NS = "http://www.w3.org/1999/xhtml"
EPUB_NS = "http://www.idpf.org/2007/ops"

STYLES_DIR = Path(__file__).parent / "styles"
CHINESE_FINE_CSS_PATH = STYLES_DIR / "chinese_fine.css"

CONFLICTING_INLINE_PROPS = re.compile(
    r"(?:^|;)\s*(?:font-size|line-height|color|background-color|background|mso-[a-z-]+)\s*:[^;]*",
    re.IGNORECASE,
)
FOOTNOTE_ID_PATTERN = re.compile(
    r"^(?:fn|note|footnote|endnote|ftn|ref_footnote|duokan-footnote)",
    re.IGNORECASE,
)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
STRAIGHT_DOUBLE_QUOTES_RE = re.compile(r'"([^"\n]{1,200})"')
SKIP_TEXT_TAGS = {"pre", "code", "script", "style", "title"}
MEDIA_TAGS = {"img", "svg", "image", "audio", "video", "canvas", "hr", "table"}


class EpubOptimizerError(RuntimeError):
    """Raised when an EPUB cannot be read or optimized."""


@dataclass
class _DeepCleanStats:
    leading_spaces_cleaned: int = 0
    empty_paragraphs_removed: int = 0
    punctuation_normalized: int = 0
    empty_spans_unwrapped: int = 0
    popup_footnotes_upgraded: int = 0


def read_epub_metadata(epub_path: Path) -> BookMetadata:
    """Extract basic metadata (title, authors, publisher, language, isbn) from an EPUB."""
    if not epub_path.is_file():
        raise EpubOptimizerError(f"找不到 EPUB 文件: {epub_path}")

    with zipfile.ZipFile(epub_path, "r") as zf:
        opf_path = _find_opf_path(zf)
        opf_root = etree.fromstring(zf.read(opf_path))

    ns = {"opf": OPF_NS, "dc": DC_NS}
    title = _first_text(opf_root, ".//dc:title", ns)
    authors = [
        el.text.strip()
        for el in opf_root.findall(".//dc:creator", ns)
        if el.text and el.text.strip()
    ]
    publisher = _first_text(opf_root, ".//dc:publisher", ns)
    language = _first_text(opf_root, ".//dc:language", ns)
    description = _first_text(opf_root, ".//dc:description", ns)
    published_date = _first_text(opf_root, ".//dc:date", ns)
    tags = [
        el.text.strip()
        for el in opf_root.findall(".//dc:subject", ns)
        if el.text and el.text.strip()
    ]

    isbn = ""
    for ident in opf_root.findall(".//dc:identifier", ns):
        val = (ident.text or "").strip()
        scheme = (
            ident.get(f"{{{OPF_NS}}}scheme", "") or ident.get("scheme", "")
        ).lower()
        if (
            "isbn" in scheme
            or "isbn" in val.lower()
            or re.fullmatch(r"97[89]\d{10}", re.sub(r"[^0-9]", "", val))
        ):
            isbn = re.sub(r"[^0-9Xx]", "", val)
            break

    return BookMetadata(
        title=title,
        authors=authors,
        publisher=publisher,
        published_date=published_date,
        language=language,
        isbn=isbn,
        description=description,
        tags=tags,
        source="epub",
    )


class EpubOptimizer:
    """Optimizes EPUB files for Kindle Send to Kindle with lossless or deep typography mode."""

    def __init__(self, config: OptimizerConfig | None = None) -> None:
        self.config = config or OptimizerConfig()

    def optimize(
        self,
        input_path: Path,
        output_path: Path,
        *,
        mode: Literal["lossless", "deep"] | None = None,
        metadata: BookMetadata | None = None,
        cover: CoverCandidate | None = None,
    ) -> OptimizeReport:
        if not input_path.is_file():
            raise EpubOptimizerError(f"输入文件不存在: {input_path}")

        active_mode: Literal["lossless", "deep"] = mode or self.config.default_mode
        report = OptimizeReport(
            input_path=input_path,
            output_path=output_path,
            mode=active_mode,
        )

        with tempfile.TemporaryDirectory(prefix="bookcraft_epub_") as tmp_str:
            tmp_dir = Path(tmp_str)
            with zipfile.ZipFile(input_path, "r") as zf:
                opf_rel = _find_opf_path(zf)
                zf.extractall(tmp_dir)

            opf_file = tmp_dir / opf_rel
            opf_dir = opf_file.parent
            opf_tree = etree.parse(str(opf_file))
            opf_root = opf_tree.getroot()

            # 1. Enrich OPF metadata + fix required Kindle metadata fields
            meta_changed, kindle_meta_fixes = self._update_opf_metadata(
                opf_root, metadata
            )
            report.metadata_updated = meta_changed
            report.kindle_fixes.extend(kindle_meta_fixes)

            # 2. Embed high-resolution cover + generate SVG fullscreen cover page
            if cover is not None and cover.image_bytes:
                self._embed_cover(
                    opf_root,
                    opf_dir,
                    cover.image_bytes,
                    width=cover.width or 1200,
                    height=cover.height or 1800,
                )
                report.cover_updated = True
                report.cover_resolution = f"{cover.width}x{cover.height}"
                report.cover_source = cover.source
                report.kindle_fixes.append("已按 EPUB2+EPUB3 双规范嵌入高清 RGB JPEG 封面")
                report.kindle_fixes.append("已生成 SVG 自适应全屏高清封面页并置顶")

            # 3. Fix XHTML encoding / XML declarations (+ deep cleanup & popup footnotes)
            xhtml_fixes = self._fix_xhtml_documents(
                opf_root,
                opf_dir,
                deep_mode=(active_mode == "deep"),
            )
            report.kindle_fixes.extend(xhtml_fixes)

            # 4. Inject hierarchical Chinese fine-typography CSS in deep mode
            if active_mode == "deep":
                self._inject_fine_css(opf_root, opf_dir)
                report.css_injected = True

            # Write updated OPF
            opf_tree.write(
                str(opf_file),
                encoding="utf-8",
                xml_declaration=True,
                pretty_print=True,
            )

            # 5. Repack EPUB strictly according to OCF spec (uncompressed mimetype first)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            _repack_epub(tmp_dir, output_path)
            report.kindle_fixes.append("已按 EPUB 规范重打包（mimetype 无压缩置顶）")

        # 6. Optional Calibre ebook-polish (without compressing high-res cover images)
        if self.config.use_calibre_polish and shutil.which("ebook-polish"):
            if self._run_calibre_polish(output_path):
                report.calibre_polished = True

        return report

    def _update_opf_metadata(
        self,
        opf_root: etree._Element,
        metadata: BookMetadata | None,
    ) -> tuple[bool, list[str]]:
        fixes: list[str] = []
        changed = False

        meta_el = opf_root.find(f"{{{OPF_NS}}}metadata")
        if meta_el is None:
            meta_el = etree.SubElement(opf_root, f"{{{OPF_NS}}}metadata")

        if metadata is not None:
            if metadata.title:
                _set_dc_single(meta_el, "title", metadata.title)
                changed = True
            if metadata.authors:
                _set_dc_multi(meta_el, "creator", metadata.authors)
                changed = True
            if metadata.publisher:
                _set_dc_single(meta_el, "publisher", metadata.publisher)
                changed = True
            if metadata.published_date:
                _set_dc_single(meta_el, "date", metadata.published_date)
                changed = True
            if metadata.description:
                _set_dc_single(meta_el, "description", metadata.description)
                changed = True
            if metadata.tags:
                _set_dc_multi(meta_el, "subject", metadata.tags)
                changed = True
            if metadata.language:
                _set_dc_single(meta_el, "language", metadata.language)
                changed = True
            if metadata.isbn:
                _ensure_isbn_identifier(meta_el, metadata.isbn)
                changed = True

        # Kindle Send to Kindle requires valid dc:language (rejects missing or 'und')
        lang_el = meta_el.find(f"{{{DC_NS}}}language")
        if (
            lang_el is None
            or not (lang_el.text or "").strip()
            or (lang_el.text or "").strip().lower() in ("und", "unknown")
        ):
            _set_dc_single(meta_el, "language", self.config.default_language)
            fixes.append(f"补全缺失/无效的 dc:language 为 {self.config.default_language}")
            changed = True

        # Ensure dc:title exists
        title_el = meta_el.find(f"{{{DC_NS}}}title")
        if title_el is None or not (title_el.text or "").strip():
            _set_dc_single(meta_el, "title", "Untitled")
            fixes.append("补全缺失的 dc:title")

        return changed, fixes

    @staticmethod
    def _embed_cover(
        opf_root: etree._Element,
        opf_dir: Path,
        cover_bytes: bytes,
        *,
        width: int,
        height: int,
    ) -> None:
        meta_el = opf_root.find(f"{{{OPF_NS}}}metadata")
        manifest_el = opf_root.find(f"{{{OPF_NS}}}manifest")
        spine_el = opf_root.find(f"{{{OPF_NS}}}spine")
        if meta_el is None or manifest_el is None:
            return

        # Clear any existing cover-image property from old manifest items
        for item in manifest_el.findall(f"{{{OPF_NS}}}item"):
            props = (item.get("properties") or "").split()
            if "cover-image" in props:
                new_props = [p for p in props if p != "cover-image"]
                if new_props:
                    item.set("properties", " ".join(new_props))
                else:
                    del item.attrib["properties"]

        # Remove old EPUB2 <meta name="cover" .../>
        for m in list(meta_el.findall(f"{{{OPF_NS}}}meta")):
            if m.get("name") == "cover":
                meta_el.remove(m)

        # Write high-res cover image
        cover_rel = "images/bookcraft_cover.jpg"
        cover_abs = opf_dir / cover_rel
        cover_abs.parent.mkdir(parents=True, exist_ok=True)
        cover_abs.write_bytes(cover_bytes)

        # Remove existing item with same id if re-running
        cover_id = "bookcraft-cover-image"
        for item in list(manifest_el.findall(f"{{{OPF_NS}}}item")):
            if item.get("id") == cover_id or item.get("href") == cover_rel:
                manifest_el.remove(item)

        # Add manifest item with EPUB3 properties="cover-image"
        etree.SubElement(
            manifest_el,
            f"{{{OPF_NS}}}item",
            id=cover_id,
            href=cover_rel,
            **{"media-type": "image/jpeg", "properties": "cover-image"},
        )
        # Add EPUB2 <meta name="cover" content="bookcraft-cover-image"/>
        etree.SubElement(
            meta_el,
            f"{{{OPF_NS}}}meta",
            name="cover",
            content=cover_id,
        )

        # Generate standard SVG fullscreen cover page (ensures first page matches high-res cover)
        cover_page_rel = "bookcraft_cover.xhtml"
        cover_page_id = "bookcraft-cover-page"
        cover_page_xhtml = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" '
            'xmlns:epub="http://www.idpf.org/2007/ops">\n'
            "<head>\n"
            "  <title>Cover</title>\n"
            '  <style type="text/css">\n'
            "    html, body { margin: 0; padding: 0; height: 100%; width: 100%; }\n"
            "    div.cover { height: 100%; width: 100%; text-align: center; }\n"
            "  </style>\n"
            "</head>\n"
            '<body epub:type="cover">\n'
            '  <div class="cover">\n'
            '    <svg xmlns="http://www.w3.org/2000/svg" '
            'xmlns:xlink="http://www.w3.org/1999/xlink" '
            'version="1.1" width="100%" height="100%" '
            f'viewBox="0 0 {width} {height}" preserveAspectRatio="xMidYMid meet">\n'
            f'      <image width="{width}" height="{height}" xlink:href="{cover_rel}"/>\n'
            "    </svg>\n"
            "  </div>\n"
            "</body>\n"
            "</html>\n"
        )
        (opf_dir / cover_page_rel).write_text(cover_page_xhtml, encoding="utf-8")

        for item in list(manifest_el.findall(f"{{{OPF_NS}}}item")):
            if item.get("id") == cover_page_id or item.get("href") == cover_page_rel:
                manifest_el.remove(item)

        etree.SubElement(
            manifest_el,
            f"{{{OPF_NS}}}item",
            id=cover_page_id,
            href=cover_page_rel,
            **{"media-type": "application/xhtml+xml", "properties": "svg"},
        )

        if spine_el is not None:
            for ref in list(spine_el.findall(f"{{{OPF_NS}}}itemref")):
                if ref.get("idref") == cover_page_id:
                    spine_el.remove(ref)
            new_ref = etree.Element(f"{{{OPF_NS}}}itemref", idref=cover_page_id, linear="yes")
            spine_el.insert(0, new_ref)

    @staticmethod
    def _fix_xhtml_documents(
        opf_root: etree._Element,
        opf_dir: Path,
        *,
        deep_mode: bool,
    ) -> list[str]:
        fixes: list[str] = []
        manifest_el = opf_root.find(f"{{{OPF_NS}}}manifest")
        if manifest_el is None:
            return fixes

        xml_decl_fixed = 0
        inline_styles_cleaned = 0
        stats = _DeepCleanStats()

        for item in manifest_el.findall(f"{{{OPF_NS}}}item"):
            if item.get("id") == "bookcraft-cover-page":
                continue
            mtype = (item.get("media-type") or "").lower()
            href = item.get("href") or ""
            if mtype not in ("application/xhtml+xml", "text/html") and not href.lower().endswith(
                (".xhtml", ".html", ".htm")
            ):
                continue

            doc_path = (opf_dir / href).resolve()
            if not doc_path.is_file():
                continue

            raw = doc_path.read_bytes()
            text = _decode_bytes_to_utf8(raw)
            modified = False

            # Ensure UTF-8 XML declaration (critical for Kindle Chinese rendering)
            stripped = text.lstrip("\ufeff \t\r\n")
            if not stripped.startswith("<?xml"):
                text = '<?xml version="1.0" encoding="utf-8"?>\n' + stripped
                xml_decl_fixed += 1
                modified = True
            elif not re.search(r'encoding=["\']utf-?8["\']', stripped[:120], re.IGNORECASE):
                text = re.sub(
                    r"<\?xml[^?]*\?>",
                    '<?xml version="1.0" encoding="utf-8"?>',
                    stripped,
                    count=1,
                )
                xml_decl_fixed += 1
                modified = True

            if deep_mode:
                cleaned_styles = _strip_conflicting_inline_styles(text)
                if cleaned_styles != text:
                    text = cleaned_styles
                    inline_styles_cleaned += 1
                    modified = True

                deep_text, doc_changed = _deep_clean_xhtml_dom(text, stats)
                if doc_changed:
                    text = deep_text
                    modified = True

            if modified:
                doc_path.write_text(text, encoding="utf-8")

        if xml_decl_fixed:
            fixes.append(f"修复 {xml_decl_fixed} 个章节文件的 UTF-8 XML 声明（防 Kindle 乱码/拒收）")
        if inline_styles_cleaned:
            fixes.append(f"清理 {inline_styles_cleaned} 个章节的冲突内联字号/颜色与 Word 冗余样式")
        if stats.leading_spaces_cleaned or stats.empty_paragraphs_removed:
            fixes.append(
                f"段落清洗：去除 {stats.leading_spaces_cleaned} 处段首多余全角/半角空格，"
                f"移除 {stats.empty_paragraphs_removed} 个空段落"
            )
        if stats.punctuation_normalized:
            fixes.append(f"标点规范化：自动修正 {stats.punctuation_normalized} 处引号/破折号/省略号")
        if stats.empty_spans_unwrapped:
            fixes.append(f"DOM 精简：解包 {stats.empty_spans_unwrapped} 个无属性冗余 <span>")
        if stats.popup_footnotes_upgraded:
            fixes.append(f"脚注增强：将 {stats.popup_footnotes_upgraded} 处注释升级为 Kindle 原生 EPUB3 弹窗脚注")
        return fixes

    @staticmethod
    def _inject_fine_css(opf_root: etree._Element, opf_dir: Path) -> None:
        manifest_el = opf_root.find(f"{{{OPF_NS}}}manifest")
        if manifest_el is None:
            return

        css_rel = "styles/bookcraft_fine.css"
        css_abs = opf_dir / css_rel
        css_abs.parent.mkdir(parents=True, exist_ok=True)
        css_abs.write_text(CHINESE_FINE_CSS_PATH.read_text(encoding="utf-8"), encoding="utf-8")

        css_id = "bookcraft-fine-css"
        for item in list(manifest_el.findall(f"{{{OPF_NS}}}item")):
            if item.get("id") == css_id or item.get("href") == css_rel:
                manifest_el.remove(item)

        etree.SubElement(
            manifest_el,
            f"{{{OPF_NS}}}item",
            id=css_id,
            href=css_rel,
            **{"media-type": "text/css"},
        )

        # Link the stylesheet inside every content XHTML document's <head>
        for item in manifest_el.findall(f"{{{OPF_NS}}}item"):
            if item.get("id") == "bookcraft-cover-page":
                continue
            mtype = (item.get("media-type") or "").lower()
            href = item.get("href") or ""
            if mtype not in ("application/xhtml+xml", "text/html") and not href.lower().endswith(
                (".xhtml", ".html", ".htm")
            ):
                continue
            doc_path = (opf_dir / href).resolve()
            if not doc_path.is_file():
                continue

            doc_rel_dir = posixpath.dirname(href)
            rel_css_href = posixpath.relpath(css_rel, doc_rel_dir or ".")
            text = doc_path.read_text(encoding="utf-8")
            if "bookcraft_fine.css" in text:
                continue

            link_tag = f'  <link rel="stylesheet" type="text/css" href="{rel_css_href}"/>\n'
            if "</head>" in text:
                text = text.replace("</head>", link_tag + "</head>", 1)
            elif "</HEAD>" in text:
                text = text.replace("</HEAD>", link_tag + "</HEAD>", 1)
            doc_path.write_text(text, encoding="utf-8")

    @staticmethod
    def _run_calibre_polish(epub_path: Path) -> bool:
        """Run Calibre ebook-polish for final structural cleanup without compressing covers."""
        with tempfile.NamedTemporaryFile(suffix=".epub", delete=False) as tmp:
            polished_tmp = Path(tmp.name)
        try:
            proc = subprocess.run(
                ["ebook-polish", "--smarten-punctuation", str(epub_path), str(polished_tmp)],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if proc.returncode == 0 and polished_tmp.is_file() and polished_tmp.stat().st_size > 0:
                shutil.move(str(polished_tmp), str(epub_path))
                return True
            return False
        except Exception:
            return False
        finally:
            if polished_tmp.exists():
                polished_tmp.unlink(missing_ok=True)


def _local_name(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _deep_clean_xhtml_dom(xhtml_text: str, stats: _DeepCleanStats) -> tuple[str, bool]:
    """Perform safe DOM-level deep typography cleanup and EPUB3 popup footnote upgrades."""
    parser = etree.XMLParser(recover=True, remove_blank_text=False, resolve_entities=False)
    try:
        root = etree.fromstring(xhtml_text.encode("utf-8"), parser=parser)
    except Exception:
        return xhtml_text, False

    if root is None:
        return xhtml_text, False

    changed = False

    # 1. Unwrap attribute-less redundant <span> elements (common in Word/WPS exports)
    for span in list(root.iter()):
        if _local_name(span.tag) == "span" and not span.attrib and span.getparent() is not None:
            _unwrap_element(span)
            stats.empty_spans_unwrapped += 1
            changed = True

    # 2. Clean leading full-width/ASCII spaces in <p> and remove empty spacer paragraphs
    for p_el in list(root.iter()):
        if _local_name(p_el.tag) != "p":
            continue
        parent = p_el.getparent()
        if parent is None:
            continue

        # Remove empty spacer <p> (only whitespace / &nbsp; / <br/> and no media children)
        if _is_empty_spacer_paragraph(p_el):
            parent.remove(p_el)
            stats.empty_paragraphs_removed += 1
            changed = True
            continue

        # Strip leading \u3000 / spaces at the start of <p> to avoid double indent with CSS 2em
        if p_el.text:
            stripped_leading = p_el.text.lstrip(" \t\u3000\u00a0")
            if stripped_leading != p_el.text:
                p_el.text = stripped_leading
                stats.leading_spaces_cleaned += 1
                changed = True

    # 3. Punctuation normalization on safe text nodes (skipping <pre>/<code>/<style>/<script>)
    for el in root.iter():
        if _is_inside_skipped_tag(el):
            continue
        if el.text:
            new_text, count = _normalize_punctuation(el.text)
            if count:
                el.text = new_text
                stats.punctuation_normalized += count
                changed = True
        if el.tail:
            new_tail, count = _normalize_punctuation(el.tail)
            if count:
                el.tail = new_tail
                stats.punctuation_normalized += count
                changed = True

    # 4. Upgrade footnotes to Kindle native EPUB3 popup footnotes (epub:type="noteref" / "footnote")
    upgraded = _upgrade_popup_footnotes(root)
    if upgraded:
        stats.popup_footnotes_upgraded += upgraded
        changed = True

    if not changed:
        return xhtml_text, False

    # Ensure xmlns:epub is declared on root if we added epub:type attributes
    if upgraded and EPUB_NS not in (root.nsmap or {}).values():
        nsmap = dict(root.nsmap or {})
        nsmap["epub"] = EPUB_NS
        new_root = etree.Element(root.tag, attrib=root.attrib, nsmap=nsmap)
        new_root.text = root.text
        for child in list(root):
            new_root.append(child)
        root = new_root

    serialized = etree.tostring(
        root,
        encoding="utf-8",
        xml_declaration=True,
    ).decode("utf-8")
    return serialized, True


def _unwrap_element(el: etree._Element) -> None:
    parent = el.getparent()
    if parent is None:
        return
    idx = parent.index(el)
    if el.text:
        if idx > 0:
            prev = parent[idx - 1]
            prev.tail = (prev.tail or "") + el.text
        else:
            parent.text = (parent.text or "") + el.text
    for child in list(el):
        el.remove(child)
        parent.insert(idx, child)
        idx += 1
    if el.tail:
        if idx > 0:
            prev = parent[idx - 1]
            prev.tail = (prev.tail or "") + el.tail
        else:
            parent.text = (parent.text or "") + el.tail
    parent.remove(el)


def _is_empty_spacer_paragraph(p_el: etree._Element) -> bool:
    for desc in p_el.iter():
        if desc is p_el:
            continue
        lname = _local_name(desc.tag)
        if lname in MEDIA_TAGS:
            return False
        if lname != "br" and (desc.text or "").strip(" \t\r\n\u3000\u00a0"):
            return False
        if (desc.tail or "").strip(" \t\r\n\u3000\u00a0"):
            return False
    return not (p_el.text or "").strip(" \t\r\n\u3000\u00a0")


def _is_inside_skipped_tag(el: etree._Element) -> bool:
    cur: etree._Element | None = el
    while cur is not None:
        if _local_name(cur.tag) in SKIP_TEXT_TAGS:
            return True
        cur = cur.getparent()
    return False


def _normalize_punctuation(text: str) -> tuple[str, int]:
    """Normalize ellipses, em-dashes, and balanced straight double quotes."""
    count = 0
    is_cjk = bool(CJK_RE.search(text))
    result = text

    # Ellipses: 3+ consecutive dots (avoid breaking decimal numbers)
    ellipsis_repl = "……" if is_cjk else "…"
    result, n = re.subn(r"(?<!\.)\.{3,}(?!\.)", ellipsis_repl, result)
    count += n

    # Em-dashes: -- or --- (not inside longer ascii art lines)
    dash_repl = "——" if is_cjk else "—"
    result, n = re.subn(r"(?<!-)-{2,3}(?!-)", dash_repl, result)
    count += n

    # Balanced straight double quotes -> curly quotes
    result, n = STRAIGHT_DOUBLE_QUOTES_RE.subn(r"“\1”", result)
    count += n

    return result, count


def _upgrade_popup_footnotes(root: etree._Element) -> int:
    """Annotate standard anchor footnotes with EPUB3 epub:type='noteref' and 'footnote'."""
    id_map: dict[str, etree._Element] = {}
    for el in root.iter():
        el_id = el.get("id")
        if el_id:
            id_map[el_id] = el

    epub_type_attr = f"{{{EPUB_NS}}}type"
    upgraded = 0

    for a_el in root.iter():
        if _local_name(a_el.tag) != "a":
            continue
        href = (a_el.get("href") or "").strip()
        if not href.startswith("#") or len(href) <= 1:
            continue
        target_id = href[1:]
        target_el = id_map.get(target_id)
        if target_el is None:
            continue

        parent = a_el.getparent()
        in_sup = parent is not None and _local_name(parent.tag) == "sup"
        cls = (a_el.get("class") or "").lower()
        looks_like_fn = (
            in_sup
            or "note" in cls
            or "fn" in cls
            or bool(FOOTNOTE_ID_PATTERN.match(target_id))
        )
        if not looks_like_fn:
            continue

        # Mark reference link as noteref
        if a_el.get(epub_type_attr) != "noteref":
            a_el.set(epub_type_attr, "noteref")

        # Mark target block element (aside/li/p/div) as footnote
        fn_container = target_el
        if _local_name(fn_container.tag) in ("a", "span", "sup") and fn_container.getparent() is not None:
            parent_block = fn_container.getparent()
            if _local_name(parent_block.tag) in ("aside", "li", "p", "div"):
                fn_container = parent_block

        if fn_container.get(epub_type_attr) != "footnote":
            fn_container.set(epub_type_attr, "footnote")
            upgraded += 1

    return upgraded


def _find_opf_path(zf: zipfile.ZipFile) -> str:
    try:
        container_bytes = zf.read("META-INF/container.xml")
    except KeyError as exc:
        raise EpubOptimizerError("无效的 EPUB：缺少 META-INF/container.xml") from exc

    root = etree.fromstring(container_bytes)
    rootfile = root.find(f".//{{{CONTAINER_NS}}}rootfile")
    if rootfile is None or not rootfile.get("full-path"):
        raise EpubOptimizerError("无效的 EPUB：container.xml 中未找到 OPF rootfile")
    return rootfile.attrib["full-path"]


def _first_text(root: etree._Element, xpath: str, ns: dict[str, str]) -> str:
    el = root.find(xpath, ns)
    return el.text.strip() if el is not None and el.text else ""


def _set_dc_single(meta_el: etree._Element, tag: str, value: str) -> None:
    existing = meta_el.findall(f"{{{DC_NS}}}{tag}")
    if existing:
        existing[0].text = value
        for extra in existing[1:]:
            meta_el.remove(extra)
    else:
        el = etree.SubElement(meta_el, f"{{{DC_NS}}}{tag}")
        el.text = value


def _set_dc_multi(meta_el: etree._Element, tag: str, values: list[str]) -> None:
    for old in list(meta_el.findall(f"{{{DC_NS}}}{tag}")):
        meta_el.remove(old)
    for val in values:
        el = etree.SubElement(meta_el, f"{{{DC_NS}}}{tag}")
        el.text = val


def _ensure_isbn_identifier(meta_el: etree._Element, isbn: str) -> None:
    for ident in meta_el.findall(f"{{{DC_NS}}}identifier"):
        scheme = (ident.get(f"{{{OPF_NS}}}scheme", "") or ident.get("scheme", "")).lower()
        if scheme == "isbn":
            ident.text = isbn
            return
    el = etree.SubElement(meta_el, f"{{{DC_NS}}}identifier")
    el.set(f"{{{OPF_NS}}}scheme", "ISBN")
    el.text = isbn


def _decode_bytes_to_utf8(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "big5", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _strip_conflicting_inline_styles(xhtml_text: str) -> str:
    def _clean_attr(match: re.Match[str]) -> str:
        quote_char = match.group(1)
        style_val = match.group(2)
        cleaned = CONFLICTING_INLINE_PROPS.sub("", style_val).strip(" ;")
        if not cleaned:
            return ""
        return f"style={quote_char}{cleaned}{quote_char}"

    return re.sub(r'style=(["\'])(.*?)\1', _clean_attr, xhtml_text)


def _repack_epub(source_dir: Path, output_path: Path) -> None:
    mimetype_path = source_dir / "mimetype"
    if not mimetype_path.is_file():
        mimetype_path.write_text("application/epub+zip", encoding="ascii")

    with zipfile.ZipFile(output_path, "w") as zf:
        # Per EPUB OCF spec, `mimetype` MUST be the first entry and stored uncompressed
        zf.write(mimetype_path, "mimetype", compress_type=zipfile.ZIP_STORED)
        for file_path in sorted(source_dir.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(source_dir).as_posix()
            if rel == "mimetype":
                continue
            zf.write(file_path, rel, compress_type=zipfile.ZIP_DEFLATED)
