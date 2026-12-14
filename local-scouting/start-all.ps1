param([switch]$NoBrowser)

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$profileDir = [Environment]::GetFolderPath("UserProfile")
$scouts = Join-Path $root "Scouts"
if (-not (Test-Path -LiteralPath (Join-Path $scouts "package.json"))) {
  $repositoryParent = Split-Path -Parent $root
  if (Test-Path -LiteralPath (Join-Path $repositoryParent "package.json")) {
    $scouts = $repositoryParent
  } else {
    $scouts = Join-Path $profileDir "Scouts"
  }
}
$logDir = Join-Path $env:LOCALAPPDATA "TamanKeetScouting\logs"
$null = New-Item -Path $logDir -ItemType Directory -Force
$mutex = New-Object System.Threading.Mutex($false, "Local\TamanKeetScoutingLauncher")
$locked = $false

function Test-Ready($Service) {
  try {
    if ($Service.Name -eq "captura") {
      $health = Invoke-RestMethod ($Service.Url + "api/health") -TimeoutSec 2
      return $health.ok -and $health.service -eq "taman-keet-ai-scout"
    }
    $page = Invoke-WebRequest $Service.Url -UseBasicParsing -TimeoutSec 2
    return $page.StatusCode -eq 200 -and $page.Content -match "<title>Scouting"
  } catch {
    return $false
  }
}

try {
  $locked = $mutex.WaitOne(0)
  if (-not $locked) { return }
  $keys = Join-Path $root "API_KEYS.txt"
  if (-not (Test-Path -LiteralPath $keys)) {
    Copy-Item -LiteralPath (Join-Path $root "API_KEYS.example.txt") -Destination $keys
  }
  $venvPython = Join-Path $root ".venv\Scripts\python.exe"
  $vite = Join-Path $scouts "node_modules\vite\bin\vite.js"
  if (-not (Test-Path -LiteralPath $venvPython) -or -not (Test-Path -LiteralPath $vite)) {
    & (Join-Path $root "install.ps1") -ScoutsDirectory $scouts
  }

  # Start the local vision model in the background. It listens only on loopback.
  $modelHealth = $false
  try { $modelHealth = (Invoke-RestMethod "http://127.0.0.1:9931/health" -TimeoutSec 2).status -eq "ok" } catch {}
  $modelPortBusy = [bool](Get-NetTCPConnection -LocalPort 9931 -State Listen -ErrorAction SilentlyContinue)
  if (-not $modelHealth -and -not $modelPortBusy) {
    $llamaPackages = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Packages\ggml.llamacpp*"
    $llamaServer = Get-ChildItem -Path $llamaPackages -Filter "llama-server.exe" -Recurse -File -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($llamaServer) {
      $modelLogs = Join-Path $root "models\logs"
      $modelCache = Join-Path $root "models\llama-cache"
      $null = New-Item -Path $modelLogs -ItemType Directory -Force
      $env:LLAMA_CACHE = $modelCache
      Start-Process -FilePath $llamaServer.FullName -WindowStyle Hidden -PassThru `
        -ArgumentList @("--hf-repo", "ggml-org/Qwen3.5-4B-GGUF:Q4_K_M", "--host", "127.0.0.1", "--port", "9931", "--ctx-size", "8192", "--n-gpu-layers", "auto") `
        -WorkingDirectory $root -RedirectStandardOutput (Join-Path $modelLogs "qwen-server.log") `
        -RedirectStandardError (Join-Path $modelLogs "qwen-server.error.log") | Out-Null
    }
  }

  $services = @(
    @{ Name = "captura"; Port = 8000; Url = "http://127.0.0.1:8000/"; Directory = $root
       Arguments = '-NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $root "start.ps1") + '"' }
    @{ Name = "scouting"; Port = 5173; Url = "http://127.0.0.1:5173/"; Directory = $scouts
       Arguments = '-NoProfile -Command "npm.cmd run dev -- --host 127.0.0.1 --port 5173 --strictPort; exit $LASTEXITCODE"' }
  )
  foreach ($service in $services) {
    if (Test-Ready $service) { continue }
    if (Get-NetTCPConnection -LocalPort $service.Port -State Listen -ErrorAction SilentlyContinue) {
      throw "El puerto $($service.Port) está ocupado y no responde como $($service.Name)."
    }
    $service.Process = Start-Process powershell.exe -WindowStyle Hidden -PassThru `
      -ArgumentList $service.Arguments -WorkingDirectory $service.Directory `
      -RedirectStandardOutput (Join-Path $logDir "$($service.Name).log") `
      -RedirectStandardError (Join-Path $logDir "$($service.Name).error.log")
  }
  foreach ($service in $services) {
    $deadline = [DateTime]::UtcNow.AddSeconds(45)
    while (-not (Test-Ready $service)) {
      if (($service.Process -and $service.Process.HasExited) -or [DateTime]::UtcNow -ge $deadline) {
        throw "No arrancó $($service.Name) en el puerto $($service.Port). Revisa los registros en $logDir."
      }
      Start-Sleep -Milliseconds 500
    }
  }

  if (-not $NoBrowser) {
    foreach ($service in $services) { Start-Process $service.Url }
  }
  Write-Host "Servicios listos en los puertos 8000 y 5173."
} catch {
  Add-Content -LiteralPath (Join-Path $logDir "inicio.error.log") -Value $_.Exception.Message
  throw
} finally {
  if ($locked) { $mutex.ReleaseMutex() }
  $mutex.Dispose()
}
