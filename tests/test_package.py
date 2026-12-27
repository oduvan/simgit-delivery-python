"""The library as a package: installed with the lines of the README, as a player installs it."""

import base64
import csv
import hashlib
import http.server
import importlib.util
import os
import pathlib
import re
import shlex
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from delivery import _api  # noqa: E402


def lines_of_the_readme():
    """The two lines for this system: one makes an environment, and one installs the library into it."""
    kind = "powershell" if os.name == "nt" else "sh"
    found = re.findall(rf"^```{kind}\n(\S+) -m venv (\S+)\n(\S+) (-m pip install .*https://github\.com/\S+)\n```$", (ROOT / "README.md").read_text(encoding="utf-8"), re.MULTILINE)
    assert len(found) == 1 and found[0][0] == ("py" if os.name == "nt" else "python3"), found
    _, environment, python, install = found[0]
    return environment, python, shlex.split(install)


class ThePackage(unittest.TestCase):
    def test_its_list_of_files_is_right(self):
        # pip does not look at it closely. Other tools do.
        sys.path.insert(0, str(ROOT / "packing"))
        self.addCleanup(sys.path.remove, str(ROOT / "packing"))
        import pack

        with tempfile.TemporaryDirectory() as folder:
            with zipfile.ZipFile(pathlib.Path(folder) / pack.build_wheel(folder)) as wheel:
                about = next(name for name in wheel.namelist() if name.endswith("/RECORD"))
                said = {name: (digest, size) for name, digest, size in csv.reader(wheel.read(about).decode().splitlines())}
                self.assertEqual(set(said), set(wheel.namelist()))
                self.assertEqual(said.pop(about), ("", ""))
                for name, told in said.items():
                    digest = base64.urlsafe_b64encode(hashlib.sha256(wheel.read(name)).digest()).decode().rstrip("=")
                    self.assertEqual(told, (f"sha256={digest}", str(len(wheel.read(name)))), name)


    def test_an_old_python_is_told_so(self):
        # An editor starts a program with whatever Python is chosen there.
        old = "import sys; sys.version_info = (3, 9, 6, 'final', 0); import delivery"
        done = subprocess.run([sys.executable, "-c", old], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stderr), (1, f"delivery needs Python 3.10 or newer, and {sys.executable} is 3.9\n"))


@unittest.skipUnless(importlib.util.find_spec("ensurepip"), "this Python cannot make an environment of its own")
class TheInstalledLibrary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = pathlib.Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.folder, ignore_errors=True)
        cls.environment, python, cls.typed = lines_of_the_readme()
        subprocess.run([sys.executable, "-m", "venv", cls.folder / cls.environment], check=True)
        cls.python = cls.folder / python
        # GitHub, made up: it packs what is in the folder "source" now, in a folder of its own, as GitHub does.
        cls.source = cls.folder / "source"
        shutil.copytree(ROOT, cls.source, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        source = cls.source

        class GitHub(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.end_headers()
                with zipfile.ZipFile(self.wfile, "w") as out:
                    for file in source.rglob("*"):
                        out.write(file, pathlib.PurePath("simgit-delivery-python-master") / file.relative_to(source))

            def log_message(self, *_):
                pass

        # Not http.server's own class: that one asks for the name of the machine, which can take half a minute.
        there = socketserver.TCPServer(("127.0.0.1", 0), GitHub)
        threading.Thread(target=there.serve_forever, daemon=True).start()
        cls.addClassCleanup(there.server_close)
        cls.addClassCleanup(there.shutdown)
        cls.github = f"http://127.0.0.1:{there.server_address[1]}"

    def run_there(self, *typed):
        clean = {name: value for name, value in os.environ.items() if not name.startswith(("PYTHON", "PIP_"))}
        # Everything that is not in the archive would have to come from an index, and there is none.
        clean |= {"PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_CACHE_DIR": str(self.folder / "cache")}
        done = subprocess.run([self.python, *typed], cwd=self.folder, env=clean, capture_output=True, text=True, timeout=300)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done.stdout.strip()

    def install(self):
        self.run_there(*[word.replace("https://github.com", self.github) for word in self.typed])

    def test_the_lines_install_it_and_bring_it_up_to_date(self):
        self.install()
        where = pathlib.Path(self.run_there("-c", "import delivery; print(delivery.__file__)")).resolve()
        self.assertIn((self.folder / self.environment).resolve(), where.parents)
        self.assertEqual({p.name for p in where.parent.glob("*.py")}, {p.name for p in (ROOT / "delivery").glob("*.py")})
        self.assertEqual(self.run_there("-c", "import importlib.metadata as m; print(m.version('simgit-delivery'))"), f"0.{_api.API_VERSION}")
        self.assertIn("No broken requirements", self.run_there("-m", "pip", "check"))
        self.assertEqual(self.run_there("-c", "from delivery import on, me, outside; print(outside.connect.__name__)"), "connect")

        # A library that was repaired, for the same version of the API.
        core = self.source / "delivery" / "_core.py"
        core.write_text(core.read_text(encoding="utf-8") + "\nREPAIRED = True\n", encoding="utf-8")
        self.install()
        self.assertEqual(self.run_there("-c", "from delivery import _core; print(_core.REPAIRED)"), "True")

        # It goes away without a trace.
        self.run_there("-m", "pip", "uninstall", "--yes", "simgit-delivery")
        self.assertEqual([p for p in where.parent.parent.iterdir() if "delivery" in p.name], [])


if __name__ == "__main__":
    unittest.main()
