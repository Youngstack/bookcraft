"""Multi-source book metadata and high-resolution cover fetcher."""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Iterable
from urllib.parse import quote

import httpx
from bs4 import BeautifulSoup
from PIL import Image

from bookcraft.config import MetadataConfig
from bookcraft.models import BookMetadata, CoverCandidate

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def _contains_cjk(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text))


def _clean_isbn(raw: str) -> str:
    return re.sub(r"[^0-9Xx]", "", raw or "").upper()


def isbn13_to_isbn10(isbn: str) -> str:
    """Convert a 978-prefixed ISBN-13 to ISBN-10 (or return valid ISBN-10 as-is)."""
    cleaned = _clean_isbn(isbn)
    if len(cleaned) == 10:
        return cleaned
    if len(cleaned) == 13 and cleaned.startswith("978") and cleaned[:12].isdigit():
        core = cleaned[3:12]
        total = sum(int(ch) * (10 - idx) for idx, ch in enumerate(core))
        rem = (11 - (total % 11)) % 11
        check = "X" if rem == 10 else str(rem)
        return core + check
    return ""


def amazon_cover_urls_from_isbn(isbn: str) -> list[str]:
    """Generate high-resolution Amazon cover image URLs from an ISBN-10/ISBN-13."""
    isbn10 = isbn13_to_isbn10(isbn)
    if not isbn10:
        return []
    return [
        f"https://images-na.ssl-images-amazon.com/images/P/{isbn10}.01.MAIN._SCRM_.jpg",
        f"https://m.media-amazon.com/images/P/{isbn10}.01._SCLZZZZZZZ_.jpg",
    ]


