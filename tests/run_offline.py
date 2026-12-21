"""Run the Windows suite with a fresh interpreter and disposable profile per module."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile


def main():
    root = Path(__file__).resolve().parents[1]
    if sys.platform != "win32" or sys.version_info[:2] != (3, 11) or sys.maxsize <= 2**32:
        raise SystemExit("Use 64-bit Python 3.11 on Windows.")
    pack = root / "ocr_pack"
    if not (pack / "shundan_ocr_worker.exe").is_file():
        raise SystemExit("Prepare the local OCR component with build_ocr_pack.ps1 first.")
    env = os.environ.copy()
    for key in ("DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY", "JUHE_TCP_PORT", "PYTHONPATH",
                "GH_TOKEN", "GITHUB_TOKEN", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        env.pop(key, None)
    env.update(PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", PYTHONUTF8="1", QT_QPA_PLATFORM="offscreen",
               PYTHONDONTWRITEBYTECODE="1", SHUNDAN_OCR_PACK_DIR=str(pack))
    modules = sorted((root / "tests").glob("test_*.py"))
    failed = []
    if not modules:
        raise SystemExit("No test modules found.")
    for index, path in enumerate(modules, 1):
        print(f"[{index}/{len(modules)}] {path.name}", flush=True)
        with tempfile.TemporaryDirectory(prefix="shundan-ci-") as tmp:
            env.update(TMP=tmp, TEMP=tmp, TMPDIR=tmp)
            command = [sys.executable, "-B", "-m", "pytest", "-q", "--tb=short",
                       "-p", "no:cacheprovider", str(path.relative_to(root))]
            if subprocess.run(command, cwd=root, env=env).returncode:
                failed.append(path.name)
    if failed:
        raise SystemExit("Failed modules " + ", ".join(failed))
    print(f"Passed {len(modules)} modules.")


if __name__ == "__main__":
    main()
