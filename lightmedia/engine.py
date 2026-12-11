from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .config import Settings
from .hls import (
    CancelledError,
    HLSClient,
    HLSKey,
    HLSMap,
    HLSResolver,
    HLSSegment,
    HLSError,
    TrackPlan,
    iter_concat_items,
)
from .store import Database
from .utils import (
    clear_directory,
    ensure_extension,
    normalize_headers,
    safe_filename,
    title_from_url,
    unique_path,
    utc_now,
)


class MergeError(RuntimeError):
    pass


@dataclass
class RunnerHooks:
    update: Callable[..., None]
    log: Callable[[str], None]
    register_process: Callable[[subprocess.Popen | None], None]


def _startupinfo() -> tuple[int, subprocess.STARTUPINFO | None]:
    if os.name != "nt":
        return 0, None
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    return subprocess.CREATE_NO_WINDOW, startupinfo


def _tail_error(stderr_path: Path, limit: int = 900) -> str:
    try:
        data = stderr_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = [line.strip() for line in data.splitlines() if line.strip()]
    text = " | ".join(lines[-8:])
    return text[-limit:]


def _hash_text(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:16]


def _iv_hex(key: HLSKey, sequence: int) -> str:
    raw = (key.iv or "").strip()
    if raw:
        if raw.lower().startswith("0x"):
            raw = raw[2:]
        raw = raw.zfill(32)
        if len(raw) != 32 or not re.fullmatch(r"[0-9a-fA-F]{32}", raw):
            raise HLSError(f"无效的 AES IV: {key.iv}")
        return raw.lower()
    return sequence.to_bytes(16, "big").hex()


def detect_input_format(path: Path) -> str:
    with path.open("rb") as handle:
        header = handle.read(32)
    if len(header) >= 8 and header[4:8] == b"ftyp":
        return "mov"
    if header[:4] == b"\x1aE\xdf\xa3":
        return "webm"
    if header[:1] == b"\x47" or (
        len(header) > 188 and header[188:189] == b"\x47"
    ):
        return "mpegts"
    return "mpegts"


