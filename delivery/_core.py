"""The core of the client library: the connection to the server, the handing out of events
to handlers one at a time, reads with their cache, commands and operations.

It holds no list of its own. Every name of an event, a command, an operation and a piece of
readable data comes from the generated file, _api.py, which the game's release step writes
from the API description. A new command in the game needs no change here.

It holds no rule of the game either. A question that needs a rule, such as a route length,
is an operation that the server answers.
"""

from __future__ import annotations

import collections
import dataclasses
import inspect
import json
import os
import socket
import sys
import traceback
from types import SimpleNamespace
from typing import Any, Callable

from . import _api


class DeliveryError(Exception):
    """The server could not do what the program asked, and said why."""

    def __init__(self, sentence: str, code: str | None = None):
        super().__init__(sentence)
        self.code = code


# The socket ----------------------------------------------------------------------------


class _Line:
    """One line of JSON each way, over the Unix socket the server or the runner gives."""

    def __init__(self, path: str):
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.connect(path)
        self._reader = self._sock.makefile("r", encoding="utf-8", newline="\n")
        self._writer = self._sock.makefile("w", encoding="utf-8", newline="\n")

    def send(self, message: dict[str, Any]) -> None:
        self._writer.write(json.dumps(message, separators=(",", ":")) + "\n")
        self._writer.flush()

    def receive(self) -> dict[str, Any]:
        line = self._reader.readline()
        if not line:
            raise ConnectionError("the server closed the socket")
        return json.loads(line)


# The program ---------------------------------------------------------------------------


class _Program:
    """Everything of the one running program: its handlers, its socket, the events that came
    while a handler waited for an answer, and the answers it read in this handler."""

    def __init__(self) -> None:
        self.handlers: dict[str, tuple[Callable[[Any], Any], int | None]] = {}
        self.line: _Line | None = None
        self.waiting: collections.deque[dict[str, Any]] = collections.deque()
        self.cache: dict[str, Any] = {}
        self.next_id = 0
        self.hello: dict[str, Any] = {}

    # -- asking the server --

    def ask(self, message: dict[str, Any]) -> dict[str, Any]:
        """Send a message and wait for its answer. An event that comes meanwhile is kept, and
        handed out after the handler that waits ends: one handler at a time."""
        if self.line is None:
            raise DeliveryError("the program is not connected to the game yet: send commands from a handler")
        self.next_id += 1
        message = dict(message, id=f"m{self.next_id}")
        self.line.send(message)
        while True:
            got = self.line.receive()
            if got.get("type") == "event":
                self.waiting.append(got)
                continue
            if got.get("type") == "answer" and got.get("id") == message["id"]:
                return got

    def read(self, name: str) -> Any:
        """Read one piece of readable data. Within one handler the answer is kept, so reading
        it twice costs one request; the next event starts with nothing kept."""
        if name not in _api.DATA:
            raise AttributeError(f"there is no readable data {name!r}")
        if name not in self.cache:
            answer = self.ask({"type": "read", "name": name})
            if answer.get("error"):
                raise DeliveryError(answer["error"], answer.get("code"))
            self.cache[name] = answer.get("value")
        return self.cache[name]

    def operate(self, name: str, params: dict[str, Any]) -> Any:
        """Do an operation of the API and return its value."""
        if name not in _api.OPERATIONS:
            raise AttributeError(f"there is no operation {name!r}")
        answer = self.ask({"type": "operation", "name": name, "params": params})
        if answer.get("error"):
            raise DeliveryError(answer["error"], answer.get("code"))
        if name in ("memory_write", "memory_remove"):
            self.cache.pop("memory", None)
        return answer.get("value")

    def command(self, name: str, params: dict[str, Any], depth: int = 2) -> Answer:
        """Send a command, with the file and line of the code that sent it."""
        caller = inspect.stack()[depth]
        answer = self.ask({
            "type": "command", "name": name, "params": params,
            "file": os.path.basename(caller.filename), "line": caller.lineno,
        })
        if answer.get("error"):
            raise DeliveryError(answer["error"], answer.get("code"))
        self.cache.clear()  # what the code reads next may have changed by its own command
        return Answer(accepted=bool(answer.get("accepted")), code=answer.get("code") or "",
                      command_id=answer.get("command_id"))

    # -- running --

    def run(self, path: str) -> None:
        """Connect, say which events the handlers want, and hand out events until the server
        closes the socket."""
        self.line = _Line(path)
        self.hello = self.line.receive()
        if self.hello.get("type") != "hello":
            raise ConnectionError(f"the server did not start with hello: {self.hello}")
        events = []
        for name, (_, limit) in self.handlers.items():
            sub: dict[str, Any] = {"name": name}
            if limit is not None:
                sub["limit"] = limit
            events.append(sub)
        self.line.send({"type": "ready", "events": events})
        while True:
            message = self.waiting.popleft() if self.waiting else self.line.receive()
            if message.get("type") == "event":
                self.handle(message)

    def handle(self, message: dict[str, Any]) -> None:
        """Call the handler of one event. A handler that fails does not stop the program: the
        error is printed, and the next event is handled as usual."""
        self.cache.clear()
        event = message.get("event") or {}
        handler = self.handlers.get(event.get("name", ""))
        try:
            if handler is not None:
                handler[0](_event(event))
        except Exception:  # a player's handler may fail in any way
            traceback.print_exc(file=sys.stderr)
        finally:
            assert self.line is not None
            self.line.send({"type": "done", "number": message.get("number")})


