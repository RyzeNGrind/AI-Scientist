"""OpenAI-compatible HTTP front for the council, with bearer-token auth."""

import hmac
import json
import os
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .core import Config, CouncilError, ask

MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_CONCURRENT = 4
MODEL_LANES = {"council": None, "council-private": "private", "council-public": "public"}


def load_token() -> str:
    """Read the bearer token from COUNCIL_SERVER_TOKEN_FILE or COUNCIL_SERVER_TOKEN."""
    token_file = os.environ.get("COUNCIL_SERVER_TOKEN_FILE")
    if token_file:
        try:
            with open(token_file, encoding="utf-8") as fh:
                token = fh.read().strip()
        except OSError as exc:
            raise CouncilError("server token file unreadable") from exc
    else:
        token = os.environ.get("COUNCIL_SERVER_TOKEN", "").strip()
    if not token:
        raise CouncilError("refusing to start: no server token configured")
    return token


class CouncilServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, cfg: Config, token: str, max_concurrent: int = MAX_CONCURRENT):
        super().__init__(address, Handler)
        self.cfg = cfg
        self.token = token.encode()
        self.slots = threading.BoundedSemaphore(max_concurrent)


class Handler(BaseHTTPRequestHandler):
    timeout = 30  # socket timeout for reading requests
    server_version = "council"
    sys_version = ""

    def log_message(self, format, *args):  # never log prompts, bodies or keys
        return

    def _send_json(self, status: int, obj: dict, headers: dict | None = None) -> None:
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        return hmac.compare_digest(header[len("Bearer "):].encode(), self.server.token)

    def _deny(self) -> None:
        self.close_connection = True  # request body, if any, is not read
        self._send_json(401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"})

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._send_json(200, {"ok": True})
        elif self.path == "/v1/models":
            if not self._authorized():
                return self._deny()
            data = [{"id": m, "object": "model", "owned_by": "council"} for m in MODEL_LANES]
            self._send_json(200, {"object": "list", "data": data})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            return self._send_json(404, {"error": "not found"})
        if not self._authorized():
            return self._deny()
        length = self.headers.get("Content-Length", "")
        if self.headers.get("Transfer-Encoding") or not length.isdigit():
            self.close_connection = True
            return self._send_json(411, {"error": "content-length required"})
        if int(length) > MAX_BODY_BYTES:
            self.close_connection = True
            return self._send_json(413, {"error": "request too large"})
        try:
            body = json.loads(self.rfile.read(int(length)))
        except ValueError:
            return self._send_json(400, {"error": "invalid JSON body"})
        if not isinstance(body, dict):
            return self._send_json(400, {"error": "invalid request body"})
        model = body.get("model")
        if not isinstance(model, str) or model not in MODEL_LANES:
            return self._send_json(404, {"error": "unknown model"})
        stream = body.get("stream") is True

        if not self.server.slots.acquire(blocking=False):
            return self._send_json(429, {"error": "busy"}, {"Retry-After": "5"})
        try:
            result = ask(body.get("messages"), MODEL_LANES[model], self.server.cfg)
        except ValueError:
            return self._send_json(400, {"error": "invalid messages"})
        except CouncilError:
            return self._send_json(502, {"error": "council unavailable"})
        except Exception:  # generic by design: no internals leak to clients
            return self._send_json(500, {"error": "internal error"})
        finally:
            self.server.slots.release()

        created = int(time.time())
        council = {
            "lane": result.lane,
            "reasons": result.reasons,
            "chair": result.chair,
            "answered": result.answered,
            "failed": result.failed,
            "rerouted": result.rerouted,
        }
        completion_id = "chatcmpl-" + uuid.uuid4().hex
        if stream:
            chunk = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "content": result.answer},
                    "finish_reason": "stop",
                }],
                "council": council,
            }
            payload = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self._send_json(200, {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": result.answer},
                "finish_reason": "stop",
            }],
            "council": council,
        })
