from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from lightmedia.store import Database, public_task


class DatabaseMigrationTests(unittest.TestCase):
    def test_existing_task_table_gets_media_metadata_columns(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "legacy.db"
            connection = sqlite3.connect(path)
            connection.executescript(
                """
                CREATE TABLE tasks (
                    id TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    filename TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'queued',
                    progress REAL NOT NULL DEFAULT 0,
                    stage TEXT NOT NULL DEFAULT '',
                    downloaded_bytes INTEGER NOT NULL DEFAULT 0,
                    total_segments INTEGER NOT NULL DEFAULT 0,
                    completed_segments INTEGER NOT NULL DEFAULT 0,
                    speed REAL NOT NULL DEFAULT 0,
                    duration REAL NOT NULL DEFAULT 0,
                    resolution TEXT NOT NULL DEFAULT '',
                    format TEXT NOT NULL DEFAULT 'mp4',
                    quality TEXT NOT NULL DEFAULT 'best',
                    output_name TEXT NOT NULL DEFAULT '',
                    output_path TEXT NOT NULL DEFAULT '',
                    thumbnail_path TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    logs TEXT NOT NULL DEFAULT '[]',
                    options TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL DEFAULT ''
                );
                """
            )
            connection.close()
            database = Database(path)
            try:
                columns = {
                    row["name"]
                    for row in database._connection.execute(
                        "PRAGMA table_info(tasks)"
                    ).fetchall()
                }
                self.assertTrue(
                    {"width", "height", "hdr", "source_type", "site"}.issubset(
                        columns
                    )
                )
            finally:
                database.close()

    def test_public_task_exposes_hdr_and_site_fields(self) -> None:
        task = public_task(
            {
                "id": "abc",
                "url": "https://example.com/video",
                "status": "downloading",
                "resolution": "3840x2160",
                "width": 3840,
                "height": 2160,
                "hdr": "HDR10",
                "source_type": "ytdlp",
                "site": "Youtube",
            }
        )
        self.assertEqual(task["resolution"], "3840x2160")
        self.assertEqual(task["hdr"], "HDR10")
        self.assertEqual(task["sourceType"], "ytdlp")
        self.assertEqual(task["site"], "Youtube")


if __name__ == "__main__":
    unittest.main()

