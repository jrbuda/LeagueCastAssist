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
WHEP = "https://media.example/stream/whep/program/whep"
OFFER, ANSWER = "v=0 offer", "v=0 answer"
SDP = {"Content-Type": "application/sdp"}


class Media:
    """The portal's feed answer, and the media server behind it."""

    def __init__(self) -> None:
        self.now = 100.0
        self.live = True
        self.error: HubError | None = None
        self.asked = 0
        self.calls: list[httpx.Request] = []
        self.status = 201

    def ask(self) -> dict:
        self.asked += 1
        if self.error:
            raise self.error
        return {"program": {"live": self.live, "whep_url": WHEP},
                "authorization": SECRET}  # fmt: skip

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.headers.get("Authorization") != SECRET or self.status != 201:
            return httpx.Response(self.status if self.status != 201 else 401, text=f"no {SECRET}")
        return httpx.Response(201, text=ANSWER, headers={"Location": "/program/whep/a-session"})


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
    live = obs.get("/threeview/live")
    assert live.json() == {"live": True}
    video = obs.post("/threeview/whep", content=OFFER, headers=SDP)
    assert (video.status_code, video.text) == (201, ANSWER)
    assert video.headers["content-type"] == "application/sdp"
    call = media.calls[-1]
    assert (call.method, str(call.url), call.content) == ("POST", WHEP, OFFER.encode())
    assert call.headers["Authorization"] == SECRET
    assert call.headers["Content-Type"] == "application/sdp"
    for answer in (page, live, video):
        assert SECRET not in answer.text + str(answer.headers) and "whep_url" not in answer.text
        assert "media.example" not in answer.text + str(answer.headers)
        assert answer.headers["cache-control"] == "no-store"
    assert SECRET not in caplog.text


@pytest.mark.parametrize("path", [
    "/", "/threeview/", "/threeview/whep/", "/threeview/../whep", "/threeview/%77hep",
    "/threeview/threeview.html", "/threeview/server.py", "/api/feed", "/program/whep",
])  # fmt: skip
def test_every_other_path_is_refused(server, media, path) -> None:  # noqa: ANN001
    media.asked, connection = 0, http.client.HTTPConnection("127.0.0.1", server.port)
    for method in ("GET", "POST"):  # httpx would tidy the path up first
        connection.request(method, path, body=OFFER, headers=SDP)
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
        offer = obs.post("/threeview/whep", content=OFFER, headers={"Host": host, **SDP})
        assert offer.status_code == 403
    # What another web page could send here without asking the browser first.
    for kind in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
        offer = obs.post("/threeview/whep", content=OFFER, headers={"Content-Type": kind})
        assert offer.status_code == 403
    assert obs.options("/threeview/whep").status_code == 501
    assert media.asked == 0 and media.calls == []


@pytest.mark.parametrize(("size", "status"), [(0, 400), (64 * 1024, 201), (64 * 1024 + 1, 400)])
def test_the_size_of_an_offer(obs, media, size, status) -> None:  # noqa: ANN001
    obs.get("/threeview/live")
    answer = obs.post("/threeview/whep", content=b"v" * size, headers=SDP)
    assert answer.status_code == status and len(media.calls) == (status == 201)


def test_the_picture_survives_a_portal_that_is_away_but_not_a_sign_out(obs, media) -> None:  # noqa: ANN001
    assert obs.get("/threeview/live").json() == {"live": True}
    obs.get("/threeview/live")
    assert media.asked == 1  # not again within seconds
    media.now += 5
    media.error = HubError(0, UNREACHABLE, "down")
    assert obs.get("/threeview/live").json() == {"live": True}
    assert obs.post("/threeview/whep", content=OFFER, headers=SDP).status_code == 201
    media.now += 5
    media.error = HubError(0, "not_signed_in", "Sign in first.")
    assert obs.get("/threeview/live").json() == {"live": False}
    assert obs.post("/threeview/whep", content=OFFER, headers=SDP).status_code == 404
    media.now += 5
    media.error, media.live = None, False
    assert obs.get("/threeview/live").json() == {"live": False}


@pytest.mark.parametrize(("status", "seen"), [(401, 502), (404, 404), (500, 502)])
def test_a_refusal_does_not_carry_the_media_servers_text(obs, media, status, seen) -> None:  # noqa: ANN001
    obs.get("/threeview/live")
    media.status = status
    answer = obs.post("/threeview/whep", content=OFFER, headers=SDP)
    assert (answer.status_code, answer.text) == (seen, "")


def test_the_page_says_that_the_network_blocks_the_video(obs, server, media) -> None:  # noqa: ANN001
    assert not server.blocked
    obs.get("/threeview/live?picture=blocked")
    assert server.blocked
    media.now += 11  # OBS was closed
    assert not server.blocked
    obs.get("/threeview/live?picture=blocked")
    obs.get("/threeview/live?picture=playing")
    assert not server.blocked


def test_a_taken_port_is_explained(server, media) -> None:  # noqa: ANN001
    second = FeedServer(Feed(media.ask))
    second.start(server.port)
    assert second.port is None and "taken" in second.error
    second.start(0)
    assert second.port and second.error == ""
    second.close()
    assert page_address(38070) == "http://127.0.0.1:38070/threeview"
