# Installs copilot365 into %USERPROFILE%\.copilot365\venv, puts it on your PATH,
# and registers the "Copilot 365" model in VS Code.
#   powershell -ExecutionPolicy Bypass -File install.ps1
$ErrorActionPreference = 'Stop'

# Find a Python 3.10+ interpreter and resolve its full path (skips the Microsoft Store "python" stub).
$check = 'import sys; print(sys.executable * (sys.version_info >= (3, 10)))'  # no double quotes: PS 5.1 mangles them
$exe = $null
foreach ($cand in @('py -3', 'python', 'python3')) {
    $name, $rest = $cand -split ' '
    if (-not (Get-Command $name -ErrorAction SilentlyContinue)) { continue }
    $out = & $name @(@($rest | Where-Object { $_ }) + @('-c', $check))
    if ($LASTEXITCODE -eq 0 -and $out) { $exe = "$out".Trim(); break }
}
if (-not $exe) { throw 'Python 3.10+ not found. Install it from https://www.python.org/downloads/ and re-run.' }

$dataDir = if ($env:COPILOT365_HOME) { $env:COPILOT365_HOME } else { Join-Path $HOME '.copilot365' }
$venv = Join-Path $dataDir 'venv'
$bin = Join-Path $venv 'Scripts'

Write-Host "Creating virtual environment in $venv"
& $exe -m venv $venv
if ($LASTEXITCODE -ne 0) { throw 'venv creation failed' }
& (Join-Path $bin 'python.exe') -m pip install --quiet --upgrade pip $PSScriptRoot
if ($LASTEXITCODE -ne 0) { throw 'pip install failed' }

$userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if (($userPath -split ';') -notcontains $bin) {
    [Environment]::SetEnvironmentVariable('Path', ($userPath.TrimEnd(';') + ";$bin").TrimStart(';'), 'User')
    Write-Host "Added $bin to your user PATH (open a new terminal to use it)."
}
$env:Path = "$bin;$env:Path"

copilot365 setup-vscode
if ($LASTEXITCODE -ne 0) { throw 'VS Code setup failed' }

Write-Host @'

Installed. Next steps:
  1. copilot365 capture-script | clip
     Open https://copilot.cloud.microsoft/chat in your browser, press F12, paste into the Console.
     Send a message (optionally click "New chat" + send a message a few times, one per VS Code chat you want).
     Then run in the Console:  copy(__copilotCapture)
  2. Get-Clipboard | copilot365 import
  3. copilot365 serve
  4. In VS Code Copilot Chat, pick the model "Copilot 365".
Repeat steps 1-2 when the token expires (~1 hour).
'@