class MetadataFetcher:
    """Fetches book metadata and highest-resolution covers from multiple providers."""

    def __init__(self, config: MetadataConfig | None = None) -> None:
        self.config = config or MetadataConfig()

    def _client(self, extra_headers: dict[str, str] | None = None) -> httpx.Client:
        headers = dict(DEFAULT_HEADERS)
        if extra_headers:
            headers.update(extra_headers)
        return httpx.Client(
            headers=headers,
            timeout=self.config.timeout_seconds,
            follow_redirects=True,
        )

    def fetch_metadata(
        self,
        title: str,
        *,
        author: str = "",
        isbn: str = "",
    ) -> tuple[BookMetadata, list[str]]:
        """Query configured providers, merge best metadata, and return candidate cover URLs."""
        query = f"{title} {author}".strip() if author else title.strip()
        clean_isbn = _clean_isbn(isbn)

        results: list[BookMetadata] = []
        cover_urls: list[tuple[str, str]] = []

        for source in self.config.sources:
            try:
                if source == "douban":
                    meta = self._fetch_douban(query, isbn=clean_isbn)
                elif source == "apple":
                    meta = self._fetch_apple_books(query, is_cjk=_contains_cjk(query))
                elif source == "google":
                    meta = self._fetch_google_books(query, isbn=clean_isbn)
                elif source == "openlibrary":
                    meta = self._fetch_openlibrary(query, isbn=clean_isbn)
                else:
                    meta = None
            except Exception:
                meta = None

            if meta:
                results.append(meta)
                if meta.cover_url:
                    cover_urls.append((source, meta.cover_url))

        merged = self._merge_metadata(results, fallback_title=title, fallback_author=author)
        resolved_isbn = clean_isbn or merged.isbn
        if resolved_isbn:
            for amz_url in amazon_cover_urls_from_isbn(resolved_isbn):
                cover_urls.append(("amazon", amz_url))

        dedup_covers = list(dict.fromkeys(url for _, url in cover_urls))
        return merged, dedup_covers

    @staticmethod
    def _merge_metadata(
        items: list[BookMetadata],
        *,
        fallback_title: str = "",
        fallback_author: str = "",
    ) -> BookMetadata:
        if not items:
            return BookMetadata(
                title=fallback_title,
                authors=[fallback_author] if fallback_author else [],
            )

        merged = BookMetadata(source=items[0].source)
        for item in items:
            if not merged.title and item.title:
                merged.title = item.title
            if not merged.authors and item.authors:
                merged.authors = item.authors
            if not merged.publisher and item.publisher:
                merged.publisher = item.publisher
            if not merged.published_date and item.published_date:
                merged.published_date = item.published_date
            if not merged.language and item.language:
                merged.language = item.language
            if not merged.isbn and item.isbn:
                merged.isbn = item.isbn
            if (not merged.description or len(item.description) > len(merged.description)) and item.description:
                merged.description = item.description
            if not merged.tags and item.tags:
                merged.tags = item.tags
            if not merged.cover_url and item.cover_url:
                merged.cover_url = item.cover_url

        if not merged.title:
            merged.title = fallback_title
        if not merged.authors and fallback_author:
            merged.authors = [fallback_author]
        return merged

    def _fetch_douban(self, query: str, *, isbn: str = "") -> BookMetadata | None:
        search_q = isbn or query
        if not search_q:
            return None

        extra = {}
        if self.config.douban_cookie:
            extra["Cookie"] = self.config.douban_cookie

        with self._client(extra) as client:
            resp = client.get(
                f"https://book.douban.com/j/subject_suggest?q={quote(search_q)}",
                headers={"Referer": "https://book.douban.com/"},
            )
            if resp.status_code != 200:
                return None
            suggestions = resp.json()
            if not isinstance(suggestions, list) or not suggestions:
                return None

            first = suggestions[0]
            subject_url = first.get("url", "")
            title = str(first.get("title") or "").strip()
            author_str = str(first.get("author_name") or "").strip()
            year = str(first.get("year") or "").strip()
            pic = str(first.get("pic") or "").strip()
            # Upgrade Douban thumbnail URL (/view/subject/s/ -> /view/subject/l/)
            high_res_pic = re.sub(r"/view/subject/[sm]/", "/view/subject/l/", pic)

            meta = BookMetadata(
                title=title,
                authors=[a.strip() for a in re.split(r"[/,，、]", author_str) if a.strip()],
                published_date=year,
                language="zh-CN" if _contains_cjk(title) else "",
                cover_url=high_res_pic,
                source="douban",
            )

            if subject_url and subject_url.startswith("https://book.douban.com/subject/"):
                detail_resp = client.get(subject_url, headers={"Referer": "https://book.douban.com/"})
                if detail_resp.status_code == 200:
                    self._enrich_from_douban_html(meta, detail_resp.text)
            return meta

    @staticmethod
    def _enrich_from_douban_html(meta: BookMetadata, html: str) -> None:
        soup = BeautifulSoup(html, "lxml")

        # High-resolution cover from mainpic anchor
        mainpic = soup.select_one("#mainpic a.nbg")
        if mainpic and mainpic.get("href"):
            href = str(mainpic["href"]).strip()
            if href.startswith("http"):
                meta.cover_url = href

        info_div = soup.select_one("#info")
        if info_div:
            info_text = info_div.get_text("\n", strip=True)
            pub_match = re.search(r"出版社:\s*(.+)", info_text)
            if pub_match:
                meta.publisher = pub_match.group(1).strip()
            date_match = re.search(r"出版年:\s*(.+)", info_text)
            if date_match:
                meta.published_date = date_match.group(1).strip()
            isbn_match = re.search(r"ISBN:\s*([0-9Xx-]+)", info_text)
            if isbn_match:
                meta.isbn = _clean_isbn(isbn_match.group(1))

        intro = soup.select_one("#link-report .all.hidden .intro") or soup.select_one(
            "#link-report .intro"
        )
        if intro:
            paragraphs = [p.get_text(strip=True) for p in intro.select("p") if p.get_text(strip=True)]
            if paragraphs:
                meta.description = "\n".join(paragraphs)

        tags = [a.get_text(strip=True) for a in soup.select("#db-tags-section a.tag")]
        if tags:
            meta.tags = tags[:8]

    def _fetch_apple_books(self, query: str, *, is_cjk: bool = False) -> BookMetadata | None:
        if not query:
            return None
        countries = ["cn", "tw", "us"] if is_cjk else ["us", "cn"]
        with self._client() as client:
            for country in countries:
                resp = client.get(
                    "https://itunes.apple.com/search",
                    params={
                        "term": query,
                        "media": "ebook",
                        "entity": "ebook",
                        "country": country,
                        "limit": 3,
                    },
                )
                if resp.status_code != 200:
                    continue
                data = resp.json()
                results = data.get("results") or []
                if not results:
                    continue
                item = results[0]
                artwork = str(item.get("artworkUrl100") or "").strip()
                # Apple Books serves crisp high-res covers when requesting 1400x1400bb
                high_res = re.sub(r"\d+x\d+bb", "1400x1400bb", artwork) if artwork else ""
                desc_html = str(item.get("description") or "")
                desc_text = BeautifulSoup(desc_html, "lxml").get_text("\n", strip=True) if desc_html else ""
                genres = [str(g) for g in (item.get("genres") or []) if g]
                release = str(item.get("releaseDate") or "")[:10]

                return BookMetadata(
                    title=str(item.get("trackName") or "").strip(),
                    authors=[str(item["artistName"]).strip()] if item.get("artistName") else [],
                    published_date=release,
                    language="zh-CN" if country == "cn" else ("zh-TW" if country == "tw" else "en"),
                    description=desc_text,
                    tags=genres[:6],
                    cover_url=high_res,
                    source=f"apple-{country}",
                )
        return None

    def _fetch_google_books(self, query: str, *, isbn: str = "") -> BookMetadata | None:
        q = f"isbn:{isbn}" if isbn else query
        if not q:
            return None
        with self._client() as client:
            resp = client.get(
                "https://www.googleapis.com/books/v1/volumes",
                params={"q": q, "maxResults": 3},
            )
            if resp.status_code != 200:
                return None
            items = resp.json().get("items") or []
            if not items:
                return None
            vol = items[0].get("volumeInfo") or {}
            images = vol.get("imageLinks") or {}
            raw_cover = (
                images.get("extraLarge")
                or images.get("large")
                or images.get("medium")
                or images.get("thumbnail")
                or ""
            )
            if raw_cover:
                raw_cover = raw_cover.replace("http://", "https://").replace("&edge=curl", "")
                raw_cover = re.sub(r"zoom=\d+", "zoom=0", raw_cover)

            found_isbn = ""
            for ident in vol.get("industryIdentifiers") or []:
                if ident.get("type") == "ISBN_13":
                    found_isbn = _clean_isbn(ident.get("identifier", ""))
                    break
                if ident.get("type") == "ISBN_10" and not found_isbn:
                    found_isbn = _clean_isbn(ident.get("identifier", ""))

            return BookMetadata(
                title=str(vol.get("title") or "").strip(),
                authors=[str(a).strip() for a in (vol.get("authors") or []) if a],
                publisher=str(vol.get("publisher") or "").strip(),
                published_date=str(vol.get("publishedDate") or "").strip(),
                language=str(vol.get("language") or "").strip(),
                isbn=found_isbn,
                description=str(vol.get("description") or "").strip(),
                tags=[str(c).strip() for c in (vol.get("categories") or []) if c],
                cover_url=raw_cover,
                source="google",
            )

    def _fetch_openlibrary(self, query: str, *, isbn: str = "") -> BookMetadata | None:
        if not query and not isbn:
            return None
        params = {"isbn": isbn, "limit": 3} if isbn else {"q": query, "limit": 3}
        with self._client() as client:
            resp = client.get("https://openlibrary.org/search.json", params=params)
            if resp.status_code != 200:
                return None
            docs = resp.json().get("docs") or []
            if not docs:
                return None
            doc = docs[0]
            cover_id = doc.get("cover_i")
            cover_url = f"https://covers.openlibrary.org/b/id/{cover_id}-L.jpg" if cover_id else ""
            publishers = doc.get("publisher") or []
            isbns = doc.get("isbn") or []
            return BookMetadata(
                title=str(doc.get("title") or "").strip(),
                authors=[str(a).strip() for a in (doc.get("author_name") or [])[:3]],
                publisher=str(publishers[0]).strip() if publishers else "",
                published_date=str(doc.get("first_publish_year") or ""),
                isbn=_clean_isbn(str(isbns[0])) if isbns else "",
                cover_url=cover_url,
                source="openlibrary",
            )

    def fetch_best_cover(
        self,
        cover_urls: Iterable[str],
        *,
        local_cover_path: Path | None = None,
    ) -> CoverCandidate | None:
        """Download candidate covers, inspect true pixel dimensions, and pick the highest resolution."""
        if local_cover_path is not None and local_cover_path.is_file():
            raw = local_cover_path.read_bytes()
            normalized, w, h = normalize_cover_to_jpeg(raw)
            return CoverCandidate(
                source="local",
                url=str(local_cover_path),
                width=w,
                height=h,
                image_bytes=normalized,
            )

        candidates: list[CoverCandidate] = []
        with self._client() as client:
            for url in cover_urls:
                if not url or not url.startswith("http"):
                    continue
                try:
                    headers = {}
                    if "doubanio.com" in url or "douban.com" in url:
                        headers["Referer"] = "https://book.douban.com/"
                    resp = client.get(url, headers=headers)
                    if resp.status_code != 200 or len(resp.content) < 2048:
                        continue
                    normalized, w, h = normalize_cover_to_jpeg(resp.content)
                    # Reject degenerate 1x1 tracking pixels or extreme aspect ratios
                    if w < 100 or h < 100:
                        continue
                    candidates.append(
                        CoverCandidate(
                            source=_infer_source_from_url(url),
                            url=url,
                            width=w,
                            height=h,
                            image_bytes=normalized,
                        )
                    )
                except Exception:
                    continue

        if not candidates:
            return None

        # Prefer covers meeting min_cover_width, then sort by total pixel area descending
        high_res = [c for c in candidates if c.width >= self.config.min_cover_width]
        pool = high_res if high_res else candidates
        pool.sort(key=lambda c: c.resolution, reverse=True)
        return pool[0]


def normalize_cover_to_jpeg(raw_bytes: bytes, *, quality: int = 92) -> tuple[bytes, int, int]:
    """Convert any valid cover image (PNG/WebP/CMYK/RGBA) into a crisp RGB JPEG for Kindle."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        if img.mode in ("RGBA", "LA", "P"):
            bg = Image.new("RGB", img.size, (255, 255, 255))
            converted = img.convert("RGBA")
            bg.paste(converted, mask=converted.split()[-1])
            rgb = bg
        elif img.mode != "RGB":
            rgb = img.convert("RGB")
        else:
            rgb = img.copy()

        w, h = rgb.size
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=quality, optimize=True)
        return buf.getvalue(), w, h


def _infer_source_from_url(url: str) -> str:
    lower = url.lower()
    if "douban" in lower:
        return "douban"
    if "mzstatic.com" in lower or "apple.com" in lower:
        return "apple"
    if "amazon.com" in lower or "media-amazon.com" in lower:
        return "amazon"
    if "google" in lower:
        return "google"
    if "openlibrary" in lower:
        return "openlibrary"
    return "web"
