$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

Write-Host "=== FloatTicker build ===" -ForegroundColor Cyan
python -m PyInstaller --noconfirm --clean --distpath release --workpath build floatticker.spec
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed"
}

Copy-Item "release-README.txt" "release\README.txt" -Force

$exe = Join-Path $PSScriptRoot "release\FloatTicker.exe"
Write-Host ""
Write-Host "Build complete:" -ForegroundColor Green
Write-Host "  EXE  $exe"
