from __future__ import annotations

import signal
import sys
import threading

from lightmedia.config import load_settings
from lightmedia.manager import TaskManager
from lightmedia.server import AppServer
from lightmedia.store import Database


def main() -> int:
    settings = load_settings()
    database = Database(settings.database_path)
    manager = TaskManager(settings, database)
    manager.start()

    try:
        server = AppServer((settings.host, settings.port), settings, manager)
    except OSError as exc:
        database.close()
        print(f"无法监听 {settings.host}:{settings.port}: {exc}", file=sys.stderr)
        return 1

    stop_event = threading.Event()

    def stop_server(*_: object) -> None:
        if stop_event.is_set():
            return
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, stop_server)
    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, stop_server)

    print(
        f"{settings.app_name} {settings.version} listening on "
        f"http://{settings.host}:{settings.port}",
        flush=True,
    )
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        stop_server()
    finally:
        server.server_close()
        manager.shutdown()
        database.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

