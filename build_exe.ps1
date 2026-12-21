param([string]$Python = "python", [string]$OutputDir, [string]$OcrArchive)
$ErrorActionPreference = "Stop"
$arguments = @("-B", "-X", "utf8", (Join-Path $PSScriptRoot "packaging/build.py"))
if ($OutputDir) { $arguments += @("--output", $OutputDir) }
if ($OcrArchive) { $arguments += @("--archive", $OcrArchive) }
& $Python @arguments
exit $LASTEXITCODE
