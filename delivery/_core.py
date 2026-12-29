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
import functools
import json
import operator
import os
import re
import secrets
import socket
import sys
import threading
import traceback
import typing
from types import SimpleNamespace
from typing import Any, Callable, NoReturn

from . import _api


class DeliveryError(Exception):
    """The server could not do what the program asked, and said why."""

    def __init__(self, sentence: str, code: str | None = None):
        super().__init__(sentence)
        self.code = code


class _NotStarted(DeliveryError):
    """The game refused the program, for example because it asks for too many events."""


def _whole(value: Any, what: str) -> int:
    """A whole number, as the game counts. Half of a tank is 20000.0 in Python, and that is one too."""
    if isinstance(value, float) and value.is_integer():
        return int(value)
    try:
        return operator.index(value)
    except TypeError:
        raise DeliveryError(f"{what} has to be a whole number, and this is {value!r}") from None


# What the game sends, as the generated shapes ------------------------------------------


@functools.lru_cache(maxsize=None)
def _maker(hint: Any) -> Callable[[Any], Any]:
    """The function that makes a value of a type of the generated file from JSON. A field that
    was left out is None, and one the generated file does not know is passed over."""
    if dataclasses.is_dataclass(hint):
        fields = [(name, _maker(of)) for name, of in typing.get_type_hints(hint).items()]
        return lambda value: hint(**{name: None if value.get(name) is None else make(value[name]) for name, make in fields})
    if typing.get_origin(hint) is list:
        one = _maker(typing.get_args(hint)[0])
        return lambda value: [one(v) for v in value]
    kinds = [k for k in typing.get_args(hint) if k is not type(None)]
    if len(kinds) == 1 and type(None) in typing.get_args(hint):  # "Point | None"
        return _maker(kinds[0])
    return lambda value: value


def _shaped(hint: Any, value: Any) -> Any:
    return None if hint is None or value is None else _maker(hint)(value)


# The socket ----------------------------------------------------------------------------


_SOCKET_FIELDS = {f.name for f in dataclasses.fields(_api.SocketMessage)}


def _message(**fields: Any) -> dict[str, Any]:
    """A message of the socket, built through the generated shape SocketMessage, so that no
    field is written that the API description lacks. Fields left as None are left out."""
    shaped = _api.SocketMessage(**fields)
    return {k: v for k, v in dataclasses.asdict(shaped).items() if v is not None}


def _dial(address: str) -> socket.socket:
    """Open the line to the game. The address is the path of a Unix socket. On a machine without
    one, such as Windows, the runner gives tcp://127.0.0.1:<port>/<secret>: a port of this
    machine, which every program on it can reach, so the first line sent there is the secret."""
    if address.startswith("tcp://"):
        where, _, secret = address[len("tcp://"):].partition("/")
        host, _, port = where.rpartition(":")
        line = socket.create_connection((host, int(port)))
        line.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # a small message goes out at once
        line.sendall(secret.encode() + b"\n")
        return line
    if not hasattr(socket, "AF_UNIX"):
        raise ValueError("this machine has no Unix sockets, so the address must begin with tcp://")
    line = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    line.connect(address)
    return line


class _Line:
    """One line of JSON each way, over the socket the server or the runner gives.

    When the game has closed the socket, send and receive end the program in order, wherever it
    is: they raise SystemExit, which is no Exception, so a handler that catches every Exception
    does not go on with a game that is gone. It is not a class of its own, because Python is
    silent about a thread that ends this way only for SystemExit itself."""

    def __init__(self, address: str):
        self._sock = _dial(address)
        self._reader = self._sock.makefile("r", encoding="utf-8", newline="\n")
        self.over = False  # the game closed the socket
        self._sending = threading.Lock()  # two threads must not mix their lines

    def send(self, message: dict[str, Any]) -> None:
        # allow_nan=False: NaN and infinity are not JSON, and the server could not read them.
        text = json.dumps(message, separators=(",", ":"), allow_nan=False) + "\n"
        try:
            with self._sending:
                self._sock.sendall(text.encode())
        except OSError:
            self._end()

    def receive(self) -> dict[str, Any]:
        try:
            line = self._reader.readline()
        except OSError:
            line = ""
        if not line.endswith("\n"):
            self._end()
        message = json.loads(line)
        unknown = set(message) - _SOCKET_FIELDS
        if unknown or message.get("type") is None:
            raise ConnectionError(f"the server sent a message the API description does not describe: {sorted(unknown)}")
        return message

    def _end(self) -> NoReturn:
        self.over = True
        raise SystemExit(0) from None


