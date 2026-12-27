"""Tests of a program outside of the game, against a made-up server. The game's own repository runs the
same library against the real one."""

import http.server
import json
import os
import pathlib
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import delivery
from delivery import _api, outside

KEY = "dlv_a-key-that-nobody-may-see"


class Game:
    """A made-up server: the answers are taken in order, and every request is kept."""

    def __init__(self, test: unittest.TestCase):
        self.asked: list[dict] = []
        self.answers: list = []
        game = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                text = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                game.asked.append({"line": f"{self.command} {self.path}", "headers": dict(self.headers), "line_of": self.client_address[1],
                                   "body": json.loads(text) if text else None})
                answer = game.answers.pop(0) if game.answers else (500, {"error": "nobody expected this request"})
                if callable(answer):
                    answer = answer(self)
                    if answer is None:
                        return
                status, body, *more = answer
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/html" if isinstance(body, bytes) else "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                for name, value in more:
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(data)

            do_POST = do_GET

            def log_message(self, *args) -> None:
                pass

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def server_bind(self) -> None:  # the usual one asks for the name of this machine, which can take long
                socketserver.TCPServer.server_bind(self)
                self.server_name, self.server_port = self.server_address[:2]

        self.server = Server(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)

    def lines(self) -> list[str]:
        return [a["line"] for a in self.asked]


def hang_up(handler) -> None:
    """Close the line without an answer."""
    handler.close_connection = True


CITY = {"tick": 9, "day": 1}
ME = {"company": "1", "cash": 500, "cars": []}


