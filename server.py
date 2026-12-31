"""Dual-port HTTP + SSE server for Jundle.

- Private port (default 8088, exposed via Tailscale Serve):
    /play, full static assets, /data/* (with HTTP 206 Range), POST /api/state,
    GET /api/state, GET /api/events, plus /view preview.
- Public port (default 8089, exposed via Cloudflare Tunnel):
    STRICTLY read-only /view display + allowlisted viewer assets +
    GET /api/state + GET /api/events. No /play, no /data/*, no write API.
"""

from __future__ import annotations

import json
import mimetypes
import os
import queue
import re
import secrets
import signal
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

WEB_DIR = Path(os.environ.get("BANDLE_WEB_DIR", Path(__file__).resolve().parent / "web")).resolve()
HOST = os.environ.get("BANDLE_HOST", "0.0.0.0")
PRIVATE_PORT = int(os.environ.get("BANDLE_PRIVATE_PORT", "8088"))
PUBLIC_PORT = int(os.environ.get("BANDLE_PUBLIC_PORT", "8089"))

MAX_STATE_BYTES = 65_536
SSE_HEARTBEAT_SEC = 20.0
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")

# Public port serves ONLY the files required to render /view (zero leak of /play, audio or catalog).
PUBLIC_STATIC_ALLOWLIST = frozenset({
    "/view.css",
    "/view.js",
    "/style.css",
    "/icon.svg",
    "/icon-192.png",
    "/icons/drums.svg",
    "/icons/bass.svg",
    "/icons/guitar.svg",
    "/icons/piano.svg",
    "/icons/keys_guitar.svg",
    "/icons/other.svg",
    "/icons/vocals.svg",
})

mimetypes.add_type("audio/mp4", ".m4a")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("application/manifest+json", ".webmanifest")


