# delivery: the Python client library of Delivery

Delivery is a programming game: you run a delivery company in a city, by code. This is the
library your Python program imports to take part in the game.

```python
from delivery import on, me, orders

@on.idle
def next_job(event):
    car = me.cars[event.car]
    for order in orders:
        if order.can_be_taken and order.weight <= car.free_capacity:
            car.go_to(order.next_storage(car).place, reason=f"order {order.id} pays {order.fee}")
            break
```

Your program gets only the events it has a handler for. Each event carries only its own data;
read the rest when you need it, with `me`, `orders`, `businesses`, `markets`, `city`, `city.map`, `memory` and `read(name)`. What
you read has the fields the API reference names, as attributes: `city.map.roads[0].length`. A
field that the game left out, such as the place of a car that is on a road, is `None`. A car's commands
are its methods, such as `car.go_to(place)` and `car.halt()`, and those of a driver are too: `driver.assign(car)`. A command for the company as a whole is a function:
`from delivery import bid, markets`, and then `bid(offer, amount)` for one of `markets.cars`. Every command can take a
`reason`, which the game shows in your history of decisions. `can(car.go_to, place)` or `can(bid, offer, amount)` asks what
a command would do, without sending it.

You walk `me.cars`, `me.drivers`, `orders` and `businesses` with `for`, and take one of them by its id: `orders["12"]`. Three helpers
put together what you would read anyway: `car.orders` are the orders the car has taken, `car.has_all(order)` says whether
all their goods are on board, and `order.next_storage(car)` is the nearest storage with something that is still missing.

What you read stays the same while one handler runs, also after your own commands: the game
applies commands at the next tick. Your program may start threads of its own. A thread may read
and send at any moment, and it always reads the city as it is now. One thread at a time asks the
game: a call from a second thread waits until the first call has its answer.

On the game's server your program runs in a code container, and the game supplies this library
itself. You install it on your own machine so that your editor knows the names, and for a program that runs
outside of the game.

## Installing and updating

In the folder of your program, on Linux and on a Mac:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --force-reinstall https://github.com/oduvan/simgit-delivery-python/archive/master.zip
```

On Windows:

```powershell
py -m venv .venv
.venv\Scripts\python -m pip install --force-reinstall https://github.com/oduvan/simgit-delivery-python/archive/master.zip
```

**The same lines bring an old library up to date.** The second one downloads this repository and nothing else. The first
makes an environment for your program, the folder `.venv`. Most editors find it by themselves, and in a terminal you
start your program with the Python in it: `.venv/bin/python my_program.py`.

## A program outside of the game

You do not have to upload your program. It can run on your own machine and control your company in a
live city from there, with the access key that `delivery login` stored, or the one in `DELIVERY_KEY`.
It can do the same, with one difference: no event is sent to it. It asks what changed.

```python
from delivery import outside

city = outside.connect("riverton")
tick = city.tick
while True:
    changed = city.changes(since=tick)  # waits a moment when nothing changed
    for event in changed.events:
        if event.name == "idle":
            city.me.cars[event.car].go_to("12", reason="the nearest storage")
    tick = changed.tick
```

With `city.changes(since=tick, own=True)` it gets only the events that your company alone is told of, and waits for the next of them. A program that
has no interest in the orders of others reads much less this way.

`city.me`, `city.orders`, `city.businesses`, `city.markets`, `city.map`, `city.memory`, `city.can(car.go_to, place)`, `city.bid(offer, amount)` and
a car's commands have the names they have inside. Nothing that is read is kept: every read asks the game. When the server is away for a
moment, the library asks again for a minute, and a command is never done twice.

The game changes, and a library that was installed long ago may no longer fit. The game says so by itself:
your program gets a `DeliveryError` with the code `tool_too_old`, whose sentence says how to update. The
code `tool_too_new` means the opposite: the library is newer than the game. The request did nothing. When the answer
to an earlier try of the same command got lost, the error says that nobody knows whether the game did it. Inside the game neither
can happen, because there the game supplies the library.

## How it is made

- `delivery/_api.py` holds every name and shape of the player API. It is **generated** from
  the game's API description and written here by the game's release step. Never edit it by
  hand.
- `delivery/_core.py` is the core, written by hand: the connection to the game, handing out
  events to handlers one at a time, reads that are kept while one handler runs, and commands.
  It reads every name from the generated file, so a new command in the game needs no change
  here.
- `delivery/outside.py` is the way to the game over HTTPS, for a program outside.

- `packing/pack.py` makes the package that pip installs. Its version is `0.<version of the player API>`.

It needs Python 3.10 or newer, and nothing but Python's standard library.

## Tests

```sh
python3 -m unittest discover -s tests
```

## Actions

A function can be an **action**. You, the CLI and an AI assistant can call it while the program
runs. What it returns is the answer.

```python
from delivery import action, memory, publish

@action(text="The most this company bids for a car", lowest=0, highest=20000)
def set_highest_bid(amount: int):
    memory["highest_bid"] = amount
    publish("highest bid", amount)
    return f"highest bid is now {amount}"
```

The type of a parameter says what a caller gives: `int`, `str`, `bool`, or `Literal["a", "b"]`.
`publish` shows a value next to the actions.
