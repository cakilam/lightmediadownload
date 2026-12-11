from __future__ import annotations

import hmac
import json
import mimetypes
import re
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from .config import Settings
from .hls import HLSError
from .manager import TaskConflict, TaskManager
from .sites import YTDLPError


STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8", "no-cache"),
    "/index.html": ("index.html", "text/html; charset=utf-8", "no-cache"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8", "public, max-age=3600"),
    "/app.js": (
        "app.js",
        "application/javascript; charset=utf-8",
        "public, max-age=3600",
    ),
    "/favicon.svg": ("favicon.svg", "image/svg+xml", "public, max-age=86400"),
}

TASK_ROUTE = re.compile(
    r"^/api/tasks/([a-f0-9]{12})(?:/(thumbnail|retry|cancel))?$"
)


class AppServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        settings: Settings,
        manager: TaskManager,
    ) -> None:
        self.settings = settings
        self.manager = manager
        super().__init__(server_address, AppHandler)


class AppHandler(BaseHTTPRequestHandler):
    server: AppServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"[http] {self.address_string()} {fmt % args}", flush=True)

    def _send_common_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: blob:; "
            "media-src 'self' blob:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
            "connect-src 'self'; object-src 'none'; base-uri 'none'; "
            "frame-ancestors 'none'",
        )

    def _json(
        self,
        payload: Any,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self._send_common_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _error(self, status: int, message: str) -> None:
        self._json({"error": message}, status=status)

    def _read_json(self) -> dict[str, Any]:
        raw_length = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ValueError("无效的 Content-Length") from exc
        if length <= 0:
            return {}
        if length > 1024 * 1024:
            raise ValueError("请求体过大")
        body = self.rfile.read(length)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("JSON 请求格式无效") from exc
        if not isinstance(payload, dict):
            raise ValueError("JSON 请求必须是对象")
        return payload

    def _query(self) -> dict[str, list[str]]:
        return parse_qs(urlsplit(self.path).query, keep_blank_values=True)

    def _path(self) -> str:
        return unquote(urlsplit(self.path).path)

    def _authorized(self) -> bool:
        expected = self.server.settings.access_token
        if not expected:
            return True
        authorization = self.headers.get("Authorization", "")
        provided = ""
        if authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip()
        if not provided:
            provided = self._query().get("token", [""])[0]
        return bool(provided) and hmac.compare_digest(provided, expected)

    def do_GET(self) -> None:
        path = self._path()
        if path == "/api/health":
            self._json(
                {
                    "status": "ok",
                    "app": self.server.settings.app_name,
                    "version": self.server.settings.version,
                }
            )
            return
        if path in STATIC_FILES:
            try:
                self._serve_static(path)
            except FileNotFoundError:
                self._error(404, "静态文件不存在")
            return
        if path.startswith("/fonts/"):
            try:
                self._serve_public_asset(path)
            except FileNotFoundError:
                self._error(404, "字体文件不存在")
            return
        if not self._authorized():
            self._error(401, "需要访问令牌")
            return
        try:
            if path == "/api/bootstrap":
                self._json(self.server.manager.bootstrap())
                return
            if path == "/api/tasks":
                limit = int(self._query().get("limit", ["100"])[0])
                self._json({"tasks": self.server.manager.list_tasks(limit)})
                return
            if path == "/api/files":
                self._json({"files": self.server.manager.list_files()})
                return
            if path == "/api/stats":
                self._json(
                    {
                        "stats": self.server.manager.database.stats(),
                        "storage": self.server.manager.storage_info(),
                    }
                )
                return
            if path == "/api/system":
                self._json(
                    {
                        "engine": self.server.manager.engine_info(refresh=True),
                        "storage": self.server.manager.storage_info(),
                    }
                )
                return

            task_match = TASK_ROUTE.match(path)
            if task_match:
                self._handle_task_get(*task_match.groups())
                return
            if path.startswith("/api/files/"):
                self._handle_file_get(path[len("/api/files/") :])
                return
            self._error(404, "路径不存在")
        except FileNotFoundError:
            self._error(404, "文件不存在")
        except KeyError as exc:
            self._error(404, str(exc).strip("'"))
        except ValueError as exc:
            self._error(400, str(exc))
        except HLSError as exc:
            self._error(422, str(exc))
        except YTDLPError as exc:
            self._error(422, str(exc))
        except TaskConflict as exc:
            self._error(409, str(exc))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as exc:
            traceback.print_exc()
            self._error(500, f"服务器错误: {exc}")

    def do_POST(self) -> None:
        if not self._authorized():
            self._error(401, "需要访问令牌")
            return
        path = self._path()
        try:
            if path == "/api/tasks":
                payload = self._read_json()
                task = self.server.manager.create_task(payload)
                self._json({"task": task}, status=201)
                return
            if path == "/api/inspect":
                payload = self._read_json()
                self._json({"media": self.server.manager.inspect(payload)})
                return
            task_match = TASK_ROUTE.match(path)
            if task_match:
                task_id, action = task_match.groups()
                if action == "cancel":
                    self._json({"task": self.server.manager.cancel_task(task_id)})
                    return
                if action == "retry":
                    self._json({"task": self.server.manager.retry_task(task_id)})
                    return
            self._error(404, "路径不存在")
        except KeyError as exc:
            self._error(404, str(exc).strip("'"))
        except ValueError as exc:
            self._error(400, str(exc))
        except HLSError as exc:
            self._error(422, str(exc))
        except YTDLPError as exc:
            self._error(422, str(exc))
        except TaskConflict as exc:
            self._error(409, str(exc))
        except Exception as exc:
            traceback.print_exc()
            self._error(500, f"服务器错误: {exc}")

    def do_DELETE(self) -> None:
        if not self._authorized():
            self._error(401, "需要访问令牌")
            return
        path = self._path()
        try:
            task_match = TASK_ROUTE.match(path)
            if task_match and not task_match.group(2):
                payload = self._read_json()
                self.server.manager.delete_task(
                    task_match.group(1),
                    delete_file=bool(payload.get("deleteFile")),
                )
                self._json({"ok": True})
                return
            if path.startswith("/api/files/"):
                name = path[len("/api/files/") :]
                self.server.manager.delete_file(name)
                self._json({"ok": True})
                return
            self._error(404, "路径不存在")
        except FileNotFoundError:
            self._error(404, "文件不存在")
        except KeyError as exc:
            self._error(404, str(exc).strip("'"))
        except TaskConflict as exc:
            self._error(409, str(exc))
        except Exception as exc:
            traceback.print_exc()
            self._error(500, f"服务器错误: {exc}")

    def do_HEAD(self) -> None:
        self.do_GET()

    def _handle_task_get(self, task_id: str, action: str | None) -> None:
        if action == "thumbnail":
            path = self.server.manager.thumbnail_for_task(task_id)
            self._send_file(path, inline=True, cache_control="private, max-age=3600")
            return
        if action:
            self._error(404, "路径不存在")
            return
        self._json({"task": self.server.manager.get_task(task_id)})

    def _handle_file_get(self, raw_name: str) -> None:
        name = Path(unquote(raw_name)).name
        if not name or name != unquote(raw_name):
            raise FileNotFoundError(raw_name)
        path = self.server.manager.resolve_download_file(name)
        inline = self._query().get("inline", ["0"])[0] in {"1", "true", "yes"}
        self._send_file(path, inline=inline)

    def _serve_static(self, route: str) -> None:
        filename, content_type, cache = STATIC_FILES[route]
        path = (self.server.settings.web_dir / filename).resolve()
        if (
            not path.is_file()
            or path.parent != self.server.settings.web_dir.resolve()
        ):
            raise FileNotFoundError(filename)
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self._send_common_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _serve_public_asset(self, route: str) -> None:
        root = (self.server.settings.web_dir / "fonts").resolve()
        relative = route.lstrip("/")
        path = (self.server.settings.web_dir / relative).resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise FileNotFoundError(route) from exc
        if not path.is_file():
            raise FileNotFoundError(route)
        body = path.read_bytes()
        if path.suffix.lower() == ".woff2":
            content_type = "font/woff2"
        elif path.suffix.lower() == ".css":
            content_type = "text/css; charset=utf-8"
        else:
            content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self._send_common_headers()
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_file(
        self,
        path: Path,
        inline: bool,
        cache_control: str = "private, max-age=60",
    ) -> None:
        file_size = path.stat().st_size
        content_type = (
            mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        )
        disposition = "inline" if inline else "attachment"
        ascii_name = path.name.encode("ascii", "ignore").decode("ascii") or "video"
        content_disposition = (
            f'{disposition}; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(path.name)}"
        )
        range_header = self.headers.get("Range", "")
        start = 0
        end = file_size - 1
        status = 200
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if not match:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self._send_common_headers()
                self.end_headers()
                return
            first, second = match.groups()
            if not first and second:
                suffix = min(file_size, int(second))
                start = file_size - suffix
            else:
                start = int(first or "0")
                if second:
                    end = min(file_size - 1, int(second))
            if start < 0 or start >= file_size or end < start:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self._send_common_headers()
                self.end_headers()
                return
            status = 206

        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Disposition", content_disposition)
        self.send_header("Cache-Control", cache_control)
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self._send_common_headers()
        self.end_headers()
        if self.command == "HEAD":
            return
        remaining = length
        try:
            with path.open("rb") as handle:
                handle.seek(start)
                while remaining > 0:
                    chunk = handle.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

