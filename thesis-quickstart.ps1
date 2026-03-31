param(
    [switch]$Gpu,
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$root = $PSScriptRoot
if (-not $root) {
    $root = (Get-Location).Path
}
Set-Location $root

Write-Host "=== AI Clipper Thesis Quickstart ===" -ForegroundColor Cyan

if ($Gpu) {
    Write-Host "[1/5] Menjalankan setup GPU..." -ForegroundColor Yellow
    & "$root\setup-gpu.bat"
    if ($LASTEXITCODE -ne 0) {
        throw "setup-gpu.bat gagal dijalankan."
    }
}

$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pythonCmd) {
    throw "Python tidak ditemukan di PATH. Install Python 3.10+ terlebih dulu."
}

$venvPython = "$root\venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Host "[2/5] Membuat virtual environment..." -ForegroundColor Yellow
    python -m venv venv
}

if (-not $SkipInstall) {
    Write-Host "[3/5] Menginstall dependencies..." -ForegroundColor Yellow
    & $venvPython -m pip install --upgrade pip
    & $venvPython -m pip install -r "$root\requirements.txt"
} else {
    Write-Host "[3/5] Skip install dependencies (--SkipInstall)." -ForegroundColor DarkYellow
}

if (-not (Test-Path "$root\.env")) {
    Write-Host "[4/5] Membuat .env dari template..." -ForegroundColor Yellow
    Copy-Item "$root\.env.example" "$root\.env"
}

$envLine = ""
try {
    $envLine = Select-String -Path "$root\.env" -Pattern "^GEMINI_API_KEY=" | Select-Object -First 1 | ForEach-Object { $_.Line }
} catch {
    $envLine = ""
}

if (-not $envLine -or $envLine -match "^GEMINI_API_KEY\s*=\s*$" -or $envLine -match "your-gemini-key-here") {
    Write-Host "[WARNING] GEMINI_API_KEY belum diisi di .env" -ForegroundColor Red
    Write-Host "Silakan isi dulu, lalu jalankan ulang script ini." -ForegroundColor Red
    exit 1
}

Write-Host "[5/5] Menjalankan backend..." -ForegroundColor Yellow
Set-Location "$root\backend"
& $venvPython app.py