class OutsideTest(unittest.TestCase):
    def setUp(self) -> None:
        self.game = Game(self)
        self.home = tempfile.mkdtemp()
        plain = {k: v for k, v in os.environ.items() if not k.startswith("DELIVERY_")}
        plain |= {"HOME": self.home, "USERPROFILE": self.home, "AppData": self.home, "DELIVERY_SERVER": self.game.address, "DELIVERY_KEY": KEY}
        plain.pop("XDG_CONFIG_HOME", None)
        for change in (mock.patch.dict(os.environ, plain, clear=True), mock.patch.object(outside, "_PAUSE", 0.01), mock.patch.object(outside, "_LONGEST_PAUSE", 0.05)):
            change.start()
            self.addCleanup(change.stop)

    def connect(self, city="3"):
        self.game.answers.append((200, ME))
        found = outside.connect(city)
        self.game.asked.clear()
        return found

    def store(self, servers) -> None:
        """What "delivery login" and "delivery use" write."""
        path = pathlib.Path(outside._settings())
        path.parent.mkdir(parents=True)
        path.write_text(servers if isinstance(servers, str) else json.dumps({"servers": servers}))

    def fails(self, wanted: str, do) -> delivery.DeliveryError:
        with self.assertRaises(delivery.DeliveryError) as caught:
            do()
        self.assertIn(wanted, str(caught.exception))
        self.assertNotIn(KEY, str(caught.exception))
        return caught.exception

    # -- finding the city --

    def test_a_city_by_its_id_and_by_its_name(self) -> None:
        self.game.answers = [(200, ME)]
        self.assertEqual(repr(outside.connect(3)), f"<city 3 at {self.game.address}>")
        self.assertEqual(self.game.lines(), ["GET /api/cities/3/data/me"])
        self.assertEqual(self.game.asked[0]["headers"]["Authorization"], "Bearer " + KEY)
        cities = [{"city": "3", "name": "My Test Town"}, {"city": "4", "name": "Riverton"}, {"city": "5", "name": "riverton!"}]
        self.game.asked.clear()
        self.game.answers = [(200, cities), (200, CITY), (200, cities), (200, cities)]
        outside.connect("my-test-town")
        self.assertEqual(self.game.lines(), ["GET /api/cities", "GET /api/cities/3/data/me"])
        self.fails("you have 2 cities with the name 'Riverton'. Say which one with its id: 4 or 5", lambda: outside.connect("Riverton"))
        self.fails("you have no city 'nowhere'", lambda: outside.connect("nowhere"))

    def test_the_key_and_the_city_of_the_cli(self) -> None:
        del os.environ["DELIVERY_KEY"]
        self.store({self.game.address: {"key": "dlv_kept", "city": "7"}, "https://delivery.simgit.io": {"key": "dlv_of-another-server"}})
        self.game.answers = [(200, CITY)] * 4
        outside.connect()
        os.environ["DELIVERY_CITY"] = "8"
        outside.connect()
        outside.connect(9)
        os.environ["DELIVERY_KEY"] = KEY
        outside.connect()
        self.assertEqual([(a["line"].split("/")[3], a["headers"]["Authorization"]) for a in self.game.asked],
                         [("7", "Bearer dlv_kept"), ("8", "Bearer dlv_kept"), ("9", "Bearer dlv_kept"), ("8", "Bearer " + KEY)])

    def test_no_city_and_no_key(self) -> None:
        self.fails("say which city", outside.connect)
        del os.environ["DELIVERY_KEY"]
        self.game.answers = [(401, {"error": "sign in first"})]
        self.fails(f"there is no access key for {self.game.address}. Make one there in Settings, and type: delivery login", lambda: outside.connect(3))
        self.assertNotIn("Authorization", self.game.asked[0]["headers"])

    def test_settings_that_cannot_be_read(self) -> None:
        for text in ('{"servers": {"https://a": {"key": "dlv_secret', "[]", '{"servers": {"%s": 5}}' % self.game.address):
            with self.subTest(text):
                with mock.patch.dict(os.environ, {k: os.path.join(self.home, str(len(text))) for k in ("HOME", "USERPROFILE", "AppData")}):
                    self.store(text)
                    error = self.fails("Remove the file and sign in again", lambda: outside.connect(3))
                    self.assertNotIn("dlv_", str(error))

    def test_the_key_goes_only_where_it_may(self) -> None:
        for address, wanted in {
            "http://delivery.simgit.io": "is not https, and anybody on the way could read the access key",
            "http://127.evil.example": "is not https",
            "http://localhost.evil.example": "is not https",
            "ftp://delivery.simgit.io": "is not the address of a server",
            "https://a@delivery.simgit.io": "is not the address of a server",
            "https://delivery.simgit.io/api": "is not the address of a server",
            "https://delivery.simgit.io:port": "is not the address of a server",
        }.items():
            with self.subTest(address), mock.patch.dict(os.environ, {"DELIVERY_SERVER": address}):
                self.fails(wanted, lambda: outside.connect(3))
        other = Game(self)
        self.game.answers = [(302, b"moved", ("Location", other.address + "/api/cities/3/data/city"))]
        self.fails("gave no answer of the game (status 302)", lambda: outside.connect(3))
        self.assertEqual(other.asked, [])
        with mock.patch.dict(os.environ, {"DELIVERY_KEY": "dlv_a\nb"}):
            self.fails("the access key holds characters that no key has", lambda: outside.connect(3))

    # -- what a program does --

    def test_the_names_are_the_same_as_inside(self) -> None:
        city = self.connect()
        me = {"company": "1", "cash": 500, "cars": [{"id": "1", "place": "4"}, {"id": "2", "road": "r1"}]}
        self.game.answers = [(200, me), (200, me), (200, {"accepted": True, "command_id": "77"}), (200, {"accepted": False, "code": "no_route"}),
                             (200, {"accepted": True, "ticks": 3}), (200, 150), (200, CITY), (200, {"roads": [{"id": "r1", "length": 5}]}), (200, [])]
        self.assertEqual(city.me.cash, 500)
        car = city.me.cars["1"]
        self.assertIsNone(car.road)
        answer = car.go_to(12, reason="the nearest storage")
        self.assertEqual((answer.accepted, answer.command_id), (True, "77"))
        self.assertEqual(car.halt().code, "no_route")
        self.assertEqual(city.can(car.go_to, 12, reason="nobody reads it").ticks, 3)
        self.assertEqual(city.route_length(1, "2"), 150)
        self.assertEqual(city.tick, 9)
        self.assertEqual(city.map.roads[0].length, 5)
        self.assertEqual(city.read("me.cars"), [])
        self.assertEqual(self.game.lines(), [
            "GET /api/cities/3/data/me", "GET /api/cities/3/data/me", "POST /api/cities/3/commands", "POST /api/cities/3/commands",
            "POST /api/cities/3/operations/can", "POST /api/cities/3/operations/city.route_length", "GET /api/cities/3/data/city",
            "GET /api/cities/3/data/city.map", "GET /api/cities/3/data/me.cars"])
        self.assertEqual(self.game.asked[2]["body"], {"name": "car.go_to", "params": {"car": "1", "place": "12", "reason": "the nearest storage"}})
        self.assertEqual(self.game.asked[4]["body"], {"command": {"name": "car.go_to", "params": {"car": "1", "place": "12"}}})
        self.assertEqual(self.game.asked[5]["body"], {"a": "1", "b": "2"})
        ids = [a["headers"].get("Delivery-Sender-Id") for a in self.game.asked]
        self.assertEqual(len({i for i in ids if i}), 4)
        self.assertIsNone(ids[0])
        with self.assertRaises(AttributeError):
            city.log
        with self.assertRaises(AttributeError):
            city.read("nothing")
        with self.assertRaises(AttributeError):
            car.fly

    def test_the_markets_and_the_commands_of_the_company(self) -> None:
        city = self.connect()
        self.game.answers = [(200, [{"id": "7", "lowest_bid": 12000}]), (200, {"accepted": True, "price": 12000}), (200, {"accepted": True, "command_id": "5"})]
        offer = city.markets.cars["7"]
        self.assertEqual(city.can(city.bid, offer, offer.lowest_bid).price, 12000)
        self.assertTrue(city.bid(offer, 12000, reason="a cheap one").accepted)
        self.assertEqual(self.game.lines(), ["GET /api/cities/3/data/markets.cars", "POST /api/cities/3/operations/can", "POST /api/cities/3/commands"])
        self.assertEqual(self.game.asked[2]["body"], {"name": "bid", "params": {"offer": "7", "amount": 12000, "reason": "a cheap one"}})
        with self.assertRaises(AttributeError):
            city.go_to

    def test_the_memory_and_the_uploaded_programs(self) -> None:
        city = self.connect()
        self.game.answers = [(200, {}), (200, {"name": "plan", "value": "6", "written_by": "ui", "tick": 1}), (404, {"error": "nothing", "code": "unknown"}),
                             (200, [{"id": "7", "repository": "ana-k/cars", "state": "running"}]), (200, {}), (200, {"accepted": False, "why": "no main.py"}),
                             (200, [{"city": "3", "name": "Riverton"}])]
        city.memory["plan"] = 6
        self.assertEqual(city.memory["plan"], "6")
        self.assertEqual(city.memory.get("nothing", 0), 0)
        self.assertEqual(city.code_status()[0].repository, "ana-k/cars")
        city.restart_code("ana-k/cars")
        self.assertEqual(city.check_code([{"name": "a.py", "text": ""}], language="python").why, "no main.py")
        self.assertEqual(city.cities()[0].name, "Riverton")
        self.assertEqual([a["body"] for a in self.game.asked if a["body"] is not None], [
            {"name": "plan", "value": "6"}, {"name": "plan"}, {"name": "nothing"}, {}, {"repository": "ana-k/cars"},
            {"files": [{"name": "a.py", "text": ""}], "language": "python"}])

    def test_what_changed(self) -> None:
        city = self.connect()
        self.game.answers = [(200, {"newest": 12, "ticks": [
            {"tick": 11, "events": [{"name": "idle", "car": "1", "why": "arrived"}], "positions": []},
            {"tick": 12, "events": [{"name": "fuel_below", "car": "2"}], "positions": []}]}), (200, {"newest": 12, "ticks": []}), (200, {"newest": 900, "ticks": []})]
        changed = city.changes(since="10")  # the memory gives text
        self.assertEqual((changed.tick, [(e.name, e.car, e.why) for e in changed.events], [t.tick for t in changed.ticks]),
                         (12, [("idle", "1", "arrived"), ("fuel_below", "2", None)], [11, 12]))
        self.assertEqual(city.changes(changed.tick), outside.Changed(tick=12, events=[], ticks=[]))
        self.assertEqual(city.changes(12, own=True), outside.Changed(tick=900, events=[], ticks=[]))
        self.assertEqual(self.game.lines(), ["GET /api/cities/3/changes?since=10", "GET /api/cities/3/changes?since=12", "GET /api/cities/3/changes?since=12&own=true"])

    # -- when something goes wrong --

    def test_the_game_says_no(self) -> None:
        city = self.connect()
        self.game.answers = [(409, {"error": "there is no program to start", "code": "no_program"}), (403, {"error": "this key is no longer valid"}), (400, {})]
        self.assertEqual(self.fails("there is no program to start", city.restart_code).code, "no_program")
        self.fails("this key is no longer valid", lambda: city.tick)
        self.fails("answered with the status 400 and no reason", lambda: city.tick)
        self.fails("cannot be sent to the game", lambda: city.me and outside._Outside(city._way.server, "3").command("car.refuel", {"amount": float("nan")}))
        self.assertEqual(len(self.game.asked), 3)  # none of them goes out again

    def test_a_library_that_does_not_fit(self) -> None:
        """The library says who it is with every request, and tells what the game says about it at once."""
        for code in ("tool_too_old", "tool_too_new"):
            self.game.answers = [(400, {"error": "update the library", "code": code})]
            self.assertEqual(self.fails("update the library", lambda: outside.connect("3")).code, code)
        city = self.connect()
        self.game.answers = [(400, {"error": "update the library", "code": "tool_too_old"})] * 2
        self.assertEqual(self.fails("update the library", city.restart_code).code, "tool_too_old")
        self.assertEqual(self.fails("update the library", lambda: city.tick).code, "tool_too_old")
        self.assertEqual([a["headers"]["Delivery-Tool"] for a in self.game.asked], [f"python {_api.API_VERSION}"] * 2)

    def test_a_no_after_a_lost_answer(self) -> None:
        """The answer of a command got lost, and then the game is a newer one, or the key is not valid any more. What
        became of the command is not known. Any other no is the answer to the command itself."""
        city = self.connect()
        for status, body, known in ((400, {"error": "update the library", "code": "tool_too_old"}, False), (403, {"error": "this key is no longer valid"}, False),
                                    (409, {"error": "the car is broken", "code": "broken"}, True)):
            for lost, sure in ((hang_up, known), ((429, {"error": "too many"}), True)):
                with self.subTest(status=status, sure=sure):
                    self.game.answers = [lost, (status, body)]
                    said = self.fails(body["error"], lambda: city._way.command("car.halt", {}))
                    self.assertEqual((said.code, str(said).endswith("Whether the game did it all the same is not known")), (body.get("code"), not sure))
        self.game.answers = [hang_up, (400, {"error": "update the library", "code": "tool_too_old"})]
        self.assertEqual(str(self.fails("update the library", lambda: city.tick)), "update the library")  # a question does nothing

    def test_a_lost_answer(self) -> None:
        """The same request goes out again, with the same sender's id, until the server is back."""
        city = self.connect()
        self.game.answers = [hang_up, (502, b"<html>Bad Gateway</html>"), (503, {"error": "the database is away"}), (429, {"error": "too many"}),
                             (200, {"accepted": True, "command_id": "5"})]
        self.assertTrue(city._way.command("car.halt", {"car": "1"}).accepted)
        self.assertEqual(len(self.game.asked), 5)
        self.assertEqual(len({a["headers"]["Delivery-Sender-Id"] for a in self.game.asked}), 1)
        self.game.answers = [hang_up, (200, CITY)]
        self.assertEqual(city.tick, 9)

    def test_a_server_that_does_not_come_back(self) -> None:
        city = self.connect()
        with mock.patch.object(outside, "_AGAIN", 0.1):
            begun = time.time()
            self.fails("nobody expected this request. Whether the game did it all the same is not known", lambda: city._way.command("car.halt", {}))
            self.assertLess(time.time() - begun, 5)
            self.game.server.shutdown()
            self.game.server.server_close()
            city = outside.OutsideCity(outside._Outside(outside._Server(self.game.address, KEY), "3"))
            self.assertNotIn("not known", str(self.fails(f"{self.game.address} does not answer: ", lambda: city._way.command("car.halt", {}))))
        self.fails("does not answer", lambda: outside.connect(3))  # the first question goes out once

    def test_a_line_that_was_closed_meanwhile(self) -> None:
        """A server closes a line that nobody used for a while. That is no failure: a new line is used at once."""
        city = self.connect()
        self.game.answers = [lambda handler: hang_up(handler) or (200, CITY), (200, CITY)]
        with mock.patch.object(outside, "_PAUSE", 1000):
            self.assertEqual((city.tick, city.tick), (9, 9))
        lines = [a["line_of"] for a in self.game.asked]
        self.assertNotEqual(lines[0], lines[1])

    def test_one_line_for_many_requests(self) -> None:
        city = self.connect()
        self.game.answers = [(200, CITY)] * 3
        for _ in range(3):
            city.tick
        self.assertEqual(len({a["line_of"] for a in self.game.asked}), 1)

    def test_a_thread_commands_while_another_waits(self) -> None:
        city = self.connect()
        go_on = threading.Event()
        self.game.answers = [lambda handler: go_on.wait(10) and (200, {"newest": 1, "ticks": []}), (200, {"accepted": True})]
        waits = threading.Thread(target=city.changes, args=(1,))
        waits.start()
        while not self.game.asked:
            time.sleep(0.001)
        self.assertTrue(city._way.command("car.halt", {}).accepted)
        self.assertTrue(waits.is_alive())
        go_on.set()
        waits.join()

    def test_ctrl_c_during_a_request(self) -> None:
        program = "import sys; sys.path.insert(0, sys.argv[1])\nfrom delivery import outside\nprint('ready', flush=True)\noutside.connect(3)"
        self.game.answers = [lambda handler: time.sleep(5)]
        if sys.platform == "win32":
            self.skipTest("Windows sends Ctrl-C in another way")
        import signal
        run = subprocess.Popen([sys.executable, "-c", program, str(pathlib.Path(__file__).resolve().parents[1])], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        assert run.stdout is not None
        run.stdout.readline()
        while not self.game.asked:
            time.sleep(0.001)
        run.send_signal(signal.SIGINT)
        _, errors = run.communicate(timeout=10)
        self.assertIn("KeyboardInterrupt", errors)
        self.assertNotIn(KEY, errors)


if __name__ == "__main__":
    unittest.main()
