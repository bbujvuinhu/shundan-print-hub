"""Create a separate Windows user-bound signing identity, or sign one release."""
from __future__ import annotations

import argparse
import base64
import hashlib
from pathlib import Path
import sys

from Cryptodome.PublicKey import ECC
from Cryptodome.Signature import eddsa

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src import __version__, vault
from src.updates import PUBLIC, canonical, verify


def initialize(key_file):
    if key_file.exists() or key_file.parent.exists():
        raise ValueError("请在仓库之外指定一个尚不存在的专用子目录。")
    vault.create_private(key_file.parent)
    key = ECC.generate(curve="Ed25519")
    vault.atomic(key_file, vault.protect(key.seed))
    print("Public key (hex)", key.public_key().export_key(format="raw").hex())


def sign(key_file, package, notes):
    key = eddsa.import_private_key(vault.protect(key_file.read_bytes(), True))
    if key.public_key().export_key(format="raw") != PUBLIC:
        raise ValueError("签发身份与软件内的公钥不匹配。")
    target = package.with_name("stable.json")
    with package.open("rb") as f:
        digest = hashlib.file_digest(f, "sha256").hexdigest()
    doc = dict(product="shundan", platform="windows-x64", version=__version__,
               file=package.name, sha256=digest, size=package.stat().st_size,
               notes=notes.read_text("utf-8-sig").strip())
    signature = eddsa.new(key, "rfc8032").sign(canonical(doc))
    data = canonical({"release": doc, "signature": base64.b64encode(signature).decode("ascii")})
    verify(data)
    with target.open("xb") as f:
        f.write(data)
    verify(target.read_bytes())
    print(package.name, digest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("key", type=Path, help="DPAPI protected file in a private folder outside this checkout")
    parser.add_argument("--init", action="store_true", help="For a fresh channel only")
    parser.add_argument("--exe", type=Path)
    parser.add_argument("--notes", type=Path)
    args = parser.parse_args()
    path = args.key.resolve()
    if path.is_relative_to(ROOT) or path.suffix.lower() != ".dpapi":
        parser.error("请使用仓库外的 .dpapi 文件。")
    if args.init and not (args.exe or args.notes):
        initialize(path)
    elif args.exe and args.notes and not args.init:
        sign(path, args.exe.resolve(), args.notes)
    else:
        parser.error("Use --init alone or provide both --exe and --notes")
