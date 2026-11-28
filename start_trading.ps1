$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) { throw "Virtualenv not found. Run: py -3.13 -m venv .venv; .venv\Scripts\python.exe -m pip install -r requirements.txt -c constraints.txt" }

$executor = Start-Process -FilePath $python -ArgumentList "-m", "executor" -WorkingDirectory $PSScriptRoot -PassThru
Write-Host "Executor started (PID $($executor.Id)), waiting for http://127.0.0.1:9199/health ..."
$ready = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 1
    if ($executor.HasExited) { throw "Executor exited (code $($executor.ExitCode)). See logs\executor\executor.log" }
    try { Invoke-RestMethod -Uri "http://127.0.0.1:9199/health" -TimeoutSec 2 | Out-Null; $ready = $true; break } catch { }
}
if (-not $ready) { Stop-Process -Id $executor.Id -Force; throw "Executor did not become healthy" }
Write-Host "Executor healthy. Starting the LLM trading bot (dashboard http://localhost:8000) ..."
try {
    & $python start.py
}
finally {
    if (-not $executor.HasExited) { Stop-Process -Id $executor.Id -Force }
    Write-Host "Executor stopped."
}
