from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse


INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
CONTROL_CHAR = re.compile(r"[\x00-\x1f\x7f]")
HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
WINDOWS_RESERVED = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def validate_http_url(value: str) -> str:
    url = (value or "").strip()
    if not url:
        raise ValueError("请输入 M3U8 地址")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("仅支持 http 或 https 地址")
    if not parsed.netloc:
        raise ValueError("链接缺少有效域名")
    return url


def clean_header_value(value: object, field_name: str) -> str:
    if value is None:
        return ""
    text = str(value)
    if CONTROL_CHAR.search(text):
        raise ValueError(f"{field_name} 含有非法控制字符")
    return text.strip()


def normalize_headers(raw: object) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("请求头格式无效")

    headers: dict[str, str] = {}
    for raw_name, raw_value in raw.items():
        name = str(raw_name).strip()
        if not HEADER_NAME.match(name):
            raise ValueError(f"无效的请求头名称: {name}")
        value = clean_header_value(raw_value, name)
        if value:
            headers[name] = value
    return headers


def safe_filename(value: str, fallback: str = "video") -> str:
    text = unicodedata.normalize("NFKC", value or "")
    text = INVALID_FILENAME.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text:
        text = fallback
    stem = Path(text).stem.strip() or fallback
    suffix = Path(text).suffix[:12]
    if stem.lower() in WINDOWS_RESERVED:
        stem = f"_{stem}"
    stem = stem[:120].rstrip(" .")
    if not stem:
        stem = fallback
    return f"{stem}{suffix}"


def title_from_url(url: str) -> str:
    parsed = urlparse(url)
    path_name = Path(unquote(parsed.path)).name
    stem = Path(path_name).stem
    stem = re.sub(r"(?i)(_|-)index$", "", stem)
    if not stem or stem.lower() in {"index", "playlist", "master", "manifest"}:
        stem = parsed.hostname or "video"
    return safe_filename(stem, "video")


def ensure_extension(filename: str, extension: str) -> str:
    extension = extension.lower().lstrip(".")
    suffix = Path(filename).suffix.lower().lstrip(".")
    if suffix in {"mp4", "mkv", "ts", "webm", "mov"}:
        return filename
    return f"{filename}.{extension}"


def unique_path(directory: Path, filename: str) -> Path:
    candidate = directory / safe_filename(filename)
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for index in range(2, 10000):
        candidate = directory / f"{stem} ({index}){suffix}"
        if not candidate.exists():
            return candidate
    raise RuntimeError("无法生成唯一文件名")


def clear_directory(path: Path) -> None:
    if not path.exists():
        return
    for item in path.iterdir():
        if item.is_dir():
            clear_directory(item)
            item.rmdir()
        else:
            item.unlink(missing_ok=True)


def is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False

