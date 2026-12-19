"""StaySync - Real-Time Journey-to-Stay Disruption Engine.

Zero external dependencies (Python 3.8+ standard library only).

RUN LOCALLY:
    python app.py
    Open http://localhost:8000

DEPLOY (Render / Railway / Fly.io / Docker):
    Reads PORT (default 8000), HOST (default 0.0.0.0), and DB_PATH from env.
    Optional STAYSYNC_API_KEY protects POST /api/disruption for external webhooks.

LIVE INTEGRATION POINT:
    curl -X POST http://localhost:8000/api/disruption \
      -H "Content-Type: application/json" \
      -d '{"mode":"flight","ref":"AI-865","status":"cancelled","weather":"fog","minutes":480}'
"""

from __future__ import annotations

import hmac
import json
import os
import queue
import signal
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from core import StaySyncStore, fetch_live_weather

START_TIME = time.time()
STATIC_INDEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "index.html")
STORE = StaySyncStore()


def _check_webhook_key(headers) -> bool:
    expected = os.environ.get("STAYSYNC_API_KEY", "").strip()
    if not expected:
        return True
    provided = headers.get("X-API-Key", "").strip()
    return hmac.compare_digest(expected, provided)


class StaySyncHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _set_common_headers(self, content_type: str, length: int | None = None, cache: str = "no-store") -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key")
        self.send_header("X-Content-Type-Options", "nosniff")
        if length is not None:
            self.send_header("Content-Length", str(length))

    def _send_json(self, code: int, payload: dict) -> None:
        data = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self._set_common_headers("application/json; charset=utf-8", len(data))
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, code: int, html: bytes) -> None:
        self.send_response(code)
        self._set_common_headers("text/html; charset=utf-8", len(html))
        self.end_headers()
        self.wfile.write(html)

    def _read_json(self) -> dict:
        raw_len = self.headers.get("Content-Length") or "0"
        length = int(raw_len)
        if length > 1024 * 256:
            raise ValueError("Payload too large")
        body = self.rfile.read(length) if length > 0 else b"{}"
        data = json.loads(body.decode("utf-8") or "{}")
        if not isinstance(data, dict):
            raise ValueError("Expected JSON object")
        return data

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._set_common_headers("text/plain", 0)
        self.end_headers()

    def _handle_sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

        sub = STORE.broker.subscribe()
        try:
            initial = json.dumps(STORE.snapshot())
            self.wfile.write(f"event: state\ndata: {initial}\n\n".encode("utf-8"))
            self.wfile.flush()
            while True:
                try:
                    ev_name, payload = sub.get(timeout=15)
                    msg = json.dumps(payload)
                    self.wfile.write(f"event: {ev_name}\ndata: {msg}\n\n".encode("utf-8"))
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            STORE.broker.unsubscribe(sub)

    def do_GET(self) -> None:
        path = urlparse(self.path).path

        if path in ("/health", "/api/health"):
            return self._send_json(
                200,
                {
                    "status": "ok",
                    "service": "staysync",
                    "uptime_sec": round(time.time() - START_TIME, 1),
                    "subscribers": STORE.broker.subscriber_count,
                    "db_path": STORE.db_path,
                    "auth_enabled": bool(os.environ.get("STAYSYNC_API_KEY", "").strip()),
                },
            )

        if path == "/api/state":
            return self._send_json(200, STORE.snapshot())

        if path == "/api/events":
            return self._handle_sse()

        if path in ("/", "/traveler", "/hotel", "/integrations", "/index.html"):
            try:
                with open(STATIC_INDEX, "rb") as f:
                    return self._send_html(200, f.read())
            except FileNotFoundError:
                return self._send_json(500, {"error": "UI asset missing"})

        return self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json()
        except (ValueError, TypeError) as exc:
            return self._send_json(400, {"error": f"bad json: {exc}"})

        try:
            if path == "/api/delay":
                snap = STORE.set_delay(
                    body.get("minutes", 0),
                    mode=body.get("mode"),
                    ref=body.get("ref"),
                    status=body.get("status"),
                    src=str(body.get("source") or "TRAVEL").upper()[:20],
                )
            elif path == "/api/disruption":
                if not _check_webhook_key(self.headers):
                    return self._send_json(401, {"error": "invalid or missing X-API-Key"})
                snap = STORE.apply_disruption(body)
            elif path == "/api/group":
                snap = STORE.set_group_size(body.get("size", 8))
            elif path == "/api/weather":
                if body.get("refresh"):
                    city = str(body.get("city") or STORE.state.get("city") or "Jaipur").strip()
                    try:
                        live = fetch_live_weather(city)
                        snap = STORE.set_weather(custom_weather=live, src="OPEN-METEO")
                    except Exception as exc:
                        return self._send_json(
                            502,
                            {
                                "error": f"Live weather unavailable: {exc}",
                                "hint": "Use preset conditions (clear, rain, fog, storm) when offline.",
                            },
                        )
                else:
                    snap = STORE.set_weather(condition=body.get("condition", "clear"))
            elif path == "/api/vote":
                snap = STORE.cast_vote(str(body.get("id", "")), voter=body.get("voter", "Guest"))
            elif path == "/api/simulate":
                snap = STORE.simulate_vote()
            elif path == "/api/ticket/ack":
                snap = STORE.ack_ticket(
                    str(body.get("id", "")),
                    status=str(body.get("status", "done")),
                    by=str(body.get("by", "Ops Desk")),
                )
            elif path == "/api/room/update":
                snap = STORE.update_room(str(body.get("room", "")), str(body.get("status", "ready")))
            elif path == "/api/scenario":
                snap = STORE.run_scenario(str(body.get("id", "on_time")))
            elif path == "/api/reset":
                snap = STORE.reset()
            else:
                return self._send_json(404, {"error": "not found"})
            return self._send_json(200, snap)
        except ValueError as exc:
            return self._send_json(400, {"error": str(exc)})
        except Exception as exc:
            return self._send_json(500, {"error": f"server error: {exc}"})

    def log_message(self, fmt: str, *args) -> None:
        if os.environ.get("STAYSYNC_LOG_REQUESTS", "0") == "1":
            sys.stdout.write(f"[HTTP] {self.address_string()} - {fmt % args}\n")
            sys.stdout.flush()

    def handle(self) -> None:
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError):
            pass


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def create_server(host: str | None = None, port: int | None = None) -> ReusableThreadingHTTPServer:
    bind_host = host or os.environ.get("HOST", "0.0.0.0")
    bind_port = int(port if port is not None else os.environ.get("PORT", "8000"))
    return ReusableThreadingHTTPServer((bind_host, bind_port), StaySyncHandler)


def main() -> None:
    server = create_server()
    host, port = server.server_address[:2]
    print(f"StaySync live engine listening on http://{host}:{port} (DB: {STORE.db_path})", flush=True)

    def _shutdown(signum, _frame):
        print(f"Shutting down StaySync (signal {signum})...", flush=True)
        server.shutdown()

    signal.signal(signal.SIGINT, _shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _shutdown)

    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
