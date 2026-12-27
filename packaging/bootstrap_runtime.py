"""Build two private Windows x64 environments. Run with a Python 3.14 build host."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.request import urlopen
from zipfile import ZipFile


HERE = Path(__file__).resolve().parent
PYTHON = "cpython-3.11.18+20261215-x86_64-pc-windows-msvc-install_only.tar.gz"
XML = "python-3.11.18-hb12b558_0_cpython.conda"
EXPAT = "libexpat-2.11.0-h5461014_0.conda"
FORGE = "https://conda.anaconda.org/conda-forge/win-64/"
SOURCES = {
    PYTHON: ("https://github.com/astral-sh/python-build-standalone/releases/download/20261215/"
             + PYTHON.replace("+", "%2B"),
             "5a58e2f6b1dae96d8c6494b9d6452ef428498a6513a6097a157a6569f7aeb489"),
    XML: (FORGE + XML, "41633e2654177e21e5a903cb3bfffa5f048f12c702e3b3069abff278becc931a"),
    EXPAT: (FORGE + EXPAT, "3821f2020adeeb3f9f43d25a160f97f062b75406cc66e651af62620eaeccd53b"),
}


def verified(name, cache, offline):
    url, expected = SOURCES[name]
    path = cache / name
    if not offline and not path.exists():
        with urlopen(url, timeout=120) as response, path.open("xb") as target:
            if not response.url.startswith("https://"):
                raise ValueError("HTTPS required")
            shutil.copyfileobj(response, target)
    with path.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != expected:
            raise ValueError(f"SHA-256 mismatch for {name}")
    return path


def copy_members(path, files):
    # Extract only the named, regular files. Never execute conda install hooks.
    with ZipFile(path) as archive:
        for name in archive.namelist():
            if not name.endswith(".tar.zst"):
                continue
            with archive.open(name) as src, tarfile.open(fileobj=src, mode="r|zst") as tar:
                for item in tar:
                    dest = files.pop(item.name, None)
                    if dest:
                        if not item.isfile():
                            raise ValueError(item.name)
                        with tar.extractfile(item) as data, dest.open("wb") as out:
                            shutil.copyfileobj(data, out)
    if files:
        raise ValueError(f"Missing members {list(files)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    if sys.version_info < (3, 14) or sys.platform != "win32" or sys.maxsize <= 2**32:
        raise SystemExit("Windows x64 Python 3.14+ required for tar.zst extraction")
    root = args.folder.resolve()
    cache = args.cache.resolve()
    root.mkdir(parents=True, exist_ok=False)
    cache.mkdir(parents=True, exist_ok=True)
    tmp = root / "tmp"
    tmp.mkdir()
    os.environ.update(TMP=str(tmp), TEMP=str(tmp), TMPDIR=str(tmp), PYTHONUTF8="1",
                      PYTHONDONTWRITEBYTECODE="1", PIP_CONFIG_FILE=os.devnull)
    tempfile.tempdir = str(tmp)
    base = root / "python"
    with tarfile.open(verified(PYTHON, cache, args.offline)) as tar:
        tar.extractall(root, filter="data")
    # Both extension modules must come from the same CPython build. Keep
    # ElementTree and pyexpat on the same external Expat C API.
    copy_members(verified(XML, cache, args.offline), {
        "DLLs/pyexpat.pyd": base / "DLLs/pyexpat.pyd",
        "DLLs/_elementtree.pyd": base / "DLLs/_elementtree.pyd",
        "info/licenses/LICENSE": base / "LICENSE-python-xml.txt",
    })
    copy_members(verified(EXPAT, cache, args.offline), {
        "Library/bin/libexpat.dll": base / "DLLs/libexpat.dll",
        "info/licenses/COPYING": base / "LICENSE-expat.txt",
    })
    python = base / "python.exe"
    pip = [python, "-IB", "-m", "pip", "--isolated", "--disable-pip-version-check",
           "--no-cache-dir", "--no-input"]
    for group, lock in (("main", HERE.parent / "requirements.txt"), ("ocr", HERE / "ocr.lock")):
        target = root / group
        exe = target / "Scripts/python.exe"
        subprocess.run([python, "-IB", "-m", "venv", "--without-pip", target], check=True)
        flags = ["--only-binary=:all:", "--require-hashes", "-r", lock]
        wheels = cache / group
        if not args.offline:
            subprocess.run([*pip, "download", "--index-url", "https://pypi.org/simple",
                            "-d", wheels, *flags], check=True)
        subprocess.run([*pip, "--python", exe, "install", "--no-compile", "--no-index",
                        "--find-links", wheels, *flags], check=True)
        subprocess.run([*pip, "--python", exe, "check"], check=True)
        subprocess.run([exe, "-IB", HERE / "runtime_check.py", group], check=True)
        print(exe)


if __name__ == "__main__":
    main()
