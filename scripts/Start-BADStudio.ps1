#Requires -Version 5.1
<#
.SYNOPSIS
    Start B.A.D. Studio on Windows 11: ComfyUI (--lowvram), Ollama, and the HUD.

.DESCRIPTION
    Detects this machine's Tailscale IPv4 address and binds rojo_bridge to it on
    port 8787 so an iPad on the tailnet can open the HUD. ComfyUI stays on
    127.0.0.1:8188. If Tailscale is not installed or not running, the HUD binds
    to 127.0.0.1 and a warning is printed.

.PARAMETER ComfyDir
    ComfyUI install directory. Default: C:\Users\ikste\ComfyUI

.PARAMETER BridgePort
    HUD port. Default: 8787

.PARAMETER ComfyPort
    ComfyUI port. Default: 8188

.PARAMETER OllamaPort
    Ollama port. Default: 11434

.PARAMETER Python
    Python used to launch uvicorn. Default: python

.PARAMETER ConfigureFirewall
    Create a Windows Firewall rule that allows inbound TCP on the HUD port
    only from Tailscale CGNAT (100.64.0.0/10). Requires an elevated shell.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\Start-BADStudio.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\Start-BADStudio.ps1 -ConfigureFirewall
#>
[CmdletBinding()]
param(
    [string]$ComfyDir = "C:\Users\ikste\ComfyUI",
    [int]$BridgePort = 8787,
    [int]$ComfyPort = 8188,
    [int]$OllamaPort = 11434,
    [string]$Python = "python",
    [switch]$ConfigureFirewall
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Test-Administrator {
    $principal = New-Object Security.Principal.WindowsPrincipal(
        [Security.Principal.WindowsIdentity]::GetCurrent()
    )
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Test-LocalPort {
    param([Parameter(Mandatory = $true)][int]$Port)
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $async = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
        $opened = $async.AsyncWaitHandle.WaitOne(500, $false)
        if (-not $opened) {
            return $false
        }
        try {
            $client.EndConnect($async)
        } catch {
            return $false
        }
        return $true
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Wait-LocalPort {
    param(
        [Parameter(Mandatory = $true)][int]$Port,
        [int]$Attempts = 20
    )
    for ($i = 0; $i -lt $Attempts; $i++) {
        if (Test-LocalPort -Port $Port) {
            return $true
        }
        Start-Sleep -Seconds 1
    }
    return $false
}

function Get-BadBindHost {
    $tailscale = Get-Command tailscale -ErrorAction SilentlyContinue
    if (-not $tailscale) {
        Write-Warning "Tailscale is not running (the tailscale CLI was not found). Binding the HUD to 127.0.0.1."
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
        Write-Warning "Tailscale is not running (tailscale ip -4 failed). Binding the HUD to 127.0.0.1."
        return "127.0.0.1"
    }
    $pattern = '^(?:25[0-5]|2[0-4]\d|1?\d?\d)(?:\.(?:25[0-5]|2[0-4]\d|1?\d?\d)){3}$'
    $ip = $null
    foreach ($line in @($raw)) {
        $candidate = "$line".Trim()
        if ($candidate -match $pattern) {
            $ip = $Matches[0]
            break
        }
    }
    if (-not $ip) {
        Write-Warning "Tailscale is not running (tailscale ip -4 returned no IPv4 address). Binding the HUD to 127.0.0.1."
        return "127.0.0.1"
    }
    return $ip
}

function Get-ComfyPython {
    param([Parameter(Mandatory = $true)][string]$Dir)
    $candidates = @(
        (Join-Path $Dir "venv\Scripts\python.exe"),
        (Join-Path $Dir ".venv\Scripts\python.exe")
    )
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) {
            return $candidate
        }
    }
    return "python"
}

function Enable-HudFirewall {
    param([Parameter(Mandatory = $true)][int]$Port)
    $ruleName = "B.A.D. Studio HUD TCP $Port (Tailscale)"
    $existing = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
    if ($existing) {
        Remove-NetFirewallRule -DisplayName $ruleName
    }
    New-NetFirewallRule `
        -DisplayName $ruleName `
        -Direction Inbound `
        -Action Allow `
        -Protocol TCP `
        -LocalPort "$Port" `
        -RemoteAddress "100.64.0.0/10" `
        -Profile Any | Out-Null
    Write-Host "Firewall rule '$ruleName' allows TCP $Port only from Tailscale CGNAT 100.64.0.0/10."
}

if ($ConfigureFirewall -and -not (Test-Administrator)) {
    throw "-ConfigureFirewall must be run from an elevated PowerShell session."
}

$RepoRoot = Split-Path -Parent $PSScriptRoot
$BridgePath = Join-Path $RepoRoot "rojo_bridge.py"
if (-not (Test-Path -LiteralPath $BridgePath)) {
    throw "rojo_bridge.py was not found at $BridgePath. Keep this script in the repo scripts folder."
}

Write-Host "Checking Python dependencies for the B.A.D. Studio bridge..."
& $Python -c "import fastapi, uvicorn, httpx, PIL, pydantic"
if ($LASTEXITCODE -ne 0) {
    throw "Bridge dependencies are missing. From $RepoRoot run: $Python -m pip install -r requirements.txt"
}

if ($ConfigureFirewall) {
    Enable-HudFirewall -Port $BridgePort
}

$ComfyMain = Join-Path $ComfyDir "main.py"
if (Test-LocalPort -Port $ComfyPort) {
    Write-Host "ComfyUI is already listening on 127.0.0.1:$ComfyPort"
} elseif (-not (Test-Path -LiteralPath $ComfyMain)) {
    throw "ComfyUI main.py was not found at $ComfyMain. Pass -ComfyDir to the install folder."
} else {
    $comfyPython = Get-ComfyPython -Dir $ComfyDir
    Write-Host "Starting ComfyUI with --lowvram --listen 127.0.0.1 --port $ComfyPort"
    Start-Process -FilePath $comfyPython -WorkingDirectory $ComfyDir -WindowStyle Minimized -ArgumentList @(
        "main.py",
        "--lowvram",
        "--listen", "127.0.0.1",
        "--port", "$ComfyPort"
    )
    if (-not (Wait-LocalPort -Port $ComfyPort)) {
        Write-Warning "ComfyUI did not open port $ComfyPort yet. The HUD health badge stays offline until it does."
    }
}

if (Test-LocalPort -Port $OllamaPort) {
    Write-Host "Ollama is already listening on 127.0.0.1:$OllamaPort"
} else {
    $ollama = Get-Command ollama -ErrorAction SilentlyContinue
    if (-not $ollama) {
        Write-Warning "Ollama is not on PATH and port $OllamaPort is closed. Prompt expansion will fall back to the raw storyboard."
    } else {
        Write-Host "Starting ollama serve"
        Start-Process -FilePath $ollama.Source -WindowStyle Minimized -ArgumentList @("serve")
        if (-not (Wait-LocalPort -Port $OllamaPort)) {
            Write-Warning "Ollama did not open port $OllamaPort yet. Prompt expansion will fall back to the raw storyboard until it does."
        }
    }
}

$BindHost = Get-BadBindHost
$env:BAD_BIND_HOST = $BindHost
$env:COMFYUI_URL = "http://127.0.0.1:$ComfyPort"
$env:OLLAMA_URL = "http://127.0.0.1:$OllamaPort"
$env:PYTHONUNBUFFERED = "1"
if ([string]::IsNullOrWhiteSpace($env:BAD_OUTPUT_DIR)) {
    $env:BAD_OUTPUT_DIR = Join-Path $ComfyDir "output"
}

if ($env:BAD_HUD_TOKEN) {
    Write-Host "HUD token is configured. Enter it in the iPad token field. The value is not printed here."
}

Write-Host ""
Write-Host "iPad HUD URL: http://${BindHost}:$BridgePort"
Write-Host "ComfyUI stays on 127.0.0.1:$ComfyPort with --lowvram. One render runs at a time."
if ($BindHost -eq "127.0.0.1") {
    Write-Warning "The HUD is bound to 127.0.0.1, so the iPad cannot open it until Tailscale is running."
}

Set-Location -LiteralPath $RepoRoot
& $Python -m uvicorn rojo_bridge:app --host $BindHost --port $BridgePort --app-dir $RepoRoot
if ($null -ne $LASTEXITCODE) {
    exit $LASTEXITCODE
}
exit 0
