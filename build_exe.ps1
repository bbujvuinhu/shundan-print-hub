param(
    [string]$DistDir = ""
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    throw "未找到项目虚拟环境: $py"
}

$specFile = Join-Path $root "顺单聚合打印台.spec"
if (-not (Test-Path $specFile)) {
    throw "未找到打包配置: $specFile"
}

$targetDist = if ([string]::IsNullOrWhiteSpace($DistDir)) {
    Join-Path $root "dist"
} elseif ([System.IO.Path]::IsPathRooted($DistDir)) {
    $DistDir
} else {
    Join-Path $root $DistDir
}
$targetExe = Join-Path $targetDist "顺单聚合打印台.exe"

# 防御性检查：若目标路径上的 exe 正在运行，清晰报错而不强杀
$runningSame = Get-Process -Name '顺单聚合打印台' -ErrorAction SilentlyContinue | Where-Object {
    $_.Path -and ($_.Path -ieq $targetExe)
}
if ($runningSame) {
    $pids = ($runningSame | Select-Object -ExpandProperty Id) -join ', '
    throw "检测到目标可执行文件正在运行（PID: $pids）：$targetExe`n请先从系统托盘右键「彻底退出程序」后再执行打包。"
}

$buildTmp = Join-Path $root ".build_tmp"
$pyiCfgDir = Join-Path $buildTmp "pyinstaller_config"
$origTemp = $env:TEMP
$origTmp = $env:TMP
$origPyiCfg = $env:PYINSTALLER_CONFIG_DIR

Push-Location $root
try {
    New-Item -ItemType Directory -Force -Path $pyiCfgDir | Out-Null
    $env:TEMP = $buildTmp
    $env:TMP = $buildTmp
    $env:PYINSTALLER_CONFIG_DIR = $pyiCfgDir
    Write-Output "[0/3] 已将构建临时区与 PyInstaller 缓存定向至数据盘: $buildTmp"

    Write-Output "[1/3] 正在通过 PyInstaller 编译单文件 EXE..."
    & $py -m PyInstaller `
        --noconfirm `
        --clean `
        --distpath $targetDist `
        --workpath (Join-Path $root "build") `
        $specFile
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller 打包失败 (exit=$LASTEXITCODE)"
    }

    $exe = $targetExe
    if (-not (Test-Path $exe)) {
        throw "未生成目标可执行文件: $exe"
    }

    $exeInfo = Get-Item $exe
    $exeHash = (Get-FileHash -Algorithm SHA256 -Path $exe).Hash.ToLowerInvariant()
    Write-Output ("[2/3] 单文件编译完成: {0} ({1:N0} bytes / {2:N2} MB)" -f $exe, $exeInfo.Length, ($exeInfo.Length / 1MB))
    Write-Output "      EXE SHA-256: $exeHash"

    Write-Output "[3/3] 正在制作绿色便携发布包并执行完整性校验..."
    $releaseDir = Join-Path $root "release_pkg"
    New-Item -ItemType Directory -Force -Path $releaseDir | Out-Null
    $zipPath = Join-Path $releaseDir "顺单聚合打印台-v0.1-Windows-x64.zip"

    $packPy = @'
import hashlib
import json
import sys
import zipfile
from pathlib import Path

root = Path(sys.argv[1]).resolve()
exe_path = Path(sys.argv[2]).resolve()
zip_path = Path(sys.argv[3]).resolve()

entries = [
    (exe_path, exe_path.name),
    (root / "README.md", "README.md"),
    (root / "LICENSE", "LICENSE"),
    (root / "carriers.json", "carriers.json"),
    (root / "config" / "settings.json", "config/settings.json"),
    (root / "config" / "sort_presets.json", "config/sort_presets.json"),
    (root / "rules" / "00_sku_cluster_default.json", "rules/00_sku_cluster_default.json"),
    (root / "rules" / "01_carrier_priority_zone.json", "rules/01_carrier_priority_zone.json"),
    (root / "rules" / "02_province_order_city.json", "rules/02_province_order_city.json"),
    (root / "rules" / "03_product_style_size.json", "rules/03_product_style_size.json"),
    (root / "rules" / "example_sku_plugin.py", "rules/example_sku_plugin.py"),
    (root / "rules" / "README.md", "rules/README.md"),
]

for src, _ in entries:
    if not src.is_file():
        raise FileNotFoundError(f"发布包缺少必要文件: {src}")

if zip_path.exists():
    zip_path.unlink()

with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
    for src, arcname in entries:
        zf.write(src, arcname=arcname)

with zipfile.ZipFile(zip_path, "r") as zf:
    bad = zf.testzip()
    if bad is not None:
        raise RuntimeError(f"ZIP 完整性校验失败，损坏条目: {bad}")
    names = zf.namelist()

sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
print(json.dumps({
    "zip_path": str(zip_path),
    "zip_bytes": zip_path.stat().st_size,
    "zip_sha256": sha,
    "entries": names,
    "testzip_ok": True,
}, ensure_ascii=False))
'@

    $zipResultRaw = $packPy | & $py - $root $exe $zipPath
    if ($LASTEXITCODE -ne 0) {
        throw "制作发布 ZIP 失败 (exit=$LASTEXITCODE)"
    }
    $zipResult = $zipResultRaw | ConvertFrom-Json
    Write-Output ("      发布包完成: {0} ({1:N0} bytes / {2:N2} MB)" -f $zipResult.zip_path, $zipResult.zip_bytes, ($zipResult.zip_bytes / 1MB))
    Write-Output "      ZIP SHA-256: $($zipResult.zip_sha256)"
    Write-Output "      ZIP 校验: zipfile.testzip() PASSED (共 $($zipResult.entries.Count) 个文件)"
} finally {
    $env:TEMP = $origTemp
    $env:TMP = $origTmp
    if ($null -eq $origPyiCfg) {
        Remove-Item Env:PYINSTALLER_CONFIG_DIR -ErrorAction SilentlyContinue
    } else {
        $env:PYINSTALLER_CONFIG_DIR = $origPyiCfg
    }
    if (Test-Path $buildTmp) {
        Remove-Item -Recurse -Force $buildTmp -ErrorAction SilentlyContinue
    }
    Pop-Location
}
