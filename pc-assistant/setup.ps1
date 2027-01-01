# Sets up the assistant on Windows. Safe to run again.
#
#   powershell -ExecutionPolicy Bypass -File .\setup.ps1          typed mode
#   powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Voice   also the microphone and speech
#   powershell -ExecutionPolicy Bypass -File .\setup.ps1 -App     also the desktop app (needs Rust)
#
# It installs nothing outside this folder, except the model, which Ollama stores itself,
# the Rust packages that -App builds with, which Rust keeps in your user folder, and a
# Start menu entry for the app.
param([switch]$Voice, [switch]$App)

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

if ($App) {
    if (-not (Get-Command cargo -ErrorAction SilentlyContinue)) {
        throw "Rust was not found. Install it from https://rustup.rs, then open a new PowerShell window and run this again."
    }
    Write-Host "Building the desktop app (a few minutes the first time)..."
    # Files from a GitHub ZIP can look older than the last build, and Cargo would then skip them.
    Get-ChildItem -Path app\src\*.rs, app\Cargo.toml | ForEach-Object { $_.LastWriteTime = Get-Date }
    cargo build --release --locked --manifest-path app\Cargo.toml
    Assert-Ok "Building the desktop app (if it is open, close it first)"
    $shell = New-Object -ComObject WScript.Shell
    $entry = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath("Programs")) "Vesper.lnk"))
    $entry.TargetPath = Join-Path $PSScriptRoot "app\target\release\pc-assistant.exe"
    $entry.WorkingDirectory = $PSScriptRoot
    $entry.IconLocation = Join-Path $PSScriptRoot "app\vesper.ico"
    $entry.Save()
    Write-Host "Built. Vesper is in your Start menu."
}

Write-Host ""
& $python assistant.py --check
Write-Host ""
Write-Host "Setup finished. If anything above says PROBLEM, fix that first. Then try test mode:"
Write-Host "  .\.venv\Scripts\python.exe assistant.py --dry-run"
exit 0
