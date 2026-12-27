"""Verify locked interpreters and native files actually collected in each onedir."""
from __future__ import annotations

import hashlib
from importlib import metadata
from pathlib import Path
import sys


HERE = Path(__file__).resolve().parent
WHEEL_GUI = "a03a55835fc415136c6853b3606dbf2bfb54869deffefb7b9529a2c56a8ca62e"
COMMON = {
    "vcruntime140.dll": "d5e4d9a3e835fa679450145d6a7d94e36573a509317111904d9b3712c30d9066",
    "vcruntime140_1.dll": "1f2d41c4aa5db0bc33ebf7b66d72943a817d7ce6cbe880502a9403823633093f",
    "msvcp140.dll": "2869f84e6de14c91502fddde24b2e5922bffa7fc5bcf15148f062bd689c5bc78",
    "msvcp140_1.dll": "bda93874952535bd1e6a0d681f0858a1876c5eccd5734b0b3ad6558a0009e682",
    "python311.dll": "43769cc01d469db6e3dcf41955e6306d1666fe859e5be03ecfcea9b3c5211eb3",
    "libexpat.dll": "43ebbe8645501bb20b9bf01e5b6b9fad2c44e85499a81d86a4ab45abc937d019",
    "pyexpat.pyd": "93cb4bc45a4b47e4fa3a10e9bfed5cb9b3bf89d8af2e63121ea7942d1148de16",
    "_elementtree.pyd": "a05c39ae7d8444259cde515bfecef50e17df1efd1cda927e9b65ac57eb00a684",
    "libcrypto-3-x64.dll": "84a75d76bdc94f580235fbbadaa1108ad6cfa5596f739c5475019703489701f0",
    "libssl-3-x64.dll": "b8a70b3b035a9fa77fdf01ecd8917eb8188b64a0d3dfb2eaca2c68e483a3f65b",
    "_ssl.pyd": "f0473c77d8cc0b824edab0000bc71036b3e034aeb8899025db2e0b532369f9ee",
    "_hashlib.pyd": "5f7228db5d54a16d1c3c7013f14afd08857067d31d513e16acf9b6e2f08edf0b",
}
MAIN = {
    "msvcp140_2.dll": "ce032ef5f4b479dce9ec5535660957b77ddd17087038c8074a2cce376ca34334",
    "sqlite3.dll": "ace2132cd8f492dd2e3b51d6cf4eb8fb1f84c72171dca771280d78c23bab9d7a",
    "_sqlite3.pyd": "ef199ed31b9e46dc9e5c3fb469a2791bf6ce6b79d4fac1b61381fb36e7171d71",
    "sqlcipher3/_sqlite3.cp311-win_amd64.pyd": "e3e1460da86087656dec947c05a1b50511a6914567d44fa3d2f6eb16758ca3d6",
    "PySide6/Qt6Gui.dll": "89bc0c52f9f37313cd86ea2c30caa4f11e0117f238af3c94ba5e4ff0f008fca3",
    "PySide6/Qt6Core.dll": "2ddd0de52a60683fb8ae000e81755334a2892eb75e3b7a720a5cf721e6539835",
    "PySide6/Qt6Pdf.dll": "b9372ac049c2ac6583ec0c19f9c9098ea67dc24f684d75bcd6bcb641636b58e6",
}
OCR = {
    "cv2/cv2.pyd": "42a68e5dc8779ebc7413f5b7c13d5d5e7cd908ba91e151984fa20ec76ef97e82",
    "onnxruntime/capi/onnxruntime.dll": "e9feebaed867b76f741c14ae64e056a3da64a153a61994f1fb48eadc7f9b3ba8",
    "rapidocr_onnxruntime/models/ch_PP-OCRv4_det_infer.onnx": "d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9",
    "rapidocr_onnxruntime/models/ch_PP-OCRv4_rec_infer.onnx": "48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b",
    "rapidocr_onnxruntime/models/ch_ppocr_mobile_v2.0_cls_infer.onnx": "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c",
}


