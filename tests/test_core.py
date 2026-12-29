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
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any, Literal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import delivery  # noqa: E402
from delivery import _api, _core  # noqa: E402

SOCKET_FIELDS = {f.name for f in dataclasses.fields(_api.SocketMessage)}
SOCKET_TYPES = {"hello", "ready", "event", "read", "command", "operation", "answer", "done", "error"}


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
        self.over = threading.Event()  # close() was called
        self.settled = threading.Event()  # the thread has a connection, or will never have one
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        # The listener must not be closed while this thread waits in accept. The system gives the
        # number of a closed socket to the next one, and the thread of a finished test would then
        # take the connection of the next test. So the thread waits a little at a time.
        try:
            self.listener.settimeout(0.05)
            while self.conn is None:
                if self.over.is_set():
                    return  # the test is over, and nobody came
                try:
                    self.conn, _ = self.listener.accept()
                except socket.timeout:
                    pass
            self.conn.setblocking(True)
        except OSError:
            return
        finally:
            self.settled.set()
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
        self.over.set()
        self.settled.wait(3)
        if self.conn is not None:
            try:
                self.conn.shutdown(socket.SHUT_RDWR)  # the reader's file keeps the socket open otherwise
            except OSError:
                pass
        self.thread.join(3)
        if self.conn is not None:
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

    def test_a_limit_that_makes_no_sense(self) -> None:
        """Without a word the program would wait for ever for an event that never comes."""
        def handler(event):
            pass

        for wrong, want in (
            (lambda: delivery.on.fuel_below(handler), "the event fuel_below needs a limit, as in @on.fuel_below(10000)"),
            (lambda: delivery.on.idle(5), "the event idle has no limit: write @on.idle"),
            (lambda: delivery.on.fuel_below("abc"), "the limit of the event fuel_below has to be a whole number, and this is 'abc'"),
            (lambda: delivery.on.fuel_below(0.5), "the limit of the event fuel_below has to be a whole number, and this is 0.5"),
            (lambda: delivery.on.service_below(0), "the limit of the event service_below has to be 1 or more, because it comes when a car has less"),
            (lambda: delivery.on.fuel_below(2**63), f"the limit of the event fuel_below is larger than any number of the game: {2**63}"),
            (lambda: delivery.on.service_below(-5.0), "the limit of the event service_below has to be 1 or more, because it comes when a car has less"),
        ):
            with self.assertRaises(delivery.DeliveryError) as e:
                wrong()
            self.assertEqual(str(e.exception), want)
        self.assertEqual(_core._program.handlers, {})

    def test_several_limits_for_one_event(self) -> None:
        got = []

        @delivery.on.fuel_below(40000 / 2)  # a whole number, though Python writes 20000.0
        def low(event):
            got.append(("low", event.fuel))

        @delivery.on.fuel_below(5000)
        def very_low(event):
            got.append(("very low", event.fuel))

        self.assertEqual(self.start()["events"], [{"name": "fuel_below", "limit": 20000}, {"name": "fuel_below", "limit": 5000}])
        for number, x, fuel in ((1, 20000, 19000), (2, 5000, 4000)):
            self.event(number, "fuel_below", car="1", x=x, fuel=fuel)
            self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(got, [("low", 19000), ("very low", 4000)])

    def test_two_handlers_for_one_event(self) -> None:
        delivery.on.idle(lambda event: None)
        delivery.on.fuel_below(5)(lambda event: None)
        with self.assertRaisesRegex(delivery.DeliveryError, "there are two handlers for the event idle"):
            delivery.on.idle(lambda event: None)
        with self.assertRaisesRegex(delivery.DeliveryError, r"there are two handlers for the event fuel_below\(5\)"):
            delivery.on.fuel_below(5)(lambda event: None)

    def test_the_game_does_not_take_the_events(self) -> None:
        delivery.on.idle(lambda event: None)
        ready = self.start()
        self.server.send({"type": "answer", "id": ready["id"], "error": "a program can ask for 100 events"})
        for _ in range(100):
            if self.errors:
                break
            time.sleep(0.02)
        self.assertEqual([str(e) for e in self.errors], ["the game does not start this program: a program can ask for 100 events"])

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

    def test_an_answer_counts_as_true_when_it_is_a_yes(self) -> None:
        for yes in (True, False):
            self.assertIs(bool(delivery.Answer(accepted=yes)), yes)
            self.assertIs(bool(_api.CanAnswer(tick=1, accepted=yes)), yes)

    def test_what_answers_an_event(self) -> None:
        """Everything a handler sends names the event it was called for. What a thread of the player's own sends,
        also while a handler works, names none."""
        go = threading.Event()

        def beside() -> None:
            go.wait(5)
            delivery.log("from a thread")

        thread = threading.Thread(target=beside)
        thread.start()

        @delivery.on.idle
        def free(event):
            car = delivery.me.cars[event.car]
            delivery.memory["plan"] = "north"
            car.halt()
            go.set()
            thread.join(5)

        self.start()
        self.event(8, "idle", car="4")
        self.answer(self.server.receive(), value={"cars": [{"id": "4"}]})
        sent = []
        for _ in range(3):
            message = self.server.receive()
            sent.append((message["name"], message.get("number")))
            self.answer(message, accepted=True, command_id="1") if message["type"] == "command" else self.answer(message, value={})
        self.assertEqual(sent, [("memory_write", 8), ("car.halt", 8), ("log", None)])
        self.assertEqual(self.server.receive(), {"type": "done", "number": 8})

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
        for number in (1, 2):
            self.event(number, "idle", car="1")
            error = self.server.receive()
            self.assertEqual((error["type"], error["number"]), ("error", number))
            self.assertIn("RuntimeError: a mistake of the player", error["error"])
            self.assertNotIn("ends", error)
            self.assertEqual(self.server.receive(), {"type": "done", "number": number})
        self.assertEqual(handled, [1, 1])

    def test_a_handler_is_registered_in_the_start_file(self) -> None:
        got = []

        @delivery.on.idle
        def free(event):
            @delivery.on.idle  # another one for the same event is fine
            def again(event):
                got.append(event.car)

            @delivery.on.started
            def begun(event):
                pass

        self.start()
        self.event(1, "idle", car="1")
        error = self.server.receive()
        self.assertEqual(error["type"], "error")
        self.assertIn("a handler for the event started has to be there when the start file ends", error["error"])
        self.assertEqual(self.server.receive()["type"], "done")
        self.event(2, "idle", car="2")
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(got, ["2"])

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
            with self.assertRaisesRegex(delivery.DeliveryError, "database"):
                delivery.memory.get("plan", "none")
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
        self.answer(missing, error="the memory has no value with that name", code="unknown")
        failed = self.server.receive()
        self.answer(failed, error="the game cannot reach its database just now")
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
            car.refuel(40000 / 2)  # this is one too, though Python writes 20000.0

        self.start()
        self.event(1, "idle", car="4")
        self.answer(self.server.receive(), value={"cars": [{"id": "4"}]})
        go = self.server.receive()
        self.assertEqual(go["params"], {"car": "4", "place": "7"})
        self.answer(go, accepted=True, command_id="1")
        fuel = self.server.receive()
        self.assertEqual(fuel["params"], {"car": "4", "amount": 30})
        self.answer(fuel, accepted=True, command_id="2")
        half = self.server.receive()
        self.assertEqual(json.dumps(half["params"]["amount"]), "20000")
        self.answer(half, accepted=True, command_id="3")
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
            for amount in (float("nan"), 12.5, "all"):
                try:
                    delivery.me.cars[event.car].refuel(amount)
                except delivery.DeliveryError as e:
                    failures.append(str(e))

        self.start()
        self.event(1, "idle", car="4")
        self.answer(self.server.receive(), value={"cars": [{"id": "4"}]})
        self.assertEqual(self.server.receive()["type"], "done")  # the command was never sent
        self.assertEqual(failures, [f"amount of car.refuel has to be a whole number, and this is {x}" for x in ("nan", "12.5", "'all'")])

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

    def test_a_command_of_the_company(self) -> None:
        got: list = []

        @delivery.on.offer_added
        def look(event):
            offer = delivery.markets.cars[event.offer]
            got.append(delivery.can(delivery.bid, offer, offer.lowest_bid))
            got.append(delivery.bid(offer, 12_000.0, reason="a cheap one"))
            got.append(delivery.cancel_bid(event.offer))
            with self.assertRaisesRegex(AttributeError, r"a car offer has no 'bid'. bid\(…\) is a call of its own: from delivery import bid"):
                offer.bid(12_000)

        self.start()
        self.event(1, "offer_added", market="cars", offer="7")
        ask = self.server.receive()
        self.assertEqual((ask["type"], ask["name"]), ("read", "markets.cars"))
        self.answer(ask, value=[{"id": "7", "lowest_bid": 12000}])
        ask = self.server.receive()
        self.assertEqual(ask["params"]["command"], {"name": "bid", "params": {"offer": "7", "amount": 12000}})
        self.answer(ask, value={"accepted": True, "price": 12000})
        ask = self.server.receive()
        self.assertEqual((ask["type"], ask["name"]), ("command", "bid"))
        self.assertEqual(ask["params"], {"offer": "7", "amount": 12000, "reason": "a cheap one"})
        self.answer(ask, accepted=True, command_id="1")
        ask = self.server.receive()
        self.assertEqual((ask["name"], ask["params"]), ("cancel_bid", {"offer": "7"}))
        self.answer(ask, accepted=False, code="unknown")
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(got[0].price, 12000)
        self.assertEqual([a.accepted for a in got[1:]], [True, False])
        with self.assertRaises(AttributeError):
            delivery.markets.houses
        with self.assertRaises(TypeError):
            delivery.bid("7", 1, 2)
        self.assertTrue({"bid", "take_loan", "markets", "orders"} <= set(delivery.__all__) & set(dir(delivery)))
        self.assertFalse({"go_to", "car.go_to"} & set(delivery.__all__))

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
            got.append(delivery.read("city.map").start_places[0].plot.min.x)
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
                                 "start_places": [{"place": "1", "plot": {"min": {"x": 12, "y": 3}}, "from_a_newer_game": 1}]})
        # Without a place it is on a road: what was left out is None, and no mistake.
        self.answer(self.server.receive(), value={"cars": [{"id": "1", "road": "4", "fuel": 9}]})
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(got, [150, 12, [(None, "4", 9)]])
        self.assertEqual(self.errors, [])

    # Two cars. The first has taken two orders, and has a part of order 12 on board. The second is on a road.
    CARS = {"cars": [
        {"id": "1", "place": "5", "orders": ["12", "9", "10"], "cargo": [
            {"order": "12", "item": "1", "weight": 30}, {"order": "12", "item": "2", "weight": 5}, {"order": "9", "item": "2", "weight": 80}]},
        {"id": "2", "road": "3", "route": ["7", "8"], "orders": [], "cargo": []}]}
    ORDERS = [
        {"id": "10", "shop": {"id": "4", "place": "44"}, "items": [{"item": "1", "weight": 10}], "weight": 10, "fee": 70, "taken_by": "1"},
        {"id": "11", "shop": {"id": "4", "place": "44"}, "items": [{"item": "2", "weight": 10}], "weight": 10, "fee": 90, "can_be_taken": True},
        {"id": "12", "shop": {"id": "3", "place": "33"}, "fee": 240, "taken_by": "1",
         "items": [{"item": "1", "weight": 30}, {"item": "2", "weight": 20}, {"item": "3", "weight": 40}], "weight": 90}]

    def test_orders_and_their_helpers(self) -> None:
        got: dict[str, Any] = {}

        @delivery.on.idle
        def free(event):
            from delivery import businesses, orders
            car, second = delivery.me.cars["1"], delivery.me.cars["2"]
            got["of the car"] = [(o.id, o.shop.place, o.fee) for o in car.orders]  # in the order it took them; order 9 ran out since
            got["has all"] = car.has_all(car.orders[0])
            got["next"] = car.orders[0].next_storage(car).name
            got["free"] = [o.id for o in orders if o.can_be_taken]
            got["by id"] = (orders["11"].weight, orders[11].fee, len(orders), "11" in orders, "99" in orders, orders.get("99"), repr(orders["12"]))
            got["of the second"] = second.orders
            got["from a road"] = orders["11"].next_storage(second).place
            got["the same"] = [o.id for o in delivery.city.orders]
            got["businesses"] = [(b.id, b.name, b.stock[0].weight) for b in businesses]
            with self.assertRaisesRegex(KeyError, "among the orders there is none with the id 99"):
                orders["99"]
            with self.assertRaisesRegex(AttributeError, "an order has no 'colour'"):
                orders["11"].colour
            with self.assertRaises(ImportError):
                from delivery import companions  # noqa: F401

        self.start()
        self.event(1, "idle", car="1")
        self.answer(self.server.receive(), value=self.CARS)
        read = self.server.receive()
        self.assertEqual((read["type"], read["name"]), ("read", "orders"))
        self.answer(read, value=self.ORDERS)
        ask = self.server.receive()
        self.assertEqual((ask["name"], ask["params"]), ("city.nearest", {"place": "5", "kind": "storage", "items": ["2", "3"]}))
        self.answer(ask, value={"id": "6", "kind": "storage", "name": "Storage North", "place": "21"})
        ask = self.server.receive()
        self.assertEqual((ask["name"], ask["params"]), ("city.nearest", {"place": "7", "kind": "storage", "items": ["2"]}))
        self.answer(ask, value={"id": "7", "kind": "storage", "place": "22"})
        read = self.server.receive()
        self.assertEqual((read["type"], read["name"]), ("read", "businesses"))
        self.answer(read, value=[{"id": "6", "name": "Storage North", "stock": [{"item": "1", "weight": 700}]}])
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(self.errors, [])
        self.assertEqual(got, {
            "of the car": [("12", "33", 240), ("10", "44", 70)], "has all": False, "next": "Storage North", "free": ["11"],
            "by id": (10, 90, 3, True, False, None, "<order 12>"), "of the second": [], "from a road": "22", "the same": ["10", "11", "12"],
            "businesses": [("6", "Storage North", 700)]})

    def test_a_business_takes_the_commands_of_its_kind(self) -> None:
        got: list[Any] = []

        @delivery.on.idle
        def run(event):
            from delivery import businesses
            shop = businesses["3"]
            got.append(shop.set_retail_price("1", 60))
            got.append(shop.use_built_in("retail_price"))
            with self.assertRaisesRegex(AttributeError, "a business has no 'set_stock_plan'"):
                shop.set_stock_plan("1", 5)

        self.start()
        self.event(1, "idle", car="1")
        read = self.server.receive()
        self.assertEqual(read["name"], "businesses")
        self.answer(read, value=[{"id": "3", "kind": "shop", "name": "Baker 12", "stock": []}])
        sent = self.server.receive()
        self.assertEqual((sent["name"], sent["params"]), ("shop.set_retail_price", {"shop": "3", "item": "1", "price": 60}))
        self.answer(sent, accepted=True, command_id="1")
        sent = self.server.receive()
        self.assertEqual((sent["name"], sent["params"]), ("business.use_built_in", {"business": "3", "setting": "retail_price"}))
        self.answer(sent, accepted=True, command_id="2")
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(self.errors, [])

    def test_a_car_that_has_all(self) -> None:
        got: list[Any] = []

        @delivery.on.orders_changed
        def changed(event):
            car, small = delivery.me.cars["1"], delivery.orders["13"]
            got.extend([event.added, event.gone, event.amount, car.has_all(small), small.next_storage(car)])
            got.append(car.load(small).code)
            car.deliver(small, reason="all on board")
            delivery.city.nearest(car.place, kind="shop", items=(1, "2"))

        self.assertEqual(self.start()["events"], [{"name": "orders_changed"}])
        self.event(1, "orders_changed", added=["13"], taken=[], gone=[])
        self.answer(self.server.receive(), value={"cars": [{"id": "1", "place": "5", "orders": ["13"], "cargo": [{"order": "13", "item": "2", "weight": 10}]}]})
        self.answer(self.server.receive(), value=[{"id": "13", "items": [{"item": "2", "weight": 10}]}])
        load = self.server.receive()
        self.assertEqual((load["name"], load["params"]), ("car.load", {"car": "1", "order": "13"}))
        self.answer(load, accepted=False, code="not_in_stock")
        deliver = self.server.receive()
        self.assertEqual((deliver["name"], deliver["params"]), ("car.deliver", {"car": "1", "order": "13", "reason": "all on board"}))
        self.answer(deliver, accepted=True, command_id="4")
        ask = self.server.receive()
        self.assertEqual(ask["params"], {"place": "5", "kind": "shop", "items": ["1", "2"]})
        self.answer(ask, value={"id": "3", "place": "33"})
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(got, [["13"], [], None, True, None, "not_in_stock"])
        self.assertEqual(self.errors, [])

    def test_drivers(self) -> None:
        got: list[Any] = []

        @delivery.on.orders_changed
        def changed(event):
            mine = delivery.me.drivers
            spare = [d for d in mine if d.car is None][0]
            old = mine[delivery.me.cars["2"].driver]
            got.extend([spare.name, old.salary, len(mine), "3" in mine, repr(old), delivery.can(spare.assign, delivery.me.cars["2"]).speed_now])
            got.append(spare.assign(delivery.me.cars["2"], reason="faster").accepted)
            got.append(old.dismiss().code)
            old.unassign()
            with self.assertRaisesRegex(KeyError, "the company has no driver 3"):
                mine[3]
            with self.assertRaisesRegex(AttributeError, "a driver has no 'mood'"):
                spare.mood

        self.start()
        self.event(1, "orders_changed", added=[], taken=[], gone=[])
        self.answer(self.server.receive(), value={"cars": [{"id": "2", "driver": "1"}], "drivers": [
            {"id": "1", "name": "Ana", "car": "2", "starting": True, "salary": 10}, {"id": "7", "name": "Milan", "salary": 14}]})
        ask = self.server.receive()
        self.assertEqual((ask["name"], ask["params"]), ("can", {"command": {"name": "driver.assign", "params": {"driver": "7", "car": "2"}}}))
        self.answer(ask, value={"tick": 9, "accepted": True, "speed_now": 12})
        sent = self.server.receive()
        self.assertEqual((sent["name"], sent["params"]), ("driver.assign", {"driver": "7", "car": "2", "reason": "faster"}))
        self.answer(sent, accepted=True, command_id="1")
        sent = self.server.receive()
        self.assertEqual((sent["name"], sent["params"]), ("driver.dismiss", {"driver": "1"}))
        self.answer(sent, accepted=False, code="starting")
        sent = self.server.receive()
        self.assertEqual((sent["name"], sent["params"]), ("driver.unassign", {"driver": "1"}))
        self.answer(sent, accepted=True, command_id="2")
        self.assertEqual(self.server.receive()["type"], "done")
        self.assertEqual(self.errors, [])
        self.assertEqual(got, ["Milan", 10, 2, False, "<driver 1>", 12, True, "starting"])

    def test_every_helper_is_there(self) -> None:
        """The game names the helpers, and they are written by hand in the core."""
        things = {"car": _core.Car, "order": _core.Order}
        self.assertTrue(_api.HELPERS)
        for helper in _api.HELPERS:
            on, _, name = helper.partition(".")
            self.assertTrue(callable(getattr(things[on], name, None)), f"the helper {helper} is missing")

    def test_the_lists_of_the_city_can_be_imported(self) -> None:
        self.assertIn("orders", _core.LISTED)
        self.assertIn("businesses", _core.LISTED)
        self.assertNotIn("memory", _core.LISTED)
        here: dict[str, Any] = {}
        exec("from delivery import *", here)
        self.assertLessEqual({"orders", "businesses", "me", "on"}, set(here))
        self.assertLessEqual({"orders", "me"}, set(dir(delivery)))

    def test_the_start_file_runs_after_hello(self) -> None:
        """python -m delivery connects and reads hello before the start file runs, so a start
        file may read and send at once; ready comes after it."""
        start = os.path.join(self.server.dir, "main.py")
        with open(start, "w") as f:
            f.write("import delivery\nprint(delivery.me.cash)\n@delivery.on.idle\ndef free(event):\n    pass\n")
        env = dict(os.environ, DELIVERY_SOCKET=self.server.path, PYTHONPATH=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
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

    def fails(self, code: str, **files: str) -> tuple[dict, str, "subprocess.Popen[str]"]:
        """A program of its own that makes a mistake: the message it sends, and what it prints."""
        self.server = FakeServer(self, self.port)
        self.addCleanup(self.server.close)
        for name, text in files.items():
            path = os.path.join(self.server.dir, f"{name}.py")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(text)
        child = self.child(code)
        # A terminal takes whatever is printed. A pipe does not: on Windows it is full after 4 KB, and then
        # the program waits. So what it prints is read from the beginning.
        printed: queue.Queue[str] = queue.Queue()
        threading.Thread(target=lambda: printed.put(child.communicate()[1]), daemon=True).start()
        got = self.server.receive()
        if got["type"] == "ready":
            self.event(5, "idle", car="1")
            got = self.server.receive()
        self.assertEqual(got["type"], "error")
        if not got.get("ends"):
            self.assertEqual(self.server.receive(), {"type": "done", "number": 5})
            self.server.close()
        err = printed.get(timeout=10)
        self.assertEqual(err.rstrip("\n"), got["error"], "the terminal shows the same")
        return got, err, child

    def test_an_error_says_where_it_happened(self) -> None:
        """The file and the line are the innermost ones of the player's own code, and the text begins
        there too. The first line of every start file here is the import."""
        handler = "@delivery.on.idle\ndef free(event):\n  "
        route = "import json\ndef way():\n    return json.loads('{')\n"
        for what, code, files, file, line, words, ends in [
            ("in a handler", handler + "1 / 0\n", {}, "main.py", 4, "ZeroDivisionError", False),
            ("in another file, inside Python's own code", "import route\n" + handler + "route.way()\n", {"route": route}, "route.py", 3, "JSONDecodeError", False),
            ("inside the client library", handler + "delivery.read('nothing')\n", {}, "main.py", 4, "there is no readable data 'nothing'", False),
            ("in the start file", "delivery.nothing\n", {}, "main.py", 2, "AttributeError", True),
            ("in the grammar of the start file", "def (:\n", {}, "main.py", 2, "SyntaxError", True),
            ("in the grammar of another file", "import route\n", {"route": "\n\nif:\n"}, "route.py", 3, "SyntaxError", True),
            ("an import of nothing", "\nimport ordrs\n", {}, "main.py", 3, "No module named 'ordrs'", True),
            ("without a text", handler + "raise ValueError\n", {}, "main.py", 4, "ValueError", False),
            ("one that cannot be printed", handler + "raise type('Odd', (Exception,), {'__str__': lambda s: 1/0})()\n", {}, "main.py", 4, "Odd", False),
            ("one so strange that Python cannot print it", handler + "raise type('Odd', (Exception,), {'__suppress_context__': property(lambda s: int('x'))})()\n", {}, "main.py", 4, "Odd, and it cannot be printed", False),
            ("one that says nonsense about itself", handler + "raise SyntaxError('Odd', (__file__, 'no number', 1, 7))\n", {}, "main.py", None, "SyntaxError", False),
            ("in a package that was installed next to it", "sys.path.append('site-packages')\nimport route\n" + handler + "route.way()\n", {"site-packages/route": route}, "main.py", 6, "JSONDecodeError", False),
            ("after the folder was left", "import os\n" + handler + "os.chdir('/'); 1 / 0\n", {}, "main.py", 5, "ZeroDivisionError", False),
        ]:
            with self.subTest(what):
                got, err, child = self.fails(code, **files)
                self.assertEqual((got.get("file"), got.get("line"), got.get("ends", False)), (file, line, ends), err)
                self.assertIn(words, got["error"])
                if line is not None and "SyntaxError" not in words and "cannot be printed" not in words:
                    self.assertIn(f"main.py\", line {line if file == 'main.py' else 5}, in ", got["error"], "the text begins at the start file")
                self.assertNotIn("runpy", got["error"])
                self.assertNotIn("in handle", got["error"])
                self.assertEqual(child.returncode, 1 if ends else 0)

    def test_a_program_that_is_not_started_ends_with_one_sentence(self) -> None:
        child = self.child("@delivery.on.idle\ndef free(event):\n  pass\n")
        ready = self.server.receive()
        self.server.send({"type": "answer", "id": ready["id"], "error": "a program can ask for 100 events"})
        want = "the game does not start this program: a program can ask for 100 events"
        self.assertEqual(self.server.receive(), {"type": "error", "error": want, "ends": True})
        self.assertEqual(child.communicate(timeout=10)[1].rstrip("\n"), want)
        self.assertEqual(child.returncode, 1)

    def test_the_library_inside_the_folder_of_the_program(self) -> None:
        shutil.copytree(os.path.dirname(_core.__file__), os.path.join(self.server.dir, "delivery"))
        self.child("@delivery.on.idle\ndef free(event):\n  delivery.read('nothing')\n")
        self.assertEqual(self.server.receive()["type"], "ready")
        self.event(5, "idle", car="1")
        got = self.server.receive()
        self.assertEqual((got["type"], got["file"], got["line"]), ("error", "main.py", 4))
        self.assertNotIn("in handle", got["error"])

    def test_a_start_file_in_another_folder(self) -> None:
        """The files next to the start file can be imported, and the names of files begin there."""
        with open(os.path.join(self.server.dir, "route.py"), "w") as f:
            f.write("way = 1 / 0\n")
        self.child("import route\n", start=os.path.join(self.server.dir, "main.py"), cwd="/")
        got = self.server.receive()
        self.assertEqual((got["type"], got["file"], got["line"]), ("error", "route.py", 1), got["error"])

    def test_what_was_printed_before_an_error_comes_first(self) -> None:
        child = self.child("print('before')\n1 / 0\n", stderr=subprocess.STDOUT)
        out, _ = child.communicate(timeout=10)
        self.assertTrue(out.startswith("before\nTraceback"), out)

    def test_an_error_with_what_is_no_text(self) -> None:
        self.child("@delivery.on.idle\ndef free(event):\n  raise ValueError(chr(0xD800) + chr(0))\n")
        self.assertEqual(self.server.receive()["type"], "ready")
        self.event(5, "idle", car="1")
        self.assertIn("ValueError", self.server.receive()["error"])
        self.assertEqual(self.server.receive(), {"type": "done", "number": 5})

    def test_a_long_error_is_cut_in_the_middle(self) -> None:
        got, _, _ = self.fails("@delivery.on.idle\ndef free(event):\n  raise ValueError('begin' + 'x' * 2_000_000 + 'end')\n")
        self.assertLess(len(got["error"]), 10_200)
        self.assertIn("ValueError: begin", got["error"])
        self.assertTrue(got["error"].endswith("end"))
        self.assertIn("characters are left out here", got["error"])

    def test_an_error_in_a_thread_does_not_end_the_program(self) -> None:
        child = self.child("def work():\n  1 / 0\nt = threading.Thread(target=work)\nt.start()\nt.join()\n@delivery.on.idle\ndef free(event): pass\n")
        got = self.server.receive()
        self.assertEqual((got["type"], got["file"], got["line"]), ("error", "main.py", 3))
        self.assertNotIn("ends", got)
        self.assertEqual(self.server.receive()["type"], "ready")
        self.server.close()
        child.communicate(timeout=10)

    def child(self, code: str, start: str = "main.py", cwd: str = "", stderr: int = subprocess.PIPE) -> "subprocess.Popen[str]":
        """A program of its own, started as the game starts it, after hello."""
        with open(os.path.join(self.server.dir, "main.py"), "w") as f:
            f.write("import delivery, sys, threading\n" + code)
        env = dict(os.environ, DELIVERY_SOCKET=self.server.path, PYTHONPATH=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
        child = subprocess.Popen([sys.executable, "-m", "delivery", start], env=env, cwd=cwd or self.server.dir, stdout=subprocess.PIPE, stderr=stderr, text=True)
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
        env = dict(os.environ, DELIVERY_SOCKET=nobody, PYTHONPATH=os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
        start = os.path.join(self.server.dir, "main.py")
        with open(start, "w") as f:
            f.write("import delivery\n")
        done = subprocess.run([sys.executable, "-m", "delivery", start], env=env, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("no game answers", done.stderr)
        self.assertNotIn("s3cret", done.stderr)

    def test_actions_are_declared_called_and_answered(self) -> None:
        @delivery.action(text="The most for a car", lowest=0, highest={"most": 500})
        def bid(most: int, how: Literal["now", "later"], quietly: bool, note):
            delivery.publish("most", most)
            return f"{most} {how} {quietly} {note}"

        @delivery.action
        def stop():
            """Stop buying."""

        def loop() -> None:
            try:
                _core._program.run(self.server.path)
            except (SystemExit, OSError, ValueError):
                pass
            except BaseException as e:  # noqa: BLE001 - shown to the test
                self.errors.append(e)

        threading.Thread(target=loop, daemon=True).start()
        self.server.send({"type": "hello", "company": "1", "repository": "ana-k/cars", "city": "3", "tick": 0})
        declared = []
        for _ in range(2):
            message = self.server.receive()
            declared.append((message["name"], message["params"]))
            self.answer(message, value={})
        self.assertEqual(declared, [
            ("declare_action", {"name": "bid", "text": "The most for a car", "parameters": [
                {"name": "most", "type": "number", "lowest": 0, "highest": 500},
                {"name": "how", "type": "choice", "choices": ["now", "later"]},
                {"name": "quietly", "type": "switch"},
                {"name": "note", "type": "text"}]}),
            ("declare_action", {"name": "stop", "text": "Stop buying.", "parameters": []}),
        ])
        self.assertEqual(self.server.receive()["type"], "ready")

        self.event(1, "action_called", call=7, action="bid", caller="cli", values={"most": 3, "how": "now", "quietly": True, "note": "n"})
        published = self.server.receive()
        self.assertEqual((published["name"], published["params"]), ("publish", {"name": "most", "value": "3"}))
        self.answer(published, value={})
        answered = self.server.receive()
        self.assertEqual((answered["name"], answered["params"], answered["number"]), ("answer", {"call": 7, "value": "3 now True n"}, 1))
        self.answer(answered, value={})
        self.assertEqual(self.server.receive(), {"type": "done", "number": 1})

        self.event(2, "action_called", call=8, action="stop", caller="ui", values={})  # it returns nothing
        self.assertEqual(self.server.receive(), {"type": "done", "number": 2})
        self.assertEqual(self.errors, [])

    def test_an_action_the_game_cannot_take(self) -> None:
        with self.assertRaisesRegex(delivery.DeliveryError, "the parameter x of the action half has to be"):
            @delivery.action
            def half(x: float):
                pass

        @delivery.action
        def twice():
            pass

        with self.assertRaisesRegex(delivery.DeliveryError, "two actions with the name twice"):
            delivery.action(twice)


class CoreOverAPortTest(CoreTest):
    """The same tests over a port with a secret, as a local run gives it on Windows."""

    port = True


if __name__ == "__main__":
    unittest.main()
