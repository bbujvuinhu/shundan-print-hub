param([string]$Python = "python", [string]$OcrArchive, [string]$ParentDir = $PSScriptRoot)
$ErrorActionPreference = "Stop"
$arguments = @("-B", "-X", "utf8", (Join-Path $PSScriptRoot "packaging/prepare_ocr.py"), "--parent", $ParentDir)
if ($OcrArchive) { $arguments += @("--archive", $OcrArchive) }
& $Python @arguments
exit $LASTEXITCODE
