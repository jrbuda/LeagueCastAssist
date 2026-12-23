"""The feed for OBS: what the server on this PC gives away, and to whom."""

from __future__ import annotations

import http.client
import logging
import socket

import httpx
import pytest

from league_cast_assist.hub.errors import UNREACHABLE, HubError
from league_cast_assist.threeview.server import Feed, FeedServer, page_address

SECRET = "Basic c2VjcmV0LWxvZ2lu"
FOLDER = "https://media.example/stream/hls/program"


class Media:
    """The portal's feed answer, and the media server behind it."""

    def __init__(self) -> None:
        self.now = 100.0
        self.live = True
        self.error: HubError | None = None
        self.asked = 0
        self.calls: list[httpx.Request] = []
        self.status = 200

    def ask(self) -> dict:
        self.asked += 1
        if self.error:
            raise self.error
        return {"program": {"live": self.live, "hls_url": f"{FOLDER}/index.m3u8"},
                "authorization": SECRET}  # fmt: skip

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.headers.get("Authorization") != SECRET or self.status != 200:
            return httpx.Response(self.status if self.status != 200 else 401, text=f"no {SECRET}")
        if request.url.path.endswith("index.m3u8") and not request.url.query:
            return httpx.Response(302, headers={"Location": f"{FOLDER}/index.m3u8?cookieCheck=1"})
        return httpx.Response(
            200, text="#EXTM3U", headers={"Content-Type": "application/vnd.apple.mpegurl"}
        )


@pytest.fixture
def media() -> Media:
    return Media()


@pytest.fixture
def server(media):  # noqa: ANN001, ANN201
    http = httpx.Client(transport=httpx.MockTransport(media))
    server = FeedServer(Feed(media.ask, http=http, clock=lambda: media.now))
    server.start(0)
    yield server
    server.close()


@pytest.fixture
def obs(server):  # noqa: ANN001, ANN201
    with httpx.Client(base_url=f"http://127.0.0.1:{server.port}") as client:
        yield client


def test_obs_gets_the_page_and_the_video_but_never_the_credential(obs, media, caplog) -> None:  # noqa: ANN001
    caplog.set_level(logging.DEBUG, logger="league_cast_assist")
    page = obs.get("/threeview")
    assert page.status_code == 200 and "transparent" in page.text
    assert obs.get("/threeview/hls.min.js").status_code == 200
    live = obs.get("/threeview/live")
    assert live.json() == {"live": True}
    video = obs.get("/threeview/hls/index.m3u8")
    assert (video.status_code, video.text) == (200, "#EXTM3U")
    assert video.headers["content-type"] == "application/vnd.apple.mpegurl"
    obs.get("/threeview/hls/part_7.mp4?_HLS_msn=4")
    assert str(media.calls[-1].url) == f"{FOLDER}/part_7.mp4?_HLS_msn=4"
    assert all(call.headers["Authorization"] == SECRET for call in media.calls)
    for answer in (page, live, video):
        assert SECRET not in answer.text + str(answer.headers) and "hls_url" not in answer.text
        assert "media.example" not in answer.text + str(answer.headers)
        assert answer.headers["cache-control"] == "no-store"
    assert SECRET not in caplog.text


@pytest.mark.parametrize("path", [
    "/", "/threeview/", "/threeview/hls/", "/threeview/hls/../pov01/index.m3u8",
    "/threeview/hls/%2e%2e/x.mp4", "/threeview/hls/..%5cx.mp4", "/threeview/hls/a/b.mp4",
    "/threeview/hls.LICENSE.txt", "/threeview/server.py", "/api/feed",
    "/threeview/hls/https://evil.example/a.mp4",
])  # fmt: skip
def test_every_other_path_is_refused(server, media, path) -> None:  # noqa: ANN001
    media.asked, connection = 0, http.client.HTTPConnection("127.0.0.1", server.port)
    connection.request("GET", path)  # httpx would tidy the path up first
    assert connection.getresponse().status == 404
    connection.close()
    assert media.calls == [] and media.asked == 0


def test_only_this_pc_and_only_by_its_own_name(server, obs, media) -> None:  # noqa: ANN001
    assert server._server.server_address[0] == "127.0.0.1"
    own = {info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)}
    for address in own - {"127.0.0.1"}:
        with pytest.raises(OSError):
            socket.create_connection((address, server.port), timeout=1).close()
    for host in ("evil.example", f"evil.example:{server.port}", ""):
        assert obs.get("/threeview/live", headers={"Host": host}).status_code == 403
    assert obs.post("/threeview").status_code == 501
    assert media.asked == 0


def test_the_picture_survives_a_portal_that_is_away_but_not_a_sign_out(obs, media) -> None:  # noqa: ANN001
    assert obs.get("/threeview/live").json() == {"live": True}
    obs.get("/threeview/live")
    assert media.asked == 1  # not again within seconds
    media.now += 5
    media.error = HubError(0, UNREACHABLE, "down")
    assert obs.get("/threeview/live").json() == {"live": True}
    assert obs.get("/threeview/hls/a.mp4").status_code == 200
    media.now += 5
    media.error = HubError(0, "not_signed_in", "Sign in first.")
    assert obs.get("/threeview/live").json() == {"live": False}
    assert obs.get("/threeview/hls/a.mp4").status_code == 404
    media.now += 5
    media.error, media.live = None, False
    assert obs.get("/threeview/live").json() == {"live": False}


@pytest.mark.parametrize(("status", "seen"), [(401, 502), (404, 404), (500, 502)])
def test_a_refusal_does_not_carry_the_media_servers_text(obs, media, status, seen) -> None:  # noqa: ANN001
    obs.get("/threeview/live")
    media.status = status
    answer = obs.get("/threeview/hls/a.mp4")
    assert (answer.status_code, answer.text) == (seen, "")


def test_a_taken_port_is_explained(server, media) -> None:  # noqa: ANN001
    second = FeedServer(Feed(media.ask))
    second.start(server.port)
    assert second.port is None and "taken" in second.error
    second.start(0)
    assert second.port and second.error == ""
    second.close()
    assert page_address(38070) == "http://127.0.0.1:38070/threeview"