# The program ---------------------------------------------------------------------------


class _Program:
    """Everything of the one running program: its handlers, its socket, what came over it and
    was not taken yet, and the answers it read in this handler."""

    def __init__(self) -> None:
        # By the name of the event, and the limit when it has one.
        self.handlers: dict[tuple[str, int | None], Callable[[Any], Any]] = {}
        # The actions by their names: what the game is told of each, and its function.
        self.actions: dict[str, tuple[dict[str, Any], Callable[..., Any]]] = {}
        self.ready = False  # the game knows which events the program wants
        self.refused = ""  # why it does not take them
        self.line: _Line | None = None
        self.cache: dict[str, Any] = {}
        self.handling: int | None = None  # the thread that runs a handler now
        self.event: int | None = None  # and the number of its event
        self.next_id = 0
        # A sender's id must be unique within one company in one city, also across restarts
        # and across the company's repositories, so every run starts its ids with a random part.
        self.run_id = secrets.token_hex(6)
        self.hello: dict[str, Any] = {}
        # One thread at a time asks the server. Calls from another thread wait their turn.
        self.lock = threading.RLock()
        # What came and was not taken yet. The thread that hands out events and a thread that
        # asks may wait at the same moment. One of them reads the socket, for both.
        self.came = threading.Condition()
        self.reading = False
        self.events: collections.deque[dict[str, Any]] = collections.deque()
        self.answers: collections.deque[dict[str, Any]] = collections.deque()

    # -- asking the server --

    def take(self, wanted: collections.deque[dict[str, Any]]) -> dict[str, Any]:
        """Wait for the next message of one kind: self.events or self.answers. A message of the
        other kind that comes meanwhile is kept for whoever wants it."""
        assert self.line is not None
        while True:
            with self.came:
                if self.refused:
                    raise _NotStarted(f"the game does not start this program: {self.refused}")
                if wanted:
                    return wanted.popleft()
                if self.reading:
                    self.came.wait()
                    continue
                self.reading = True
            got: dict[str, Any] = {}
            try:
                got = self.line.receive()
            finally:  # also when the game is over: the other thread then finds that out by itself
                with self.came:
                    self.reading = False
                    if got.get("type") == "event":
                        self.events.append(got)
                    elif got.get("id") == "ready":  # it is answered only when something is wrong with it
                        self.refused = got.get("error") or "no reason was given"
                    elif got.get("type") == "answer":
                        self.answers.append(got)
                    self.came.notify_all()

    def subscribe(self, name: str, limit: int | None, handler: Callable[[Any], Any]) -> None:
        """Keep the handler of an event. While it runs, a program may put another one in its place."""
        there = (name, limit) in self.handlers
        which = name if limit is None else f"{name}({limit})"
        if self.ready and not there:
            raise DeliveryError(f"a handler for the event {which} has to be there when the start file ends")
        if there and not self.ready:
            raise DeliveryError(f"there are two handlers for the event {which}. Only one function gets it, so let it do both")
        self.handlers[name, limit] = handler

    def declare(self, declared: dict[str, Any], function: Callable[..., Any]) -> None:
        """Keep an action, and tell the game about it, at once when the program is connected."""
        name = declared["name"]
        if name in self.actions and not self.ready:
            raise DeliveryError(f"there are two actions with the name {name}")
        if self.line is not None:
            self.operate("declare_action", declared)
        self.actions[name] = declared, function

    def call(self, name: str, values: dict[str, Any], number: int) -> None:
        """Do a called action, and answer with what its function returns."""
        if name not in self.actions:
            return
        result = self.actions[name][1](**values)
        if result is not None:
            self.operate("answer", {"call": number, "value": str(result)})

    def ask(self, message: dict[str, Any]) -> dict[str, Any]:
        """Send a message and wait for its answer. An event that comes meanwhile is handed out
        after the handler that waits ends: one handler at a time."""
        if self.line is None:
            raise DeliveryError("the program is not connected to the game yet: send commands from a handler")
        with self.lock:
            self.next_id += 1
            message = dict(message, id=f"{self.run_id}-{self.next_id}")
            try:
                self.line.send(message)
            except ValueError as e:
                raise DeliveryError(f"the message cannot be written as JSON: {e}") from e
            while True:
                got = self.take(self.answers)
                if got.get("id") == message["id"]:
                    return got
                if got.get("id") is None and got.get("error"):
                    # The server could not read the message far enough to know its id; only
                    # this message waits, so the answer is for it.
                    return got

    def read(self, name: str) -> Any:
        """Read one piece of readable data. Within one handler the answer is kept, so reading
        it twice costs one request; the next event starts with nothing kept. Outside of a
        handler, as in a thread of the player's own, nothing is kept: nothing would ever say
        that it is old."""
        if name not in _api.DATA:
            raise AttributeError(f"there is no readable data {name!r}")
        keep = self.handling == threading.get_ident()
        if keep and name in self.cache:
            return self.cache[name]
        answer = self.ask(_message(type="read", name=name))
        if answer.get("error"):
            raise DeliveryError(answer["error"], answer.get("code"))
        value = _shaped(_api.DATA_SHAPES[name], answer.get("value"))
        if keep:
            self.cache[name] = value
        return value

    def operate(self, name: str, params: dict[str, Any]) -> Any:
        """Do an operation of the API and return its value."""
        if name not in _api.OPERATIONS:
            raise AttributeError(f"there is no operation {name!r}")
        answer = self.ask(_message(type="operation", name=name, params=params, number=self.answering()))
        if answer.get("error"):
            raise DeliveryError(answer["error"], answer.get("code"))
        return _shaped(_api.OPERATION_SHAPES.get(name), answer.get("value"))

    def answering(self) -> int | None:
        """The number of the event whose handler asks now, for the history of decisions. A thread of the player's
        own, and the start file, answer no event."""
        return self.event if self.handling == threading.get_ident() else None

    def command(self, name: str, params: dict[str, Any]) -> Answer:
        """Send a command, with the file and line of the code that sent it."""
        file, line = _caller()
        answer = self.ask(_message(type="command", name=name, params=params, file=file, line=line, number=self.answering()))
        if answer.get("error"):
            raise DeliveryError(answer["error"], answer.get("code"))
        return Answer(accepted=bool(answer.get("accepted")), code=answer.get("code") or "",
                      command_id=answer.get("command_id"))

    # -- running --

    def connect(self, address: str) -> None:
        """Connect to the socket and read hello, as the first steps of a start."""
        self.line = _Line(address)
        self.hello = self.line.receive()
        if self.hello.get("type") != "hello":
            raise ConnectionError(f"the server did not start with hello: {self.hello}")

    def run(self, address: str) -> None:
        """Connect, then serve: the order of a start when the start file has run already."""
        self.connect(address)
        self.serve()

    def serve(self) -> None:
        """Say which events the handlers want, and hand out events until the server closes the
        socket."""
        assert self.line is not None
        if not self.ready:
            for declared, _ in list(self.actions.values()):  # those from before there was a connection
                self.operate("declare_action", declared)
        self.ready = True
        events = []
        for name, limit in self.handlers:
            sub: dict[str, Any] = {"name": name}
            if limit is not None:
                sub["limit"] = limit
            events.append(sub)
        self.line.send(_message(type="ready", id="ready", events=events))
        while True:
            self.handle(self.take(self.events))

    def handle(self, message: dict[str, Any]) -> None:
        """Call the handler of one event. A handler that fails does not stop the program: the
        error is sent and printed, and the next event is handled as usual. A handler that ends the
        program, as with sys.exit, is not done with its event: a local run waits at this tick
        for the next start."""
        assert self.line is not None
        self.cache.clear()
        self.event = message.get("number")
        self.handling = threading.get_ident()
        event = message.get("event") or {}
        name = event.get("name", "")
        handler = self.handlers.get((name, event.get("x") if name in _api.EVENTS_WITH_LIMIT else None))
        try:
            if name == _api.EVENT_ACTION_CALLED and event.get("action") in self.actions:
                self.call(event["action"], event.get("values") or {}, event["call"])
            elif handler is not None:
                handler(_event(event))
        except Exception as e:  # a player's handler may fail in any way
            self.failed(e, number=message.get("number"))
        finally:
            self.handling = None
        self.line.send(_message(type="done", number=message.get("number")))

    def failed(self, error: BaseException, ends: bool = False, number: int | None = None) -> None:
        """Tell the game about an error in the player's code, and print it. What the program
        printed before it goes out first."""
        text, file, line = _failure(error)
        try:
            sys.stdout.flush()
        except (OSError, ValueError):
            pass  # nobody reads it, or the program closed it
        try:
            if self.line is not None and not self.line.over:
                self.line.send(_message(type="error", error=text, file=file, line=line, ends=ends or None, number=number))
        finally:
            print(text, file=sys.stderr, flush=True)


