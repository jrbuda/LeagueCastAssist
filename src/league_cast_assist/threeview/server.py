"""The three-lane feed as a page for an OBS Browser Source, on this PC only. No Qt.

The page asks this server for everything, and this server adds the credential, so that OBS
never sees one. Only the video itself comes to the page straight from the media server, by
WebRTC (contract §11.3).
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from league_cast_assist.hub.errors import HubError
from league_cast_assist.net import options

HOST = "127.0.0.1"
PAGE = "/threeview"
PAGES_DIR = Path(__file__).resolve().parent / "pages"
SDP = "application/sdp"
MAX_OFFER = 64 * 1024  # bytes; a real one has a few thousand
ASK_EVERY = 4.0  # seconds; the page looks every three
REPORT_FOR = 10.0  # seconds that the page's word about its picture counts
TIMEOUT = httpx.Timeout(15, connect=5)  # the media server may have to wait for the feed


def page_address(port: int) -> str:
    return f"http://{HOST}:{port}{PAGE}"


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    protocol_version = "HTTP/1.1"  # one connection for the many small pieces of video
    timeout = 60

    def do_GET(self) -> None:  # noqa: N802
        url = urlsplit(self.path)
        if not self._from_this_pc():
            self._answer(403)
        elif url.path == PAGE:
            page = (PAGES_DIR / "threeview.html").read_bytes()
            self._answer(200, page, "text/html; charset=utf-8")
        elif url.path == f"{PAGE}/live":
            self.server.feed.report(parse_qs(url.query).get("picture", [""])[0])
            live = json.dumps({"live": self.server.feed.live()}).encode()
            self._answer(200, live, "application/json")
        else:
            self._answer(404)

    def do_POST(self) -> None:  # noqa: N802
        """The page's WebRTC offer (WHEP); the media server's answer goes back."""
        length = self.headers.get("Content-Length", "")
        size = int(length) if length.isdecimal() else 0
        # Read also what is refused: closing on unread data would cut the answer off.
        offer = self.rfile.read(min(size, 2 * MAX_OFFER))
        # A web page elsewhere cannot send this content type without being refused first.
        if not self._from_this_pc() or self.headers.get("Content-Type") != SDP:
            status, body = 403, b""
        elif self.path != f"{PAGE}/whep":
            status, body = 404, b""
        elif not 0 < size <= MAX_OFFER:
            status, body = 400, b""
        else:
            status, body = self.server.feed.connect(offer)
        if size > 2 * MAX_OFFER:
            self.close_connection = True
        self._answer(status, body, SDP)

    def _from_this_pc(self) -> bool:
        """Any other name is a web page that pointed its own name at this PC."""
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            return False
        port = self.server.server_address[1]
        return self.headers.get("Host") in (f"{HOST}:{port}", f"localhost:{port}")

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
        """Silent: the page asks every few seconds."""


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
        self._http = http or httpx.Client(**options())
        self._clock = clock
        self._lock = threading.Lock()
        self._known: dict[str, Any] | None = None  # the last answer, with the credential
        self._asked = -ASK_EVERY
        self._picture, self._reported = "", -REPORT_FOR

    def report(self, picture: str) -> None:
        self._picture, self._reported = picture, self._clock()

    @property
    def blocked(self) -> bool:
        """The page in OBS says that the media server agreed, but no video arrives."""
        return self._picture == "blocked" and self._clock() - self._reported < REPORT_FOR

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

    def connect(self, offer: bytes) -> tuple[int, bytes]:
        known = self._known
        if known is None:
            return 404, b""
        try:
            answer = self._http.post(
                str(known["program"]["whep_url"]),
                content=offer,
                headers={"Authorization": str(known["authorization"]), "Content-Type": SDP},
                timeout=TIMEOUT,
            )
        except (httpx.HTTPError, httpx.InvalidURL):
            return 502, b""
        if answer.status_code != 201:  # its text may tell more than OBS needs to know
            return 404 if answer.status_code == 404 else 502, b""
        return 201, answer.content

    def close(self) -> None:
        self._http.close()


class FeedServer:
    """Listens between ``start`` and ``stop``. ``error`` says why it does not."""

    def __init__(self, feed: Feed) -> None:
        self._feed = feed
        self._server: _Server | None = None
        self.error = ""

    @property
    def blocked(self) -> bool:
        return self._feed.blocked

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
                "Choose another port in the settings, under Account → Advanced."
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
