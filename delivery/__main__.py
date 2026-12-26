"""python -m delivery main.py starts a program in the order communication.md gives: it
connects to the socket and reads hello, runs the start file, which registers its handlers,
and then sends ready and hands out events until the game closes the socket."""

import os
import runpy
import sys
import threading

from . import _core
from ._core import connect, run


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m delivery <start file>")
    start = sys.argv[1]
    _core.home = os.path.dirname(os.path.realpath(start))
    sys.path.insert(0, _core.home)  # so the start file can import the files next to it
    sys.argv = [start]
    connect()
    threading.excepthook = _core._thread_failed
    runpy.run_path(start, run_name="__main__")
    run()


try:
    main()
except KeyboardInterrupt:
    # Ctrl-C at a local run. It is no mistake of the program, so there is no traceback.
    raise SystemExit(130) from None
except Exception as e:
    _core._program.failed(e, ends=True)
    raise SystemExit(1) from None
