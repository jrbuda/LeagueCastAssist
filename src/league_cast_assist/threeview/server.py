"""The three-lane feed as a page for an OBS Browser Source, on this PC only. No Qt.

The page asks this server for everything, and this server adds the credential, so that OBS
never sees one (contract §11.3).
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from league_cast_assist.hub.errors import HubError

HOST = "127.0.0.1"
PAGE = "/threeview"
PAGES_DIR = Path(__file__).resolve().parent / "pages"
FILES = {
    PAGE: ("threeview.html", "text/html; charset=utf-8"),
    f"{PAGE}/hls.min.js": ("hls.min.js", "text/javascript; charset=utf-8"),
}
VIDEO = f"{PAGE}/hls/"
VIDEO_FILE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9]+")
ASK_EVERY = 4.0  # seconds; the page looks every three
TIMEOUT = httpx.Timeout(20, connect=5)  # the media server holds a request until there is news


def page_address(port: int) -> str:
    return f"http://{HOST}:{port}{PAGE}"


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    protocol_version = "HTTP/1.1"  # one connection for the many small pieces of video
    timeout = 60

    def do_GET(self) -> None:  # noqa: N802
        url = urlsplit(self.path)
        port = self.server.server_address[1]
        # Any other name is a web page that pointed its own name at this PC.
        if self.headers.get("Host") not in (f"{HOST}:{port}", f"localhost:{port}"):
            self._answer(403)
        elif url.path in FILES:
            name, kind = FILES[url.path]
            self._answer(200, (PAGES_DIR / name).read_bytes(), kind)
        elif url.path == f"{PAGE}/live":
            live = json.dumps({"live": self.server.feed.live()}).encode()
            self._answer(200, live, "application/json")
        elif url.path.startswith(VIDEO) and VIDEO_FILE.fullmatch(url.path[len(VIDEO) :]):
            self._answer(*self.server.feed.video(url.path[len(VIDEO) :], url.query))
        else:
            self._answer(404)

    def _answer(self, status: int, body: bytes = b"", kind: str = "text/plain") -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            self.close_connection = True  # OBS hung up

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        """Silent: there are several requests a second."""


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows, address reuse would let another program listen on the same port.
    allow_reuse_address = False

    def __init__(self, port: int, feed: Feed) -> None:
        self.feed = feed
        super().__init__((HOST, port), _Handler)

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request: object, client_address: object) -> None:
        """Silent: OBS closing a connection is not worth a traceback on stderr."""


class Feed:
    """Gets the feed from the media server. ``ask`` is ``LeagueStreamClient.feed``."""

    def __init__(
        self,
        ask: Callable[[], dict[str, Any]],
        http: httpx.Client | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ask = ask
        self._http = http or httpx.Client()
        self._clock = clock
        self._lock = threading.Lock()
        self._known: dict[str, Any] | None = None  # the last answer, with the credential
        self._asked = -ASK_EVERY

    def live(self) -> bool:
        with self._lock:
            now = self._clock()
            if now - self._asked >= ASK_EVERY:
                self._asked = now
                try:
                    self._known = self._ask()
                except HubError as exc:
                    if not exc.transient:  # signed out, or no longer allowed to watch
                        self._known = None
            known = self._known
        return known is not None and bool(known["program"].get("live"))

    def video(self, name: str, query: str) -> tuple[int, bytes, str]:
        known = self._known
        if known is None:
            return 404, b"", "text/plain"
        folder = str(known["program"]["hls_url"]).rpartition("/")[0]
        try:
            answer = self._http.get(
                f"{folder}/{name}" + (f"?{query}" if query else ""),
                headers={"Authorization": str(known["authorization"])},
                follow_redirects=True,  # the media server starts every viewer with one
                timeout=TIMEOUT,
            )
        except (httpx.HTTPError, httpx.InvalidURL):
            return 502, b"", "text/plain"
        if not answer.is_success:  # its text may tell more than OBS needs to know
            return answer.status_code if answer.status_code == 404 else 502, b"", "text/plain"
        kind = answer.headers.get("Content-Type", "application/octet-stream")
        return 200, answer.content, kind

    def close(self) -> None:
        self._http.close()


class FeedServer:
    """Listens between ``start`` and ``stop``. ``error`` says why it does not."""

    def __init__(self, feed: Feed) -> None:
        self._feed = feed
        self._server: _Server | None = None
        self.error = ""

    @property
    def port(self) -> int | None:
        return self._server.server_address[1] if self._server else None

    def start(self, port: int) -> None:
        if self.port == port:
            return
        self.stop()
        try:
            self._server = _Server(port, self._feed)
        except OSError:
            self.error = (
                f"Port {port} on this PC is taken by another program, so OBS cannot get the feed. "
                "Choose another port in the settings, on the Hub tab."
            )
            return
        threading.Thread(
            target=self._server.serve_forever, name="threeview-feed", daemon=True
        ).start()

    def stop(self) -> None:
        self.error = ""
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()

    def close(self) -> None:
        self.stop()
        self._feed.close()
