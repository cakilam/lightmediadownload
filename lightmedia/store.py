from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

from .utils import utc_now


TASK_FIELDS = {
    "url",
    "title",
    "filename",
    "status",
    "progress",
    "stage",
    "downloaded_bytes",
    "total_segments",
    "completed_segments",
    "speed",
    "duration",
    "resolution",
    "width",
    "height",
    "hdr",
    "source_type",
    "site",
    "format",
    "quality",
    "output_name",
    "output_path",
    "thumbnail_path",
    "error",
    "logs",
    "options",
    "created_at",
    "updated_at",
    "completed_at",
}

JSON_FIELDS = {"logs", "options"}
ACTIVE_STATUSES = {
    "queued",
    "analyzing",
    "downloading",
    "merging",
    "cancelling",
}


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            str(path), check_same_thread=False, timeout=30
        )
        self._connection.row_factory = sqlite3.Row
        with self._lock:
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute("PRAGMA synchronous=NORMAL")
            self._connection.execute("PRAGMA busy_timeout=30000")
            self._initialize()

    def _initialize(self) -> None:
        self._connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                filename TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'queued',
                progress REAL NOT NULL DEFAULT 0,
                stage TEXT NOT NULL DEFAULT '等待下载',
                downloaded_bytes INTEGER NOT NULL DEFAULT 0,
                total_segments INTEGER NOT NULL DEFAULT 0,
                completed_segments INTEGER NOT NULL DEFAULT 0,
                speed REAL NOT NULL DEFAULT 0,
                duration REAL NOT NULL DEFAULT 0,
                resolution TEXT NOT NULL DEFAULT '',
                width INTEGER NOT NULL DEFAULT 0,
                height INTEGER NOT NULL DEFAULT 0,
                hdr TEXT NOT NULL DEFAULT '',
                source_type TEXT NOT NULL DEFAULT 'hls',
                site TEXT NOT NULL DEFAULT '',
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
            CREATE INDEX IF NOT EXISTS idx_tasks_created_at
                ON tasks(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_tasks_status
                ON tasks(status);
            """
        )
        existing = {
            row["name"]
            for row in self._connection.execute("PRAGMA table_info(tasks)").fetchall()
        }
        migrations = {
            "width": "ALTER TABLE tasks ADD COLUMN width INTEGER NOT NULL DEFAULT 0",
            "height": "ALTER TABLE tasks ADD COLUMN height INTEGER NOT NULL DEFAULT 0",
            "hdr": "ALTER TABLE tasks ADD COLUMN hdr TEXT NOT NULL DEFAULT ''",
            "source_type": (
                "ALTER TABLE tasks ADD COLUMN source_type TEXT NOT NULL DEFAULT 'hls'"
            ),
            "site": "ALTER TABLE tasks ADD COLUMN site TEXT NOT NULL DEFAULT ''",
        }
        for column, statement in migrations.items():
            if column not in existing:
                self._connection.execute(statement)
        self._connection.commit()

    @staticmethod
    def _decode_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        item = dict(row)
        for key in JSON_FIELDS:
            try:
                item[key] = json.loads(item.get(key) or ("[]" if key == "logs" else "{}"))
            except (TypeError, json.JSONDecodeError):
                item[key] = [] if key == "logs" else {}
        return item

    def create_task(
        self,
        task_id: str,
        url: str,
        filename: str,
        format_name: str,
        quality: str,
        options: dict[str, Any],
        source_type: str = "hls",
    ) -> dict[str, Any]:
        now = utc_now()
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO tasks (
                    id, url, filename, status, progress, stage, format, quality,
                    source_type, options, created_at, updated_at
                ) VALUES (?, ?, ?, 'queued', 0, '等待下载', ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    url,
                    filename,
                    format_name,
                    quality,
                    source_type,
                    json.dumps(options, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            self._connection.commit()
        task = self.get_task(task_id)
        if task is None:
            raise RuntimeError("任务创建失败")
        return task

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        return self._decode_row(row)

    def list_tasks(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._decode_row(row) for row in rows if row is not None]  # type: ignore[misc]

    def update_task(self, task_id: str, **fields: Any) -> None:
        invalid = set(fields) - TASK_FIELDS
        if invalid:
            raise ValueError(f"不允许更新字段: {', '.join(sorted(invalid))}")
        fields["updated_at"] = utc_now()
        assignments: list[str] = []
        values: list[Any] = []
        for key, value in fields.items():
            assignments.append(f"{key} = ?")
            if key in JSON_FIELDS:
                value = json.dumps(value, ensure_ascii=False)
            values.append(value)
        values.append(task_id)
        with self._lock:
            self._connection.execute(
                f"UPDATE tasks SET {', '.join(assignments)} WHERE id = ?", values
            )
            self._connection.commit()

    def append_log(self, task_id: str, message: str, limit: int = 160) -> None:
        with self._lock:
            row = self._connection.execute(
                "SELECT logs FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None:
                return
            try:
                logs = json.loads(row["logs"] or "[]")
            except json.JSONDecodeError:
                logs = []
            logs.append({"time": utc_now(), "message": message[:2000]})
            logs = logs[-limit:]
            self._connection.execute(
                "UPDATE tasks SET logs = ?, updated_at = ? WHERE id = ?",
                (
                    json.dumps(logs, ensure_ascii=False),
                    utc_now(),
                    task_id,
                ),
            )
            self._connection.commit()

    def delete_task(self, task_id: str) -> None:
        with self._lock:
            self._connection.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            self._connection.commit()

    def reset_interrupted(self) -> list[str]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT id FROM tasks
                WHERE status IN (
                    'queued', 'analyzing', 'downloading', 'merging', 'cancelling'
                )
                """
            ).fetchall()
            ids = [row["id"] for row in rows]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                self._connection.execute(
                    f"""
                    UPDATE tasks
                    SET status = 'queued', stage = '服务重启，已恢复队列',
                        speed = 0, updated_at = ?
                    WHERE id IN ({placeholders})
                      AND status != 'queued'
                    """,
                    [utc_now(), *ids],
                )
                self._connection.commit()
        return ids

    def stats(self) -> dict[str, Any]:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed,
                    SUM(CASE WHEN status IN (
                        'queued', 'analyzing', 'downloading', 'merging', 'cancelling'
                    ) THEN 1 ELSE 0 END) AS active,
                    SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                    SUM(CASE WHEN status = 'completed' THEN downloaded_bytes ELSE 0 END)
                        AS completed_bytes
                FROM tasks
                """
            ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "completed": int(row["completed"] or 0),
            "active": int(row["active"] or 0),
            "failed": int(row["failed"] or 0),
            "completedBytes": int(row["completed_bytes"] or 0),
        }

    def get_task_by_output(self, output_name: str) -> dict[str, Any] | None:
        if not output_name:
            return None
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM tasks WHERE output_name = ? ORDER BY updated_at DESC LIMIT 1",
                (output_name,),
            ).fetchone()
        return self._decode_row(row)

    def close(self) -> None:
        with self._lock:
            self._connection.close()


def public_task(task: dict[str, Any]) -> dict[str, Any]:
    output_name = task.get("output_name") or ""
    thumbnail_path = task.get("thumbnail_path") or ""
    result = {
        "id": task["id"],
        "url": task["url"],
        "title": task.get("title") or Path(output_name).stem or "M3U8 video",
        "filename": task.get("filename") or "",
        "status": task["status"],
        "progress": round(float(task.get("progress") or 0), 1),
        "stage": task.get("stage") or "",
        "downloadedBytes": int(task.get("downloaded_bytes") or 0),
        "totalSegments": int(task.get("total_segments") or 0),
        "completedSegments": int(task.get("completed_segments") or 0),
        "speed": int(task.get("speed") or 0),
        "duration": float(task.get("duration") or 0),
        "resolution": task.get("resolution") or "",
        "width": int(task.get("width") or 0),
        "height": int(task.get("height") or 0),
        "hdr": task.get("hdr") or "",
        "sourceType": task.get("source_type") or "",
        "site": task.get("site") or "",
        "format": task.get("format") or "mp4",
        "quality": task.get("quality") or "best",
        "outputName": output_name,
        "downloadUrl": f"/api/files/{output_name}" if output_name else "",
        "thumbnailUrl": f"/api/tasks/{task['id']}/thumbnail?v={output_name}"
        if thumbnail_path
        else "",
        "error": task.get("error") or "",
        "logs": task.get("logs") or [],
        "createdAt": task.get("created_at") or "",
        "updatedAt": task.get("updated_at") or "",
        "completedAt": task.get("completed_at") or "",
    }
    return result


def task_url_host(url: str) -> str:
    from urllib.parse import urlparse

    return urlparse(url).hostname or ""


def merge_task_lists(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [public_task(item) for item in items]

