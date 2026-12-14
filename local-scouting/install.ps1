param([string]$ScoutsDirectory = (Join-Path $PSScriptRoot "Scouts"))

$ErrorActionPreference = "Stop"
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
Push-Location -LiteralPath $PSScriptRoot
try {
  if (-not (Test-Path -LiteralPath $python)) {
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
      & py.exe -3 -m venv .venv
    } elseif (Get-Command python.exe -ErrorAction SilentlyContinue) {
      & python.exe -m venv .venv
    } else {
      throw "Instala Python 3.11 o posterior con acceso desde PATH."
    }
    if ($LASTEXITCODE -ne 0) { throw "No se pudo crear el entorno Python." }
  }
  & $python -m pip install -e ".[test]"
  if ($LASTEXITCODE -ne 0) { throw "No se pudieron instalar las dependencias Python." }
  if (-not (Test-Path -LiteralPath (Join-Path $ScoutsDirectory "package.json"))) {
    $repositoryParent = Split-Path -Parent $PSScriptRoot
    if (Test-Path -LiteralPath (Join-Path $repositoryParent "package.json")) {
      $ScoutsDirectory = $repositoryParent
    } else {
      $ScoutsDirectory = Join-Path ([Environment]::GetFolderPath("UserProfile")) "Scouts"
    }
  }
  if (-not (Get-Command npm.cmd -ErrorAction SilentlyContinue)) {
    throw "Instala Node.js 22 con npm y vuelve a abrir el lanzador."
  }
  Push-Location -LiteralPath $ScoutsDirectory
  try {
    & npm.cmd ci
    if ($LASTEXITCODE -ne 0) { throw "npm ci no pudo instalar las dependencias de Scouting." }
  } finally {
    Pop-Location
  }
} finally {
  Pop-Location
}
