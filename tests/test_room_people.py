"""One person is one name in the room, however many connections their LCA has."""

from __future__ import annotations

import socket
import time

import pytest

from league_cast_assist.telestrator.client import ControlLink, StrokePublisher
from league_cast_assist.telestrator.server import RelayServer


class Person:
    def __init__(self, room, url: str, name: str, kind: str, person: str) -> None:
        self.room, self.url, self.person = room, url, person
        self.events: list[dict] = []
        self.link = ControlLink(
            url, room="cast", display_name=name, on_event=self.events.append,
            person=person, kind=kind,
        )
        self.link.start()
        room.append(self.link)
        until(lambda: self.link.connected and self.of("chat_history"))

    def draw(self, name: str = "") -> StrokePublisher:
        publisher = StrokePublisher(name, self.url, room="cast", person=self.person)
        publisher.start()
        self.room.append(publisher)
        until(lambda: publisher.connected)
        return publisher

    def of(self, kind: str) -> list[dict]:
        return [event for event in list(self.events) if event.get("type") == kind]

    @property
    def peers(self) -> list[tuple[str, str]]:
        return [(peer["name"], peer["role"]) for peer in self.of("presence")[-1]["peers"]]

    def heard(self) -> list[str]:
        return [event["text"] for event in self.of("chat")]


def until(done, seconds: float = 5.0) -> None:  # noqa: ANN001
    end = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < end, "it did not happen"
        time.sleep(0.01)


@pytest.fixture
def join():  # noqa: ANN201
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server, room = RelayServer(port=port), []
    server.start()
    count = iter(range(100))

    def join(name: str, kind: str, person: str = "") -> Person:
        person = person or f"person{next(count):04d}"
        return Person(room, f"ws://127.0.0.1:{port}/ws", name, kind, person)

    yield join
    for each in room:
        each.stop()
    server.stop()


def test_a_caster_is_a_caster_and_once_in_the_list(join) -> None:
    producer = join("Prod", "producer")
    caster = join("", "caster")
    assert caster.link.assigned_name == "caster1"
    until(lambda: len(producer.peers) == 2)
    assert producer.peers == [("caster1", "caster"), ("Prod", "producer")]

    drawing = caster.draw()
    assert drawing.assigned_name == "caster1"
    producer.link.send_chat("only you", "caster1")
    caster.link.send_chat("hello")
    until(lambda: caster.heard() == ["only you", "hello"])
    until(lambda: producer.heard() == ["only you", "hello"])
    assert producer.of("chat")[1]["role"] == "caster"
    assert producer.peers == [("caster1", "caster"), ("Prod", "producer")]


def test_drawing_first_gives_the_same_name(join) -> None:
    caster = join("Ann", "caster")
    caster.draw()
    caster.link.stop()
    again = join("", "caster", caster.person)
    assert again.link.assigned_name == "Ann"


def test_the_same_name_twice_is_numbered(join) -> None:
    first, second = join("Ann", "caster"), join("Ann", "producer")
    assert (first.link.assigned_name, second.link.assigned_name) == ("Ann", "Ann2")
    assert second.draw("Ann").assigned_name == "Ann2"


def test_the_sender_and_nobody_else_hears_who_saw_it(join) -> None:
    producer, ann, bob = join("Prod", "producer"), join("Ann", "caster"), join("Bob", "caster")
    producer.link.send_chat("ready?")
    producer.link.send_chat("only Ann", "Ann")
    until(lambda: len(ann.of("chat")) == 2 and len(bob.of("chat")) == 1)
    everyone, private = (event["id"] for event in ann.of("chat"))

    ann.link.send_receipt([everyone, private, "nonsense"], seen=True)
    bob.link.send_receipt([everyone, private], seen=False)  # the second is not his
    producer.link.send_receipt([everyone], seen=True)  # nor is one's own

    def state() -> dict:
        items: dict = {}
        for event in producer.of("receipts"):
            items.update(event["items"])
        return items

    until(lambda: state().get(everyone, {}).get("delivered") == ["Ann", "Bob"])
    assert state()[everyone] == {
        "people": ["Ann", "Bob"], "delivered": ["Ann", "Bob"], "seen": ["Ann"],
    }
    assert state()[private] == {"people": ["Ann"], "delivered": ["Ann"], "seen": ["Ann"]}
    assert not ann.of("receipts") and not bob.of("receipts")

    producer.link.stop()
    back = join("Prod", "producer", producer.person)
    until(lambda: back.of("receipts"))
    assert set(back.of("receipts")[0]["items"]) == {everyone, private}


def test_a_message_to_somebody_who_left_is_an_error_about_that_message(join) -> None:
    producer = join("Prod", "producer")
    producer.link.send_chat("hi", "Ann")
    until(lambda: producer.of("error"))
    assert producer.of("error")[0]["about"] == "chat"
    assert "Ann is not in the room" in producer.of("error")[0]["detail"]