def read_gui(source: Path, *, expected: str = MAIN["PySide6/Qt6Gui.dll"]) -> bytes:
    """Read the approved GUI once, before freezing or touching the desktop output."""
    with source.open("rb") as stream:
        data = stream.read(32 * 1024 * 1024 + 1)
    if len(data) > 32 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != expected:
        raise ValueError("Expected the pinned Qt6Gui.dll with the upstream font fix")
    return data


def stage_gui(app: Path, data: bytes, *, original: str = WHEEL_GUI) -> None:
    """Only replace the wheel copy in PyInstaller's new directory. check_dist rechecks it."""
    target = app / "_internal" / "PySide6" / "Qt6Gui.dll"
    if not target.resolve().is_relative_to(app.resolve()) or target.is_symlink():
        raise ValueError("Qt6Gui.dll must be inside the new application directory")
    with target.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != original:
            raise ValueError("Unexpected PySide6 wheel copy of Qt6Gui.dll")
    # Use a separate inode even if a packaging tool staged a hard link.
    incoming = target.with_suffix(".dll.new")
    with incoming.open("xb") as stream:
        stream.write(data)
    incoming.replace(target)


def check_environment(group):
    import pyexpat
    import sqlite3
    import ssl
    from xml.etree import ElementTree

    lock = {"main": HERE.parent / "requirements.txt", "ocr": HERE / "ocr.lock"}[group]
    for line in lock.read_text("utf8").splitlines():
        name, expected = line.split()[0].split("==")
        if metadata.version(name) != expected:
            raise RuntimeError(f"Wrong {name} version")
    actual = (sys.version_info[:3], pyexpat.version_info, ssl.OPENSSL_VERSION.split()[1],
              sqlite3.sqlite_version, ElementTree.fromstring("<r/>").tag)
    if actual != ((3, 11, 18), (2, 11, 0), "3.5.10", "3.55.0", "r"):
        raise RuntimeError(f"Unexpected runtime {actual}")
    if group == "main":
        from sqlcipher3 import dbapi2
        from PySide6 import QtCore, QtPdf
        if dbapi2.sqlite_version != "3.55.0" or QtCore.qVersion() != "6.12.1":
            raise RuntimeError("Wrong SQLCipher/Qt runtime")
        try:
            metadata.version("sqlcipher3-wheels")
        except metadata.PackageNotFoundError:
            pass
        else:
            raise RuntimeError("Use a clean environment without sqlcipher3-wheels")
    print(group, actual, flush=True)


def check_dist(folder, group):
    from PyInstaller.archive.readers import CArchiveReader

    internal = folder / "_internal"
    (exe,) = folder.glob("*.exe")
    if group == "ocr" and (exe.name != "shundan_ocr_worker.exe" or hashlib.sha256(exe.read_bytes()).hexdigest()
                           != "e8e0cb01c5513b3f43b259872ef99273fe1657c79cb1ac1a29692babd6e1978f"):
        raise ValueError("Worker does not match src/ocr_choice.py")
    archive = CArchiveReader(str(exe))
    if group == "main" and "qt_fonts" not in archive.toc:
        raise ValueError("Missing Qt font policy")
    modules = archive.open_embedded_archive("PYZ.pyz").toc
    if any(name.startswith(("PIL.ImageMath", "PySide6.QtQml", "PySide6.QtQuick")) for name in modules):
        raise ValueError("Unexpected rendering module")
    wanted = COMMON | {"main": MAIN, "ocr": OCR}[group]
    for relative, expected in wanted.items():
        with (internal / relative).open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError(f"Unexpected {group} native dependency {relative}")
    for path in internal.rglob("*"):
        if (path.name.lower().startswith(("qt6quick", "qt6qml", "qtvirtualkeyboard"))
                or path.name.lower() in ("libcrypto-3.dll", "libssl-3.dll")
                or path.suffix.lower() in (".pdb", ".qml")):
            raise ValueError(f"Unexpected {group} dependency {path.name}")


if __name__ == "__main__":
    if len(sys.argv) == 2:
        check_environment(sys.argv[1])
    else:
        check_dist(Path(sys.argv[2]), sys.argv[1])
