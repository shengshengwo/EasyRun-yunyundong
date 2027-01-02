"""本地 HTTP 服务：仅监听 127.0.0.1，API + 静态资源，不包含业务逻辑。"""
from __future__ import annotations

import http.server
import json
import mimetypes
import sys
import traceback
import urllib.parse
from pathlib import Path
from typing import Any

from ..api import WorkbenchAPI
from ..errors import AppError, ValidationError

STATIC_DIR = Path(__file__).resolve().parent / "static"
# 一张 8 MB 的照片转成 Base64 后约 10.7 MB，留出 JSON 封装余量。
MAX_BODY_BYTES = 12 * 1024 * 1024
FACE_IMAGE_PREFIX = "/api/faces/image/"


class WorkbenchHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], api: WorkbenchAPI,
                 static_dir: Path = STATIC_DIR) -> None:
        self.api = api
        self.static_dir = Path(static_dir).resolve()
        super().__init__(address, WorkbenchHandler)


class WorkbenchHandler(http.server.BaseHTTPRequestHandler):
    server: WorkbenchHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_bytes(self, status: int, data: bytes, content_type: str,
                    extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
            "base-uri 'none'; frame-ancestors 'none'",
        )
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, data, "application/json; charset=utf-8",
                         {"Cache-Control": "no-store"})

    def _send_result(self, status: int, result: dict[str, Any]) -> None:
        self._send_json(status, {"ok": True, "data": result})

    def _send_error(self, error: AppError) -> None:
        self._send_json(error.status, {
            "ok": False, "error": {"code": error.code, "message": error.message},
        })

    def _handle_api_error(self, exc: Exception) -> None:
        if isinstance(exc, AppError):
            self._send_error(exc)
            return
        traceback.print_exc(file=sys.stderr)
        self._send_error(AppError("服务内部错误，请查看终端日志", code="internal_error", status=500))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        try:
            if parsed.path.startswith(FACE_IMAGE_PREFIX):
                photo_id = urllib.parse.unquote(parsed.path[len(FACE_IMAGE_PREFIX):])
                data, content_type = self.server.api.face_image(photo_id)
                self._send_bytes(200, data, content_type, {"Cache-Control": "no-store"})
                return
            if parsed.path.startswith("/api/"):
                query = urllib.parse.parse_qs(parsed.query)
                result = self.server.api.handle("GET", parsed.path, query)
                self._send_result(200, result)
                return
            self._serve_static(parsed.path)
        except Exception as exc:
            self._handle_api_error(exc)

    def _serve_static(self, request_path: str) -> None:
        relative = urllib.parse.unquote(request_path).lstrip("/") or "index.html"
        candidate = (self.server.static_dir / relative).resolve()
        static_dir = self.server.static_dir
        if candidate != static_dir and static_dir not in candidate.parents:
            self._send_error(AppError("资源不存在", code="not_found", status=404))
            return
        if not candidate.is_file():
            self._send_error(AppError("资源不存在", code="not_found", status=404))
            return
        content_type = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
        if candidate.suffix == ".js":
            content_type = "text/javascript; charset=utf-8"
        elif content_type.startswith("text/"):
            content_type += "; charset=utf-8"
        data = candidate.read_bytes()
        self._send_bytes(200, data, content_type, {"Cache-Control": "no-cache"})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        try:
            length_header = self.headers.get("Content-Length") or "0"
            try:
                length = int(length_header)
            except ValueError as exc:
                raise ValidationError("Content-Length 无效") from exc
            if length < 0 or length > MAX_BODY_BYTES:
                raise AppError("请求体过大", code="payload_too_large", status=413)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValidationError("请求体不是有效 JSON") from exc
            if not isinstance(body, dict):
                raise ValidationError("请求体必须是 JSON 对象")
            result = self.server.api.handle("POST", parsed.path,
                                            urllib.parse.parse_qs(parsed.query), body)
            self._send_result(200, result)
        except Exception as exc:
            self._handle_api_error(exc)
