"""The client library of Delivery, a programming game: run a delivery company by code.

    from delivery import on, me

    @on.idle
    def next_job(event):
        car = me.cars[event.car]
        car.go_to("12", reason="the nearest storage")

Run the start file with python -m delivery main.py. The game's code container and the runner
do this, and give the program its socket in DELIVERY_SOCKET.
"""

from ._core import Answer, Car, Cars, DeliveryError, can, cities, city, connect, log, me, memory, on, read, run

__all__ = ["Answer", "Car", "Cars", "DeliveryError", "can", "cities", "city", "connect", "log", "me", "memory", "on", "read", "run"]