_program = _Program()


class Game(typing.Protocol):
    """One way to the game. What it cannot do at all is a DeliveryError."""

    def read(self, name: str) -> Any: ...

    def operate(self, name: str, params: dict[str, Any]) -> Any: ...

    def command(self, name: str, params: dict[str, Any]) -> Answer: ...


class _Inside:
    """The way of a program inside of the game: the socket of the one running program."""

    def read(self, name: str) -> Any:
        return _program.read(name)

    def operate(self, name: str, params: dict[str, Any]) -> Any:
        return _program.operate(name, params)

    def command(self, name: str, params: dict[str, Any]) -> Answer:
        return _program.command(name, params)


_inside = _Inside()


# An error as the player reads it -------------------------------------------------------

_LONGEST = 10_000  # characters of a text that is sent


def _own(filename: str) -> bool:
    """Whether a file is the player's own: it lies in the folder of the program, and is no package
    that was installed there."""
    path = os.path.realpath(os.path.join(home, filename))
    library = os.path.dirname(os.path.realpath(__file__))
    return (path.startswith(os.path.join(home, "")) and os.path.isfile(path) and "site-packages" not in path.split(os.sep)
            and not path.startswith(os.path.join(library, "")))


def _failure(error: BaseException) -> tuple[str, str | None, int | None]:
    """What to say about an error: its text, and the file and the line of the player's code where it
    happened. The text begins at the player's code and leaves out how the library called it. When
    nothing in it is known to be the player's, it is the whole text: more, never less."""
    file, line = None, None
    if isinstance(error, _NotStarted):  # the sentence says it all, and no line of the player's is at fault
        return str(error), None, None
    try:
        begin = step = error.__traceback__
        while step is not None:
            filename = step.tb_frame.f_code.co_filename
            if _own(filename):
                begin = begin if file else step
                file, line = _where(filename), step.tb_lineno
            step = step.tb_next
        if isinstance(error, SyntaxError) and error.filename and _own(error.filename):
            # A file that could not even be read. When it is the start file, no line of the player's
            # ran, and the text of the error alone names the place.
            begin = begin if file else None
            file, line = _where(error.filename), error.lineno if isinstance(error.lineno, int) else None
        text = "".join(traceback.format_exception(type(error), error, begin)).rstrip("\n")
    except Exception as e:  # an error so strange that it cannot be printed must not end the program
        text = f"{type(error).__name__}, and it cannot be printed: {type(e).__name__}"
    if len(text) > _LONGEST:
        half = _LONGEST // 2
        text = f"{text[:half]}\n... {len(text) - 2 * half} characters are left out here ...\n{text[-half:]}"
    return text, file, line


