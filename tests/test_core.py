"""Tests of the core, against a fake server that speaks the messages of the socket.

Run them from the repository's root:

    python -m unittest discover -s tests
"""

from __future__ import annotations

import dataclasses
import json
import os
import queue
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from typing import Any

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import delivery  # noqa: E402
from delivery import _api, _core  # noqa: E402

SOCKET_FIELDS = {f.name for f in dataclasses.fields(_api.SocketMessage)}
SOCKET_TYPES = {"hello", "ready", "event", "read", "command", "operation", "answer", "done"}


class FakeServer:
    """The server's side of one socket, driven by the test, message by message."""

    def __init__(self, test: unittest.TestCase, port: bool):
        self.test = test
        self.dir = tempfile.mkdtemp()
        self.secret = b"s3cret\n" if port else b""
        if port:
            self.listener = socket.create_server(("127.0.0.1", 0))
            self.path = f"tcp://127.0.0.1:{self.listener.getsockname()[1]}/s3cret"
        else:
            self.path = os.path.join(self.dir, "game.sock")
            self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.listener.bind(self.path)
            self.listener.listen(1)
        self.got: queue.Queue[dict] = queue.Queue()
        self.conn: socket.socket | None = None
        self.accepted = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        try:
            self.conn, _ = self.listener.accept()
        except OSError:
            return  # the test is over, and nobody came
        lines = self.conn.makefile("rb")
        if self.secret:
            self.test.assertEqual(lines.readline(), self.secret)
        self.accepted.set()
        for line in lines:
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
            try:
                self.conn.shutdown(socket.SHUT_RDWR)  # the reader's file keeps the socket open otherwise
            except OSError:
                pass
            self.conn.close()
        self.listener.close()


