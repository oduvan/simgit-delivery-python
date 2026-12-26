"""Packs the library for pip, as PEP 517 describes it: pip calls build_wheel in the folder of the repository.

The version is 0.<version of the player API>. It is read from the generated file, so nobody has to write it.
"""

from __future__ import annotations

import base64
import hashlib
import pathlib
import re
import zipfile

NAME = "simgit-delivery"
ABOUT = "The Python client library of Delivery, a programming game"
OLDEST_PYTHON = "3.10"

ROOT = pathlib.Path(__file__).resolve().parent.parent


def version() -> str:
    made = (ROOT / "delivery" / "_api.py").read_text(encoding="utf-8")
    found = re.search(r"^API_VERSION = (\d+)$", made, re.MULTILINE)
    if not found:
        raise SystemExit("delivery/_api.py does not say for which version of the player API it was made")
    return f"0.{found[1]}"


def build_wheel(wheel_directory: str, config_settings: object = None, metadata_directory: object = None) -> str:
    packed = f"{NAME.replace('-', '_')}-{version()}"
    about = f"{packed}.dist-info"
    files = {f"delivery/{file.name}": file.read_bytes() for file in sorted((ROOT / "delivery").glob("*.py"))}
    files[f"{about}/METADATA"] = "\n".join([
        "Metadata-Version: 2.1",
        f"Name: {NAME}",
        f"Version: {version()}",
        f"Summary: {ABOUT}",
        "Project-URL: Repository, https://github.com/oduvan/simgit-delivery-python",
        f"Requires-Python: >={OLDEST_PYTHON}",
        "Description-Content-Type: text/markdown",
        "",
        (ROOT / "README.md").read_text(encoding="utf-8"),
    ]).encode()
    files[f"{about}/WHEEL"] = b"Wheel-Version: 1.0\nGenerator: pack\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    record = [f"{name},sha256={digest(text)},{len(text)}" for name, text in files.items()]
    files[f"{about}/RECORD"] = "\n".join([*record, f"{about}/RECORD,,", ""]).encode()
    name = f"{packed}-py3-none-any.whl"
    with zipfile.ZipFile(pathlib.Path(wheel_directory) / name, "w", zipfile.ZIP_DEFLATED) as out:
        for inside, text in files.items():
            out.writestr(inside, text)
    return name


def digest(text: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(text).digest()).rstrip(b"=").decode()
