from __future__ import annotations

import unittest

from lightmedia.engine import detect_hdr
from lightmedia.hls import hdr_from_video_range, parse_resolution
from lightmedia.sites import (
    detect_source_type,
    format_selector,
    ytdlp_media_info,
)


class SiteSupportTests(unittest.TestCase):
    def test_detects_hls_and_site_urls(self) -> None:
        self.assertEqual(
            detect_source_type("https://cdn.example.com/master.m3u8?token=1"),
            "hls",
        )
        self.assertEqual(detect_source_type("https://www.bilibili.com/video/BV1"), "ytdlp")
        self.assertEqual(detect_source_type("https://youtu.be/example"), "ytdlp")
        self.assertEqual(detect_source_type("https://example.com/movie.mp4"), "ytdlp")

    def test_format_selector_applies_quality_limit(self) -> None:
        self.assertEqual(format_selector("best"), "bv*+ba/b")
        self.assertIn("height<=1080", format_selector("1080"))
        self.assertIn("height<=720", format_selector("720"))

    def test_ytdlp_metadata_detects_resolution_and_hdr(self) -> None:
        media = ytdlp_media_info(
            {
                "title": "HDR sample",
                "duration": 12,
                "width": 3840,
                "height": 2160,
                "dynamic_range": "HDR",
                "vcodec": "vp9.2",
                "extractor_key": "Youtube",
                "formats": [{}, {}],
            }
        )
        self.assertEqual(media["resolution"], "3840x2160")
        self.assertEqual(media["width"], 3840)
        self.assertEqual(media["height"], 2160)
        self.assertEqual(media["hdr"], "HDR10")
        self.assertEqual(media["site"], "Youtube")

    def test_hls_video_range_and_resolution_helpers(self) -> None:
        self.assertEqual(hdr_from_video_range("PQ"), "HDR10")
        self.assertEqual(hdr_from_video_range("HLG"), "HLG")
        self.assertEqual(hdr_from_video_range("SDR"), "SDR")
        self.assertEqual(
            hdr_from_video_range("PQ", "dvh1.08.06"), "Dolby Vision"
        )
        self.assertEqual(parse_resolution("1920x1080"), (1920, 1080))

    def test_ffprobe_style_hdr_detection(self) -> None:
        self.assertEqual(
            detect_hdr({"color_transfer": "smpte2084"}), "HDR10"
        )
        self.assertEqual(
            detect_hdr({"color_transfer": "arib-std-b67"}), "HLG"
        )
        self.assertEqual(detect_hdr({"codec_tag_string": "dvh1"}), "Dolby Vision")
        self.assertEqual(detect_hdr({"color_transfer": "bt709"}), "SDR")


if __name__ == "__main__":
    unittest.main()

