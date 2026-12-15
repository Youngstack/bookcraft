"""Native Amazon Send to Kindle client built on `stkclient` (HTTP/OAuth/S3, no email)."""

from __future__ import annotations

import os
from pathlib import Path

import stkclient

from bookcraft.config import BookCraftConfig
from bookcraft.epub_optimizer import read_epub_metadata
from bookcraft.models import KindleDevice, SendResult

SUPPORTED_STK_FORMATS = {
    ".epub": "EPUB",
    ".pdf": "PDF",
    ".txt": "TXT",
    ".rtf": "RTF",
    ".doc": "DOC",
    ".docx": "DOCX",
    ".html": "HTML",
    ".htm": "HTML",
    ".png": "PNG",
    ".jpg": "JPG",
    ".jpeg": "JPEG",
    ".gif": "GIF",
    ".bmp": "BMP",
}


class KindleError(RuntimeError):
    """Raised when a native Send to Kindle operation fails."""


class KindleNotLoggedInError(KindleError):
    """Raised when no saved Amazon Send to Kindle OAuth session exists."""


class KindleSender:
    """Manages OAuth login, device discovery, and direct S3 uploads to Amazon Send to Kindle."""

    def __init__(self, config: BookCraftConfig) -> None:
        self.config = config
        self.token_path: Path = config.resolved_kindle_token_path()

    def is_logged_in(self) -> bool:
        return self.token_path.is_file()

    def start_oauth(self) -> tuple[stkclient.OAuth2, str]:
        """Initialize an Amazon OAuth2 PKCE login flow and return (oauth_obj, signin_url)."""
        oauth = stkclient.OAuth2()
        return oauth, oauth.get_signin_url()

    def finish_oauth(self, oauth: stkclient.OAuth2, redirect_url: str) -> list[KindleDevice]:
        """Exchange the redirect URL authorization code for device credentials and persist them."""
        url = redirect_url.strip()
        if not url:
            raise KindleError("重定向 URL 不能为空。")
        try:
            client = oauth.create_client(url)
        except Exception as exc:
            raise KindleError(f"亚马逊 OAuth 授权失败: {exc}") from exc

        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.token_path, "w", encoding="utf-8") as fp:
            client.dump(fp)
        try:
            os.chmod(self.token_path, 0o600)
        except OSError:
            pass

        return self._convert_devices(client.get_owned_devices())

    def _load_client(self) -> stkclient.Client:
        if not self.token_path.is_file():
            raise KindleNotLoggedInError(
                f"尚未登录亚马逊 Send to Kindle（未找到凭证文件 {self.token_path}）。\n"
                "请先运行 `bookcraft kindle login` 完成 OAuth 授权。"
            )
        try:
            with open(self.token_path, "r", encoding="utf-8") as fp:
                return stkclient.Client.load(fp)
        except Exception as exc:
            raise KindleError(
                f"读取凭证文件 {self.token_path} 失败，请重新运行 `bookcraft kindle login`: {exc}"
            ) from exc

    def list_devices(self) -> list[KindleDevice]:
        client = self._load_client()
        return self._convert_devices(client.get_owned_devices())

    def send_book(
        self,
        file_path: Path,
        *,
        target_devices: list[str] | None = None,
        title: str | None = None,
        author: str | None = None,
        force_convert: bool = False,
    ) -> SendResult:
        """Upload a book directly to Amazon Send to Kindle (no email required)."""
        if not file_path.is_file():
            raise KindleError(f"待推送的文件不存在: {file_path}")

        suffix = file_path.suffix.lower()
        fmt = SUPPORTED_STK_FORMATS.get(suffix)
        if not fmt:
            raise KindleError(
                f"不支持的 Send to Kindle 格式 `{suffix}`。支持: {', '.join(sorted(SUPPORTED_STK_FORMATS))}"
            )

        # Auto-extract title & author from EPUB if not explicitly provided
        resolved_title = (title or "").strip()
        resolved_author = (author or "").strip()
        if suffix == ".epub" and (not resolved_title or not resolved_author):
            try:
                epub_meta = read_epub_metadata(file_path)
                if not resolved_title and epub_meta.title:
                    resolved_title = epub_meta.title
                if not resolved_author and epub_meta.author_display:
                    resolved_author = epub_meta.author_display
            except Exception:
                pass

        if not resolved_title:
            resolved_title = file_path.stem
        if not resolved_author:
            resolved_author = "Unknown"

        client = self._load_client()
        serials = list(target_devices or self.config.kindle.default_devices)
        if not serials:
            owned = client.get_owned_devices()
            if not owned:
                raise KindleError("当前亚马逊账号下未找到可用的 Kindle 设备或 Kindle App。")
            serials = [d.device_serial_number for d in owned]

        try:
            sku = client.send_file(
                file_path=file_path,
                target_device_serial_numbers=serials,
                author=resolved_author,
                title=resolved_title,
                format=fmt,
                force_convert=force_convert,
            )
        except Exception as exc:
            raise KindleError(f"Send to Kindle 上传推送失败: {exc}") from exc

        return SendResult(
            file_path=file_path,
            title=resolved_title,
            author=resolved_author,
            format=fmt,
            target_devices=serials,
            sku=sku,
        )

    def logout(self) -> None:
        if self.token_path.is_file():
            try:
                client = self._load_client()
                client.logout()
            except Exception:
                pass
            self.token_path.unlink(missing_ok=True)

    @staticmethod
    def _convert_devices(owned: list[stkclient.OwnedDevice]) -> list[KindleDevice]:
        return [
            KindleDevice(
                name=d.device_name,
                serial_number=d.device_serial_number,
                capabilities=dict(d.device_capabilities),
            )
            for d in owned
        ]