_program = _Program()


def _event(fields: dict[str, Any]) -> SimpleNamespace:
    """An event as the handler gets it: every field of the event shape, None when missing."""
    names = [f.name for f in dataclasses.fields(_api.Event)]
    return SimpleNamespace(**{n: fields.get(n) for n in names})


def _id(value: Any) -> str:
    """An id as the API sends it: its number as text. A thing with an id may be passed too."""
    if hasattr(value, "id"):
        value = value.id
    return str(value)


# What a player uses --------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Answer:
    """The answer to a command: accepted, or refused with its code."""

    accepted: bool
    code: str = ""
    command_id: str | None = None

    @property
    def refused(self) -> bool:
        return not self.accepted


class _On:
    """@on.idle subscribes a handler to the event idle; @on.fuel_below(20) to an event with
    the limit the code chose."""

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name not in _api.EVENTS:
            raise AttributeError(f"there is no event {name!r}")

        def subscribe(arg: Any) -> Any:
            if callable(arg):
                _program.handlers[name] = (arg, None)
                return arg

            def with_limit(handler: Callable[[Any], Any]) -> Callable[[Any], Any]:
                _program.handlers[name] = (handler, int(arg))
                return handler
            return with_limit

        return subscribe


on = _On()


def _params_class(command: str) -> Any:
    """The generated parameters of a command, by the naming of the generator: car.go_to has
    CarGoToParams."""
    camel = "".join(part.capitalize() for part in command.replace(".", "_").split("_"))
    return getattr(_api, camel + "Params")