def _thread_failed(args: Any) -> None:
    """An error that ends a thread of the player's own. The program goes on."""
    if args.exc_type is not SystemExit and args.exc_value is not None:
        _program.failed(args.exc_value)


def _event(fields: dict[str, Any]) -> SimpleNamespace:
    """An event as the handler gets it: every field of the event shape, None when missing."""
    names = [f.name for f in dataclasses.fields(_api.Event)]
    return SimpleNamespace(**{n: fields.get(n) for n in names})


# The folder of the player's program. python -m delivery sets it to the folder of the start file.
home = os.path.realpath(os.getcwd())


def _where(filename: str) -> str:
    """A file as the player knows it: relative to the folder of the program, with its folders,
    such as lib/route.py."""
    path = os.path.relpath(os.path.realpath(os.path.join(home, filename)), home)
    return os.path.basename(filename) if path.startswith("..") else path


def _caller() -> tuple[str, int]:
    """The place in the player's code that called the library. Without one, the first place outside
    of the library."""
    library = os.path.dirname(os.path.realpath(__file__))
    frame, first = sys._getframe(1), None
    while frame is not None:
        filename = frame.f_code.co_filename
        if _own(filename):
            return _where(filename), frame.f_lineno
        if first is None and os.path.dirname(os.path.realpath(filename)) != library:
            first = _where(filename), frame.f_lineno
        frame = frame.f_back
    return first or ("", 0)


