from __future__ import annotations

import shutil
import subprocess
import threading
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import Settings
from .engine import HLSRunner, RunnerHooks, inspect_url as inspect_hls_url
from .sites import (
    YTDLPRunner,
    detect_source_type,
    inspect_site_url,
)
from .store import ACTIVE_STATUSES, Database, public_task
from .utils import (
    ensure_extension,
    is_relative_to,
    normalize_headers,
    safe_filename,
    utc_now,
    validate_http_url,
)


class TaskConflict(RuntimeError):
    pass


class TaskManager:
    def __init__(self, settings: Settings, database: Database) -> None:
        self.settings = settings
        self.database = database
        self.executor = ThreadPoolExecutor(
            max_workers=settings.max_active_tasks,
            thread_name_prefix="lmd-task",
        )
        self._lock = threading.RLock()
        self._cancel_events: dict[str, threading.Event] = {}
        self._processes: dict[str, subprocess.Popen] = {}
        self._futures: dict[str, Future[None]] = {}
        self._engine_info: dict[str, Any] | None = None

    def start(self) -> None:
        for task_id in self.database.reset_interrupted():
            self._enqueue(task_id)

    def shutdown(self) -> None:
        with self._lock:
            for event in self._cancel_events.values():
                event.set()
            for process in self._processes.values():
                try:
                    process.terminate()
                except OSError:
                    pass
        self.executor.shutdown(wait=True, cancel_futures=True)

    def create_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = validate_http_url(str(payload.get("url") or ""))
        quality = str(payload.get("quality") or "best").lower()
        if quality not in {"best", "2160", "1080", "720", "480", "360"}:
            quality = "best"
        format_name = str(payload.get("format") or "mp4").lower()
        if format_name not in {"mp4", "mkv"}:
            format_name = "mp4"

        raw_filename = str(payload.get("filename") or "").strip()
        filename = safe_filename(raw_filename) if raw_filename else ""
        if filename:
            filename = ensure_extension(filename, format_name)

        headers = normalize_headers(payload.get("headers") or {})
        proxy = str(payload.get("proxy") or "").strip()
        if proxy and urlparse(proxy).scheme not in {"http", "https"}:
            raise ValueError("代理地址仅支持 http 或 https")

        try:
            concurrency = int(payload.get("concurrency") or 8)
        except (TypeError, ValueError):
            concurrency = self.settings.default_concurrency
        concurrency = max(
            1, min(self.settings.max_segment_concurrency, concurrency)
        )
        options = {
            "headers": headers,
            "proxy": proxy,
            "concurrency": concurrency,
        }
        source_type = detect_source_type(url)
        task_id = uuid.uuid4().hex[:12]
        task = self.database.create_task(
            task_id=task_id,
            url=url,
            filename=filename,
            format_name=format_name,
            quality=quality,
            options=options,
            source_type=source_type,
        )
        self._enqueue(task_id)
        return public_task(task)

    def _enqueue(self, task_id: str) -> None:
        with self._lock:
            event = threading.Event()
            self._cancel_events[task_id] = event
            future = self.executor.submit(self._run_task, task_id, event)
            self._futures[task_id] = future

    def _run_task(self, task_id: str, cancel_event: threading.Event) -> None:
        task = self.database.get_task(task_id)
        if task is None:
            self._forget(task_id)
            return
        if cancel_event.is_set():
            self.database.update_task(
                task_id,
                status="cancelled",
                stage="已取消",
                speed=0,
            )
            self._forget(task_id)
            return

        self.database.update_task(
            task_id,
            status="analyzing",
            stage="解析播放列表" if task.get("source_type") == "hls" else "解析网络视频",
            progress=1,
            speed=0,
            error="",
        )

        def update(**fields: Any) -> None:
            allowed = {
                "title",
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
                "output_name",
                "output_path",
                "thumbnail_path",
                "completed_at",
                "error",
            }
            filtered = {key: value for key, value in fields.items() if key in allowed}
            if filtered:
                self.database.update_task(task_id, **filtered)

        def log(message: str) -> None:
            self.database.append_log(task_id, message)

        def register_process(process: subprocess.Popen | None) -> None:
            with self._lock:
                if process is None:
                    self._processes.pop(task_id, None)
                else:
                    self._processes[task_id] = process

        hooks = RunnerHooks(
            update=update, log=log, register_process=register_process
        )
        if task.get("source_type") == "ytdlp":
            runner = YTDLPRunner(
                self.settings, self.database, task, cancel_event, hooks
            )
        else:
            runner = HLSRunner(
                self.settings, self.database, task, cancel_event, hooks
            )
        try:
            runner.run()
        finally:
            self._forget(task_id)

    def _forget(self, task_id: str) -> None:
        with self._lock:
            self._cancel_events.pop(task_id, None)
            self._processes.pop(task_id, None)
            self._futures.pop(task_id, None)

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        task = self._require_task(task_id)
        if task["status"] not in ACTIVE_STATUSES:
            raise TaskConflict("当前任务不在运行中")
        with self._lock:
            event = self._cancel_events.setdefault(task_id, threading.Event())
            event.set()
            future = self._futures.get(task_id)
        self.database.update_task(
            task_id, status="cancelling", stage="正在停止", speed=0
        )
        self.database.append_log(task_id, "收到停止请求")
        if future and future.cancel():
            self.database.update_task(
                task_id, status="cancelled", stage="已取消", speed=0
            )
            self._forget(task_id)
        return public_task(self._require_task(task_id))

    def retry_task(self, task_id: str) -> dict[str, Any]:
        task = self._require_task(task_id)
        if task["status"] not in {"failed", "cancelled"}:
            raise TaskConflict("只有失败或已取消的任务可以重试")
        self.database.update_task(
            task_id,
            status="queued",
            stage="等待重试",
            progress=0,
            speed=0,
            error="",
            completed_at="",
        )
        self.database.append_log(task_id, "任务已加入重试队列")
        self._enqueue(task_id)
        return public_task(self._require_task(task_id))

    def delete_task(self, task_id: str, delete_file: bool = False) -> None:
        task = self._require_task(task_id)
        if task["status"] in ACTIVE_STATUSES:
            raise TaskConflict("请先停止运行中的任务")
        output_path = Path(task.get("output_path") or "")
        thumbnail_path = Path(task.get("thumbnail_path") or "")
        if delete_file and output_path and is_relative_to(
            output_path, self.settings.download_dir
        ):
            output_path.unlink(missing_ok=True)
        if thumbnail_path and is_relative_to(
            thumbnail_path, self.settings.thumbnail_dir
        ):
            thumbnail_path.unlink(missing_ok=True)
        workdir = self.settings.work_dir / task_id
        if workdir.exists() and is_relative_to(workdir, self.settings.work_dir):
            shutil.rmtree(workdir, ignore_errors=True)
        self.database.delete_task(task_id)

    def inspect(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = validate_http_url(str(payload.get("url") or ""))
        headers = normalize_headers(payload.get("headers") or {})
        proxy = str(payload.get("proxy") or "").strip()
        quality = str(payload.get("quality") or "best").lower()
        if detect_source_type(url) == "hls":
            return inspect_hls_url(
                self.settings, url, headers=headers, proxy=proxy, quality=quality
            )
        return inspect_site_url(
            self.settings, url, headers=headers, proxy=proxy, quality=quality
        )

    def get_task(self, task_id: str) -> dict[str, Any]:
        return public_task(self._require_task(task_id))

    def list_tasks(self, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(500, limit))
        return [
            public_task(task) for task in self.database.list_tasks(limit=limit)
        ]

    def _require_task(self, task_id: str) -> dict[str, Any]:
        task = self.database.get_task(task_id)
        if task is None:
            raise KeyError("任务不存在")
        return task

    def list_files(self) -> list[dict[str, Any]]:
        extensions = {".mp4", ".mkv", ".ts", ".webm", ".mov"}
        files: list[dict[str, Any]] = []
        if not self.settings.download_dir.exists():
            return files
        for path in self.settings.download_dir.iterdir():
            if (
                not path.is_file()
                or path.name.startswith(".")
                or path.suffix.lower() not in extensions
            ):
                continue
            stat = path.stat()
            task = self.database.get_task_by_output(path.name)
            files.append(
                {
                    "name": path.name,
                    "size": stat.st_size,
                    "modifiedAt": utc_now()
                    if not stat.st_mtime
                    else datetime.fromtimestamp(
                        stat.st_mtime, timezone.utc
                    ).isoformat(timespec="seconds"),
                    "downloadUrl": f"/api/files/{path.name}",
                    "streamUrl": f"/api/files/{path.name}?inline=1",
                    "thumbnailUrl": f"/api/tasks/{task['id']}/thumbnail"
                    if task and task.get("thumbnail_path")
                    else "",
                    "duration": float(task.get("duration") or 0) if task else 0,
                    "resolution": task.get("resolution") or "" if task else "",
                    "format": path.suffix.lower().lstrip("."),
                }
            )
        files.sort(key=lambda item: item["modifiedAt"], reverse=True)
        return files

    def resolve_download_file(self, name: str) -> Path:
        candidate = (self.settings.download_dir / name).resolve()
        if (
            not candidate.is_file()
            or candidate.parent != self.settings.download_dir
            or Path(name).name != name
        ):
            raise FileNotFoundError(name)
        return candidate

    def delete_file(self, name: str) -> None:
        path = self.resolve_download_file(name)
        task = self.database.get_task_by_output(path.name)
        if task and task["status"] in ACTIVE_STATUSES:
            raise TaskConflict("文件仍被运行中的任务使用")
        path.unlink(missing_ok=True)
        if task:
            thumbnail = Path(task.get("thumbnail_path") or "")
            if thumbnail and is_relative_to(
                thumbnail, self.settings.thumbnail_dir
            ):
                thumbnail.unlink(missing_ok=True)
            self.database.delete_task(task["id"])

    def thumbnail_for_task(self, task_id: str) -> Path:
        task = self._require_task(task_id)
        path = Path(task.get("thumbnail_path") or "")
        if (
            not path.is_file()
            or not is_relative_to(path, self.settings.thumbnail_dir)
        ):
            raise FileNotFoundError(task_id)
        return path

    def storage_info(self) -> dict[str, Any]:
        usage = shutil.disk_usage(str(self.settings.data_dir))
        return {
            "total": usage.total,
            "used": usage.used,
            "free": usage.free,
            "downloadsBytes": sum(
                path.stat().st_size
                for path in self.settings.download_dir.glob("*")
                if path.is_file()
            ),
        }

    def engine_info(self, refresh: bool = False) -> dict[str, Any]:
        if self._engine_info is not None and not refresh:
            return self._engine_info

        def version(binary: str, args: list[str]) -> tuple[bool, str]:
            try:
                result = subprocess.run(
                    [binary, *args],
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
            except (OSError, subprocess.TimeoutExpired):
                return False, ""
            text = (result.stdout or result.stderr or "").strip()
            first_line = text.splitlines()[0] if text else ""
            return result.returncode == 0, first_line[:180]

        ffmpeg_ok, ffmpeg_version = version(
            self.settings.ffmpeg_bin, ["-version"]
        )
        ffprobe_ok, ffprobe_version = version(
            self.settings.ffprobe_bin, ["-version"]
        )
        openssl_ok, openssl_version = version(
            self.settings.openssl_bin, ["version"]
        )
        deno_ok, deno_version = version("deno", ["--version"])
        try:
            import yt_dlp

            ytdlp_ok = True
            ytdlp_version = f"yt-dlp {yt_dlp.version.__version__}"
        except ImportError:
            ytdlp_ok = False
            ytdlp_version = ""
        self._engine_info = {
            "ffmpegAvailable": ffmpeg_ok,
            "ffmpegVersion": ffmpeg_version,
            "ffprobeAvailable": ffprobe_ok,
            "ffprobeVersion": ffprobe_version,
            "opensslAvailable": openssl_ok,
            "opensslVersion": openssl_version,
            "ytdlpAvailable": ytdlp_ok,
            "ytdlpVersion": ytdlp_version,
            "denoAvailable": deno_ok,
            "denoVersion": deno_version,
            "maxActiveTasks": self.settings.max_active_tasks,
            "maxSegmentConcurrency": self.settings.max_segment_concurrency,
        }
        return self._engine_info

    def bootstrap(self) -> dict[str, Any]:
        return {
            "app": {
                "name": self.settings.app_name,
                "version": self.settings.version,
            },
            "tasks": self.list_tasks(),
            "files": self.list_files(),
            "stats": self.database.stats(),
            "storage": self.storage_info(),
            "paths": {
                "dataDir": str(self.settings.data_dir),
                "downloadDir": str(self.settings.download_dir),
            },
            "engine": self.engine_info(),
            "defaults": {
                "quality": "best",
                "format": "mp4",
                "concurrency": self.settings.default_concurrency,
            },
            "authEnabled": bool(self.settings.access_token),
        }

