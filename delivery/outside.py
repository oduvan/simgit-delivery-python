"""A program outside of the game: it runs on the player's own machine, and controls a company in a
live city over HTTPS, with an access key.

    from delivery import outside

    city = outside.connect("riverton")
    tick = city.tick
    while True:
        changed = city.changes(since=tick)  # waits a moment when nothing changed
        for event in changed.events:
            ...
        tick = changed.tick

It can do everything that uploaded code can do, but no event is sent to it: it asks what changed. The
names are the same: city.me, city.map, city.memory, city.bid(offer, amount), car.go_to(place, reason="...").

The key and the server are those of the CLI: what "delivery login" stored, or DELIVERY_KEY and
DELIVERY_SERVER. The key goes to the server it was made for and to nobody else.

Like the core, this file holds no name of a command and no rule of the game.
"""

from __future__ import annotations

import dataclasses
import http.client
import ipaddress
import json
import os
import secrets
import socket
import sys
import threading
import time
import unicodedata
import urllib.parse
from typing import Any

from . import _api, _core
from ._core import Answer, DeliveryError

__all__ = ["Changed", "OutsideCity", "connect"]

_DEFAULT_SERVER = "https://delivery.simgit.io"
_TIMEOUT = 45.0  # seconds for one request. The question what changed waits up to 20 on the server
_AGAIN = 60.0  # seconds in which a request that got no answer goes out again
_PAUSE = 1.0  # seconds before the first new try. Each pause is twice as long as the one before
_LONGEST_PAUSE = 10.0


@dataclasses.dataclass(frozen=True)
class Changed:
    """What changed since a tick."""

    tick: int  # the newest tick in this answer. Ask again from here
    events: list[_api.Event]  # of the company, the oldest first
    ticks: list[_api.TickChange]  # every tick, with all that changed in it


def connect(city: Any = None) -> OutsideCity:
    """Find a city, by its id or by its name, and check that the player has a company there. Without a name it is
    the one in DELIVERY_CITY, or the one that "delivery use" chose."""
    address = _address(os.environ.get("DELIVERY_SERVER") or _DEFAULT_SERVER)
    kept = _kept(address)
    key = os.environ.get("DELIVERY_KEY") or kept.get("key") or ""
    if any(c <= " " or c > "~" for c in key):
        raise DeliveryError("the access key holds characters that no key has. Copy it again from Settings")
    server = _Server(address, key)
    name = str(city if city is not None else os.environ.get("DELIVERY_CITY") or kept.get("city") or "")
    if not name:
        raise DeliveryError('say which city: outside.connect("riverton"), or choose one with: delivery use <city>')
    way = _Outside(server, name if _digits(name) else _named(server, name))
    way.read("me", patient=False)  # anybody may look at a city, and only a company can play
    return OutsideCity(way)


class OutsideCity:
    """A city, seen from outside. It has every name that city has for uploaded code, such as city.tick,
    city.map and city.route_length(a, b), and what else a program needs: me, markets, memory, can, read, cities, and
    the commands of the company, such as city.bid(offer, amount).
    What only a program outside can do are methods too, such as city.code_status().

    Nothing that is read is kept: every read asks the game."""

    def __init__(self, way: _Outside):
        self._way = way
        self._city = _core._City(way)
        self.me = _core._Me(way)
        self.markets = _core._Markets(way)
        self.memory = _core._Memory(way)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        if name in _api.OUTSIDE_OPERATIONS:
            return _core._operation(self._way, name)
        if name in _core.COMPANY_COMMANDS:
            return _core._CommandMethod(self._way, name)
        return getattr(self._city, name)

    def changes(self, since: Any, own: bool = False) -> Changed:
        """What changed after a tick. When nothing did, the game waits up to 20 seconds for the next
        tick. One answer has at most 100 ticks.

        With own=True it is only the events that your company alone is told of. Then one answer looks
        through up to 1000 ticks, and the game waits for the next such event."""
        got = self._way.changes(int(since), own)
        return Changed(tick=got.newest, ticks=got.ticks, events=[event for tick in got.ticks for event in tick.events])

    def can(self, command: Any, *args: Any, **kwargs: Any) -> Any:
        """What a command would do if it were sent now: city.can(car.go_to, place)."""
        return _core.can(command, *args, **kwargs)

    def read(self, name: str) -> Any:
        """Read any readable data by its name, such as city.map."""
        return self._way.read(name)

    def cities(self) -> Any:
        """The player's cities, and the shared cities that are listed."""
        return _cities(self._way.server)

    def __repr__(self) -> str:
        return f"<city {self._way.city} at {self._way.server.address}>"