def _id(value: Any) -> str:
    """An id as the API sends it: its number as text. A thing with an id may be passed too."""
    if hasattr(value, "id"):
        value = value.id
    return str(value)


# Actions -------------------------------------------------------------------------------


def action(function: Callable[..., Any] | None = None, *, text: str = "", lowest: Any = None, highest: Any = None,
           choices: dict[str, list[str]] | None = None) -> Any:
    """Make a function an action, which you, the CLI and an AI assistant can call while the program runs:

        @action(text="The most this company bids for a car", lowest=0, highest=20000)
        def set_highest_bid(amount: int):
            memory["highest_bid"] = amount
            return f"highest bid is now {amount}"

    The action has the name of the function, and its parameters are those of the function. The type of a
    parameter says what a caller gives: int a whole number, str a text, bool yes or no, and
    Literal["a", "b"] one of the choices. A list that the code makes is given with choices={"name": [...]}.
    lowest and highest are for the numbers: one limit for all, or a dict by the name of the parameter.
    What the function returns is the answer that the caller sees."""

    def declare(function: Callable[..., Any]) -> Callable[..., Any]:
        _program.declare(_declared(function, text, lowest, highest, choices or {}), function)
        return function

    return declare if function is None else declare(function)


def _declared(function: Callable[..., Any], text: str, lowest: Any, highest: Any,
              choices: dict[str, list[str]]) -> dict[str, Any]:
    name = function.__name__
    try:
        hints = typing.get_type_hints(function)
    except NameError as e:
        raise DeliveryError(f"the types of the action {name} cannot be read: {e}") from e
    parameters = []
    code = function.__code__
    for parameter in code.co_varnames[: code.co_argcount + code.co_kwonlyargcount]:
        hint = hints.get(parameter, str)
        one: dict[str, Any] = {"name": parameter}
        if parameter in choices:
            one.update(type="choice", choices=[str(c) for c in choices[parameter]])
        elif typing.get_origin(hint) is typing.Literal and all(isinstance(c, str) for c in typing.get_args(hint)):
            one.update(type="choice", choices=list(typing.get_args(hint)))
        elif hint is bool:
            one["type"] = "switch"
        elif hint is int:
            one["type"] = "number"
            for key, limit in (("lowest", lowest), ("highest", highest)):
                if isinstance(limit, dict):
                    limit = limit.get(parameter)
                if limit is not None:
                    one[key] = _whole(limit, f"the {key} value of {parameter}")
        elif hint is str:
            one["type"] = "text"
        else:
            raise DeliveryError(f"the parameter {parameter} of the action {name} has to be an int, a str, a bool "
                                'or a Literal["a", "b"] of texts')
        parameters.append(one)
    said: dict[str, Any] = {"name": name, "parameters": parameters}
    if text or function.__doc__:
        said["text"] = text or " ".join((function.__doc__ or "").split())
    return said


def publish(name: str, value: Any) -> None:
    """Show a value next to the actions, such as publish("delivered today", 12). A value is text; anything
    else is written as its text."""
    _program.operate("publish", {"name": name, "value": str(value)})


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

    def __bool__(self) -> bool:
        return self.accepted


class _On:
    """@on.idle subscribes a handler to the event idle; @on.fuel_below(20) to an event with
    the limit the code chose."""

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name not in _api.EVENTS:
            raise AttributeError(f"there is no event {name!r}")

        def subscribe(arg: Any) -> Any:
            if callable(arg):
                if name in _api.EVENTS_WITH_LIMIT:
                    raise DeliveryError(f"the event {name} needs a limit, as in @on.{name}(10000)")
                _program.subscribe(name, None, arg)
                return arg
            if name not in _api.EVENTS_WITH_LIMIT:
                raise DeliveryError(f"the event {name} has no limit: write @on.{name}")
            limit = _whole(arg, f"the limit of the event {name}")
            if limit < 1:
                raise DeliveryError(f"the limit of the event {name} has to be 1 or more, because it comes when a car has less")
            if limit >= 2**63:
                raise DeliveryError(f"the limit of the event {name} is larger than any number of the game: {limit}")

            def with_limit(handler: Callable[[Any], Any]) -> Callable[[Any], Any]:
                _program.subscribe(name, limit, handler)
                return handler
            return with_limit

        return subscribe