class _CommandMethod:
    """A command of a thing, as a method: car.go_to(place, reason=...). Its can(...) asks what
    the command would do, without sending it."""

    def __init__(self, thing: str, thing_id: str, name: str):
        self._command = f"{thing}.{name}"
        self._thing = thing
        self._thing_id = thing_id
        fields = [f.name for f in dataclasses.fields(_params_class(self._command))]
        self._params = [f for f in fields if f not in (thing, "reason")]

    def _build(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        if len(args) > len(self._params):
            raise TypeError(f"{self._command} takes {len(self._params)} values: {', '.join(self._params) or 'none'}")
        params: dict[str, Any] = {self._thing: self._thing_id}
        for name, value in zip(self._params, args):
            params[name] = _id(value) if isinstance(value, (int, str)) or hasattr(value, "id") else value
        for name, value in kwargs.items():
            if name not in self._params and name != "reason":
                raise TypeError(f"{self._command} has no parameter {name!r}")
            if value is not None:
                params[name] = value
        return params

    def __call__(self, *args: Any, **kwargs: Any) -> Answer:
        return _program.command(self._command, self._build(args, kwargs))

    def can(self, *args: Any, **kwargs: Any) -> Any:
        params = self._build(args, kwargs)
        params.pop("reason", None)
        value = _program.operate("can", {"command": {"name": self._command, "params": params}})
        return SimpleNamespace(**value)


class _Thing:
    """A thing the code reads, such as a car: its fields as attributes, and its commands as
    methods."""

    _kind = ""

    def __init__(self, fields: dict[str, Any]):
        self._fields = fields

    def __getattr__(self, name: str) -> Any:
        if name in self._fields:
            return self._fields[name]
        if f"{self._kind}.{name}" in _api.COMMANDS:
            return _CommandMethod(self._kind, self._fields["id"], name)
        raise AttributeError(f"a {self._kind} has no {name!r}")

    def __repr__(self) -> str:
        return f"<{self._kind} {self._fields.get('id')}>"


class Car(_Thing):
    _kind = "car"


class Cars:
    """The company's cars: walk them with for, or take one by its id with me.cars[id]."""

    def __init__(self, cars: list[dict[str, Any]]):
        self._cars = [Car(c) for c in cars]

    def __iter__(self) -> Any:
        return iter(self._cars)

    def __len__(self) -> int:
        return len(self._cars)

    def __getitem__(self, car_id: Any) -> Car:
        for car in self._cars:
            if car.id == _id(car_id):
                return car
        raise KeyError(f"the company has no car {car_id}")


class _Me:
    """The company's own data. me.cars reads the cars; every other field reads me."""

    @property
    def cars(self) -> Cars:
        return Cars(_program.read("me.cars"))

    def __getattr__(self, name: str) -> Any:
        me = _program.read("me")
        if name in me:
            return me[name]
        raise AttributeError(f"me has no {name!r}")


me = _Me()


class _City:
    """The city: city.tick and the other fields of the city, and the operations on the city,
    such as city.route_length(a, b)."""

    def __getattr__(self, name: str) -> Any:
        operation = f"city.{name}"
        if operation in _api.OPERATIONS:
            fields = [f.name for f in dataclasses.fields(_params_class(operation))]

            def call(*args: Any) -> Any:
                return _program.operate(operation, {f: _id(a) for f, a in zip(fields, args)})
            return call
        city = _program.read("city")
        if name in city:
            return city[name]
        raise AttributeError(f"the city has no {name!r}")


city = _City()


class _Memory:
    """The company's memory, which lasts across restarts: memory["plan"] = "north". A value
    is text; anything else is written as its text."""

    def __getitem__(self, name: str) -> str:
        try:
            return _program.operate("memory_read", {"name": name})["value"]
        except DeliveryError as e:
            raise KeyError(name) from e

    def __setitem__(self, name: str, value: Any) -> None:
        _program.operate("memory_write", {"name": name, "value": str(value)})

    def __delitem__(self, name: str) -> None:
        _program.operate("memory_remove", {"name": name})

    def get(self, name: str, default: Any = None) -> Any:
        try:
            return self[name]
        except KeyError:
            return default


memory = _Memory()


def read(name: str) -> Any:
    """Read any readable data by its name, such as map or positions."""
    return _program.read(name)


def log(text: Any) -> None:
    """Write a line into the company's log."""
    _program.operate("log", {"text": str(text)})


def run() -> None:
    """Connect to the socket in DELIVERY_SOCKET and hand out events until the server closes
    it. python -m delivery calls this after the start file has run."""
    path = os.environ.get("DELIVERY_SOCKET")
    if not path:
        raise SystemExit("DELIVERY_SOCKET is not set: the code container or the runner sets it to the game's socket")
    try:
        _program.run(path)
    except ConnectionError:
        pass  # the server closed the socket: the program ends