class CoreTest(unittest.TestCase):
    """Over a Unix socket, as on the server. CoreOverAPortTest runs the same tests over a port."""

    port = False

    def setUp(self) -> None:
        if not self.port and not hasattr(socket, "AF_UNIX"):
            self.skipTest("this machine has no Unix sockets")
        _core._program = _core._Program()  # every test starts with no handlers
        self.server = FakeServer(self, self.port)
        self.addCleanup(self.server.close)
        self.errors: list[BaseException] = []

    def start(self) -> dict:
        """Run the library's loop in a thread, send hello, and return its ready."""

        def loop() -> None:
            try:
                _core._program.run(self.server.path)
            except (SystemExit, OSError, ValueError):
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
        self.assertEqual((read["type"], read["name"]), ("read", "me"))
        self.answer(read, value={"cars": [{"id": "1"}]})
        self.assertEqual(self.server.receive(), {"type": "done", "number": 1})
        read = self.server.receive()  # the second handler reads again: the cache was emptied
        self.assertEqual(read["name"], "me")
        self.answer(read, value={"cars": [{"id": "1"}, {"id": "2"}]})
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
        self.assertEqual(read["name"], "me")
        self.answer(read, value={"company": "1", "cash": 5000, "cars": [{"id": "1"}], "drivers": []})
        self.assertEqual(self.server.receive()["type"], "done")  # no second read: me is kept
        self.assertEqual(cash, [5000, 5000])

    def test_a_command_carries_its_reason_file_and_line(self) -> None:
        answers: list[delivery.Answer] = []

        @delivery.on.idle
        def free(event):
            car = delivery.me.cars[event.car]
            answers.append(car.go_to("7", reason="the far shop"))

        self.start()
        self.event(1, "idle", car="4")
        self.answer(self.server.receive(), value={"cars": [{"id": "4"}]})
        command = self.server.receive()
        self.assertEqual(command["type"], "command")
        self.assertEqual(command["name"], "car.go_to")
        self.assertEqual(command["params"], {"car": "4", "place": "7", "reason": "the far shop"})
        self.assertEqual(command["file"], os.path.relpath(__file__))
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
        self.answer(self.server.receive(), value={"cars": [{"id": "4"}]})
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
            got.append(delivery.cities())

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
        listed = self.server.receive()
        self.assertEqual((listed["type"], listed["name"]), ("operation", "cities"))
        self.answer(listed, value=[{"city": "3", "name": "Riverton"}])
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(got[:4], ["north", "none", 150, 9])
        self.assertEqual([(c.city, c.name) for c in got[4]], [("3", "Riverton")])
        self.assertEqual(self.errors, [])

    def test_ids_are_text_and_numbers_stay_numbers(self) -> None:
        @delivery.on.idle
        def free(event):
            car = delivery.me.cars[event.car]
            car.go_to(place=7)  # a keyword id is text on the wire, as a positional one
            car.refuel(30)  # a whole number stays a number

        self.start()
        self.event(1, "idle", car="4")
        self.answer(self.server.receive(), value={"cars": [{"id": "4"}]})
        go = self.server.receive()
        self.assertEqual(go["params"], {"car": "4", "place": "7"})
        self.answer(go, accepted=True, command_id="1")
        fuel = self.server.receive()
        self.assertEqual(fuel["params"], {"car": "4", "amount": 30})
        self.answer(fuel, accepted=True, command_id="2")
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(self.errors, [])

    def test_a_command_keeps_what_was_read(self) -> None:
        @delivery.on.idle
        def free(event):
            delivery.me.cars[event.car].halt()
            delivery.me.cash  # still from the same read: no second read after a command

        self.start()
        self.event(1, "idle", car="4")
        self.answer(self.server.receive(), value={"cash": 1, "cars": [{"id": "4"}]})
        halt = self.server.receive()
        self.assertEqual(halt["type"], "command")
        self.answer(halt, accepted=True, command_id="1")
        self.assertEqual(self.server.receive()["type"], "done")

    def test_message_ids_differ_between_runs(self) -> None:
        @delivery.on.idle
        def free(event):
            delivery.me.cash

        self.start()
        self.event(1, "idle", car="4")
        first = self.server.receive()
        self.assertRegex(first["id"], r"^[0-9a-f]{12}-1$")
        self.assertNotEqual(_core._Program().run_id, _core._program.run_id)
        self.answer(first, value={"cash": 1})
        self.server.receive()

    def test_an_error_with_no_id_ends_the_wait(self) -> None:
        failures: list[str] = []

        @delivery.on.idle
        def free(event):
            try:
                delivery.me.cash
            except delivery.DeliveryError as e:
                failures.append(str(e))

        self.start()
        self.event(1, "idle", car="4")
        self.server.receive()
        self.server.send({"type": "answer", "error": "the message is not JSON", "code": "bad_message"})
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(len(failures), 1)

    def test_not_a_number_is_refused_before_it_is_sent(self) -> None:
        failures: list[str] = []

        @delivery.on.idle
        def free(event):
            try:
                delivery.me.cars[event.car].refuel(float("nan"))
            except delivery.DeliveryError as e:
                failures.append(str(e))

        self.start()
        self.event(1, "idle", car="4")
        self.answer(self.server.receive(), value={"cars": [{"id": "4"}]})
        self.assertEqual(self.server.receive()["type"], "done")  # the command was never sent
        self.assertEqual(len(failures), 1)

    def test_can_at_the_top(self) -> None:
        got: list = []

        @delivery.on.idle
        def free(event):
            car = delivery.me.cars[event.car]
            got.append(delivery.can(car.go_to, "7"))

        self.start()
        self.event(1, "idle", car="4")
        self.answer(self.server.receive(), value={"cars": [{"id": "4"}]})
        ask = self.server.receive()
        self.assertEqual((ask["type"], ask["name"]), ("operation", "can"))
        self.assertEqual(ask["params"]["command"], {"name": "car.go_to", "params": {"car": "4", "place": "7"}})
        self.answer(ask, value={"accepted": True, "route_length": 120, "ticks": 4})
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(got[0].ticks, 4)
        with self.assertRaises(TypeError):
            delivery.can(print)

    def test_one_thread_at_a_time(self) -> None:
        both = threading.Barrier(2)
        values: list[int] = []

        @delivery.on.idle
        def free(event):
            def other():
                both.wait()
                values.append(_core._program.operate("log", {"text": "from a thread"}) or 0)

            t = threading.Thread(target=other)
            t.start()
            both.wait()
            delivery.me.cash
            t.join()

        self.start()
        self.event(1, "idle", car="4")
        first = self.server.receive()
        # While the first call waits for its answer, the other thread sends nothing.
        with self.assertRaises(queue.Empty):
            self.server.got.get(timeout=0.3)
        self.answer(first, value={"cash": 1} if first["type"] == "read" else {})
        second = self.server.receive()
        self.answer(second, value={"cash": 1} if second["type"] == "read" else {})
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(self.errors, [])

    def test_a_thread_asks_while_the_program_waits_for_events(self) -> None:
        """The loop and a thread wait at the same moment, and each gets what is for it."""
        events, asked = 200, 400
        seen: list[str] = []
        wrong: list[Any] = []
        over = threading.Event()

        @delivery.on.idle
        def free(event):
            seen.append(event.car)

        def ask() -> None:
            for n in range(asked):
                far = _core._program.operate("city.route_length", {"a": "1", "b": str(n)})
                if far != n:
                    wrong.append((n, far))
            over.set()

        self.start()
        threading.Thread(target=ask, daemon=True).start()
        told, done, answered = 0, 0, 0
        while done < events or answered < asked:
            if told < events and told - done < 5:
                told += 1
                self.event(told, "idle", car=str(told))
            message = self.server.receive()
            if message["type"] == "done":
                done += 1
                self.assertEqual(message["number"], done)
            else:
                answered += 1
                self.answer(message, value=int(message["params"]["b"]))
        self.assertTrue(over.wait(3))
        self.assertEqual(seen, [str(n + 1) for n in range(events)])
        self.assertEqual((wrong, self.errors), ([], []))

    def test_nothing_is_kept_outside_of_a_handler(self) -> None:
        """A thread that looks again and again sees the city go on."""
        got: list[int] = []
        looked = threading.Event()

        def look() -> None:
            got.extend(delivery.city.tick for _ in range(3))
            looked.set()

        self.start()
        threading.Thread(target=look, daemon=True).start()
        for tick in (5, 6, 7):
            self.answer(self.server.receive(), value={"tick": tick})
        self.assertTrue(looked.wait(3))
        self.assertEqual(got, [5, 6, 7])

    def test_what_is_read_has_the_shape_of_the_api(self) -> None:
        got: list[Any] = []

        @delivery.on.idle
        def free(event):
            got.append(delivery.city.map.roads[0].length)
            got.append(delivery.read("city.map").businesses[0].plot.min.x)
            got.append([(car.place, car.road, car.fuel) for car in delivery.me.cars])
            with self.assertRaisesRegex(AttributeError, "a car has no 'wheels'"):
                delivery.me.cars[1].wheels
            with self.assertRaisesRegex(AttributeError, "city has no 'mayor'"):
                delivery.city.mayor

        self.start()
        self.event(1, "idle", car="1")
        read = self.server.receive()
        self.assertEqual((read["type"], read["name"]), ("read", "city.map"))
        self.answer(read, value={"roads": [{"id": "1", "a": "1", "b": "2", "length": 150}],
                                 "businesses": [{"id": "1", "plot": {"min": {"x": 12, "y": 3}}, "from_a_newer_game": 1}]})
        # Without a place it is on a road: what was left out is None, and no mistake.
        self.answer(self.server.receive(), value={"cars": [{"id": "1", "road": "4", "fuel": 9}]})
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(got, [150, 12, [(None, "4", 9)]])
        self.assertEqual(self.errors, [])

    def test_the_start_file_runs_after_hello(self) -> None:
        """python -m delivery connects and reads hello before the start file runs, so a start
        file may read and send at once; ready comes after it."""
        start = os.path.join(self.server.dir, "main.py")
        with open(start, "w") as f:
            f.write("import delivery\nprint(delivery.me.cash)\n@delivery.on.idle\ndef free(event):\n    pass\n")
        env = dict(os.environ, DELIVERY_SOCKET=self.server.path, PYTHONPATH=os.path.join(os.path.dirname(__file__), ".."))
        child = subprocess.Popen([sys.executable, "-m", "delivery", start], env=env, stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.kill)
        self.server.send({"type": "hello", "company": "1", "repository": "ana-k/cars", "city": "3", "tick": 0})
        read = self.server.receive()
        self.assertEqual((read["type"], read["name"]), ("read", "me"))
        self.answer(read, value={"cash": 77})
        ready = self.server.receive()
        self.assertEqual((ready["type"], ready["events"]), ("ready", [{"name": "idle"}]))
        self.server.close()
        out, _ = child.communicate(timeout=5)
        child.stdout.close()
        self.assertEqual(out.strip(), "77")

    def child(self, code: str) -> "subprocess.Popen[str]":
        """A program of its own, started as the game starts it, after hello."""
        start = os.path.join(self.server.dir, "main.py")
        with open(start, "w") as f:
            f.write("import delivery, sys, threading\n" + code)
        env = dict(os.environ, DELIVERY_SOCKET=self.server.path, PYTHONPATH=os.path.join(os.path.dirname(__file__), ".."))
        child = subprocess.Popen([sys.executable, "-m", "delivery", start], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(child.kill)
        self.server.send({"type": "hello", "company": "1", "repository": "ana-k/cars", "city": "3", "tick": 0})
        return child

    def test_the_game_ends_while_the_program_works(self) -> None:
        """The program ends in order wherever it is, also in code that catches every Exception."""
        greedy = "while True:\n  try: delivery.read('city.map')\n  except Exception: pass\n"
        for what, code in {
            "in the start file": greedy,
            "in a handler": "@delivery.on.idle\ndef free(event):\n " + greedy.replace("\n", "\n "),
            "in a thread": "t = threading.Thread(target=lambda: delivery.read('city.map'))\nt.start()\nt.join()\n",
        }.items():
            with self.subTest(what):
                self.server = FakeServer(self, self.port)
                self.addCleanup(self.server.close)
                child = self.child(code)
                message = self.server.receive()
                if message["type"] == "ready":
                    self.event(1, "idle", car="1")
                    message = self.server.receive()
                self.assertEqual(message["type"], "read")
                self.server.close()
                out, err = child.communicate(timeout=10)
                self.assertEqual((child.returncode, out, err), (0, "", ""))

    def test_a_handler_ends_the_program_itself(self) -> None:
        child = self.child("@delivery.on.idle\ndef free(event):\n  sys.exit(3)\n")
        self.assertEqual(self.server.receive()["type"], "ready")
        self.event(1, "idle", car="1")
        self.assertEqual(child.wait(timeout=10), 3)
        # It is not done with the event. A local run waits at this tick, so every run is the same.
        with self.assertRaises(queue.Empty):
            self.server.got.get(timeout=0.2)

    @unittest.skipIf(os.name == "nt", "Windows sends Ctrl-C to a whole console, not to one program")
    def test_ctrl_c_ends_the_program_without_a_traceback(self) -> None:
        child = self.child("")
        self.assertEqual(self.server.receive()["type"], "ready")
        child.send_signal(signal.SIGINT)
        _, err = child.communicate(timeout=10)
        self.assertEqual((child.returncode, err), (130, ""))

    def test_no_game_at_the_socket(self) -> None:
        nobody = os.path.join(self.server.dir, "none.sock")
        if self.port:
            with socket.create_server(("127.0.0.1", 0)) as was:
                nobody = f"tcp://127.0.0.1:{was.getsockname()[1]}/s3cret"
        env = dict(os.environ, DELIVERY_SOCKET=nobody, PYTHONPATH=os.path.join(os.path.dirname(__file__), ".."))
        start = os.path.join(self.server.dir, "main.py")
        with open(start, "w") as f:
            f.write("import delivery\n")
        done = subprocess.run([sys.executable, "-m", "delivery", start], env=env, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("no game answers", done.stderr)
        self.assertNotIn("s3cret", done.stderr)


class CoreOverAPortTest(CoreTest):
    """The same tests over a port with a secret, as a local run gives it on Windows."""

    port = True


if __name__ == "__main__":
    unittest.main()
