"""python -m delivery main.py runs the start file, which registers its handlers, and then
hands out events to them until the game closes the socket."""

import runpy
import sys

from ._core import run


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m delivery <start file>")
    start = sys.argv[1]
    sys.argv = [start]
    runpy.run_path(start, run_name="__main__")
    run()


main()