class _Outside:
    """The way to the game from outside: one city of one server."""

    def __init__(self, server: _Server, city: str):
        self.server = server
        self.city = city
        self._path = "/api/cities/" + urllib.parse.quote(city, safe="")

    def read(self, name: str, patient: bool = True) -> Any:
        if name not in _api.DATA:
            raise AttributeError(f"there is no readable data {name!r}")
        value = self.server.ask("GET", f"{self._path}/data/{urllib.parse.quote(name, safe='')}", patient=patient)
        return _core._shaped(_api.DATA_SHAPES[name], value)

    def operate(self, name: str, params: dict[str, Any]) -> Any:
        value = self.server.ask("POST", f"{self._path}/operations/{urllib.parse.quote(name, safe='')}", params)
        return _core._shaped(_api.OPERATION_SHAPES.get(name), value)

    def command(self, name: str, params: dict[str, Any]) -> Answer:
        got = self.server.ask("POST", f"{self._path}/commands", {"name": name, "params": params})
        return Answer(accepted=bool(got.get("accepted")), code=got.get("code") or "", command_id=got.get("command_id"))

    def changes(self, since: int, own: bool) -> Any:
        return _core._shaped(_api.Changes, self.server.ask("GET", f"{self._path}/changes?since={since}" + ("&own=true" if own else "")))


def _cities(server: _Server, patient: bool = True) -> Any:
    return _core._shaped(_api.OPERATION_SHAPES[_api.OPERATION_CITIES], server.ask("GET", "/api/cities", patient=patient))


def _digits(name: str) -> bool:
    return all(c in "0123456789" for c in name)


def _named(server: _Server, name: str) -> str:
    """The id of the player's city with a name, as the CLI compares names."""
    found = [c.city for c in _cities(server, patient=False) if _slug(c.name) == _slug(name)]
    if not found:
        raise DeliveryError(f"you have no city {name!r}")
    if len(found) > 1:
        raise DeliveryError(f"you have {len(found)} cities with the name {name!r}. Say which one with its id: {' or '.join(found)}")
    return found[0]


def _slug(name: str) -> str:
    """A name as it is easy to type: small letters and digits, with - for everything else."""
    plain = "".join(c if unicodedata.category(c)[0] in "LM" or c.isdecimal() else " " for c in name.lower())
    return "-".join(plain.split()) or name


# The server and the key ----------------------------------------------------------------


def _address(text: str) -> str:
    """The address of a server: the scheme, the host and the port, and nothing else. Without a scheme it
    is https."""
    try:
        url = urllib.parse.urlsplit(text if "://" in text else "https://" + text)
        good = bool(url.hostname) and url.scheme in ("http", "https") and "@" not in url.netloc and (url.port or 1) > 0
    except ValueError:
        good = False
    if not good or url.path.strip("/") or url.query or url.fragment:
        raise DeliveryError("DELIVERY_SERVER is not the address of a server. It looks like " + _DEFAULT_SERVER)
    return f"{url.scheme}://{url.netloc.lower()}"


def _settings() -> str:
    """The file in which the CLI keeps the keys, in the folder that the system has for settings."""
    home = os.path.expanduser("~")
    if sys.platform == "win32":
        folder = os.environ.get("AppData") or os.path.join(home, "AppData", "Roaming")
    elif sys.platform == "darwin":
        folder = os.path.join(home, "Library", "Application Support")
    else:
        folder = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    return os.path.join(folder, "delivery", "settings.json")


def _kept(address: str) -> dict[str, Any]:
    """What the CLI keeps for one server: the key and the city. The text of the file never goes into an
    error, because it holds keys."""
    path = _settings()
    try:
        with open(path, encoding="utf-8") as file:
            kept = (json.load(file).get("servers") or {}).get(address) or {}
            if isinstance(kept, dict):
                return kept
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise DeliveryError(f"the settings in {path} cannot be read: {e.strerror}") from None
    except (ValueError, AttributeError):
        pass
    raise DeliveryError(f"the settings in {path} cannot be read. Remove the file and sign in again with: delivery login") from None


def _own(host: str) -> bool:
    """Whether a host is this machine. What goes there passes no foreign network."""
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False  # a name, which may lead anywhere


class _NoAnswer(Exception):
    """No answer of the game came. perhaps says that the request may have reached it all the same."""

    def __init__(self, why: str, perhaps: bool):
        super().__init__(why)
        self.perhaps = perhaps


_UNKNOWN = ". Whether the game did it all the same is not known"


