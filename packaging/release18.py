"""Build one authenticated-by-digest self extractor. Run after the onedir spec."""
from pathlib import Path
import sys
import importlib.metadata
import shutil
import hashlib
import zipfile
import subprocess
import json
import os
import runpy

import pefile

from runtime_check import check_dist

out = Path(sys.argv[1]).resolve()
app = out / "顺单打印工作台"
internal = app / "_internal"
ocr = app / "ocr_pack"
check_dist(app, "main")
check_dist(Path(sys.argv[2]), "ocr")
shutil.copytree(Path(sys.argv[2]), ocr)
# Same pinned detector as the old optional download. Ship only model data.
name = "ch_PP-OCRv3_det_infer.onnx"
model = Path(os.environ.get("SHUNDAN_OFFLINE_DETECTOR", Path(sys.argv[2]).parent / name))
if model.stat().st_size != 2432880 or hashlib.sha256(model.read_bytes()).hexdigest() != "3439588c030faea393a54515f51e983d8e155b19a2e8aba7891934c1cf0de526":
    raise RuntimeError("Offline detector digest mismatch")
shutil.copyfile(model, ocr/name)
for path in (internal / "PySide6").glob("*140*.dll"):
    if not (internal / path.name).exists():
        shutil.copy2(path,internal / path.name)
shutil.copy2("LICENSE",internal/"LICENSE.txt")
notices = internal / "licenses"
notices.mkdir()
for name in ("Apache-2.0.txt", "GPL-3.0-only.txt", "LGPL-3.0-only.txt", "RapidOCR.txt", "SQLCipher.txt"):
    shutil.copy2(Path("packaging/licenses") / name, notices / name)
runpy.run_path("packaging/public_files.py")["check_dist"](app)
shutil.copy2("THIRD_PARTY.md", notices)
shutil.copy2(Path(sys.base_prefix, "LICENSE.txt"), notices / "Python.txt")
for name in ("LICENSE-python-xml.txt", "LICENSE-expat.txt"):
    shutil.copy2(Path(sys.base_prefix, name), notices / name)
for package in ("pillow", "openpyxl", "et-xmlfile", "zxing-cpp", "sqlcipher3", "pycryptodomex", "pyinstaller"):
    dist = importlib.metadata.distribution(package)
    for item in dist.files:
        if item.name.lower().startswith(("license", "licence", "copying", "thirdparty")):
            shutil.copy2(dist.locate_file(item), notices / f"{package}-{item.name}")


def digest(p):
    with p.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def inspect(root):
    local = {p.name.lower() for p in root.rglob("*") if p.is_file()
             and (root==ocr or ocr not in p.parents)}
    missing,crt,media = set(),set(),set()
    arch = set()
    for p in root.rglob("*"):
        if p.suffix.lower() not in (".exe",".dll",".pyd") or (root!=ocr and ocr in p.parents):
            continue
        pe = pefile.PE(str(p),fast_load=True)
        arch.add(hex(pe.FILE_HEADER.Machine))
        pe.parse_data_directories(directories=[1,13])
        for attr in ("DIRECTORY_ENTRY_IMPORT","DIRECTORY_ENTRY_DELAY_IMPORT"):
            for dep in getattr(pe, attr, []):
                name = dep.dll.decode().lower()
                if name.startswith(("msvcp14","vcruntime14","concrt14","vcomp14")):
                    crt.add(name)
                if name.startswith(("mf","icu")):
                    media.add(name)
                if name not in local and not name.startswith(("api-","ext-")):
                    missing.add(name)
        pe.close()
    return dict(arch=sorted(arch),media=sorted(media),vc=sorted(crt),crt_missing=sorted(crt-local),
                system=sorted(missing),unresolved=sorted(n for n in missing if not (Path(os.environ["SystemRoot"])/"System32"/n).exists()))

def build():
    version = runpy.run_path("src/__init__.py")["__version__"]
    windows_version = ".".join((version.split(".") + ["0"] * 4)[:4])
    info = dict(app=inspect(app),ocr=inspect(ocr))
    print(json.dumps(info,ensure_ascii=False),flush=True)
    if any(i["crt_missing"] or i["unresolved"] or i["arch"] != ["0x8664"] for i in info.values()):
        raise RuntimeError("missing dependencies or non-x64 payload")
    files = sorted(p for p in app.rglob("*") if p.is_file())
    manifest = out / "manifest.txt"
    payload = out / "data.zip"
    with zipfile.ZipFile(payload,"w",zipfile.ZIP_DEFLATED,compresslevel=4) as z,manifest.open("w",encoding="utf8",newline="\n") as f:
        for p in files:
            name = p.relative_to(app).as_posix()
            if p.is_symlink() or p.suffix.lower() in (".sqlite",".log",".csv",".xlsx",".dpapi",".key",".pfx",".pem",".db",".raw",".prn",".spl",".bak",".pdb",".dat"):
                raise ValueError(f"Unexpected package member {name}")
            f.write(digest(p)+" "+name+"\n")
            z.write(p,name)
    generated=out/"Release.cs"
    generated.write_text(f'''using System.Reflection;
[assembly: AssemblyTitle("顺单打印工作台 v{version} 正式版")]
[assembly: AssemblyVersion("{windows_version}")]
[assembly: AssemblyFileVersion("{windows_version}")]
class Release {{
    public const string Version="{version}";
    public const string Manifest="{digest(manifest)}";
    public const string Zip="{digest(payload)}";
}}''', "utf8")
    csc=Path(os.environ["SystemRoot"])/"Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    target=out/f"shundan-{version}-x64.exe"
    subprocess.run([str(csc),"/nologo","/target:winexe","/platform:x64","/optimize+","/codepage:65001",
        "/r:System.IO.Compression.dll","/r:System.Windows.Forms.dll","/r:System.Drawing.dll",
        "/win32icon:assets/shundan_icon.ico",f"/resource:{manifest},manifest",f"/resource:{payload},payload",
        f"/out:{target}",str(Path("packaging/Launch18.cs").resolve()),str(generated)],check=True)
    info.update(count=len(files),sha256=digest(target),bytes=target.stat().st_size,
                launcher=hex(pefile.PE(str(target),fast_load=True).FILE_HEADER.Machine))
    (out/"check.json").write_text(json.dumps(info,indent=2,ensure_ascii=False),"utf8")
    print(info["sha256"],flush=True)

if __name__=="__main__":
    build()
