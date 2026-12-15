"""Dual-mode EPUB optimizer:
- lossless (default): enriches metadata, embeds high-res RGB JPEG cover, fixes Kindle Send-to-Kindle issues.
- deep: additionally injects curated Chinese fine-typography CSS and cleans conflicting inline styles.
"""

from __future__ import annotations

import io
import posixpath
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Literal

from lxml import etree

from bookcraft.config import OptimizerConfig
from bookcraft.models import BookMetadata, CoverCandidate, OptimizeReport

CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"
OPF_NS = "http://www.idpf.org/2007/opf"
DC_NS = "http://purl.org/dc/elements/1.1/"
XHTML_NS = "http://www.w3.org/1999/xhtml"

STYLES_DIR = Path(__file__).parent / "styles"
CHINESE_FINE_CSS_PATH = STYLES_DIR / "chinese_fine.css"

CONFLICTING_INLINE_PROPS = re.compile(
    r"(?:^|;)\s*(?:font-size|line-height|color|background-color|background)\s*:[^;]*",
    re.IGNORECASE,
)


class EpubOptimizerError(RuntimeError):
    """Raised when an EPUB cannot be read or optimized."""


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
        if "isbn" in scheme or "isbn" in val.lower() or re.fullmatch(r"97[89]\d{10}", re.sub(r"[^0-9]", "", val)):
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

            # 2. Embed high-resolution cover (both EPUB2 & EPUB3 declarations)
            if cover is not None and cover.image_bytes:
                self._embed_cover(opf_root, opf_dir, cover.image_bytes)
                report.cover_updated = True
                report.cover_resolution = f"{cover.width}x{cover.height}"
                report.cover_source = cover.source
                report.kindle_fixes.append("已按 EPUB2+EPUB3 双规范嵌入高清 RGB JPEG 封面")

            # 3. Fix XHTML encoding / XML declarations (prevents Kindle rejection & garbled Chinese)
            xhtml_fixes = self._fix_xhtml_documents(
                opf_root,
                opf_dir,
                deep_mode=(active_mode == "deep"),
            )
            report.kindle_fixes.extend(xhtml_fixes)

            # 4. Inject Chinese fine-typography CSS in deep mode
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

        # 6. Optional Calibre ebook-polish (without shrinking high-res cover images)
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
        if lang_el is None or not (lang_el.text or "").strip() or (lang_el.text or "").strip().lower() in ("und", "unknown"):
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
    ) -> None:
        meta_el = opf_root.find(f"{{{OPF_NS}}}metadata")
        manifest_el = opf_root.find(f"{{{OPF_NS}}}manifest")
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

        for item in manifest_el.findall(f"{{{OPF_NS}}}item"):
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
                cleaned = _strip_conflicting_inline_styles(text)
                if cleaned != text:
                    text = cleaned
                    inline_styles_cleaned += 1
                    modified = True

            if modified:
                doc_path.write_text(text, encoding="utf-8")

        if xml_decl_fixed:
            fixes.append(f"修复 {xml_decl_fixed} 个章节文件的 UTF-8 XML 声明（防 Kindle 乱码/拒收）")
        if inline_styles_cleaned:
            fixes.append(f"清理 {inline_styles_cleaned} 个章节的冲突内联字号/颜色样式")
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

        # Link the stylesheet inside every XHTML document's <head>
        for item in manifest_el.findall(f"{{{OPF_NS}}}item"):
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
