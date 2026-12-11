from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from lightmedia.utils import (
    ensure_extension,
    normalize_headers,
    safe_filename,
    title_from_url,
    unique_path,
)


class UtilsTests(unittest.TestCase):
    def test_safe_filename_removes_path_and_invalid_characters(self) -> None:
        self.assertEqual(safe_filename('demo<>:"/\\|?*.mp4'), "demo.mp4")
        self.assertEqual(safe_filename(".."), "video")

    def test_ensure_extension_replaces_unknown_suffix(self) -> None:
        self.assertEqual(ensure_extension("demo", "mp4"), "demo.mp4")
        self.assertEqual(ensure_extension("demo.mkv", "mp4"), "demo.mkv")

    def test_title_from_playlist_url_falls_back_to_host(self) -> None:
        self.assertEqual(
            title_from_url("https://media.example.com/path/index.m3u8"),
            "media.example.com",
        )

    def test_unique_path_adds_counter(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            (directory / "demo.mp4").write_bytes(b"x")
            self.assertEqual(unique_path(directory, "demo.mp4").name, "demo (2).mp4")

    def test_header_validation_rejects_control_characters(self) -> None:
        with self.assertRaises(ValueError):
            normalize_headers({"Referer": "https://example.com\r\nX-Test: 1"})


if __name__ == "__main__":
    unittest.main()