def _probe_media(
    settings: Settings, path: Path, cancel_event: threading.Event
) -> dict:
    command = [
        settings.ffprobe_bin,
        "-v",
        "error",
        "-show_streams",
        "-show_format",
        "-of",
        "json",
        str(path),
    ]
    flags, startupinfo = _startupinfo()
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=90,
            creationflags=flags,
            startupinfo=startupinfo,
        )
    except FileNotFoundError as exc:
        raise MergeError("容器内未找到 ffprobe") from exc
    except subprocess.TimeoutExpired as exc:
        raise MergeError("ffprobe 校验超时") from exc
    if cancel_event.is_set():
        raise CancelledError("任务已取消")
    if result.returncode != 0:
        detail = (result.stderr or "").strip()[-600:]
        raise MergeError(f"成品校验失败: {detail or 'ffprobe 返回错误'}")
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise MergeError("ffprobe 返回了无效数据") from exc
    streams = payload.get("streams") or []
    if not streams:
        raise MergeError("成品中没有可识别的音视频流")
    format_info = payload.get("format") or {}
    try:
        duration = float(format_info.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    video = next(
        (stream for stream in streams if stream.get("codec_type") == "video"), None
    )
    resolution = ""
    if video and video.get("width") and video.get("height"):
        resolution = f"{video['width']}x{video['height']}"
    return {
        "streams": streams,
        "duration": duration,
        "resolution": resolution,
        "width": int(video.get("width") or 0) if video else 0,
        "height": int(video.get("height") or 0) if video else 0,
        "hdr": detect_hdr(video) if video else "",
        "size": int(format_info.get("size") or path.stat().st_size),
    }


def detect_hdr(stream: dict | None) -> str:
    if not stream:
        return ""
    codec_tag = str(stream.get("codec_tag_string") or "").lower()
    codec_name = str(stream.get("codec_name") or "").lower()
    transfer = str(stream.get("color_transfer") or "").lower()
    primaries = str(stream.get("color_primaries") or "").lower()
    pix_fmt = str(stream.get("pix_fmt") or "").lower()
    side_data = " ".join(
        str(item.get("side_data_type") or "").lower()
        for item in (stream.get("side_data_list") or [])
        if isinstance(item, dict)
    )
    if any(marker in f"{codec_tag} {codec_name} {side_data}" for marker in (
        "dvh1",
        "dvhe",
        "dva1",
        "dvav",
        "dolby vision",
    )):
        return "Dolby Vision"
    if transfer == "smpte2084":
        return "HDR10"
    if transfer == "arib-std-b67":
        return "HLG"
    if primaries == "bt2020" and any(
        marker in pix_fmt for marker in ("10le", "10be", "12le", "12be")
    ):
        return "HDR"
    return "SDR"


class HLSRunner:
    def __init__(
        self,
        settings: Settings,
        database: Database,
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
        self.workdir.mkdir(parents=True, exist_ok=True)
        self._progress_lock = threading.Lock()
        self._last_progress_at = 0.0
        self._downloaded_bytes = int(task.get("downloaded_bytes") or 0)
        self._session_bytes = 0
        self._completed_segments = 0
        self._total_segments = 0
        self._download_started_at = 0.0
        self._first_error: BaseException | None = None
        self._declared_hdr = ""

    def _check_cancel(self) -> None:
        if self.cancel_event.is_set():
            raise CancelledError("任务已取消")

    def _emit_progress(self, force: bool = False) -> None:
        now = time.monotonic()
        with self._progress_lock:
            if not force and now - self._last_progress_at < 0.45:
                return
            self._last_progress_at = now
            completed = self._completed_segments
            total = max(1, self._total_segments)
            elapsed = max(0.1, now - self._download_started_at)
            speed = int(self._session_bytes / elapsed) if elapsed else 0
            progress = min(92.0, 5.0 + (completed / total) * 87.0)
        self.hooks.update(
            progress=round(progress, 1),
            completed_segments=completed,
            total_segments=self._total_segments,
            downloaded_bytes=self._downloaded_bytes,
            speed=speed,
            stage="下载分片",
        )

    def _record_bytes(self) -> None:
        with self._progress_lock:
            self._completed_segments += 1
        self._emit_progress()

    def run(self) -> None:
        try:
            self._run_pipeline()
        except CancelledError:
            self.hooks.update(
                status="cancelled",
                stage="已取消",
                speed=0,
                progress=min(99.0, float(self.task.get("progress") or 0)),
            )
            self.hooks.log("任务已取消")
        except HLSError as exc:
            self._fail(str(exc))
        except MergeError as exc:
            self._fail(str(exc))
        except Exception as exc:
            self._fail(f"{type(exc).__name__}: {exc}")

    def _fail(self, message: str) -> None:
        self.hooks.update(
            status="failed",
            stage="下载失败",
            speed=0,
            error=message[:3000],
        )
        self.hooks.log(f"失败: {message[:1200]}")

    def _run_pipeline(self) -> None:
        headers = normalize_headers(self.options.get("headers") or {})
        proxy = str(self.options.get("proxy") or "").strip()
        concurrency = int(self.options.get("concurrency") or 8)
        concurrency = max(1, min(self.settings.max_segment_concurrency, concurrency))

        self._check_cancel()
        self.hooks.update(
            status="analyzing", stage="解析播放列表", progress=2, speed=0, error=""
        )
        self.hooks.log("正在解析 M3U8 播放列表")
        client = HLSClient(self.settings, headers=headers, proxy=proxy)
        resolver = HLSResolver(client)
        resolved = resolver.resolve(
            self.task["url"], quality=str(self.task.get("quality") or "best")
        )
        self._declared_hdr = resolved.hdr
        self._check_cancel()

        suggested_title = (
            self.task.get("filename")
            or resolved.title
            or title_from_url(self.task["url"])
        )
        suggested_title = safe_filename(Path(suggested_title).stem)
        total_segments = resolved.segment_count
        if total_segments <= 0:
            raise HLSError("播放列表中没有可下载的分片")
        self.hooks.update(
            title=suggested_title,
            duration=resolved.duration,
            resolution=resolved.resolution,
            width=resolved.width,
            height=resolved.height,
            hdr=resolved.hdr,
            total_segments=total_segments,
            stage="准备分片",
            progress=4,
        )
        self.hooks.log(
            f"识别到 {total_segments} 个分片，时长 {resolved.duration:.1f} 秒"
        )
        if resolved.is_live:
            self.hooks.log("检测到直播列表，将保存当前可见片段")

        key_cache = self._load_keys(client, resolved.tracks)
        self._check_cancel()
        map_paths = self._download_maps(client, resolved.tracks)
        self._check_cancel()
        segment_paths = self._download_segments(
            client, resolved.tracks, key_cache, concurrency
        )
        self._check_cancel()

        self.hooks.update(
            status="merging", stage="拼接媒体流", progress=92, speed=0
        )
        self.hooks.log("分片下载完成，开始无损拼接")
        combined: dict[str, Path] = {}
        for index, track in enumerate(resolved.tracks):
            combined_path = self.workdir / f"track-{index}-{track.kind}.combined"
            self._combine_track(
                track, map_paths, segment_paths, combined_path, index
            )
            combined[track.kind] = combined_path
            if track.kind == "video":
                self._probe_current_stream(combined_path)

        self._check_cancel()
        output_format = str(self.task.get("format") or "mp4").lower()
        if output_format not in {"mp4", "mkv"}:
            output_format = "mp4"
        merged_path = self.workdir / f"merged.{output_format}"
        merged_path.unlink(missing_ok=True)
        self.hooks.update(stage="校验成品", progress=96)
        self._merge_tracks(
            resolved, combined, merged_path, output_format
        )
        self._check_cancel()

        probe = _probe_media(self.settings, merged_path, self.cancel_event)
        has_separate_audio = any(track.kind == "audio" for track in resolved.tracks)
        has_audio_stream = any(
            stream.get("codec_type") == "audio" for stream in probe["streams"]
        )
        if has_separate_audio and not has_audio_stream:
            raise MergeError("合并完成但成品缺少音轨")
        if merged_path.stat().st_size < 1024:
            raise MergeError("合并输出文件异常")

        base_name = (
            self.task.get("filename")
            or resolved.title
            or title_from_url(self.task["url"])
        )
        base_name = safe_filename(Path(base_name).stem)
        output_name = ensure_extension(base_name, output_format)
        output_path = unique_path(self.settings.download_dir, output_name)
        thumbnail_path = self._make_thumbnail(
            merged_path, probe.get("duration") or resolved.duration
        )
        self._check_cancel()
        shutil.move(str(merged_path), output_path)
        duration = round(float(probe.get("duration") or resolved.duration), 3)
        resolution = probe.get("resolution") or resolved.resolution
        hdr = probe.get("hdr") or resolved.hdr or "SDR"
        if hdr == "SDR" and resolved.hdr not in {"", "SDR"}:
            hdr = resolved.hdr
        self.hooks.update(
            status="completed",
            stage="已完成",
            progress=100,
            speed=0,
            title=Path(output_path).stem,
            output_name=output_path.name,
            output_path=str(output_path),
            thumbnail_path=str(thumbnail_path) if thumbnail_path else "",
            duration=duration,
            resolution=resolution,
            width=probe.get("width") or resolved.width,
            height=probe.get("height") or resolved.height,
            hdr=hdr,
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

    def _load_keys(
        self, client: HLSClient, tracks: list[TrackPlan]
    ) -> dict[str, bytes]:
        key_specs: dict[str, HLSKey] = {}
        for track in tracks:
            for segment in track.playlist.segments:
                if segment.gap or not segment.key:
                    continue
                if segment.key.method == "AES-128":
                    if segment.key.key_format not in {"", "identity"}:
                        raise HLSError(
                            f"暂不支持密钥格式 {segment.key.key_format}"
                        )
                    key_specs[segment.key.uri] = segment.key
                elif segment.key.method not in {"NONE", "AES-128"}:
                    raise HLSError(
                        f"暂不支持加密方式 {segment.key.method}，请提供未加密或 AES-128 链接"
                    )
        key_cache: dict[str, bytes] = {}
        for uri, key in key_specs.items():
            self._check_cancel()
            key_cache[uri] = client.fetch_key(key)
        if key_cache:
            self.hooks.log(f"已加载 {len(key_cache)} 个 AES-128 密钥")
        return key_cache

    def _download_maps(
        self, client: HLSClient, tracks: list[TrackPlan]
    ) -> dict[str, Path]:
        specs: dict[str, HLSMap] = {}
        for track in tracks:
            for item in iter_concat_items(track):
                if isinstance(item, HLSMap):
                    specs[item.identity] = item
        destinations: dict[str, Path] = {}
        for identity, item in specs.items():
            self._check_cancel()
            path = self.workdir / f"map-{_hash_text(identity)}.bin"
            if not path.exists() or path.stat().st_size == 0:
                self.hooks.log("下载初始化分片")
                client.download_to(item.uri, path, item.byte_range)
            destinations[identity] = path
        return destinations

    def _download_segments(
        self,
        client: HLSClient,
        tracks: list[TrackPlan],
        key_cache: dict[str, bytes],
        concurrency: int,
    ) -> dict[tuple[int, int], Path]:
        jobs: list[tuple[int, int, HLSSegment]] = []
        for track_index, track in enumerate(tracks):
            for segment_index, segment in enumerate(track.playlist.segments):
                if not segment.gap:
                    jobs.append((track_index, segment_index, segment))
        self._total_segments = len(jobs)
        self._download_started_at = time.monotonic()
        self._emit_progress(force=True)
        self.hooks.log(
            f"启用 {concurrency} 路并发下载，共 {self._total_segments} 个分片"
        )

        result_paths: dict[tuple[int, int], Path] = {}
        submitted: list[Future[Path]] = []
        future_jobs: dict[Future[Path], tuple[int, int]] = {}
        abort_event = threading.Event()
        sample_probed = False

        def worker(track_index: int, segment_index: int, segment: HLSSegment) -> Path:
            if self.cancel_event.is_set():
                raise CancelledError("任务已取消")
            if abort_event.is_set():
                raise HLSError("其他分片下载失败，任务已停止")
            final_path = (
                self.workdir
                / f"track-{track_index}-{segment_index:05d}.media"
            )
            if final_path.exists() and final_path.stat().st_size > 0:
                self._record_bytes()
                return final_path

            if segment.key and segment.key.method == "AES-128":
                raw_path = (
                    self.workdir
                    / f"track-{track_index}-{segment_index:05d}.enc"
                )
                if not raw_path.exists() or raw_path.stat().st_size == 0:
                    written = client.download_to(
                        segment.url, raw_path, segment.byte_range
                    )
                    with self._progress_lock:
                        self._downloaded_bytes += written
                        self._session_bytes += written
                key = key_cache.get(segment.key.uri)
                if not key:
                    raise HLSError("缺少 AES-128 密钥")
                self._decrypt_segment(
                    raw_path,
                    final_path,
                    key,
                    _iv_hex(segment.key, segment.sequence),
                )
                raw_path.unlink(missing_ok=True)
            else:
                written = client.download_to(
                    segment.url, final_path, segment.byte_range
                )
                with self._progress_lock:
                    self._downloaded_bytes += written
                    self._session_bytes += written
            self._record_bytes()
            return final_path

        executor = ThreadPoolExecutor(
            max_workers=concurrency, thread_name_prefix="lmd-segment"
        )
        try:
            for track_index, segment_index, segment in jobs:
                future = executor.submit(
                    worker, track_index, segment_index, segment
                )
                submitted.append(future)
                future_jobs[future] = (track_index, segment_index)
            for future in as_completed(submitted):
                if self.cancel_event.is_set():
                    abort_event.set()
                    for pending in submitted:
                        pending.cancel()
                    raise CancelledError("任务已取消")
                try:
                    path = future.result()
                    track_index, _ = future_jobs[future]
                    if (
                        not sample_probed
                        and 0 <= track_index < len(tracks)
                        and tracks[track_index].kind == "video"
                    ):
                        sample_probed = True
                        self._probe_current_stream(path)
                except CancelledError:
                    raise
                except BaseException as exc:
                    abort_event.set()
                    if self._first_error is None:
                        self._first_error = exc
                    for pending in submitted:
                        pending.cancel()
            if self._first_error is not None:
                raise self._first_error
        finally:
            executor.shutdown(wait=True, cancel_futures=True)
        self._emit_progress(force=True)

        for track_index, segment_index, _ in jobs:
            path = (
                self.workdir
                / f"track-{track_index}-{segment_index:05d}.media"
            )
            if not path.exists() or path.stat().st_size == 0:
                raise HLSError(f"分片 {segment_index + 1} 缺失")
            result_paths[(track_index, segment_index)] = path
        return result_paths

    def _probe_current_stream(self, path: Path) -> None:
        try:
            probe = _probe_media(self.settings, path, self.cancel_event)
        except MergeError as exc:
            self.hooks.log(f"当前视频参数检测失败: {exc}")
            return
        resolution = probe.get("resolution") or ""
        hdr = probe.get("hdr") or ""
        if hdr == "SDR" and self._declared_hdr not in {"", "SDR"}:
            hdr = self._declared_hdr
        width = int(probe.get("width") or 0)
        height = int(probe.get("height") or 0)
        if not resolution:
            return
        self.hooks.update(
            resolution=resolution,
            width=width,
            height=height,
            hdr=hdr,
        )
        self.hooks.log(f"当前视频参数: {resolution}, {hdr or '动态范围未知'}")

    def _decrypt_segment(
        self,
        source: Path,
        destination: Path,
        key: bytes,
        iv_hex: str,
    ) -> None:
        part_path = destination.with_name(destination.name + ".part")
        part_path.unlink(missing_ok=True)
        command = [
            self.settings.openssl_bin,
            "enc",
            "-d",
            "-aes-128-cbc",
            "-K",
            key.hex(),
            "-iv",
            iv_hex,
            "-in",
            str(source),
            "-out",
            str(part_path),
        ]
        flags, startupinfo = _startupinfo()
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=120,
                creationflags=flags,
                startupinfo=startupinfo,
            )
        except FileNotFoundError as exc:
            raise HLSError("容器内未找到 openssl，无法解密 AES-128 分片") from exc
        if self.cancel_event.is_set():
            part_path.unlink(missing_ok=True)
            raise CancelledError("任务已取消")
        if result.returncode != 0:
            part_path.unlink(missing_ok=True)
            detail = (result.stderr or "").strip()[-500:]
            raise HLSError(f"AES-128 解密失败: {detail}")
        if not part_path.exists() or part_path.stat().st_size == 0:
            part_path.unlink(missing_ok=True)
            raise HLSError("AES-128 解密输出为空")
        os.replace(part_path, destination)

    def _combine_track(
        self,
        track: TrackPlan,
        map_paths: dict[str, Path],
        segment_paths: dict[tuple[int, int], Path],
        destination: Path,
        track_index: int,
    ) -> None:
        destination.unlink(missing_ok=True)
        part_path = destination.with_name(destination.name + ".part")
        last_map: HLSMap | None = None
        with part_path.open("wb") as output:
            for segment_index, segment in enumerate(track.playlist.segments):
                self._check_cancel()
                if segment.gap:
                    continue
                sources: list[Path] = []
                if segment.init_map and (
                    last_map is None
                    or segment.init_map.identity != last_map.identity
                ):
                    sources.append(map_paths[segment.init_map.identity])
                    last_map = segment.init_map
                sources.append(segment_paths[(track_index, segment_index)])
                for source in sources:
                    with source.open("rb") as handle:
                        while True:
                            chunk = handle.read(1024 * 1024)
                            if not chunk:
                                break
                            output.write(chunk)
                            self._check_cancel()
        if part_path.stat().st_size == 0:
            part_path.unlink(missing_ok=True)
            raise MergeError("拼接后的媒体流为空")
        os.replace(part_path, destination)

    def _run_ffmpeg(
        self,
        command: list[str],
        label: str,
        timeout: int = 7200,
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
        self.hooks.log(f"{label}完成")

    def _merge_tracks(
        self,
        resolved,
        combined: dict[str, Path],
        destination: Path,
        output_format: str,
    ) -> None:
        video_path = combined.get("video")
        audio_path = combined.get("audio")
        if not video_path and not audio_path:
            raise MergeError("没有可合并的媒体流")

        inputs = [path for path in (video_path, audio_path) if path]
        input_args: list[str] = []
        for path in inputs:
            input_args.extend(["-f", detect_input_format(path), "-i", str(path)])

        if video_path and audio_path:
            maps = ["-map", "0:v:0?", "-map", "1:a:0?"]
        elif video_path:
            maps = ["-map", "0:v:0?", "-map", "0:a:0?"]
        else:
            maps = ["-map", "0:a:0?"]

        destination.parent.mkdir(parents=True, exist_ok=True)
        base_command = [
            self.settings.ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "warning",
            *input_args,
            *maps,
            "-max_muxing_queue_size",
            "4096",
        ]
        if output_format == "mp4":
            container_args = ["-f", "mp4"]
        else:
            container_args = ["-f", "matroska"]

        fast_command = [
            *base_command,
            "-c",
            "copy",
            "-avoid_negative_ts",
            "make_zero",
            *container_args,
            str(destination),
        ]
        try:
            self._run_ffmpeg(fast_command, "无损合并", timeout=1800)
            probe = _probe_media(self.settings, destination, self.cancel_event)
            has_audio = any(
                stream.get("codec_type") == "audio"
                for stream in probe.get("streams", [])
            )
            if audio_path and not has_audio:
                raise MergeError("无损合并结果缺少音轨")
            return
        except MergeError as first_error:
            destination.unlink(missing_ok=True)
            self.hooks.log(f"无损合并未通过校验，进入兼容修复: {first_error}")

        repair_command = [
            *base_command,
            "-fflags",
            "+genpts+igndts",
            "-c",
            "copy",
            "-avoid_negative_ts",
            "make_zero",
            "-max_interleave_delta",
            "0",
            *container_args,
            str(destination),
        ]
        try:
            self._run_ffmpeg(repair_command, "兼容重封装", timeout=3600)
            probe = _probe_media(self.settings, destination, self.cancel_event)
            if audio_path and not any(
                stream.get("codec_type") == "audio"
                for stream in probe.get("streams", [])
            ):
                raise MergeError("兼容重封装结果缺少音轨")
            return
        except MergeError as repair_error:
            destination.unlink(missing_ok=True)
            self.hooks.log(f"兼容重封装失败，开始转码兜底: {repair_error}")

        transcode_command = [
            self.settings.ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "warning",
            *input_args,
            *maps,
            *(
                [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "20",
                    "-pix_fmt",
                    "yuv420p",
                ]
                if video_path
                else []
            ),
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-max_muxing_queue_size",
            "4096",
            *container_args,
            str(destination),
        ]
        self._run_ffmpeg(transcode_command, "兼容转码", timeout=14400)
        _probe_media(self.settings, destination, self.cancel_event)

    def _make_thumbnail(self, media_path: Path, duration: float) -> Path | None:
        seek = 1.0
        if duration > 2:
            seek = min(max(duration * 0.12, 1.0), 30.0)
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


def inspect_url(
    settings: Settings,
    url: str,
    headers: dict[str, str],
    proxy: str,
    quality: str,
) -> dict:
    client = HLSClient(settings, headers=headers, proxy=proxy)
    return HLSResolver(client).inspect(url, quality)

