"""Prepare the pinned Windows x64 aria2 release for the single-file build."""

import argparse
import hashlib
from io import BytesIO
from pathlib import Path
from urllib.request import Request, urlopen
from zipfile import ZipFile


ASSET = "aria2-1.37.0-win-64bit-build1"
ASSET_SIZE = 2475379
ASSET_SHA256 = "67d015301eef0b612191212d564c5bb0a14b5b9c4796b76454276a4d28d9b288"
ASSET_URL = "https://api.github.com/repos/aria2/aria2/releases/assets/135654444?download=1"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--archive", type=Path, help="Use a local copy of the same official archive")
    args = parser.parse_args()
    if args.archive:
        data = args.archive.read_bytes()
    else:
        request = Request(ASSET_URL, headers={"Accept": "application/octet-stream", "User-Agent": "OfficeToClassBuild"})
        with urlopen(request, timeout=45) as response:
            data = response.read(ASSET_SIZE + 1)
    if len(data) != ASSET_SIZE or hashlib.sha256(data).hexdigest() != ASSET_SHA256:
        parser.exit(1, "The archive does not match the pinned official aria2 release.\n")

    licenses = args.output / "licenses"
    licenses.mkdir(parents=True, exist_ok=True)
    with ZipFile(BytesIO(data)) as archive:
        (args.output / "aria2c.exe").write_bytes(archive.read(f"{ASSET}/aria2c.exe"))
        for name in ("COPYING", "LICENSE.OpenSSL", "README.mingw", "AUTHORS"):
            (licenses / name).write_bytes(archive.read(f"{ASSET}/{name}"))
    (licenses / "SOURCE.txt").write_text(
        "aria2 1.37.0 for Windows (64-bit, build1)\n"
        "Release and source: https://github.com/aria2/aria2/releases/tag/release-1.37.0\n"
        "Source archive: https://github.com/aria2/aria2/archive/refs/tags/release-1.37.0.tar.gz\n",
        encoding="ascii",
    )


if __name__ == "__main__":
    main()
