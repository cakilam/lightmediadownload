from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


@dataclass(frozen=True)
class Settings:
    app_name: str
    version: str
    base_dir: Path
    web_dir: Path
    data_dir: Path
    download_dir: Path
    work_dir: Path
    thumbnail_dir: Path
    database_path: Path
    host: str
    port: int
    access_token: str
    max_active_tasks: int
    default_concurrency: int
    max_segment_concurrency: int
    request_timeout: int
    insecure_tls: bool
    keep_segments: bool
    ffmpeg_bin: str
    ffprobe_bin: str
    openssl_bin: str
    default_user_agent: str


def load_settings() -> Settings:
    base_dir = Path(__file__).resolve().parent.parent
    data_dir = Path(os.getenv("LMD_DATA_DIR", str(base_dir / "data"))).resolve()
    download_dir = Path(
        os.getenv("LMD_DOWNLOAD_DIR", str(data_dir / "downloads"))
    ).resolve()
    work_dir = Path(os.getenv("LMD_WORK_DIR", str(data_dir / "work"))).resolve()
    thumbnail_dir = Path(
        os.getenv("LMD_THUMBNAIL_DIR", str(data_dir / "thumbnails"))
    ).resolve()
    default_user_agent = os.getenv(
        "LMD_USER_AGENT",
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
    )

    for directory in (data_dir, download_dir, work_dir, thumbnail_dir):
        directory.mkdir(parents=True, exist_ok=True)

    return Settings(
        app_name="Lightmediadownloader",
        version="1.0.0",
        base_dir=base_dir,
        web_dir=base_dir / "web",
        data_dir=data_dir,
        download_dir=download_dir,
        work_dir=work_dir,
        thumbnail_dir=thumbnail_dir,
        database_path=Path(
            os.getenv("LMD_DATABASE_PATH", str(data_dir / "lightmedia.db"))
        ).resolve(),
        host=os.getenv("LMD_HOST", "0.0.0.0"),
        port=_env_int("LMD_PORT", 18765, 1, 65535),
        access_token=os.getenv("LMD_ACCESS_TOKEN", "").strip(),
        max_active_tasks=_env_int("LMD_MAX_ACTIVE_TASKS", 1, 1, 8),
        default_concurrency=_env_int("LMD_DEFAULT_CONCURRENCY", 8, 1, 32),
        max_segment_concurrency=_env_int(
            "LMD_MAX_SEGMENT_CONCURRENCY", 32, 1, 64
        ),
        request_timeout=_env_int("LMD_REQUEST_TIMEOUT", 45, 5, 300),
        insecure_tls=_env_bool("LMD_INSECURE_TLS", False),
        keep_segments=_env_bool("LMD_KEEP_SEGMENTS", False),
        ffmpeg_bin=os.getenv("LMD_FFMPEG_BIN", "ffmpeg"),
        ffprobe_bin=os.getenv("LMD_FFPROBE_BIN", "ffprobe"),
        openssl_bin=os.getenv("LMD_OPENSSL_BIN", "openssl"),
        default_user_agent=default_user_agent,
    )

