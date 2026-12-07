"""Tests of the core, against a fake server that speaks the messages of the socket.

Run them from the repository's root:

    python -m unittest discover -s tests
"""

from __future__ import annotations

import dataclasses
import json
import os
import queue
import socket
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import delivery  # noqa: E402
from delivery import _api, _core  # noqa: E402

SOCKET_FIELDS = {f.name for f in dataclasses.fields(_api.SocketMessage)}
SOCKET_TYPES = {"hello", "ready", "event", "read", "command", "operation", "answer", "done"}


class FakeServer:
    """The server's side of one socket, driven by the test, message by message."""

    def __init__(self, test: unittest.TestCase):
        self.test = test
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "game.sock")
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen(1)
        self.got: queue.Queue[dict] = queue.Queue()
        self.conn: socket.socket | None = None
        self.accepted = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        self.conn, _ = self.listener.accept()
        self.accepted.set()
        for line in self.conn.makefile("r", encoding="utf-8"):
            self.got.put(json.loads(line))

    def send(self, message: dict) -> None:
        self.accepted.wait(3)
        assert self.conn is not None
        self.conn.sendall((json.dumps(message) + "\n").encode())

    def receive(self) -> dict:
        """The next message of the library, checked against the generated shape."""
        message = self.got.get(timeout=3)
        self.test.assertLessEqual(set(message), SOCKET_FIELDS, f"a field the API does not describe: {message}")
        self.test.assertIn(message["type"], SOCKET_TYPES)
        return message

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
        self.listener.close()


