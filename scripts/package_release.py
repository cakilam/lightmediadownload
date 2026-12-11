from __future__ import annotations

import tarfile
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
RELEASE = ROOT / "release"
FILES = [
    ".dockerignore",
    ".env.example",
    ".gitignore",
    "Dockerfile",
    "docker-compose.yml",
    "docker-compose.hub.yml",
    "docker-entrypoint.sh",
    "app.py",
    "README.md",
    "LICENSE",
    "THIRD_PARTY_NOTICES.md",
    "data/.gitkeep",
    "downloads/.gitkeep",
]
DIRECTORIES = ["lightmedia", "web", "screenshots"]
SKIP_PARTS = {"__pycache__", ".git", "tests", "release", "data", "downloads"}


def release_files() -> list[Path]:
    paths = [ROOT / item for item in FILES]
    for directory in DIRECTORIES:
        paths.extend(path for path in (ROOT / directory).rglob("*") if path.is_file())
    result: list[Path] = []
    for path in paths:
        if not path.is_file():
            continue
        relative = path.relative_to(ROOT)
        if any(part in SKIP_PARTS for part in relative.parts[:-1]):
            continue
        if path.suffix == ".pyc" or "__pycache__" in path.parts:
            continue
        result.append(path)
    return sorted(set(result), key=lambda item: item.relative_to(ROOT).as_posix())


def add_zip(path: Path, target: zipfile.ZipFile) -> None:
    relative = path.relative_to(ROOT).as_posix()
    info = zipfile.ZipInfo.from_file(path, relative)
    info.compress_type = zipfile.ZIP_DEFLATED
    mode = 0o755 if path.name == "docker-entrypoint.sh" else 0o644
    info.external_attr = (0o100000 | mode) << 16
    with path.open("rb") as source:
        target.writestr(info, source.read())


def add_tar(path: Path, target: tarfile.TarFile) -> None:
    relative = path.relative_to(ROOT).as_posix()
    info = target.gettarinfo(str(path), arcname=relative)
    info.mode = 0o755 if path.name == "docker-entrypoint.sh" else 0o644
    with path.open("rb") as source:
        target.addfile(info, source)


def main() -> None:
    RELEASE.mkdir(parents=True, exist_ok=True)
    files = release_files()
    zip_path = RELEASE / "lightmediadownload-docker.zip"
    tar_path = RELEASE / "lightmediadownload-docker.tar.gz"
    with zipfile.ZipFile(
        zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as archive:
        for path in files:
            add_zip(path, archive)
    with tarfile.open(tar_path, "w:gz") as archive:
        for path in files:
            add_tar(path, archive)
    print(f"{zip_path} {zip_path.stat().st_size}")
    print(f"{tar_path} {tar_path.stat().st_size}")


if __name__ == "__main__":
    main()

