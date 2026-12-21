"""One-shot listener for the browser's return from sign-in (contract §2.1)."""

from __future__ import annotations

import hmac
import queue
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from league_cast_assist.hub.errors import SIGN_IN_CANCELLED, SIGN_IN_FAILED, HubError

TIMEOUT_SECONDS = 300
_PAGE = (
    '<!doctype html><html lang="en"><meta charset="utf-8"><title>LeagueCastAssist</title>'
    '<body style="font-family:sans-serif;margin:3em"><p>{}</p></body></html>'
)


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    timeout = 10

    def do_GET(self) -> None:  # noqa: N802
        url = urlsplit(self.path)
        if url.path != "/callback" or not self.server.take():
            self.send_error(404)
            return
        query = parse_qs(url.query)
        code, state = (query.get(key, [""])[0] for key in ("code", "state"))
        good = bool(code) and hmac.compare_digest(state.encode(), self.server.state.encode())
        text = (
            "Signed in. You can close this tab."
            if good
            else "This sign-in link is not valid. Go back to LeagueCastAssist and try again."
        )
        body = _PAGE.format(text).encode()
        try:
            self.send_response(200 if good else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        finally:
            self.server.result.put((code, state))

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Silent: the request line holds the sign-in code."""


class _Server(ThreadingHTTPServer):
    # Threads, because browsers open spare connections that never send a request.
    daemon_threads = True
    # On Windows, address reuse would let another program listen on the same port.
    allow_reuse_address = False

    def __init__(self, state: str) -> None:
        self.state = state
        self.result: queue.Queue[tuple[str, str]] = queue.Queue()
        self._taken = False
        self._take_lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), _Handler)

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def take(self) -> bool:
        """True for the first callback only."""
        with self._take_lock:
            first, self._taken = not self._taken, True
            return first

    def handle_error(self, request: object, client_address: object) -> None:
        """Silent: a browser that hangs up is not worth a traceback on stderr."""


class LoopbackListener:
    """Context manager; listens from construction until exit."""

    def __init__(self, state: str) -> None:
        self._server = _Server(state)
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
        )
        self._thread.start()

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._server.server_address[:2]
        return str(host), int(port)

    def wait(self, cancelled: threading.Event, timeout: float = TIMEOUT_SECONDS) -> tuple[str, str]:
        """The callback's ``(code, state)``. The caller must check ``state``."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cancelled.is_set():
                raise HubError(0, SIGN_IN_CANCELLED, "Sign-in was cancelled.")
            try:
                return self._server.result.get(timeout=0.1)
            except queue.Empty:
                continue
        raise HubError(0, SIGN_IN_FAILED, "Sign-in timed out. Try again.")

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    def __enter__(self) -> LoopbackListener:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
