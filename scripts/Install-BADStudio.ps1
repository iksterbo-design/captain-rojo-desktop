#Requires -Version 5.1
<#
.SYNOPSIS
    One-click setup for B.A.D. Studio on Windows 11.

.DESCRIPTION
    Checks for Python, creates .venv, installs requirements.txt, builds a
    Desktop shortcut with the B.A.D. Studio emblem, prints the iPad HUD URL,
    and starts scripts/Start-BADStudio.ps1. Double-click Install-BAD-Studio.bat
    in the repo root. You do not need to open a terminal yourself.
#>
[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Test-PythonCommand {
    param(
        [Parameter(Mandatory = $true)][string]$Executable,
        [string[]]$Prefix = @()
    )
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $Executable @Prefix -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)"
        return $LASTEXITCODE -eq 0
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $previous
    }
}

function Get-BadPythonLauncher {
    $py = Get-Command py -ErrorAction SilentlyContinue
    if ($py -and (Test-PythonCommand -Executable "py" -Prefix @("-3"))) {
        return @{ Executable = "py"; Prefix = @("-3") }
    }
    $python = Get-Command python -ErrorAction SilentlyContinue
    if ($python -and (Test-PythonCommand -Executable "python")) {
        return @{ Executable = "python"; Prefix = @() }
    }
    return $null
}

function Get-InstallerBindHost {
    $tailscale = Get-Command tailscale -ErrorAction SilentlyContinue
    if (-not $tailscale) {
        Write-Warning "Tailscale is not running (the tailscale CLI was not found). The HUD URL below uses 127.0.0.1 until Tailscale is running."
        return "127.0.0.1"
    }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $raw = & tailscale ip -4 2>&1
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($exitCode -ne 0) {
        Write-Warning "Tailscale is not running (tailscale ip -4 failed). The HUD URL below uses 127.0.0.1 until Tailscale is running."
        return "127.0.0.1"
    }
    $pattern = '^(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}$'
    foreach ($line in @($raw)) {
        $candidate = "$line".Trim()
        if ($candidate -match $pattern) {
            return $Matches[0]
        }
    }
    Write-Warning "Tailscale is not running (tailscale ip -4 returned no IPv4 address). The HUD URL below uses 127.0.0.1 until Tailscale is running."
    return "127.0.0.1"
}

$RepoRoot = Split-Path -Parent $PSScriptRoot
$Requirements = Join-Path $RepoRoot "requirements.txt"
$StartScript = Join-Path $RepoRoot "scripts\Start-BADStudio.ps1"
$EmblemPng = Join-Path $RepoRoot "assets\bad-studio-emblem.png"
$EmblemIco = Join-Path $RepoRoot "assets\bad-studio-emblem.ico"

if (-not (Test-Path -LiteralPath $Requirements)) {
    throw "requirements.txt was not found at $Requirements."
}
if (-not (Test-Path -LiteralPath $StartScript)) {
    throw "Start-BADStudio.ps1 was not found at $StartScript."
}

$launcher = Get-BadPythonLauncher
if (-not $launcher) {
    Write-Host ""
    Write-Host "Python 3 was not found on PATH."
    Write-Host "Install Python 3 from https://www.python.org/downloads/"
    Write-Host "On that installer, check Add python.exe to PATH."
    Write-Host "Then double-click Install-BAD-Studio.bat again."
    Write-Host ""
    exit 1
}

$venvDir = Join-Path $RepoRoot ".venv"
$venvPython = Join-Path $venvDir "Scripts\python.exe"
if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host "Creating .venv ..."
    & $launcher.Executable @($launcher.Prefix) -m venv $venvDir
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) {
        throw "Could not create .venv. See the Python message above."
    }
}

Write-Host "Installing B.A.D. Studio Python packages ..."
& $venvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) {
    throw "pip could not upgrade itself inside .venv."
}
& $venvPython -m pip install -r $Requirements
if ($LASTEXITCODE -ne 0) {
    throw "pip install -r requirements.txt failed."
}

if (-not (Test-Path -LiteralPath $EmblemPng)) {
    throw "The B.A.D. Studio emblem was not found at $EmblemPng."
}

Write-Host "Building the Desktop icon ..."
$env:BAD_EMBLEM_PNG = $EmblemPng
$env:BAD_EMBLEM_ICO = $EmblemIco
@'
from PIL import Image
import os
image = Image.open(os.environ["BAD_EMBLEM_PNG"]).convert("RGBA")
image.save(
    os.environ["BAD_EMBLEM_ICO"],
    format="ICO",
    sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
)
'@ | & $venvPython -
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $EmblemIco)) {
    throw "Could not build assets\bad-studio-emblem.ico from the emblem."
}

$desktop = [Environment]::GetFolderPath("Desktop")
if ([string]::IsNullOrWhiteSpace($desktop)) {
    throw "Windows did not return a Desktop folder for the shortcut."
}
$shortcutPath = Join-Path $desktop "B.A.D. Studio.lnk"
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$StartScript`""
$shortcut.WorkingDirectory = $RepoRoot
$shortcut.WindowStyle = 1
$shortcut.IconLocation = "$EmblemIco,0"
$shortcut.Description = "B.A.D. Studio HUD"
$shortcut.Save()
Write-Host "Desktop shortcut: $shortcutPath"

$bindHost = Get-InstallerBindHost
Write-Host ""
Write-Host "============================================================"
Write-Host "  B.A.D. STUDIO"
Write-Host "  iPad HUD URL: http://${bindHost}:8787"
Write-Host "  On the iPad, open that URL in Safari, then tap Install on iPad."
Write-Host "============================================================"
Write-Host ""

& $StartScript
if ($null -ne $LASTEXITCODE) {
    exit $LASTEXITCODE
}
exit 0
