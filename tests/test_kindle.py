"""Tests for native Send to Kindle module via mocked stkclient."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bookcraft.config import BookCraftConfig, KindleConfig
from bookcraft.kindle import KindleNotLoggedInError, KindleSender


def test_send_book_requires_login(tmp_path: Path) -> None:
    cfg = BookCraftConfig(
        data_dir=str(tmp_path),
        kindle=KindleConfig(token_path=str(tmp_path / "missing.json")),
    )
    sample = tmp_path / "demo.epub"
    sample.write_bytes(b"dummy")

    sender = KindleSender(cfg)
    with pytest.raises(KindleNotLoggedInError):
        sender.send_book(sample, title="Demo", author="Author")


def test_send_book_uses_native_stkclient(tmp_path: Path, mocker) -> None:
    token_file = tmp_path / "stk_client.json"
    token_file.write_text('{"version": 1}', encoding="utf-8")
    cfg = BookCraftConfig(
        data_dir=str(tmp_path),
        kindle=KindleConfig(token_path=str(token_file)),
    )
    sample = tmp_path / "demo.epub"
    sample.write_bytes(b"not-a-zip")

    fake_device = MagicMock(
        device_name="My Kindle Paperwhite",
        device_serial_number="G00123456789",
        device_capabilities={"personalDocuments": True},
    )
    fake_client = MagicMock()
    fake_client.get_owned_devices.return_value = [fake_device]
    fake_client.send_file.return_value = "B0TESTSKU123"

    mocker.patch("bookcraft.kindle.stkclient.Client.load", return_value=fake_client)

    sender = KindleSender(cfg)
    res = sender.send_book(sample, title="置身事内", author="兰小欢")

    assert res.sku == "B0TESTSKU123"
    assert res.target_devices == ["G00123456789"]
    assert res.format == "EPUB"
    fake_client.send_file.assert_called_once_with(
        file_path=sample,
        target_device_serial_numbers=["G00123456789"],
        author="兰小欢",
        title="置身事内",
        format="EPUB",
        force_convert=False,
    )
