"""python -m delivery main.py starts a program in the order communication.md gives: it
connects to the socket and reads hello, runs the start file, which registers its handlers,
and then sends ready and hands out events until the game closes the socket."""

import runpy
import sys

from ._core import connect, run


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m delivery <start file>")
    start = sys.argv[1]
    sys.argv = [start]
    connect()
    runpy.run_path(start, run_name="__main__")
    run()


try:
    main()
except KeyboardInterrupt:
    # Ctrl-C at a local run. It is no mistake of the program, so there is no traceback.
    raise SystemExit(130) from None