on = _On()


class _Params:
    """The parameters of a command or an operation, as a player gives them: by their place or by
    their name."""

    def __init__(self, name: str, *given: str):
        # The naming of the generator: car.go_to has CarGoToParams.
        camel = "".join(part.capitalize() for part in name.replace(".", "_").split("_"))
        fields = dataclasses.fields(getattr(_api, camel + "Params"))
        self._of = name
        self.names = [f.name for f in fields if f.name not in given]
        # A field of the kind id or text is text on the wire; a whole number stays a number.
        self._text = {f.name for f in fields if str(f.type).startswith("str")}
        self._numbers = {f.name for f in fields if str(f.type).startswith("int")}
        self._texts = {f.name for f in fields if str(f.type).startswith("list[str]")}

    def _value(self, name: str, value: Any) -> Any:
        if name in self._text and (isinstance(value, (int, str)) or hasattr(value, "id")):
            return _id(value)
        if name in self._numbers:
            return _whole(value, f"{name} of {self._of}")
        if name in self._texts and not isinstance(value, str):
            return [_id(v) for v in value]
        if isinstance(value, list):
            return [dataclasses.asdict(v) if dataclasses.is_dataclass(v) and not isinstance(v, type) else v for v in value]
        return value

    def build(self, args: tuple[Any, ...], kwargs: dict[str, Any], by_name: tuple[str, ...] = ()) -> dict[str, Any]:
        """by_name are the ones that have no place."""
        places = [n for n in self.names if n not in by_name]
        if len(args) > len(places):
            raise TypeError(f"{self._of} takes {len(places)} values: {', '.join(places) or 'none'}")
        params = {name: self._value(name, value) for name, value in zip(places, args)}
        for name, value in kwargs.items():
            if name not in self.names:
                raise TypeError(f"{self._of} has no parameter {name!r}")
            if value is not None:
                params[name] = self._value(name, value)
        return params


def _operation(game: Game, name: str) -> Callable[..., Any]:
    """An operation as a function: city.route_length(a, b)."""
    params = _Params(name)

    def call(*args: Any, **kwargs: Any) -> Any:
        return game.operate(name, params.build(args, kwargs))
    return call


class _CommandMethod:
    """A command of a thing, as a method: car.go_to(place, reason=...), or one of the company, as a
    function: bid(offer, amount). Its can(...) asks what the command would do, without sending it."""

    def __init__(self, game: Game, name: str, **thing: str):
        """thing is the thing that the command is for, with its id. A command of the company has none."""
        self._game = game
        self._command = name
        self._thing = thing
        self._params = _Params(name, *thing)

    def _build(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
        return self._thing | self._params.build(args, kwargs, by_name=("reason",))

    def __call__(self, *args: Any, **kwargs: Any) -> Answer:
        return self._game.command(self._command, self._build(args, kwargs))

    def can(self, *args: Any, **kwargs: Any) -> Any:
        params = self._build(args, kwargs)
        params.pop("reason", None)
        return self._game.operate("can", {"command": {"name": self._command, "params": params}})


class _Thing:
    """A thing the code reads, such as a car or an order: its fields as attributes, and its commands
    as methods."""

    _kind = ""

    def __init__(self, fields: Any, game: Game = _inside):
        self._fields = fields
        self._game = game
        self._kind = self._kind or re.sub(r"\B([A-Z])", r" \1", type(fields).__name__).lower()  # a CarOffer is a "car offer"

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):  # Python asks for names of its own, also before _fields is there
            raise AttributeError(name)
        if hasattr(self._fields, name):
            return getattr(self._fields, name)
        # A business also takes the commands of its own kind: shop.set_retail_price(…).
        kinds = [self._kind, getattr(self._fields, "kind", None)] if self._kind == "business" else [self._kind]
        for kind in kinds:
            if kind and f"{kind}.{name}" in _api.COMMANDS:
                return _CommandMethod(self._game, f"{kind}.{name}", **{kind: self._fields.id})
        help = f". {name}(…) is a call of its own: from delivery import {name}" if name in _api.COMMANDS else ""
        raise AttributeError(f"{'an' if self._kind[0] in 'aeiou' else 'a'} {self._kind} has no {name!r}{help}")

    def __repr__(self) -> str:
        return f"<{self._kind} {self._fields.id}>"


