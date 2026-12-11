from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

try:
    import yt_dlp
    from yt_dlp.utils import DownloadCancelled, DownloadError
except ImportError:  # pragma: no cover - Docker always installs yt-dlp
    yt_dlp = None
    DownloadCancelled = RuntimeError
    DownloadError = RuntimeError

from .config import Settings
from .engine import (
    MergeError,
    RunnerHooks,
    _probe_media,
    _startupinfo,
    _tail_error,
    detect_hdr,
)
from .hls import CancelledError
from .utils import (
    clear_directory,
    ensure_extension,
    safe_filename,
    title_from_url,
    unique_path,
    utc_now,
)


class YTDLPError(RuntimeError):
    pass


class YTDLPUnavailableError(YTDLPError):
    pass


def detect_source_type(url: str) -> str:
    path = urlparse(url).path.lower()
    if path.endswith((".m3u8", ".m3u")):
        return "hls"
    return "ytdlp"


def format_selector(quality: str) -> str:
    normalized = (quality or "best").lower()
    match = re.search(r"\d+", normalized)
    if not match:
        return "bv*+ba/b"
    height = int(match.group(0))
    return (
        f"bv*[height<={height}]+ba/b[height<={height}]/"
        f"bv*+ba/b"
    )


def _ydl_options(
    settings: Settings,
    headers: dict[str, str],
    proxy: str,
    quality: str,
    output_format: str,
    concurrency: int,
    workdir: Path | None = None,
    progress_hook: Any = None,
    postprocessor_hook: Any = None,
) -> dict[str, Any]:
    options: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "format": format_selector(quality),
        "merge_output_format": output_format,
        "http_headers": headers,
        "socket_timeout": settings.request_timeout,
        "retries": 3,
        "fragment_retries": 5,
        "extractor_retries": 3,
        "concurrent_fragment_downloads": concurrency,
        "nocheckcertificate": settings.insecure_tls,
        "windowsfilenames": True,
        "js_runtimes": {"deno": {}},
    }
    if proxy:
        options["proxy"] = proxy
    if workdir is not None:
        options.update(
            {
                "paths": {"home": str(workdir), "temp": str(workdir)},
                "outtmpl": {"default": "download.%(ext)s"},
                "continuedl": True,
                "overwrites": False,
            }
        )
    if progress_hook:
        options["progress_hooks"] = [progress_hook]
    if postprocessor_hook:
        options["postprocessor_hooks"] = [postprocessor_hook]
    ffmpeg_path = Path(settings.ffmpeg_bin)
    if ffmpeg_path.parent != Path("."):
        options["ffmpeg_location"] = str(ffmpeg_path.parent)
    return options


def _ensure_available() -> None:
    if yt_dlp is None:
        raise YTDLPUnavailableError(
            "容器内未安装 yt-dlp，请重新构建 Docker 镜像"
        )


def _clean_error(exc: BaseException) -> str:
    message = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).strip()
    lower = message.lower()
    if "ffmpeg is not installed" in lower:
        return "网络视频需要 ffmpeg 合并音视频，请重新构建 Docker 镜像"
    if "no video formats found" in lower:
        return "没有找到可下载格式，可能需要填写 Cookie 或账号没有对应清晰度权限"
    if "sign in to confirm" in lower or "login" in lower:
        return "站点要求登录验证，请在请求参数中填写 Cookie"
    if "private video" in lower:
        return "该视频为私有视频，需要有效 Cookie 才能访问"
    return message or "网络视频处理失败"


def _extract_info(
    settings: Settings,
    url: str,
    headers: dict[str, str],
    proxy: str,
    quality: str,
) -> dict[str, Any]:
    _ensure_available()
    options = _ydl_options(
        settings,
        headers=headers,
        proxy=proxy,
        quality=quality,
        output_format="mp4",
        concurrency=1,
    )
    options["skip_download"] = True
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
    except DownloadError as exc:
        raise YTDLPError(_clean_error(exc)) from exc
    except Exception as exc:
        raise YTDLPError(f"网络视频解析失败: {exc}") from exc
    if not isinstance(info, dict):
        raise YTDLPError("解析器没有返回有效视频信息")
    entries = info.get("entries")
    if info.get("_type") == "playlist" and entries:
        info = next((entry for entry in entries if entry), None)
    if not isinstance(info, dict):
        raise YTDLPError("播放列表中没有可用视频")
    return info


