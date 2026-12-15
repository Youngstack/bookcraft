"""Z-Library integration built on top of the `heartleo/zlib` CLI."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from bookcraft.config import ZlibConfig
from bookcraft.models import BookCandidate


class ZlibError(RuntimeError):
    """Raised when a Z-Library CLI operation fails."""


class ZlibNotInstalledError(ZlibError):
    """Raised when the `zlib` CLI binary cannot be found on PATH."""


class ZlibClient:
    """Thin, structured wrapper around `heartleo/zlib` CLI."""

    def __init__(self, config: ZlibConfig | None = None) -> None:
        self.config = config or ZlibConfig()

    def is_available(self) -> bool:
        return shutil.which(self.config.binary) is not None

    def _require_binary(self) -> str:
        resolved = shutil.which(self.config.binary)
        if not resolved:
            raise ZlibNotInstalledError(
                f"未找到 `{self.config.binary}` 命令。请先安装 heartleo/zlib：\n"
                "  macOS/Linux (Homebrew): brew install heartleo/tap/zlib-cli\n"
                "  Windows (winget):       winget install --id heartleo.zlib --exact\n"
                "  安装后运行 `zlib doctor` 和 `zlib login --domain <mirror>` 登录。"
            )
        return resolved

    def _run(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        timeout: int = 120,
    ) -> subprocess.CompletedProcess[str]:
        binary = self._require_binary()
        cmd = [binary, *args]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd) if cwd else None,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise ZlibError(f"执行 `{' '.join(cmd)}` 超时（>{timeout}s）") from exc

        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise ZlibError(f"执行 `{' '.join(cmd)}` 失败 (exit={proc.returncode}): {err}")
        return proc

    def search(
        self,
        query: str,
        *,
        ext: str | None = None,
        language: str | None = None,
        count: int | None = None,
    ) -> list[BookCandidate]:
        """Search Z-Library by title/author/ISBN and optional format/language."""
        target_ext = ext or self.config.default_format
        target_count = count or self.config.default_count

        args = ["search", query, "--json", "--count", str(target_count)]
        if target_ext and target_ext.lower() != "all":
            args.extend(["--ext", target_ext.lower()])
        if language:
            args.extend(["--lang", language])

        proc = self._run(args, timeout=60)
        return self._parse_search_output(proc.stdout)

    @staticmethod
    def _parse_search_output(raw_json: str) -> list[BookCandidate]:
        text = raw_json.strip()
        if not text:
            return []
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ZlibError(f"无法解析 zlib JSON 输出: {exc}") from exc

        items: list[dict[str, Any]]
        if isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict):
            # Support common wrapper keys like {"books": [...]} or {"results": [...]}
            for key in ("books", "results", "items", "data"):
                val = payload.get(key)
                if isinstance(val, list):
                    items = val
                    break
            else:
                items = []
        else:
            items = []

        candidates: list[BookCandidate] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_authors = item.get("authors") or item.get("author") or []
            if isinstance(raw_authors, str):
                authors = [a.strip() for a in raw_authors.split(",") if a.strip()]
            elif isinstance(raw_authors, list):
                authors = [str(a).strip() for a in raw_authors if str(a).strip()]
            else:
                authors = []

            book_id = str(item.get("id", "")).strip()
            book_hash = str(item.get("hash", "")).strip()
            if not book_id:
                continue

            candidates.append(
                BookCandidate(
                    id=book_id,
                    hash=book_hash,
                    title=str(item.get("title") or item.get("name") or "Untitled").strip(),
                    authors=authors,
                    year=str(item.get("year") or "").strip(),
                    language=str(item.get("language") or "").strip(),
                    extension=str(
                        item.get("extension") or item.get("format") or ""
                    ).strip().lower(),
                    filesize=str(
                        item.get("filesize")
                        or item.get("filesizeString")
                        or item.get("size")
                        or ""
                    ).strip(),
                    publisher=str(item.get("publisher") or "").strip(),
                    cover_url=str(item.get("cover") or item.get("cover_url") or "").strip(),
                )
            )
        return candidates

    def download(self, download_ref: str, download_dir: Path) -> Path:
        """Download a book by `id:hash` into `download_dir` and return the saved file path."""
        download_dir.mkdir(parents=True, exist_ok=True)
        before = {p.resolve() for p in download_dir.iterdir() if p.is_file()}

        proc = self._run(["download", download_ref], cwd=download_dir, timeout=300)

        after = {p.resolve() for p in download_dir.iterdir() if p.is_file()}
        created = sorted(after - before, key=lambda p: p.stat().st_mtime, reverse=True)
        if created:
            return created[0]

        # Fallback: parse a path printed in stdout (e.g. if file already existed and was overwritten)
        for line in reversed(proc.stdout.splitlines()):
            candidate = line.strip().strip('"').strip("'")
            if candidate:
                p = Path(candidate)
                if not p.is_absolute():
                    p = (download_dir / p).resolve()
                if p.is_file():
                    return p

        # Last resort: pick the newest ebook file in download_dir
        ebooks = sorted(
            (p for p in download_dir.iterdir() if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if ebooks:
            return ebooks[0]
        raise ZlibError(
            f"下载命令已执行，但在 {download_dir} 中未找到新文件。输出：\n{proc.stdout}"
        )
