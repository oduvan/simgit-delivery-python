"""The client library of Delivery, a programming game: run a delivery company by code.

    from delivery import on, me, orders

    @on.idle
    def next_job(event):
        car = me.cars[event.car]
        for order in orders:
            if order.can_be_taken and order.weight <= car.free_capacity:
                car.go_to(order.next_storage(car).place, reason=f"order {order.id} pays {order.fee}")
                break

Run the start file with python -m delivery main.py. The game's code container and the runner
do this, and give the program its socket in DELIVERY_SOCKET.
"""

import sys
from typing import Any

if sys.version_info < (3, 10):
    raise SystemExit(f"delivery needs Python 3.10 or newer, and {sys.executable} is {sys.version_info[0]}.{sys.version_info[1]}")

from ._core import COMPANY_COMMANDS, LISTED, Answer, Car, Cars, DeliveryError, Driver, Drivers, Order, Things, action, can, cities, city, connect, log, markets, me, memory, named, on, publish, read, run

__all__ = ["Answer", "Car", "Cars", "DeliveryError", "Driver", "Drivers", "Order", "Things", "action", "can", "cities", "city", "connect", "log", "markets", "me", "memory", "on", "publish", "read", "run", *LISTED, *COMPANY_COMMANDS]


def __getattr__(name: str) -> Any:
    """orders, businesses and the other lists of the city, and the commands of the company, such as bid. The API
    description names them, so a new one needs no change here."""
    return named(name)


def __dir__() -> list[str]:
    return sorted({*globals(), *LISTED, *COMPANY_COMMANDS})