class LiveHub:
    """In-memory live game state and SSE fan-out.

    ponytail: Thread-per-SSE-client with a single lock; solid for car/party scale
    (~1-100 viewers). Upgrade path for thousands of viewers: asyncio/aiohttp or Redis pub/sub.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._boot_id: str = secrets.token_hex(4)
        self._state: dict | None = None
        self._updated_mono: float = 0.0
        self._seq: int = 0
        self._clients: set[queue.Queue[str]] = set()

    def _serialize(self, state: dict | None, updated_mono: float, seq: int) -> str:
        age_ms = max(0, int((time.monotonic() - updated_mono) * 1000)) if state is not None else 0
        payload = {"bootId": self._boot_id, "seq": seq, "ageMs": age_ms, "state": state}
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    def snapshot_json(self) -> str:
        with self._lock:
            return self._serialize(self._state, self._updated_mono, self._seq)

    def viewer_count(self) -> int:
        with self._lock:
            return len(self._clients)

    def update(self, new_state: dict) -> int:
        with self._lock:
            self._state = new_state
            self._updated_mono = time.monotonic()
            self._seq += 1
            msg = self._serialize(self._state, self._updated_mono, self._seq)
            clients = list(self._clients)

        for q in clients:
            try:
                q.put_nowait(msg)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    pass
        return len(clients)

    def subscribe(self) -> tuple[queue.Queue[str], str]:
        q: queue.Queue[str] = queue.Queue(maxsize=16)
        with self._lock:
            self._clients.add(q)
            initial = self._serialize(self._state, self._updated_mono, self._seq)
        return q, initial

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._clients.discard(q)


def _safe_resolve(rel_path: str) -> Path | None:
    if "\x00" in rel_path:
        return None
    clean = rel_path.lstrip("/")
    if not clean:
        return None
    try:
        candidate = (WEB_DIR / clean).resolve()
    except OSError:
        return None
    if not candidate.is_relative_to(WEB_DIR) or not candidate.is_file():
        return None
    return candidate


def _cache_control_for(url_path: str) -> str:
    if url_path in ("/sw.js", "/data/catalog.json", "/play", "/view", "/index.html", "/view.html"):
        return "no-cache, no-store, must-revalidate"
    if url_path.startswith("/data/tracks/") or url_path.startswith("/data/full/"):
        return "public, max-age=31536000, immutable"
    return "no-cache"


def make_handler(hub: LiveHub, *, public_only: bool):
    class BandleHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:
            if os.environ.get("BANDLE_QUIET") == "1":
                return
            tag = "public" if public_only else "private"
            sys.stderr.write(f"[{tag}] {self.address_string()} - {format % args}\n")

        def _send_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")

        def _send_json(self, status: int, body: str | bytes) -> None:
            raw = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(status)
            self._send_security_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_redirect(self, location: str) -> None:
            self.send_response(HTTPStatus.FOUND)
            self._send_security_headers()
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_not_found(self) -> None:
            body = b"Not Found"
            self.send_response(HTTPStatus.NOT_FOUND)
            self._send_security_headers()
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _serve_file(self, file_path: Path, url_path: str, head_only: bool = False) -> None:
            try:
                size = file_path.stat().st_size
            except OSError:
                self._send_not_found()
                return

            ctype, _ = mimetypes.guess_type(str(file_path))
            if not ctype:
                ctype = "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype = f"{ctype}; charset=utf-8"

            range_hdr = self.headers.get("Range")
            start = 0
            end = size - 1
            status = HTTPStatus.OK

            if range_hdr and size > 0:
                m = RANGE_RE.match(range_hdr.strip())
                if not m or (m.group(1) == "" and m.group(2) == ""):
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if m.group(1) == "":
                    suffix = int(m.group(2))
                    start = max(0, size - suffix)
                else:
                    start = int(m.group(1))
                    if m.group(2) != "":
                        end = min(size - 1, int(m.group(2)))
                if start >= size or start > end:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = HTTPStatus.PARTIAL_CONTENT

            length = (end - start + 1) if size > 0 else 0
            self.send_response(status)
            self._send_security_headers()
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", _cache_control_for(url_path))
            if status == HTTPStatus.PARTIAL_CONTENT:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Length", str(length))
            self.end_headers()

            if head_only or length == 0:
                return

            try:
                with file_path.open("rb") as f:
                    if start:
                        f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65_536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        def _serve_sse(self) -> None:
            self.close_connection = True
            q, initial = hub.subscribe()
            try:
                self.send_response(HTTPStatus.OK)
                self._send_security_headers()
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache, no-transform")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.end_headers()

                self.wfile.write(f"retry: 3000\ndata: {initial}\n\n".encode("utf-8"))
                self.wfile.flush()

                while True:
                    try:
                        msg = q.get(timeout=SSE_HEARTBEAT_SEC)
                        self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                    except queue.Empty:
                        # Named 'ping' event so EventSource clients can detect zombie/half-open sockets
                        self.wfile.write(b"event: ping\ndata: {}\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                hub.unsubscribe(q)

        def _handle_read(self, head_only: bool = False) -> None:
            url_path = urlsplit(self.path).path

            # Shared read-only live endpoints on both ports
            if url_path == "/api/state":
                if head_only:
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_json(HTTPStatus.OK, hub.snapshot_json())
                return

            if url_path == "/api/events" and not head_only:
                self._serve_sse()
                return

            if public_only:
                if url_path in ("/", "/view/"):
                    self._send_redirect("/view")
                    return
                if url_path == "/view":
                    target = _safe_resolve("view.html")
                    if target:
                        self._serve_file(target, "/view", head_only=head_only)
                    else:
                        self._send_not_found()
                    return
                if url_path in PUBLIC_STATIC_ALLOWLIST:
                    target = _safe_resolve(url_path)
                    if target:
                        self._serve_file(target, url_path, head_only=head_only)
                        return
                self._send_not_found()
                return

            # Private port (Tailscale): full /play app + /view preview + /data/*
            if url_path in ("/", "/play/"):
                self._send_redirect("/play")
                return
            if url_path == "/play":
                target = _safe_resolve("index.html")
                if target:
                    self._serve_file(target, "/play", head_only=head_only)
                    return
            if url_path == "/view/":
                self._send_redirect("/view")
                return
            if url_path == "/view":
                target = _safe_resolve("view.html")
                if target:
                    self._serve_file(target, "/view", head_only=head_only)
                    return

            target = _safe_resolve(url_path)
            if target:
                self._serve_file(target, url_path, head_only=head_only)
                return
            self._send_not_found()

        def do_GET(self) -> None:
            self._handle_read(head_only=False)

        def do_HEAD(self) -> None:
            self._handle_read(head_only=True)

        def do_POST(self) -> None:
            url_path = urlsplit(self.path).path
            if public_only or url_path != "/api/state":
                self.close_connection = True
                self._send_not_found()
                return

            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.close_connection = True
                self._send_json(HTTPStatus.BAD_REQUEST, '{"error":"invalid_length"}')
                return

            if length <= 0 or length > MAX_STATE_BYTES:
                self.close_connection = True
                self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, '{"error":"payload_size"}')
                return

            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json(HTTPStatus.BAD_REQUEST, '{"error":"invalid_json"}')
                return

            if not isinstance(data, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, '{"error":"object_required"}')
                return

            viewers = hub.update(data)
            self._send_json(HTTPStatus.OK, json.dumps({"ok": True, "viewers": viewers}))

    return BandleHandler


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def create_servers(
    host: str = HOST,
    private_port: int = PRIVATE_PORT,
    public_port: int = PUBLIC_PORT,
) -> tuple[ReusableThreadingHTTPServer, ReusableThreadingHTTPServer, LiveHub]:
    hub = LiveHub()
    priv = ReusableThreadingHTTPServer((host, private_port), make_handler(hub, public_only=False))
    pub = ReusableThreadingHTTPServer((host, public_port), make_handler(hub, public_only=True))
    return priv, pub, hub


def main() -> None:
    priv, pub, _ = create_servers()
    t_priv = threading.Thread(target=priv.serve_forever, daemon=True)
    t_pub = threading.Thread(target=pub.serve_forever, daemon=True)
    t_priv.start()
    t_pub.start()

    print(f"Jundle — Privé (/play, Tailscale)  : http://{HOST}:{PRIVATE_PORT}/play", flush=True)
    print(f"Jundle — Public (/view, Cloudflare): http://{HOST}:{PUBLIC_PORT}/view", flush=True)

    stop = threading.Event()

    def _on_signal(_signum, _frame) -> None:
        stop.set()

    signal.signal(signal.SIGINT, _on_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_signal)

    try:
        while not stop.is_set():
            stop.wait(0.5)
    finally:
        priv.shutdown()
        pub.shutdown()
        priv.server_close()
        pub.server_close()


if __name__ == "__main__":
    main()