def _selected_video_format(info: dict[str, Any]) -> dict[str, Any]:
    requested = info.get("requested_formats") or []
    video_formats = [
        item
        for item in requested
        if isinstance(item, dict) and item.get("vcodec") not in {None, "none"}
    ]
    if not video_formats and info.get("vcodec") not in {None, "none"}:
        video_formats = [info]
    if not video_formats:
        return {}
    return max(
        video_formats,
        key=lambda item: (
            int(item.get("height") or 0),
            int(item.get("tbr") or 0),
        ),
    )


def ytdlp_media_info(info: dict[str, Any]) -> dict[str, Any]:
    video = _selected_video_format(info)
    width = int(video.get("width") or info.get("width") or 0)
    height = int(video.get("height") or info.get("height") or 0)
    resolution = f"{width}x{height}" if width and height else ""

    dynamic_text = " ".join(
        str(value or "")
        for value in (
            video.get("dynamic_range"),
            info.get("dynamic_range"),
            video.get("format_note"),
            info.get("format_note"),
            video.get("format_id"),
            info.get("format_id"),
            video.get("vcodec"),
            info.get("vcodec"),
        )
    ).lower()
    if any(marker in dynamic_text for marker in ("dolby", "dvh", "dvhe", "dva")):
        hdr = "Dolby Vision"
    elif "hlg" in dynamic_text:
        hdr = "HLG"
    elif "hdr" in dynamic_text:
        hdr = "HDR10"
    elif "sdr" in dynamic_text:
        hdr = "SDR"
    else:
        hdr = detect_hdr(video) if video else ""

    try:
        duration = float(info.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    formats = info.get("formats") or []
    return {
        "title": str(info.get("title") or ""),
        "duration": duration,
        "resolution": resolution,
        "width": width,
        "height": height,
        "hdr": hdr,
        "site": str(info.get("extractor_key") or info.get("extractor") or ""),
        "isLive": bool(info.get("is_live")),
        "variantCount": len(formats) if isinstance(formats, list) else 0,
    }


def inspect_site_url(
    settings: Settings,
    url: str,
    headers: dict[str, str],
    proxy: str,
    quality: str,
) -> dict[str, Any]:
    info = _extract_info(settings, url, headers, proxy, quality)
    media = ytdlp_media_info(info)
    return {
        **media,
        "segmentCount": 0,
        "variants": [],
        "sourceType": "ytdlp",
        "inspectedAt": utc_now(),
    }


class YTDLPRunner:
    def __init__(
        self,
        settings: Settings,
        database,
        task: dict,
        cancel_event: threading.Event,
        hooks: RunnerHooks,
    ) -> None:
        self.settings = settings
        self.database = database
        self.task = task
        self.cancel_event = cancel_event
        self.hooks = hooks
        self.task_id = task["id"]
        self.options = task.get("options") or {}
        self.workdir = settings.work_dir / self.task_id

    def run(self) -> None:
        try:
            self._run_pipeline()
        except (DownloadCancelled, CancelledError):
            self.hooks.update(
                status="cancelled",
                stage="已取消",
                speed=0,
                progress=min(99.0, float(self.task.get("progress") or 0)),
            )
            self.hooks.log("任务已取消")
        except (YTDLPError, MergeError) as exc:
            self._fail(str(exc))
        except Exception as exc:
            self._fail(f"{type(exc).__name__}: {exc}")

    def _check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise CancelledError("任务已取消")

    def _fail(self, message: str) -> None:
        self.hooks.update(
            status="failed",
            stage="下载失败",
            speed=0,
            error=message[:3000],
        )
        self.hooks.log(f"失败: {message[:1200]}")

    def _progress_hook(self, data: dict[str, Any]) -> None:
        if self.cancel_event.is_set():
            raise DownloadCancelled("任务已取消")
        status = data.get("status")
        if status == "downloading":
            total = int(
                data.get("total_bytes")
                or data.get("total_bytes_estimate")
                or 0
            )
            downloaded = int(data.get("downloaded_bytes") or 0)
            percent = downloaded / total if total else 0
            self.hooks.update(
                status="downloading",
                stage="下载网络视频",
                progress=round(min(92.0, 5.0 + percent * 87.0), 1),
                downloaded_bytes=downloaded,
                speed=int(data.get("speed") or 0),
            )
            info = data.get("info_dict") or {}
            media = ytdlp_media_info(info)
            if media["resolution"] or media["hdr"]:
                self.hooks.update(
                    resolution=media["resolution"],
                    width=media["width"],
                    height=media["height"],
                    hdr=media["hdr"],
                    site=media["site"],
                )
        elif status == "finished":
            self.hooks.update(
                stage="准备后处理",
                progress=93,
                speed=0,
            )

    def _postprocessor_hook(self, data: dict[str, Any]) -> None:
        if self.cancel_event.is_set():
            raise DownloadCancelled("任务已取消")
        if data.get("status") == "started":
            self.hooks.update(
                status="merging",
                stage="合并音视频",
                progress=95,
                speed=0,
            )

    def _run_pipeline(self) -> None:
        _ensure_available()
        self.workdir.mkdir(parents=True, exist_ok=True)
        headers = dict(self.options.get("headers") or {})
        headers.setdefault("User-Agent", self.settings.default_user_agent)
        proxy = str(self.options.get("proxy") or "")
        concurrency = max(
            1,
            min(
                self.settings.max_segment_concurrency,
                int(self.options.get("concurrency") or 8),
            ),
        )
        quality = str(self.task.get("quality") or "best")
        output_format = str(self.task.get("format") or "mp4").lower()
        if output_format not in {"mp4", "mkv"}:
            output_format = "mp4"

        self.hooks.update(
            status="analyzing",
            stage="解析网络视频",
            progress=2,
            speed=0,
            error="",
        )
        self.hooks.log("正在解析网络视频信息")
        info = _extract_info(
            self.settings,
            self.task["url"],
            headers=headers,
            proxy=proxy,
            quality=quality,
        )
        media = ytdlp_media_info(info)
        title = safe_filename(
            Path(
                self.task.get("filename")
                or media["title"]
                or title_from_url(self.task["url"])
            ).stem
        )
        self.hooks.update(
            title=title,
            duration=media["duration"],
            resolution=media["resolution"],
            width=media["width"],
            height=media["height"],
            hdr=media["hdr"],
            site=media["site"],
            stage="准备下载",
            progress=4,
        )
        self.hooks.log(
            f"{media['site'] or '网络视频'} · {media['resolution'] or '自动清晰度'}"
            f"{' · ' + media['hdr'] if media['hdr'] else ''}"
        )
        if media["isLive"]:
            raise YTDLPError("当前版本不支持下载直播流")

        options = _ydl_options(
            self.settings,
            headers=headers,
            proxy=proxy,
            quality=quality,
            output_format=output_format,
            concurrency=concurrency,
            workdir=self.workdir,
            progress_hook=self._progress_hook,
            postprocessor_hook=self._postprocessor_hook,
        )
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                ydl.download([self.task["url"]])
        except DownloadCancelled:
            raise
        except DownloadError as exc:
            raise YTDLPError(_clean_error(exc)) from exc
        self._check_cancel()

        downloaded = self._locate_output()
        target = self.workdir / f"final.{output_format}"
        target.unlink(missing_ok=True)
        self._ensure_container(downloaded, target, output_format)
        probe = _probe_media(self.settings, target, self.cancel_event)
        if target.stat().st_size < 1024:
            raise MergeError("下载输出文件异常")

        base_name = safe_filename(
            Path(
                self.task.get("filename")
                or media["title"]
                or title_from_url(self.task["url"])
            ).stem
        )
        output_name = ensure_extension(base_name, output_format)
        output_path = unique_path(self.settings.download_dir, output_name)
        thumbnail_path = self._make_thumbnail(
            target, probe.get("duration") or media["duration"]
        )
        self._check_cancel()
        shutil.move(str(target), output_path)
        self.hooks.update(
            status="completed",
            stage="已完成",
            progress=100,
            speed=0,
            title=Path(output_path).stem,
            output_name=output_path.name,
            output_path=str(output_path),
            thumbnail_path=str(thumbnail_path) if thumbnail_path else "",
            duration=round(
                float(probe.get("duration") or media["duration"]), 3
            ),
            resolution=probe.get("resolution") or media["resolution"],
            width=probe.get("width") or media["width"],
            height=probe.get("height") or media["height"],
            hdr=probe.get("hdr") or media["hdr"] or "SDR",
            site=media["site"],
            downloaded_bytes=output_path.stat().st_size,
            completed_at=utc_now(),
            error="",
        )
        self.hooks.log(f"已保存 {output_path.name}")
        if not self.settings.keep_segments:
            try:
                clear_directory(self.workdir)
                self.workdir.rmdir()
            except OSError:
                pass

    def _locate_output(self) -> Path:
        candidates = [
            path
            for path in self.workdir.iterdir()
            if path.is_file()
            and path.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov", ".flv"}
            and not path.name.endswith((".part", ".ytdl"))
        ]
        if not candidates:
            raise YTDLPError("下载完成但未找到输出文件")
        return max(candidates, key=lambda path: path.stat().st_size)

    def _ensure_container(
        self, source: Path, destination: Path, output_format: str
    ) -> None:
        if source.suffix.lower() == f".{output_format}":
            if source != destination:
                shutil.copy2(source, destination)
            return
        container = "mp4" if output_format == "mp4" else "matroska"
        copy_command = [
            self.settings.ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-i",
            str(source),
            "-map",
            "0:v:0?",
            "-map",
            "0:a:0?",
            "-c",
            "copy",
            "-f",
            container,
            str(destination),
        ]
        try:
            self._run_ffmpeg(copy_command, "封装输出")
            _probe_media(self.settings, destination, self.cancel_event)
            return
        except MergeError:
            destination.unlink(missing_ok=True)
            self.hooks.log("直接封装失败，开始兼容转码")
        transcode_command = [
            self.settings.ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-i",
            str(source),
            "-map",
            "0:v:0?",
            "-map",
            "0:a:0?",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "20",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-max_muxing_queue_size",
            "4096",
            "-f",
            container,
            str(destination),
        ]
        self._run_ffmpeg(transcode_command, "兼容转码", timeout=14400)

    def _run_ffmpeg(
        self, command: list[str], label: str, timeout: int = 7200
    ) -> None:
        self.hooks.log(f"{label}开始")
        flags, startupinfo = _startupinfo()
        with tempfile.NamedTemporaryFile(
            mode="w+", encoding="utf-8", delete=False, suffix=".log"
        ) as stderr_file:
            stderr_path = Path(stderr_file.name)
        try:
            with stderr_path.open("w", encoding="utf-8") as stderr_handle:
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_handle,
                    creationflags=flags,
                    startupinfo=startupinfo,
                )
                self.hooks.register_process(process)
                deadline = time.monotonic() + timeout
                try:
                    while process.poll() is None:
                        if self.cancel_event.is_set():
                            process.terminate()
                            try:
                                process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                process.kill()
                            raise CancelledError("任务已取消")
                        if time.monotonic() > deadline:
                            process.kill()
                            raise MergeError(f"{label}超时")
                        time.sleep(0.2)
                finally:
                    if process.poll() is None:
                        process.kill()
                    self.hooks.register_process(None)
            if process.returncode != 0:
                detail = _tail_error(stderr_path)
                raise MergeError(
                    f"{label}失败，退出码 {process.returncode}"
                    + (f": {detail}" if detail else "")
                )
        except FileNotFoundError as exc:
            raise MergeError("容器内未找到 ffmpeg") from exc
        finally:
            stderr_path.unlink(missing_ok=True)

    def _make_thumbnail(self, media_path: Path, duration: float) -> Path | None:
        seek = min(max((duration or 0) * 0.12, 1.0), 30.0)
        destination = self.settings.thumbnail_dir / f"{self.task_id}.jpg"
        command = [
            self.settings.ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{seek:.3f}",
            "-i",
            str(media_path),
            "-frames:v",
            "1",
            "-vf",
            "scale=720:-2",
            "-q:v",
            "4",
            str(destination),
        ]
        flags, startupinfo = _startupinfo()
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                timeout=120,
                creationflags=flags,
                startupinfo=startupinfo,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode != 0 or not destination.exists():
            destination.unlink(missing_ok=True)
            return None
        return destination

