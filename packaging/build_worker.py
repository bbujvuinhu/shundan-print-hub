"""Freeze the offline CPU OCR worker using the private OCR interpreter."""
from importlib import metadata
import os
from pathlib import Path
import shutil
import subprocess
import sys

from runtime_check import check_dist, check_environment


def notices(folder):
    folder.mkdir()
    for package in ("onnxruntime", "opencv-python", "numpy", "shapely", "pyclipper",
                    "PyYAML", "flatbuffers", "protobuf", "six", "packaging", "tqdm", "colorama"):
        dist = metadata.distribution(package)
        count = 0
        for item in dist.files:
            if (item.name.lower().startswith(("license", "licence", "copying", "thirdparty"))
                    and (".dist-info/" in item.as_posix() or package == "onnxruntime")):
                count += 1
                shutil.copy2(dist.locate_file(item), folder / f"{package}-{count}-{item.name}.txt")
        if not count:
            raise ValueError(f"Missing {package} license")


def build(work, crt):
    check_environment("ocr")
    root = Path(__file__).resolve().parents[1]
    name = "shundan_ocr_worker"
    output = work / "dist" / name
    base = Path(sys.base_prefix)
    windows = Path(os.environ["SystemRoot"])
    search = (base / "DLLs", base, Path(sys.executable).parent, windows / "System32", windows)
    # The model chooser verifies the worker executable byte-for-byte.
    env = dict(os.environ, PATH=os.pathsep.join(map(str, search)),
               PYTHONHASHSEED="0", SOURCE_DATE_EPOCH="1797292800",
               TEMP=str(work), TMP=str(work), PYINSTALLER_CONFIG_DIR=str(work / "cache"),
               PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
    subprocess.run([
        sys.executable, "-B", "-m", "PyInstaller", "--noconfirm", "--onedir", "--noupx",
        "--console", "--name", name, "--specpath", work, "--distpath", work / "dist",
        "--workpath", work / "obj", "--hidden-import", "ssl", "--hidden-import", "xml.etree.ElementTree",
        "--collect-data", "rapidocr_onnxruntime", "--collect-submodules", "rapidocr_onnxruntime",
        "--collect-binaries", "onnxruntime", "--exclude-module", "tkinter",
        "--exclude-module", "PIL.ImageMath", "--exclude-module", "pytest",
        "--add-binary", str(base / "DLLs/libcrypto-3-x64.dll") + ";.",
        "--add-binary", str(base / "DLLs/libssl-3-x64.dll") + ";.",
        "--add-binary", str(base / "DLLs/libexpat.dll") + ";.",
        "--add-binary", str(base / "vcruntime140.dll") + ";.",
        "--add-binary", str(base / "vcruntime140_1.dll") + ";.",
        "--add-binary", str(crt / "MSVCP140.dll") + ";.",
        "--add-binary", str(crt / "MSVCP140_1.dll") + ";.",
        str(root / "src/ocr_worker_entry.py"),
    ], check=True, cwd=root, env=env)
    check_dist(output, "ocr")
    notices(output / "_internal/licenses")
    output.rename(work / "ocr_pack")


if __name__ == "__main__":
    build(Path(sys.argv[1]), Path(sys.argv[2]))
