from __future__ import annotations

import functools
import http.server
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path

from lightmedia.config import load_settings
from lightmedia.engine import HLSRunner, RunnerHooks
from lightmedia.store import Database


def _binary(name: str) -> str:
    direct = os.getenv(f"LMD_TEST_{name.upper()}")
    if direct and Path(direct).is_file():
        return direct
    return shutil.which(name) or ""


@unittest.skipUnless(
    _binary("ffmpeg") and _binary("ffprobe"),
    "ffmpeg and ffprobe are required for the merge integration test",
)
class MergeIntegrationTests(unittest.TestCase):
    def test_vod_hls_downloads_and_merges_to_playable_mp4(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            fixture = root / "fixture"
            fixture.mkdir()
            ffmpeg = _binary("ffmpeg")
            ffprobe = _binary("ffprobe")
            command = [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=640x360:rate=25",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=44100",
                "-t",
                "6",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-g",
                "25",
                "-c:a",
                "aac",
                "-b:a",
                "96k",
                "-f",
                "hls",
                "-hls_time",
                "2",
                "-hls_playlist_type",
                "vod",
                "-hls_segment_filename",
                str(fixture / "segment%03d.ts"),
                str(fixture / "index.m3u8"),
            ]
            subprocess.run(command, check=True, capture_output=True, timeout=120)

            handler = functools.partial(
                http.server.SimpleHTTPRequestHandler, directory=str(fixture)
            )
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            port = server.server_address[1]
            try:
                settings = replace(
                    load_settings(),
                    data_dir=root / "data",
                    download_dir=root / "data" / "downloads",
                    work_dir=root / "data" / "work",
                    thumbnail_dir=root / "data" / "thumbnails",
                    database_path=root / "data" / "test.db",
                    ffmpeg_bin=ffmpeg,
                    ffprobe_bin=ffprobe,
                    keep_segments=False,
                )
                for directory in (
                    settings.download_dir,
                    settings.work_dir,
                    settings.thumbnail_dir,
                ):
                    directory.mkdir(parents=True, exist_ok=True)
                database = Database(settings.database_path)
                task = database.create_task(
                    "integration1",
                    f"http://127.0.0.1:{port}/index.m3u8",
                    "integration",
                    "mp4",
                    "best",
                    {"headers": {}, "proxy": "", "concurrency": 4},
                )
                cancel_event = threading.Event()

                def update(**fields):
                    database.update_task(task["id"], **fields)

                def log(message):
                    database.append_log(task["id"], message)

                runner = HLSRunner(
                    settings,
                    database,
                    task,
                    cancel_event,
                    RunnerHooks(
                        update=update,
                        log=log,
                        register_process=lambda process: None,
                    ),
                )
                runner.run()
                result = database.get_task(task["id"])
                self.assertIsNotNone(result)
                self.assertEqual(result["status"], "completed", result.get("error"))
                output = settings.download_dir / result["output_name"]
                self.assertTrue(output.is_file())
                self.assertGreater(output.stat().st_size, 10_000)
                probe = subprocess.run(
                    [
                        ffprobe,
                        "-v",
                        "error",
                        "-show_entries",
                        "stream=codec_type",
                        "-of",
                        "csv=p=0",
                        str(output),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertIn("video", probe.stdout)
                self.assertIn("audio", probe.stdout)
                database.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()

