from __future__ import annotations

import json
import mimetypes
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from .api import StudioApi


class StudioHttpServer:
    def __init__(self, api: StudioApi, ui_dir: Path):
        self.api = api
        self.ui_dir = ui_dir
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address
        return f"http://{host}:{port}/"

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()

    def _handler(self):
        api = self.api
        ui_dir = self.ui_dir

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path == "/api/health":
                    self._json({"ok": True, "data": {"status": "ok"}})
                    return

                rel = unquote(parsed.path.lstrip("/")) or "index.html"
                target = (ui_dir / rel).resolve()
                if not str(target).startswith(str(ui_dir.resolve())) or not target.exists() or not target.is_file():
                    self.send_error(404)
                    return
                data = target.read_bytes()
                mime = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
                self.send_response(200)
                charset_types = {"application/javascript", "application/json", "image/svg+xml"}
                content_type = f"{mime}; charset=utf-8" if mime.startswith("text/") or mime in charset_types else mime
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                if not parsed.path.startswith("/api/"):
                    self.send_error(404)
                    return
                name = parsed.path.rsplit("/", 1)[-1]
                method = getattr(api, name, None)
                if not callable(method):
                    self._json({"ok": False, "error": f"Unknown API method: {name}"}, status=404)
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                    body = self.rfile.read(length).decode("utf-8") if length else "{}"
                    payload = json.loads(body or "{}")
                    args = payload.get("args") or []
                    if not isinstance(args, list):
                        args = [args]
                    result = method(*args)
                    self._json(result)
                except Exception as exc:
                    self._json({"ok": False, "error": str(exc)}, status=500)

            def _json(self, payload: dict[str, Any], status: int = 200) -> None:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return Handler