# The helpers stand in the two classes below. They only combine what the code can read, and ask the game
# whenever a rule is needed. _api.HELPERS names them all.


class Car(_Thing):
    _kind = "car"

    @property
    def orders(self) -> list[Order]:
        """The orders the car has taken, in the order it took them."""
        taken = self._fields.orders or []
        there = {order.id: order for order in _listed(self._game, "orders")} if taken else {}
        return [there[i] for i in taken if i in there]  # one may have run out of time since the car was read

    def has_all(self, order: Any) -> bool:
        """Whether the car carries every item of the order."""
        return bool(order.items) and not self._missing(order)

    def _missing(self, order: Any) -> list[str]:
        """The items of an order that the car still has to load."""
        loaded = {goods.item: goods.weight for goods in self.cargo or [] if goods.order == order.id}
        return [wanted.item for wanted in order.items or [] if loaded.get(wanted.item, 0) < wanted.weight]


class Order(_Thing):
    _kind = "order"

    def next_storage(self, car: Car) -> _api.Business | None:
        """The nearest storage, by route, that has an item the car still needs for this order. None when
        the car needs no more."""
        items = car._missing(self)
        if not items:
            return None
        # A car on a road can turn off at the next place.
        start = car.place or next(iter(car.route or []), None)
        return _operation(self._game, "city.nearest")(start, "storage", items)


class Driver(_Thing):
    _kind = "driver"


_THINGS: dict[str, type[_Thing]] = {"MyCar": Car, "MyDriver": Driver, "Order": Order}


class Things:
    """Many things, each with an id: walk them with for, count them with len, or take one by its id, such
    as me.cars[id]. An id that is there can be asked for with in."""

    def __init__(self, all_of_them: Callable[[], list[Any]], missing: str):
        self._all = all_of_them
        self._missing = missing

    def __iter__(self) -> Any:
        return iter(self._all())

    def __len__(self) -> int:
        return len(self._all())

    def __contains__(self, thing: Any) -> bool:
        return self.get(thing) is not None

    def __getitem__(self, thing: Any) -> Any:
        found = self.get(thing)
        if found is None:
            raise KeyError(f"{self._missing} {_id(thing)}")
        return found

    def get(self, thing: Any, default: Any = None) -> Any:
        """The thing with this id, or the default when there is none."""
        return next((one for one in self._all() if one.id == _id(thing)), default)

    def __repr__(self) -> str:
        return repr(self._all())


class Cars(Things):
    """The company's cars."""

    def __init__(self, cars: list[_api.MyCar], game: Game = _inside):
        made = [Car(c, game) for c in cars]
        super().__init__(lambda: made, "the company has no car")


class Drivers(Things):
    """The company's drivers."""

    def __init__(self, drivers: list[_api.MyDriver], game: Game = _inside):
        made = [Driver(d, game) for d in drivers]
        super().__init__(lambda: made, "the company has no driver")


# The lists that belong to no company, such as orders. The names come from the generated file.
LISTED = tuple(name for name, shape in _api.DATA_SHAPES.items()
               if "." not in name and typing.get_origin(shape) is list and hasattr(typing.get_args(shape)[0], "__dataclass_fields__")
               and "id" in typing.get_args(shape)[0].__dataclass_fields__)


def _listed(game: Game, name: str) -> Things:
    """What orders and businesses are. They are read whenever they are used, and within one handler they
    are read once, like everything else."""
    def read() -> list[Any]:
        return [_THINGS.get(type(fields).__name__, _Thing)(fields, game) for fields in game.read(name)]
    return Things(read, f"among the {name} there is none with the id")


# The commands that are for the company as a whole, such as bid. A command of a thing has a dot: car.go_to.
COMPANY_COMMANDS = tuple(name for name in _api.COMMANDS if "." not in name)


def named(name: str) -> Any:
    """What the package has under a name of the API description: orders, businesses and every other list of the
    city, and the commands of the company, such as bid."""
    if name in COMPANY_COMMANDS:
        return _CommandMethod(_inside, name)
    if name not in LISTED:
        raise AttributeError(f"delivery has no {name!r}")
    return _listed(_inside, name)


