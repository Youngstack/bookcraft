"""Tests for Z-Library CLI wrapper JSON parsing."""

from __future__ import annotations

import json

from bookcraft.zlib_client import ZlibClient


def test_parse_search_output_list_and_dict() -> None:
    raw_list = json.dumps(
        [
            {
                "id": 12345,
                "hash": "abc999",
                "title": "置身事内",
                "authors": ["兰小欢"],
                "year": "2021",
                "extension": "EPUB",
                "filesize": "2.4 MB",
            }
        ]
    )
    books = ZlibClient._parse_search_output(raw_list)
    assert len(books) == 1
    assert books[0].download_ref == "12345:abc999"
    assert books[0].extension == "epub"
    assert books[0].author_display == "兰小欢"

    raw_dict = json.dumps(
        {
            "books": [
                {
                    "id": "999",
                    "hash": "ff00",
                    "name": "Dune",
                    "author": "Frank Herbert",
                    "format": "epub",
                }
            ]
        }
    )
    books2 = ZlibClient._parse_search_output(raw_dict)
    assert len(books2) == 1
    assert books2[0].title == "Dune"
    assert books2[0].authors == ["Frank Herbert"]