class CoreTest(unittest.TestCase):
    def setUp(self) -> None:
        _core._program = _core._Program()  # every test starts with no handlers
        self.server = FakeServer(self)
        self.addCleanup(self.server.close)
        self.errors: list[BaseException] = []

    def start(self) -> dict:
        """Run the library's loop in a thread, send hello, and return its ready."""

        def loop() -> None:
            try:
                _core._program.run(self.server.path)
            except (ConnectionError, OSError, ValueError):
                pass
            except BaseException as e:  # noqa: BLE001 - shown to the test
                self.errors.append(e)

        threading.Thread(target=loop, daemon=True).start()
        self.server.send({"type": "hello", "company": "1", "repository": "ana-k/cars", "city": "3", "tick": 0})
        ready = self.server.receive()
        self.assertEqual(ready["type"], "ready")
        return ready

    def event(self, number: int, name: str, **fields) -> None:
        self.server.send({"type": "event", "number": number, "tick": number, "event": dict(name=name, **fields)})

    def answer(self, message: dict, **fields) -> None:
        self.server.send(dict(type="answer", id=message["id"], **fields))

    def test_ready_names_the_handlers_events(self) -> None:
        @delivery.on.idle
        def free(event):
            pass

        @delivery.on.fuel_below(20)
        def low(event):
            pass

        ready = self.start()
        self.assertEqual(ready["events"], [{"name": "idle"}, {"name": "fuel_below", "limit": 20}])
        with self.assertRaises(AttributeError):
            delivery.on.no_such_event

    def test_one_handler_at_a_time(self) -> None:
        seen: list[str] = []
        busy = threading.Lock()
        overlaps: list[int] = []

        @delivery.on.idle
        def free(event):
            if not busy.acquire(blocking=False):
                overlaps.append(1)
                return
            try:
                cars = delivery.me.cars
                seen.append(event.car + ":" + ",".join(c.id for c in cars))
            finally:
                busy.release()

        self.start()
        # Two events come before the first handler has its answer.
        self.event(1, "idle", car="1", why="arrived")
        self.event(2, "idle", car="2", why="arrived")
        read = self.server.receive()
        self.assertEqual((read["type"], read["name"]), ("read", "me.cars"))
        self.answer(read, value=[{"id": "1"}])
        self.assertEqual(self.server.receive(), {"type": "done", "number": 1})
        read = self.server.receive()  # the second handler reads again: the cache was emptied
        self.assertEqual(read["name"], "me.cars")
        self.answer(read, value=[{"id": "1"}, {"id": "2"}])
        self.assertEqual(self.server.receive(), {"type": "done", "number": 2})
        self.assertEqual(seen, ["1:1", "2:1,2"])
        self.assertEqual(overlaps, [], "two handlers ran at once")
        self.assertEqual(self.errors, [])

    def test_reads_are_kept_within_one_handler(self) -> None:
        cash: list[int] = []

        @delivery.on.idle
        def free(event):
            delivery.me.cars
            delivery.me.cars
            cash.append(delivery.me.cash)
            cash.append(delivery.me.cash)

        self.start()
        self.event(1, "idle", car="1")
        read = self.server.receive()
        self.assertEqual(read["name"], "me.cars")
        self.answer(read, value=[{"id": "1"}])
        read = self.server.receive()
        self.assertEqual(read["name"], "me")
        self.answer(read, value={"company": "1", "cash": 5000, "cars": [], "drivers": []})
        self.assertEqual(self.server.receive()["type"], "done")  # no third read
        self.assertEqual(cash, [5000, 5000])

    def test_a_command_carries_its_reason_file_and_line(self) -> None:
        answers: list[delivery.Answer] = []

        @delivery.on.idle
        def free(event):
            car = delivery.me.cars[event.car]
            answers.append(car.go_to("7", reason="the far shop"))

        self.start()
        self.event(1, "idle", car="4")
        self.answer(self.server.receive(), value=[{"id": "4"}])
        command = self.server.receive()
        self.assertEqual(command["type"], "command")
        self.assertEqual(command["name"], "car.go_to")
        self.assertEqual(command["params"], {"car": "4", "place": "7", "reason": "the far shop"})
        self.assertEqual(command["file"], "test_core.py")
        self.assertIsInstance(command["line"], int)
        self.answer(command, accepted=True, command_id="12")
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(answers, [delivery.Answer(accepted=True, code="", command_id="12")])

    def test_a_refused_command(self) -> None:
        answers: list[delivery.Answer] = []

        @delivery.on.idle
        def free(event):
            answers.append(delivery.me.cars[event.car].halt())

        self.start()
        self.event(1, "idle", car="4")
        self.answer(self.server.receive(), value=[{"id": "4"}])
        command = self.server.receive()
        self.assertEqual(command["params"], {"car": "4"})
        self.answer(command, accepted=False, code="not_driving")
        self.server.receive()
        self.assertTrue(answers[0].refused)
        self.assertEqual(answers[0].code, "not_driving")

    def test_a_failing_handler_does_not_stop_the_program(self) -> None:
        handled: list[int] = []

        @delivery.on.idle
        def free(event):
            handled.append(1)
            raise RuntimeError("a mistake of the player")

        self.start()
        self.event(1, "idle", car="1")
        self.assertEqual(self.server.receive(), {"type": "done", "number": 1})
        self.event(2, "idle", car="1")
        self.assertEqual(self.server.receive(), {"type": "done", "number": 2})
        self.assertEqual(handled, [1, 1])

    def test_an_event_with_no_handler_is_done_at_once(self) -> None:
        self.start()
        self.event(1, "command_failed", command="3", code="not_driving")
        self.assertEqual(self.server.receive(), {"type": "done", "number": 1})

    def test_memory_city_and_log(self) -> None:
        got: list = []

        @delivery.on.idle
        def free(event):
            delivery.memory["plan"] = "north"
            got.append(delivery.memory["plan"])
            got.append(delivery.memory.get("nothing", "none"))
            got.append(delivery.city.route_length(1, 2))
            got.append(delivery.city.tick)
            delivery.log("hello")

        self.start()
        self.event(1, "idle", car="1")
        write = self.server.receive()
        self.assertEqual((write["name"], write["params"]), ("memory_write", {"name": "plan", "value": "north"}))
        self.answer(write, value={})
        read = self.server.receive()
        self.answer(read, value={"name": "plan", "value": "north", "written_by": "code:ana-k/cars", "tick": 9})
        missing = self.server.receive()
        self.answer(missing, error="the memory has no value with that name")
        route = self.server.receive()
        self.assertEqual((route["name"], route["params"]), ("city.route_length", {"a": "1", "b": "2"}))
        self.answer(route, value=150)
        city = self.server.receive()
        self.assertEqual((city["type"], city["name"]), ("read", "city"))
        self.answer(city, value={"tick": 9})
        log = self.server.receive()
        self.assertEqual((log["name"], log["params"]), ("log", {"text": "hello"}))
        self.answer(log, value={})
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(got, ["north", "none", 150, 9])
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
