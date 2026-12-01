"""Local HTTP (and optional WebSocket) compatibility server on 127.0.0.1:2606."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from ark_costruler.compat.api_protocol import (
    DEFAULT_API_HOST,
    DEFAULT_API_PORT,
    build_api_v2_snapshot,
    dispatch_api_command,
)
from ark_costruler.core.engine import RulerEngine


class CompatApiServer:
    """Zero-dependency local HTTP snapshot/command server compatible with ArknightsCostBarRuler.

    - ``GET /`` returns the API v2 snapshot JSON (identical to ArknightsCostBarRuler's HTTP fallback).
    - ``POST /`` accepts API v2 JSON commands (e.g. ``resetTimer``, ``toggleLapTimer``).
    - Note: Full WebSocket push on the same port can be wired via ``websockets`` / ``aiohttp``
      when optional extras are installed.
    """

    def __init__(
        self,
        engine: RulerEngine,
        *,
        host: str = DEFAULT_API_HOST,
        port: int = DEFAULT_API_PORT,
    ) -> None:
        self.engine = engine
        self.host = host
        self.port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def bound_port(self) -> int:
        if self._httpd is None:
            return self.port
        return int(self._httpd.server_address[1])

    def start(self) -> None:
        engine = self.engine

        class _Handler(BaseHTTPRequestHandler):
            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                self._send_json(200, build_api_v2_snapshot(engine))

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    cmd = json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError as exc:
                    self._send_json(400, {"type": "error", "ok": False, "error": str(exc)})
                    return
                result = dispatch_api_command(cmd, engine)
                self._send_json(200 if result.get("ok", True) else 400, result)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self._httpd = ThreadingHTTPServer((self.host, self.port), _Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="ark-costruler-compat-api",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
