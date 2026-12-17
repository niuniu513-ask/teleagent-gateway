param(
    [string]$Python = ""
)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
try { [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false) } catch {}

$candidates = @()
if ($Python) { $candidates += $Python }
$candidates += @(
    (Join-Path $PSScriptRoot ".venv\Scripts\python.exe"),
    "python",
    "py"
)

foreach ($candidate in $candidates) {
    if ([string]::IsNullOrWhiteSpace($candidate)) { continue }
    $resolved = Get-Command $candidate -ErrorAction SilentlyContinue
    if (-not $resolved -and -not (Test-Path -LiteralPath $candidate)) { continue }
    $exe = if ($resolved) { $resolved.Source } else { $candidate }
    try {
        & $exe -c "import flask, requests" 2>$null
        if ($LASTEXITCODE -ne 0) { continue }
    } catch { continue }

    Write-Host "Starting TeleAgent Gateway with $exe" -ForegroundColor DarkGray
    if ($candidate -eq "py") { & $exe -3 gateway\app.py } else { & $exe gateway\app.py }
    exit $LASTEXITCODE
}

Write-Host "Python 3 with Flask and requests was not found." -ForegroundColor Red
Write-Host "Install dependencies first:  python -m pip install -r requirements.txt" -ForegroundColor Yellow
exit 1
