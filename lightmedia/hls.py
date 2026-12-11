from __future__ import annotations

import base64
import os
import re
import ssl
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urljoin, urlparse
from urllib.request import (
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

from .config import Settings
from .utils import normalize_headers, utc_now, validate_http_url


ATTRIBUTE_SPLIT = re.compile(r",(?=(?:[^\"]*\"[^\"]*\")*[^\"]*$)")


class HLSError(RuntimeError):
    pass


class CancelledError(RuntimeError):
    pass


@dataclass(frozen=True)
class HLSKey:
    method: str
    uri: str = ""
    iv: str = ""
    key_format: str = "identity"


@dataclass(frozen=True)
class HLSMap:
    uri: str
    byte_range: tuple[int, int] | None = None

    @property
    def identity(self) -> str:
        return f"{self.uri}|{self.byte_range}"


@dataclass(frozen=True)
class HLSSegment:
    url: str
    duration: float
    sequence: int
    byte_range: tuple[int, int] | None = None
    key: HLSKey | None = None
    init_map: HLSMap | None = None
    discontinuity: bool = False
    gap: bool = False


@dataclass(frozen=True)
class HLSRendition:
    media_type: str
    group_id: str
    name: str
    uri: str
    language: str = ""
    default: bool = False
    autoselect: bool = False
    channels: str = ""


@dataclass(frozen=True)
class HLSVariant:
    uri: str
    bandwidth: int = 0
    average_bandwidth: int = 0
    resolution: str = ""
    codecs: str = ""
    video_range: str = ""
    frame_rate: float = 0
    audio_group: str = ""
    subtitle_group: str = ""


@dataclass
class MediaPlaylist:
    url: str
    segments: list[HLSSegment] = field(default_factory=list)
    target_duration: float = 0
    media_sequence: int = 0
    version: int = 0
    end_list: bool = False
    playlist_type: str = ""

    @property
    def duration(self) -> float:
        return round(sum(segment.duration for segment in self.segments), 3)

    @property
    def is_live(self) -> bool:
        return not self.end_list and self.playlist_type.upper() != "VOD"


@dataclass
class ParsedPlaylist:
    kind: str
    variants: list[HLSVariant] = field(default_factory=list)
    renditions: list[HLSRendition] = field(default_factory=list)
    media: MediaPlaylist | None = None
    session_data: dict[str, str] = field(default_factory=dict)


@dataclass
class TrackPlan:
    kind: str
    playlist: MediaPlaylist


@dataclass
class ResolvedHLS:
    manifest_url: str
    title: str
    variants: list[HLSVariant]
    selected_variant: HLSVariant | None
    tracks: list[TrackPlan]
    is_live: bool = False

    @property
    def duration(self) -> float:
        if not self.tracks:
            return 0
        return max(track.playlist.duration for track in self.tracks)

    @property
    def resolution(self) -> str:
        if self.selected_variant:
            return self.selected_variant.resolution
        return ""

    @property
    def width(self) -> int:
        return parse_resolution(self.resolution)[0]

    @property
    def height(self) -> int:
        return parse_resolution(self.resolution)[1]

    @property
    def hdr(self) -> str:
        if not self.selected_variant:
            return ""
        return hdr_from_video_range(
            self.selected_variant.video_range, self.selected_variant.codecs
        )

    @property
    def segment_count(self) -> int:
        return sum(
            len([segment for segment in track.playlist.segments if not segment.gap])
            for track in self.tracks
        )


def _split_attributes(value: str) -> list[str]:
    return [part.strip() for part in ATTRIBUTE_SPLIT.split(value) if part.strip()]


def parse_attributes(value: str) -> dict[str, str]:
    attributes: dict[str, str] = {}
    for part in _split_attributes(value):
        if "=" not in part:
            continue
        name, raw_value = part.split("=", 1)
        name = name.strip().upper()
        raw_value = raw_value.strip()
        if len(raw_value) >= 2 and raw_value[0] == raw_value[-1] == '"':
            raw_value = raw_value[1:-1]
        attributes[name] = raw_value
    return attributes


def parse_byte_range(value: str) -> tuple[int, int]:
    raw = (value or "").strip()
    if "@" in raw:
        length_text, offset_text = raw.split("@", 1)
    else:
        length_text, offset_text = raw, ""
    try:
        length = int(length_text)
        offset = int(offset_text) if offset_text else -1
    except ValueError as exc:
        raise HLSError(f"无效的字节范围: {value}") from exc
    if length <= 0 or offset < -1:
        raise HLSError(f"无效的字节范围: {value}")
    return length, offset


def _absolute_url(base_url: str, value: str) -> str:
    return urljoin(base_url, value.strip())


def _build_key(attributes: dict[str, str], base_url: str) -> HLSKey:
    method = attributes.get("METHOD", "NONE").upper()
    uri = attributes.get("URI", "")
    if uri:
        uri = _absolute_url(base_url, uri)
    return HLSKey(
        method=method,
        uri=uri,
        iv=attributes.get("IV", ""),
        key_format=attributes.get("KEYFORMAT", "identity").lower(),
    )


def _build_map(attributes: dict[str, str], base_url: str) -> HLSMap:
    uri = attributes.get("URI", "")
    if not uri:
        raise HLSError("EXT-X-MAP 缺少 URI")
    byte_range = None
    if "BYTERANGE" in attributes:
        length, offset = parse_byte_range(attributes["BYTERANGE"])
        if offset < 0:
            offset = 0
        byte_range = (offset, length)
    return HLSMap(uri=_absolute_url(base_url, uri), byte_range=byte_range)


def _build_rendition(attributes: dict[str, str], base_url: str) -> HLSRendition:
    uri = attributes.get("URI", "")
    return HLSRendition(
        media_type=attributes.get("TYPE", "").upper(),
        group_id=attributes.get("GROUP-ID", ""),
        name=attributes.get("NAME", ""),
        uri=_absolute_url(base_url, uri) if uri else "",
        language=attributes.get("LANGUAGE", ""),
        default=attributes.get("DEFAULT", "").upper() == "YES",
        autoselect=attributes.get("AUTOSELECT", "").upper() == "YES",
        channels=attributes.get("CHANNELS", ""),
    )


def _build_variant(
    attributes: dict[str, str], uri: str, base_url: str
) -> HLSVariant:
    def as_int(key: str) -> int:
        try:
            return int(attributes.get(key, "0"))
        except ValueError:
            return 0

    try:
        frame_rate = float(attributes.get("FRAME-RATE", "0"))
    except ValueError:
        frame_rate = 0

    return HLSVariant(
        uri=_absolute_url(base_url, uri),
        bandwidth=as_int("BANDWIDTH"),
        average_bandwidth=as_int("AVERAGE-BANDWIDTH"),
        resolution=attributes.get("RESOLUTION", ""),
        codecs=attributes.get("CODECS", ""),
        video_range=attributes.get("VIDEO-RANGE", "").upper(),
        frame_rate=frame_rate,
        audio_group=attributes.get("AUDIO", ""),
        subtitle_group=attributes.get("SUBTITLES", ""),
    )


def parse_resolution(value: str) -> tuple[int, int]:
    match = re.search(r"(\d+)\s*[xX]\s*(\d+)", value or "")
    if not match:
        return 0, 0
    return int(match.group(1)), int(match.group(2))


def hdr_from_video_range(video_range: str, codecs: str = "") -> str:
    normalized = (video_range or "").strip().upper()
    codec_text = (codecs or "").lower()
    is_dolby_vision = any(
        marker in codec_text for marker in ("dvh1", "dvhe", "dva1", "dvav")
    )
    if is_dolby_vision:
        return "Dolby Vision"
    if normalized == "PQ":
        return "HDR10"
    if normalized == "HLG":
        return "HLG"
    if normalized == "SDR":
        return "SDR"
    return ""


def parse_playlist(text: str, base_url: str) -> ParsedPlaylist:
    normalized = (text or "").lstrip("\ufeff").replace("\r\n", "\n").replace(
        "\r", "\n"
    )
    lines = normalized.split("\n")
    if not any(line.strip().startswith("#EXTM3U") for line in lines[:5]):
        raise HLSError("返回内容不是有效的 M3U8 播放列表")

    variants: list[HLSVariant] = []
    renditions: list[HLSRendition] = []
    session_data: dict[str, str] = {}
    pending_variant: dict[str, str] | None = None

    media_sequence = 0
    target_duration = 0.0
    version = 0
    end_list = False
    playlist_type = ""
    current_key: HLSKey | None = None
    current_map: HLSMap | None = None
    pending_duration: float | None = None
    pending_byterange: tuple[int, int] | None = None
    pending_discontinuity = False
    pending_gap = False
    segments: list[HLSSegment] = []
    last_range_end: dict[str, int] = {}

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending_variant = parse_attributes(line.split(":", 1)[1])
            continue
        if line.startswith("#EXT-X-MEDIA:"):
            attributes = parse_attributes(line.split(":", 1)[1])
            if attributes.get("TYPE", "").upper() == "AUDIO":
                renditions.append(_build_rendition(attributes, base_url))
            continue
        if line.startswith("#EXT-X-SESSION-DATA:"):
            attributes = parse_attributes(line.split(":", 1)[1])
            data_id = attributes.get("DATA-ID", "")
            value = attributes.get("VALUE", "")
            if data_id and value:
                session_data[data_id] = value
            continue
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            try:
                media_sequence = int(line.split(":", 1)[1].strip())
            except ValueError:
                media_sequence = 0
            continue
        if line.startswith("#EXT-X-TARGETDURATION:"):
            try:
                target_duration = float(line.split(":", 1)[1].strip())
            except ValueError:
                target_duration = 0
            continue
        if line.startswith("#EXT-X-VERSION:"):
            try:
                version = int(line.split(":", 1)[1].strip())
            except ValueError:
                version = 0
            continue
        if line == "#EXT-X-ENDLIST":
            end_list = True
            continue
        if line.startswith("#EXT-X-PLAYLIST-TYPE:"):
            playlist_type = line.split(":", 1)[1].strip().upper()
            continue
        if line.startswith("#EXT-X-KEY:"):
            key = _build_key(parse_attributes(line.split(":", 1)[1]), base_url)
            current_key = None if key.method == "NONE" else key
            continue
        if line.startswith("#EXT-X-MAP:"):
            current_map = _build_map(parse_attributes(line.split(":", 1)[1]), base_url)
            continue
        if line.startswith("#EXTINF:"):
            duration_text = line.split(":", 1)[1].split(",", 1)[0].strip()
            try:
                pending_duration = float(duration_text)
            except ValueError as exc:
                raise HLSError(f"无效的分片时长: {duration_text}") from exc
            continue
        if line.startswith("#EXT-X-BYTERANGE:"):
            pending_byterange = parse_byte_range(line.split(":", 1)[1])
            continue
        if line == "#EXT-X-DISCONTINUITY":
            pending_discontinuity = True
            continue
        if line == "#EXT-X-GAP":
            pending_gap = True
            continue
        if line.startswith("#"):
            continue

        if pending_variant is not None:
            variants.append(_build_variant(pending_variant, line, base_url))
            pending_variant = None
            continue

        if pending_duration is None:
            raise HLSError(f"分片缺少 EXTINF: {line[:160]}")

        segment_url = _absolute_url(base_url, line)
        byte_range: tuple[int, int] | None = None
        if pending_byterange is not None:
            length, offset = pending_byterange
            if offset < 0:
                offset = last_range_end.get(segment_url, 0)
            byte_range = (offset, length)
            last_range_end[segment_url] = offset + length

        segments.append(
            HLSSegment(
                url=segment_url,
                duration=max(0.0, pending_duration),
                sequence=media_sequence + len(segments),
                byte_range=byte_range,
                key=current_key,
                init_map=current_map,
                discontinuity=pending_discontinuity,
                gap=pending_gap,
            )
        )
        pending_duration = None
        pending_byterange = None
        pending_discontinuity = False
        pending_gap = False

    if variants:
        return ParsedPlaylist(
            kind="master",
            variants=variants,
            renditions=renditions,
            session_data=session_data,
        )

    if not segments:
        raise HLSError("播放列表中没有可下载的分片")

    return ParsedPlaylist(
        kind="media",
        media=MediaPlaylist(
            url=base_url,
            segments=segments,
            target_duration=target_duration,
            media_sequence=media_sequence,
            version=version,
            end_list=end_list,
            playlist_type=playlist_type,
        ),
        session_data=session_data,
    )


class HLSClient:
    def __init__(
        self,
        settings: Settings,
        headers: dict[str, str] | None = None,
        proxy: str = "",
    ) -> None:
        self.settings = settings
        self.headers = dict(headers or {})
        self.headers.setdefault("User-Agent", settings.default_user_agent)
        self.headers.setdefault("Accept", "*/*")
        self.headers["Accept-Encoding"] = "identity"
        self.proxy = proxy.strip()
        self._build_opener()

    def _build_opener(self) -> None:
        context = ssl.create_default_context()
        if self.settings.insecure_tls:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        handlers: list[object] = [HTTPSHandler(context=context)]
        if self.proxy:
            handlers.append(
                ProxyHandler({"http": self.proxy, "https": self.proxy})
            )
        else:
            handlers.append(ProxyHandler())
        self.opener = build_opener(*handlers)

    def _request(self, url: str, extra_headers: dict[str, str] | None = None) -> Request:
        validate_http_url(url)
        headers = dict(self.headers)
        headers.update(extra_headers or {})
        return Request(url, headers=headers, method="GET")

    def _open_with_retry(
        self,
        url: str,
        extra_headers: dict[str, str] | None = None,
        attempts: int = 3,
    ):
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                return self.opener.open(
                    self._request(url, extra_headers),
                    timeout=self.settings.request_timeout,
                )
            except HTTPError as exc:
                last_error = exc
                if exc.code not in {408, 425, 429, 500, 502, 503, 504}:
                    break
                if attempt + 1 < attempts:
                    retry_after = exc.headers.get("Retry-After", "")
                    try:
                        delay = min(8.0, max(0.4, float(retry_after)))
                    except ValueError:
                        delay = 0.7 * (2**attempt)
                    time.sleep(delay)
            except (URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt + 1 < attempts:
                    time.sleep(0.6 * (2**attempt))
        if isinstance(last_error, HTTPError):
            detail = ""
            try:
                detail = last_error.read(300).decode("utf-8", "replace").strip()
            except Exception:
                pass
            suffix = f": {detail}" if detail else ""
            raise HLSError(
                f"请求失败 HTTP {last_error.code}{suffix}"
            ) from last_error
        raise HLSError(f"网络请求失败: {last_error}") from last_error

    def fetch_text(self, url: str) -> str:
        text, _ = self.fetch_text_with_url(url)
        return text

    def fetch_text_with_url(self, url: str) -> tuple[str, str]:
        response = self._open_with_retry(url)
        try:
            data = response.read()
            effective_url = response.geturl() or url
        finally:
            response.close()
        return data.decode("utf-8-sig", "replace"), effective_url

    def fetch_bytes(self, url: str, byte_range: tuple[int, int] | None = None) -> bytes:
        extra_headers: dict[str, str] = {}
        if byte_range:
            start, length = byte_range
            extra_headers["Range"] = f"bytes={start}-{start + length - 1}"
        response = self._open_with_retry(url, extra_headers)
        try:
            data = response.read()
            if byte_range and getattr(response, "status", 200) == 200:
                start, length = byte_range
                data = data[start : start + length]
            return data
        finally:
            response.close()

    def fetch_key(self, key: HLSKey) -> bytes:
        if not key.uri:
            raise HLSError("AES-128 密钥缺少 URI")
        parsed = urlparse(key.uri)
        if parsed.scheme == "data":
            header, _, payload = key.uri.partition(",")
            if ";base64" in header:
                return base64.b64decode(unquote(payload))
            return unquote(payload).encode("utf-8")
        data = self.fetch_bytes(key.uri)
        if len(data) != 16:
            raise HLSError(f"AES-128 密钥长度异常: {len(data)} 字节")
        return data

    def download_to(
        self,
        url: str,
        destination: Path,
        byte_range: tuple[int, int] | None = None,
        attempts: int = 3,
    ) -> int:
        extra_headers: dict[str, str] = {}
        if byte_range:
            start, length = byte_range
            extra_headers["Range"] = f"bytes={start}-{start + length - 1}"

        last_error: Exception | None = None
        for attempt in range(attempts):
            part_path = destination.with_name(destination.name + ".part")
            try:
                response = self._open_with_retry(url, extra_headers, attempts=1)
                status = getattr(response, "status", 200)
                start, length = byte_range or (0, None)
                cursor = 0
                written = 0
                with part_path.open("wb") as handle:
                    while True:
                        chunk = response.read(256 * 1024)
                        if not chunk:
                            break
                        chunk_start = cursor
                        chunk_end = cursor + len(chunk)
                        cursor = chunk_end
                        if status == 200 and byte_range:
                            if chunk_end <= start:
                                continue
                            begin = max(0, start - chunk_start)
                            end = len(chunk)
                            if length is not None:
                                end = min(end, begin + length - written)
                            chunk = chunk[begin:end]
                        handle.write(chunk)
                        written += len(chunk)
                response.close()
                if length is not None and written != length:
                    raise HLSError(
                        f"分片长度不一致，期望 {length} 字节，实际 {written} 字节"
                    )
                os.replace(part_path, destination)
                return written
            except (HTTPError, URLError, TimeoutError, OSError, HLSError) as exc:
                part_path.unlink(missing_ok=True)
                last_error = exc
                if isinstance(exc, HTTPError) and exc.code not in {
                    408,
                    425,
                    429,
                    500,
                    502,
                    503,
                    504,
                }:
                    break
                if attempt + 1 < attempts:
                    time.sleep(0.5 * (2**attempt))
        if isinstance(last_error, HTTPError):
            raise HLSError(f"分片下载失败 HTTP {last_error.code}") from last_error
        raise HLSError(f"分片下载失败: {last_error}") from last_error


def _variant_sort_key(variant: HLSVariant) -> tuple[int, int]:
    height = 0
    if "x" in variant.resolution.lower():
        try:
            height = int(variant.resolution.lower().split("x", 1)[1])
        except ValueError:
            height = 0
    return height, variant.bandwidth


def choose_variant(
    variants: list[HLSVariant], quality: str = "best"
) -> HLSVariant:
    if not variants:
        raise HLSError("主播放列表中没有可用清晰度")
    ordered = sorted(variants, key=_variant_sort_key)
    requested = (quality or "best").lower()
    if requested in {"best", "max", "auto", "highest"}:
        return ordered[-1]
    match = re.search(r"\d+", requested)
    if not match:
        return ordered[-1]
    target = int(match.group(0))
    lower_or_equal = [
        variant
        for variant in ordered
        if _variant_sort_key(variant)[0] <= target
    ]
    if lower_or_equal:
        return lower_or_equal[-1]
    return ordered[0]


def choose_audio_rendition(
    renditions: list[HLSRendition], group_id: str
) -> HLSRendition | None:
    candidates = [
        rendition
        for rendition in renditions
        if rendition.media_type == "AUDIO"
        and rendition.group_id == group_id
        and rendition.uri
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda item: (not item.default, not item.autoselect, item.name))
    return candidates[0]


def _title_from_session_data(data: dict[str, str]) -> str:
    for key, value in data.items():
        if "title" in key.lower() and value.strip():
            return value.strip()
    return ""


class HLSResolver:
    def __init__(self, client: HLSClient) -> None:
        self.client = client

    def _load_media(self, url: str) -> MediaPlaylist:
        text, effective_url = self.client.fetch_text_with_url(url)
        parsed = parse_playlist(text, effective_url)
        if parsed.kind != "media" or not parsed.media:
            raise HLSError("预期媒体播放列表，实际收到主播放列表")
        parsed.media.url = effective_url
        return parsed.media

    def resolve(self, url: str, quality: str = "best") -> ResolvedHLS:
        start_url = validate_http_url(url)
        initial_text, effective_url = self.client.fetch_text_with_url(start_url)
        initial = parse_playlist(initial_text, effective_url)
        title = _title_from_session_data(initial.session_data)

        if initial.kind == "media" and initial.media:
            return ResolvedHLS(
                manifest_url=start_url,
                title=title,
                variants=[],
                selected_variant=None,
                tracks=[TrackPlan(kind="video", playlist=initial.media)],
                is_live=initial.media.is_live,
            )

        variant = choose_variant(initial.variants, quality)
        video_playlist = self._load_media(variant.uri)
        tracks = [TrackPlan(kind="video", playlist=video_playlist)]

        audio = choose_audio_rendition(initial.renditions, variant.audio_group)
        if audio:
            audio_playlist = self._load_media(audio.uri)
            tracks.append(TrackPlan(kind="audio", playlist=audio_playlist))

        return ResolvedHLS(
            manifest_url=start_url,
            title=title,
            variants=initial.variants,
            selected_variant=variant,
            tracks=tracks,
            is_live=any(track.playlist.is_live for track in tracks),
        )

    def inspect(self, url: str, quality: str = "best") -> dict:
        resolved = self.resolve(url, quality)
        audio_track = next(
            (track for track in resolved.tracks if track.kind == "audio"), None
        )
        return {
            "title": resolved.title,
            "duration": resolved.duration,
            "resolution": resolved.resolution,
            "width": resolved.width,
            "height": resolved.height,
            "hdr": resolved.hdr,
            "isLive": resolved.is_live,
            "segmentCount": resolved.segment_count,
            "variantCount": len(resolved.variants),
            "variants": [
                {
                    "resolution": variant.resolution or "AUTO",
                    "bandwidth": variant.bandwidth,
                    "codecs": variant.codecs,
                    "audio": bool(variant.audio_group),
                }
                for variant in sorted(resolved.variants, key=_variant_sort_key)
            ],
            "audioSegments": len(audio_track.playlist.segments) if audio_track else 0,
            "sourceType": "hls",
            "inspectedAt": utc_now(),
        }


def iter_concat_items(track: TrackPlan) -> Iterator[HLSSegment | HLSMap]:
    last_map: HLSMap | None = None
    for segment in track.playlist.segments:
        if segment.gap:
            continue
        if segment.init_map and (
            last_map is None or segment.init_map.identity != last_map.identity
        ):
            yield segment.init_map
            last_map = segment.init_map
        yield segment

