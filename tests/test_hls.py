from __future__ import annotations

import unittest

from lightmedia.hls import (
    HLSMap,
    HLSSegment,
    choose_audio_rendition,
    choose_variant,
    iter_concat_items,
    parse_attributes,
    parse_playlist,
    TrackPlan,
)


MASTER = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-SESSION-DATA:DATA-ID="title",VALUE="Demo, stream"
#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="Chinese",DEFAULT=YES,AUTOSELECT=YES,URI="audio.m3u8"
#EXT-X-STREAM-INF:BANDWIDTH=2400000,RESOLUTION=1280x720,CODECS="avc1.4d401f,mp4a.40.2",AUDIO="audio"
720/index.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=5200000,AVERAGE-BANDWIDTH=4800000,RESOLUTION=1920x1080,VIDEO-RANGE=PQ,CODECS="hvc1.2.4.L153,mp4a.40.2",AUDIO="audio"
1080/index.m3u8
"""


MEDIA = """#EXTM3U
#EXT-X-VERSION:7
#EXT-X-TARGETDURATION:4
#EXT-X-MEDIA-SEQUENCE:42
#EXT-X-PLAYLIST-TYPE:VOD
#EXT-X-MAP:URI="init.mp4",BYTERANGE="700@0"
#EXT-X-KEY:METHOD=AES-128,URI="key.bin",IV=0x0000000000000000000000000000002a
#EXTINF:4.0,
#EXT-X-BYTERANGE:1000@700
media.ts
#EXT-X-DISCONTINUITY
#EXT-X-KEY:METHOD=NONE
#EXTINF:3.5,
part2.ts
#EXT-X-GAP
#EXTINF:2.0,
missing.ts
#EXT-X-ENDLIST
"""


class HLSParserTests(unittest.TestCase):
    def test_attribute_parser_respects_quoted_commas(self) -> None:
        attributes = parse_attributes(
            'BANDWIDTH=1200,CODECS="avc1.4d401f,mp4a.40.2",NAME="A,B"'
        )
        self.assertEqual(attributes["CODECS"], "avc1.4d401f,mp4a.40.2")
        self.assertEqual(attributes["NAME"], "A,B")

    def test_parses_master_variants_and_audio(self) -> None:
        parsed = parse_playlist(MASTER, "https://cdn.example.com/master.m3u8")
        self.assertEqual(parsed.kind, "master")
        self.assertEqual(len(parsed.variants), 2)
        self.assertEqual(parsed.variants[1].resolution, "1920x1080")
        self.assertEqual(parsed.variants[1].video_range, "PQ")
        self.assertEqual(
            parsed.variants[1].uri,
            "https://cdn.example.com/1080/index.m3u8",
        )
        self.assertEqual(parsed.session_data["title"], "Demo, stream")
        audio = choose_audio_rendition(parsed.renditions, "audio")
        self.assertIsNotNone(audio)
        self.assertEqual(audio.uri, "https://cdn.example.com/audio.m3u8")

    def test_choose_variant_prefers_target_or_lower(self) -> None:
        parsed = parse_playlist(MASTER, "https://cdn.example.com/master.m3u8")
        self.assertEqual(choose_variant(parsed.variants, "best").resolution, "1920x1080")
        self.assertEqual(choose_variant(parsed.variants, "1080").resolution, "1920x1080")
        self.assertEqual(choose_variant(parsed.variants, "720").resolution, "1280x720")

    def test_parses_media_tags_ranges_and_gap(self) -> None:
        parsed = parse_playlist(
            MEDIA, "https://cdn.example.com/1080/index.m3u8"
        )
        self.assertEqual(parsed.kind, "media")
        media = parsed.media
        self.assertIsNotNone(media)
        self.assertEqual(media.duration, 9.5)
        self.assertEqual(len(media.segments), 3)
        first = media.segments[0]
        self.assertEqual(first.sequence, 42)
        self.assertEqual(first.byte_range, (700, 1000))
        self.assertEqual(first.key.method, "AES-128")
        self.assertIsNotNone(first.init_map)
        self.assertEqual(first.init_map.byte_range, (0, 700))
        self.assertTrue(media.segments[1].discontinuity)
        self.assertIsNone(media.segments[1].key)
        self.assertTrue(media.segments[2].gap)

    def test_concat_items_insert_changed_maps_only_once(self) -> None:
        first_map = HLSMap("https://cdn/init1.mp4")
        second_map = HLSMap("https://cdn/init2.mp4")
        segments = [
            HLSSegment("https://cdn/1.ts", 2, 0, init_map=first_map),
            HLSSegment("https://cdn/2.ts", 2, 1, init_map=first_map),
            HLSSegment("https://cdn/3.ts", 2, 2, init_map=second_map),
        ]
        from lightmedia.hls import MediaPlaylist

        items = list(
            iter_concat_items(
                TrackPlan(
                    kind="video",
                    playlist=MediaPlaylist(url="https://cdn/index.m3u8", segments=segments),
                )
            )
        )
        maps = [item for item in items if isinstance(item, HLSMap)]
        self.assertEqual(maps, [first_map, second_map])


if __name__ == "__main__":
    unittest.main()