class _Server:
    """One server of the game, with the key that belongs to it."""

    def __init__(self, address: str, key: str):
        self.address = address
        self._url = urllib.parse.urlsplit(address)
        # The game reads from Delivery-Tool whether this library and it still fit together.
        self._headers = {"Accept": "application/json", "User-Agent": "delivery-python", "Delivery-Tool": f"python {_api.API_VERSION}"}
        if key:
            if self._url.scheme != "https" and not _own(self._url.hostname or ""):
                raise DeliveryError(f"{address} is not https, and anybody on the way could read the access key. It was not sent")
            self._headers["Authorization"] = "Bearer " + key
        self._mine = threading.local()  # each thread has a line of its own, because one question may wait long

    def ask(self, method: str, path: str, body: Any = None, patient: bool = True) -> Any:
        """Send a request, and give back what the game answers. When no answer comes, the same request
        goes out again for a minute, with the same sender's id, and the game does it only once. So a
        program goes on by itself after the server was away for a moment."""
        headers, text = dict(self._headers), None
        if method == "POST":
            try:
                text = json.dumps(body, separators=(",", ":"), allow_nan=False).encode()
            except (TypeError, ValueError) as e:
                raise DeliveryError(f"this cannot be sent to the game: {e}") from e
            headers |= {"Content-Type": "application/json", "Delivery-Sender-Id": "python-" + secrets.token_hex(12)}
        # The server remembers a sender's id for 100 ticks, counted from the first try. The clock on the
        # wall counts, because the city goes on while a laptop sleeps.
        begun = time.time() if method == "POST" else None
        pause, perhaps = _PAUSE, False
        while True:
            try:
                return self._once(method, path, text, headers, perhaps)
            except _NoAnswer as e:
                perhaps = perhaps or e.perhaps
                begun = time.time() if begun is None else begun
                if not patient or not 0 <= time.time() - begun + pause <= _AGAIN:
                    raise DeliveryError(f"{e}{_UNKNOWN if method == 'POST' and perhaps else ''}") from None
            time.sleep(pause)
            pause = min(2 * pause, _LONGEST_PAUSE)

    def _once(self, method: str, path: str, text: bytes | None, headers: dict[str, str], perhaps: bool) -> Any:
        status, kind, data, earlier = self._send(method, path, text, headers)
        try:
            if kind != "application/json":
                raise ValueError
            answer = json.loads(data)
        except ValueError:
            # A web server in front of the game answers with a page of its own when the game is away.
            raise _NoAnswer(f"{self.address} gave no answer of the game (status {status}). It may be starting again, "
                            "or this is not a server of Delivery", True) from None
        if status in (200, 201):
            return answer
        said = answer if isinstance(answer, dict) else {}
        why = said.get("error") or f"{self.address} answered with the status {status} and no reason"
        if status >= 500 or status == 429:
            raise _NoAnswer(why, earlier or status >= 500)
        if status in (401, 403) and "Authorization" not in self._headers:
            why = f"there is no access key for {self.address}. Make one there in Settings, and type: delivery login"
        if (perhaps or earlier) and method == "POST" and (status in (401, 403) or said.get("code") in ("tool_too_old", "tool_too_new")):
            # The game says this before it looks at the sender's id. So it does not tell what became of the
            # first try, whose answer got lost.
            why += _UNKNOWN
        raise DeliveryError(why, said.get("code"))

    def _send(self, method: str, path: str, text: bytes | None, headers: dict[str, str]) -> tuple[int, str, bytes, bool]:
        """Give back the status, the kind of data and the data. The last value says whether the request went out
        once before, on a line that the server closed."""
        earlier = False
        while True:
            line = getattr(self._mine, "line", None)
            used = line is not None
            if line is None:
                kind = http.client.HTTPSConnection if self._url.scheme == "https" else http.client.HTTPConnection
                line = self._mine.line = kind(self._url.hostname or "", self._url.port, timeout=_TIMEOUT)
            sent = False
            try:
                line.request(method, path, text, headers)
                sent = True
                answer = line.getresponse()
                return answer.status, (answer.getheader("Content-Type") or "").partition(";")[0].strip().lower(), answer.read(), earlier
            except (OSError, http.client.HTTPException) as e:
                self._mine.line = None
                line.close()
                earlier = earlier or sent
                if used and not isinstance(e, TimeoutError):
                    continue  # the server had closed the line since the last request. A new line tells more
                why = "nothing came for too long" if isinstance(e, (TimeoutError, socket.timeout)) else str(e) or type(e).__name__
                raise _NoAnswer(f"{self.address} does not answer: {why}", earlier) from None
            except BaseException:  # such as Ctrl-C: half an answer must not be taken for the next one
                self._mine.line = None
                line.close()
                raise
