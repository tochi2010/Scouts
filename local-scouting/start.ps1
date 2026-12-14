$ErrorActionPreference = "Stop"
if (-not (Test-Path ".venv\Scripts\python.exe")) { throw "Falta .venv. Ejecuta .\install.ps1" }
$env:Path = "$(Join-Path $PSScriptRoot '.venv\Scripts');$env:Path"
$ffmpeg = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages" -Filter ffmpeg.exe -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
if ($ffmpeg) { $env:Path = "$($ffmpeg.DirectoryName);$env:Path" }
& .\.venv\Scripts\python.exe -m uvicorn backend.app:app --host 127.0.0.1 --port 8000
