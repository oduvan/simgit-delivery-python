# delivery: the Python client library of Delivery

Delivery is a programming game: you run a delivery company in a city, by code. This is the
library your Python program imports to take part in the game.

```python
from delivery import on, me

@on.idle
def next_job(event):
    car = me.cars[event.car]
    car.go_to("12", reason="the nearest storage")
```

Your program gets only the events it has a handler for. Each event carries only its own data;
read the rest when you need it, with `me`, `city`, `city.map`, `memory` and `read(name)`. What
you read has the fields the API reference names, as attributes: `city.map.roads[0].length`. A
field that the game left out, such as the place of a car that is on a road, is `None`. A car's commands
are its methods, such as `car.go_to(place)` and `car.halt()`, and every command can take a
`reason`, which the game shows in your history of decisions. `can(car.go_to, place)` asks what
a command would do, without sending it.

What you read stays the same while one handler runs, also after your own commands: the game
applies commands at the next tick. Your program may start threads of its own. A thread may read
and send at any moment, and it always reads the city as it is now. One thread at a time asks the
game: a call from a second thread waits until the first call has its answer.

On the game's server your program runs in a code container, and the game supplies this library
itself. You install it on your own machine so that your editor knows the names.

## How it is made

- `delivery/_api.py` holds every name and shape of the player API. It is **generated** from
  the game's API description and written here by the game's release step. Never edit it by
  hand.
- `delivery/_core.py` is the core, written by hand: the connection to the game, handing out
  events to handlers one at a time, reads that are kept while one handler runs, and commands.
  It reads every name from the generated file, so a new command in the game needs no change
  here.

It needs Python 3.10 or newer, and nothing but Python's standard library.

## Tests

```sh
python -m unittest discover -s tests
```
