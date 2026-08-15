# UMS serverini loyiha ichidagi virtual muhit bilan ishga tushiradi.
$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Python = Join-Path $ProjectDir "venv\Scripts\python.exe"

if (-not (Test-Path $Python)) {
    throw "venv topilmadi. Avval loyiha papkasida virtual muhitni yarating."
}

Set-Location $ProjectDir
& $Python "app.py"
