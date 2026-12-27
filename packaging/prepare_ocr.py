"""Build the CPU worker from source or stage an exact, preverified local artifact."""
from __future__ import annotations
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import subprocess
import sys
from zipfile import ZipFile
from runtime_check import check_dist

SHA256 = "dbea10c200d8df5e809312fb274118520b3ce6134e7dd0b5e724c88c4d5b593d"
SIZE = 107903471


def stage(parent: Path, archive: Path | None = None) -> Path:
    parent = parent.resolve()
    parent.mkdir(parents=True, exist_ok=True)
    output = parent / "ocr_pack"
    if output.exists():
        raise FileExistsError("保留已有 OCR 包，请使用空目录。")
    with tempfile.TemporaryDirectory(dir=parent) as work:
        temp = Path(work) / "ocr_pack"
        if archive is None:
            import PySide6
            worker = Path(os.environ.get("SHUNDAN_OCR_PYTHON", Path(sys.prefix).parent / "ocr/Scripts/python.exe"))
            subprocess.run([worker, "-B", "-X", "utf8", Path(__file__).with_name("build_worker.py"),
                            work, Path(PySide6.__file__).parent], check=True)
        else:
            with archive.open("rb") as stream:
                if os.fstat(stream.fileno()).st_size != SIZE or hashlib.file_digest(stream, "sha256").hexdigest() != SHA256:
                    raise ValueError("OCR 包与当前锁定件不符，请使用配套环境从源码构建。")
                stream.seek(0)
                with ZipFile(stream) as z:
                    for entry in z.infolist():
                        target = (Path(work) / entry.filename).resolve()
                        if not target.is_relative_to(temp):
                            raise ValueError("OCR 包存在异常路径。")
                        if entry.is_dir():
                            continue
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with z.open(entry) as src, target.open("xb") as dst:
                            shutil.copyfileobj(src, dst)
        check_dist(temp, "ocr")
        cfg = temp / "_internal/rapidocr_onnxruntime/config.yaml"
        text = cfg.read_text("utf8")
        if text.count("limit_type: min") != 1 or text.count("use_cuda: false") != 3:
            raise ValueError("OCR CPU 模板不匹配。")
        # Small label strips should not be expanded until their short side reaches the detector limit.
        cfg.write_text(text.replace("limit_type: min", "limit_type: max"), "utf8", newline="\n")
        (temp / "README.txt").write_text(
            "顺单打印工作台内置 OCR 组件，使用 RapidOCR 和 PP-OCRv4 mobile，按 CPU 长边限制配置。\n"
            "随工作台整体升级，无需单独运行。模型来源及许可证见上级目录 _internal/licenses。\n",
            "utf-8-sig")
        # A newly extracted executable may be briefly busy on Windows.
        import time
        for n in range(16):
            try:
                temp.rename(output)
                break
            except PermissionError:
                if n == 15 or output.exists():raise
                time.sleep(.4)
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--parent", type=Path, default=Path.cwd())
    args = parser.parse_args()
    print(stage(args.parent, args.archive))
