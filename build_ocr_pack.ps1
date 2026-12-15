param(
    [string]$PythonExe = "",
    [switch]$KeepBuildVenv
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$entryScript = Join-Path $root "src\ocr_worker_entry.py"
if (-not (Test-Path $entryScript)) {
    throw "未找到 OCR 子进程入口脚本: $entryScript"
}

# 自动寻找兼容 onnxruntime / rapidocr-onnxruntime 的 Windows x64 Python（优先 3.11 / 3.12）
if ([string]::IsNullOrWhiteSpace($PythonExe)) {
    $localAppData = $env:LOCALAPPDATA
    $cands = @(
        (Join-Path $localAppData "Programs\Python\Python311\python.exe"),
        (Join-Path $localAppData "Programs\Python\Python312\python.exe"),
        (Join-Path $root ".venv\Scripts\python.exe")
    )
    foreach ($c in $cands) {
        if (Test-Path $c) {
            $PythonExe = $c
            break
        }
    }
}
if (-not (Test-Path $PythonExe)) {
    throw "未找到可用于构建 ocr_pack 的 Python 解释器: $PythonExe"
}

$buildTmp = Join-Path $root ".build_tmp"
$ocrVenv = Join-Path $buildTmp "ocr_build_venv"
$pipCache = Join-Path $buildTmp "pip_cache"
$pyiCfg = Join-Path $buildTmp "pyinstaller_config"
$ocrWork = Join-Path $buildTmp "ocr_pyi_work"
$ocrDist = Join-Path $buildTmp "ocr_pyi_dist"
$outPackDir = Join-Path $root "ocr_pack"
$releaseDir = Join-Path $root "release_pkg"
$outZip = Join-Path $releaseDir "顺单聚合打印台-OCR增强包-v0.1-Windows-x64.zip"

$origTemp = $env:TEMP
$origTmp = $env:TMP
$origPipCache = $env:PIP_CACHE_DIR
$origPyiCfg = $env:PYINSTALLER_CONFIG_DIR

Push-Location $root
try {
    New-Item -ItemType Directory -Force -Path $buildTmp, $pipCache, $pyiCfg, $ocrWork, $ocrDist, $releaseDir | Out-Null
    $env:TEMP = $buildTmp
    $env:TMP = $buildTmp
    $env:PIP_CACHE_DIR = $pipCache
    $env:PYINSTALLER_CONFIG_DIR = $pyiCfg
    Write-Output "[0/5] 构建临时目录与 pip/PyInstaller 缓存全部重定向至数据盘: $buildTmp"

    $venvPy = Join-Path $ocrVenv "Scripts\python.exe"
    if (-not (Test-Path $venvPy)) {
        Write-Output "[1/5] 正在基于 $PythonExe 创建独立 OCR 构建虚拟环境..."
        & $PythonExe -m venv $ocrVenv
        if ($LASTEXITCODE -ne 0) {
            throw "创建 OCR 构建虚拟环境失败"
        }
    } else {
        Write-Output "[1/5] 复用已有 OCR 构建虚拟环境: $ocrVenv"
    }

    Write-Output "[2/5] 正在安装 rapidocr-onnxruntime / onnxruntime / pillow / pyinstaller (缓存位于 D 盘)..."
    & $venvPy -m pip install --upgrade --prefer-binary rapidocr-onnxruntime onnxruntime pillow pyinstaller
    if ($LASTEXITCODE -ne 0) {
        throw "安装 OCR 依赖失败"
    }

    Write-Output "[3/5] 正在通过 PyInstaller --onedir 编译独立高速 OCR 增强包..."
    if (Test-Path $ocrDist) { Remove-Item -Recurse -Force $ocrDist }
    if (Test-Path $ocrWork) { Remove-Item -Recurse -Force $ocrWork }

    & $venvPy -m PyInstaller `
        --noconfirm `
        --clean `
        --onedir `
        --console `
        --name "shundan_ocr_worker" `
        --distpath $ocrDist `
        --workpath $ocrWork `
        --specpath $buildTmp `
        --collect-all rapidocr_onnxruntime `
        --collect-all onnxruntime `
        --exclude-module tkinter `
        --exclude-module _tkinter `
        --exclude-module matplotlib `
        --exclude-module scipy `
        --exclude-module PySide6 `
        --exclude-module PyQt5 `
        --exclude-module PyQt6 `
        --exclude-module pytest `
        --exclude-module _pytest `
        --exclude-module IPython `
        $entryScript
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller 构建 shundan_ocr_worker 失败"
    }

    $builtDir = Join-Path $ocrDist "shundan_ocr_worker"
    $builtExe = Join-Path $builtDir "shundan_ocr_worker.exe"
    if (-not (Test-Path $builtExe)) {
        throw "未找到编译产物: $builtExe"
    }

    # 先确保旧 ocr_pack 目录未有残留子进程占用
    Get-Process -Name "shundan_ocr_worker" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 300

    if (Test-Path $outPackDir) {
        Remove-Item -Recurse -Force $outPackDir
    }
    Move-Item -Path $builtDir -Destination $outPackDir

    # 写入独立增强包说明与 manifest.json
    $packSizeBytes = (Get-ChildItem -Recurse -File $outPackDir | Measure-Object -Property Length -Sum).Sum
    $manifest = [ordered]@{
        name = "顺单聚合打印台-OCR增强包"
        version = "0.1.0"
        engine = "rapidocr_onnxruntime"
        worker_exe = "shundan_ocr_worker.exe"
        arch = "Windows-x64"
        models = "PP-OCRv4-mobile (zh-CN)"
        total_bytes = [int64]$packSizeBytes
        built_at = (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
    }
    ($manifest | ConvertTo-Json -Depth 4) | Set-Content -Path (Join-Path $outPackDir "manifest.json") -Encoding UTF8

    $readmeText = @"
顺单聚合打印台 — 独立额外 OCR 高速增强包（Windows x64 离线版）
================================================================

安装方式（即插即用，无需安装 Python，无需系统中文 OCR 语言包）：
1. 将本压缩包中的整个 `ocr_pack` 文件夹，解压放置在 `顺单聚合打印台.exe` 同一目录下
   （或放置在您设置的自定义数据根目录下）；
2. 打开或重启「顺单聚合打印台」后，在「设备与设置 → OCR 快识别增强包」中即可看到
   `RapidOCR 高速增强包` 自动就绪；
3. 正常矢量面单走 0 额外开销快通道，仅对 Win10 纯图/混合面单缺失的商品明细或省市自动按需快识。

说明：
- 本增强包内置 PP-OCRv4 mobile 中文离线模型与 ONNX Runtime 推理引擎，完全离线运行；
- 严格零 PII：上联/地址区 OCR 仅在内存中提取安全省市后立即丢弃原始文本，绝不落库或写入日志。
"@
    $readmeText | Set-Content -Path (Join-Path $outPackDir "README.txt") -Encoding UTF8

    Write-Output "[4/5] 正在对独立 ocr_pack\shundan_ocr_worker.exe 执行离网自检 (--probe)..."
    $finalExe = Join-Path $outPackDir "shundan_ocr_worker.exe"
    $probeOut = & $finalExe --probe
    if ($LASTEXITCODE -ne 0) {
        throw "ocr_pack 自检失败: $probeOut"
    }
    Write-Output "      自检通过: $probeOut"

    Write-Output "[5/5] 正在打包独立增强包 ZIP 并执行完整性校验..."
    $packZipPy = @'
import hashlib
import json
import sys
import zipfile
from pathlib import Path

pack_dir = Path(sys.argv[1]).resolve()
zip_path = Path(sys.argv[2]).resolve()

if zip_path.exists():
    zip_path.unlink()

count = 0
with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
    for item in sorted(pack_dir.rglob("*")):
        if item.is_file():
            arc = "ocr_pack/" + item.relative_to(pack_dir).as_posix()
            zf.write(item, arcname=arc)
            count += 1

with zipfile.ZipFile(zip_path, "r") as zf:
    bad = zf.testzip()
    if bad is not None:
        raise RuntimeError(f"ZIP 损坏条目: {bad}")

sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
print(json.dumps({
    "zip_path": str(zip_path),
    "zip_bytes": zip_path.stat().st_size,
    "zip_sha256": sha,
    "file_count": count,
    "testzip_ok": True,
}, ensure_ascii=False))
'@
    $zipResRaw = $packZipPy | & $venvPy - $outPackDir $outZip
    if ($LASTEXITCODE -ne 0) {
        throw "制作 OCR 增强包 ZIP 失败"
    }
    $zipRes = $zipResRaw | ConvertFrom-Json
    Write-Output ("      OCR 增强包目录: {0} ({1:N2} MB)" -f $outPackDir, ($packSizeBytes / 1MB))
    Write-Output ("      OCR 增强包 ZIP: {0} ({1:N2} MB, 共 {2} 个文件)" -f $zipRes.zip_path, ($zipRes.zip_bytes / 1MB), $zipRes.file_count)
    Write-Output "      ZIP SHA-256: $($zipRes.zip_sha256)"
    Write-Output "      ZIP 校验: zipfile.testzip() PASSED"
} finally {
    $env:TEMP = $origTemp
    $env:TMP = $origTmp
    if ($null -eq $origPipCache) {
        Remove-Item Env:PIP_CACHE_DIR -ErrorAction SilentlyContinue
    } else {
        $env:PIP_CACHE_DIR = $origPipCache
    }
    if ($null -eq $origPyiCfg) {
        Remove-Item Env:PYINSTALLER_CONFIG_DIR -ErrorAction SilentlyContinue
    } else {
        $env:PYINSTALLER_CONFIG_DIR = $origPyiCfg
    }
    if (-not $KeepBuildVenv) {
        if (Test-Path $ocrWork) { Remove-Item -Recurse -Force $ocrWork -ErrorAction SilentlyContinue }
        if (Test-Path $ocrDist) { Remove-Item -Recurse -Force $ocrDist -ErrorAction SilentlyContinue }
    }
    Pop-Location
}
