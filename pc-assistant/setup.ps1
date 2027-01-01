# Sets up the assistant on Windows. Safe to run again.
#
#   powershell -ExecutionPolicy Bypass -File .\setup.ps1          typed mode
#   powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Voice   also push-to-talk and speech
#
# It installs nothing outside this folder, except the model, which Ollama stores itself.
param([switch]$Voice)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

function Assert-Ok([string]$What) {
    if ($LASTEXITCODE -ne 0) { throw "$What failed. See the message above." }
}

foreach ($tool in @(
        @{ Name = "py"; Help = "Install Python 3.13 from https://www.python.org/downloads/ (keep the py launcher ticked)." },
        @{ Name = "ollama"; Help = "Install Ollama from https://ollama.com/download" })) {
    if (-not (Get-Command $tool.Name -ErrorAction SilentlyContinue)) {
        throw "'$($tool.Name)' was not found. $($tool.Help) Then open a new PowerShell window and run this again."
    }
}

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) {
    Write-Host "Creating a private Python environment..."
    py -3 -m venv .venv
    Assert-Ok "Creating the Python environment"
}
& $python -c "import sys; sys.exit(not (3, 11) <= sys.version_info[:2] <= (3, 14))"
Assert-Ok "The Python version check (3.11 to 3.14 is needed; delete the .venv folder after installing one)"

$model = & $python -c "import assistant; print(assistant.load_settings(assistant.HERE / 'settings.toml')['model'])"
Assert-Ok "Reading settings.toml"
Write-Host "Downloading the language model $model (several GB the first time)..."
ollama pull $model
Assert-Ok "Downloading the model"

if ($Voice) {
    Write-Host "Installing the voice parts..."
    & $python -m pip install --disable-pip-version-check --only-binary=:all: -r requirements-voice.txt
    Assert-Ok "Installing the voice parts"
    Write-Host "Downloading the speech models (about 850 MB the first time)..."
    & $python -c "import assistant, voice; voice.download_kokoro(); voice.load_whisper(assistant.load_settings(assistant.HERE / 'settings.toml')['voice']['whisper_model'], offline=False)"
    Assert-Ok "Downloading the speech models"
}

Write-Host ""
& $python assistant.py --check
Write-Host ""
Write-Host "Setup finished. If anything above says PROBLEM, fix that first. Then try test mode:"
Write-Host "  .\.venv\Scripts\python.exe assistant.py --dry-run"
exit 0