def _field(game: Game, of: str, name: str) -> Any:
    """What me.<name> and city.<name> are: readable data with this name, such as city.map, or a
    field of me or city."""
    if f"{of}.{name}" in _api.DATA:
        return game.read(f"{of}.{name}")
    if name in {f.name for f in dataclasses.fields(_api.DATA_SHAPES[of])}:
        return getattr(game.read(of), name)
    raise AttributeError(f"{of} has no {name!r}")


class _Me:
    """The company's own data. me.cars reads the cars and me.drivers the drivers; every other field reads me."""

    def __init__(self, game: Game):
        self._game = game

    @property
    def cars(self) -> Cars:
        # Read from me, so that the cars and the rest of me are of the same tick.
        return Cars(self._game.read("me").cars, self._game)

    @property
    def drivers(self) -> Drivers:
        return Drivers(self._game.read("me").drivers, self._game)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return _field(self._game, "me", name)


me = _Me(_inside)


class _City:
    """The city: city.tick and the other fields of the city, city.map, city.orders, city.businesses, and
    the operations on the city, such as city.route_length(a, b)."""

    def __init__(self, game: Game):
        self._game = game

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if f"city.{name}" in _api.OPERATIONS:
            return _operation(self._game, f"city.{name}")
        if name in LISTED:
            return _listed(self._game, name)
        return _field(self._game, "city", name)


city = _City(_inside)


class _Markets:
    """The markets of the city: markets.cars, markets.loans and every other one, each a list of offers."""

    def __init__(self, game: Game):
        self._game = game

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_") or f"markets.{name}" not in _api.DATA:
            raise AttributeError(f"there is no market of {name}")
        return _listed(self._game, f"markets.{name}")


markets = _Markets(_inside)


class _Memory:
    """The company's memory, which lasts across restarts: memory["plan"] = "north". A value
    is text; anything else is written as its text."""

    def __init__(self, game: Game):
        self._game = game

    def __getitem__(self, name: str) -> str:
        try:
            return self._game.operate("memory_read", {"name": name}).value
        except DeliveryError as e:
            if e.code != _api.CODE_UNKNOWN:
                raise  # the game could not look, which does not mean that nothing is there
            raise KeyError(name) from e

    def __setitem__(self, name: str, value: Any) -> None:
        self._game.operate("memory_write", {"name": name, "value": str(value)})

    def __delitem__(self, name: str) -> None:
        self._game.operate("memory_remove", {"name": name})

    def get(self, name: str, default: Any = None) -> Any:
        try:
            return self[name]
        except KeyError:
            return default


memory = _Memory(_inside)


def can(command: _CommandMethod, *args: Any, **kwargs: Any) -> Any:
    """What a command would do if it were sent now, without sending it:
    can(car.go_to, place) or can(bid, offer, amount). The answer has accepted, code, and for a
    drive route_length and ticks."""
    if not isinstance(command, _CommandMethod):
        raise TypeError("can takes a command, such as can(car.go_to, place)")
    return command.can(*args, **kwargs)


def cities() -> Any:
    """The player's cities, and the listed shared cities, as the operation cities gives them."""
    return _program.operate("cities", {})


def read(name: str) -> Any:
    """Read any readable data by its name, such as city.map: read("city.map").roads."""
    return _program.read(name)


def log(text: Any) -> None:
    """Write a line into the company's log."""
    _program.operate("log", {"text": str(text)})


def run() -> None:
    """Connect to the socket in DELIVERY_SOCKET and hand out events until the server closes
    it. python -m delivery calls this after the start file has run."""
    if _program.line is None:
        connect()
    try:
        _program.serve()
    except SystemExit:
        if _program.line is None or not _program.line.over:
            raise  # a handler ended the program itself


def connect() -> None:
    """Connect to the socket in DELIVERY_SOCKET and read hello. python -m delivery does this
    before it runs the start file, as communication.md orders a start."""
    address = os.environ.get("DELIVERY_SOCKET")
    if not address:
        raise SystemExit("DELIVERY_SOCKET is not set: the code container or the runner sets it to the game's socket")
    try:
        _program.connect(address)
    except (OSError, ValueError, SystemExit) as e:
        shown = address.rpartition("/")[0] if address.startswith("tcp://") else address  # the secret stays out of the log
        why = "it closed the socket" if isinstance(e, SystemExit) else e
        raise SystemExit(f"no game answers at {shown}: {why}") from e
