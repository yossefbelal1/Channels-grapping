param(
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"

$KeyPath    = "C:\Users\NV LAP\Downloads\telegram-saas-key.pem"
$RemoteHost = "root@167.233.246.102"
$LocalPort  = 8000
$Url        = "http://127.0.0.1:$LocalPort"
$PidFile    = Join-Path $env:TEMP "leadhunter_tunnel.pid"

function Show-ErrorBox([string]$Message) {
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show(
        $Message,
        "LeadHunter Dashboard",
        [System.Windows.Forms.MessageBoxButtons]::OK,
        [System.Windows.Forms.MessageBoxIcon]::Error
    ) | Out-Null
}

function Test-LocalPortOpen([int]$Port) {
    $client = $null
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $iar = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
        $connected = $iar.AsyncWaitHandle.WaitOne(400, $false)
        if ($connected -and $client.Connected) {
            $client.EndConnect($iar)
            return $true
        }
        return $false
    } catch {
        return $false
    } finally {
        if ($client) {
            $client.Close()
            $client.Dispose()
        }
    }
}

# 1. Start hidden SSH tunnel only if port is not already listening
if (-not (Test-LocalPortOpen -Port $LocalPort)) {
    if (-not (Test-Path -LiteralPath $KeyPath)) {
        Show-ErrorBox "SSH key not found:`n$KeyPath"
        exit 1
    }

    $sshArgs = @(
        "-N",
        "-o", "BatchMode=yes",
        "-o", "StrictHostKeyChecking=no",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-i", "`"$KeyPath`"",
        "-L", "127.0.0.1:${LocalPort}:127.0.0.1:${LocalPort}",
        $RemoteHost
    )

    try {
        $proc = Start-Process -FilePath "ssh.exe" -ArgumentList $sshArgs -WindowStyle Hidden -PassThru
        Set-Content -Path $PidFile -Value $proc.Id -Encoding ASCII
    } catch {
        Show-ErrorBox "Failed to launch ssh.exe:`n$($_.Exception.Message)"
        exit 1
    }

    # Poll every 250ms up to 12 seconds (48 iterations)
    $ready = $false
    for ($i = 0; $i -lt 48; $i++) {
        Start-Sleep -Milliseconds 250
        if (Test-LocalPortOpen -Port $LocalPort) {
            $ready = $true
            break
        }
        if ($proc.HasExited) {
            break
        }
    }

    if (-not $ready) {
        if ($proc -and -not $proc.HasExited) {
            Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
        }
        if ([System.IO.File]::Exists($PidFile)) {
            [System.IO.File]::Delete($PidFile)
        }
        Show-ErrorBox "Could not connect SSH tunnel to $RemoteHost on port $LocalPort.`nCheck your internet connection and SSH key."
        exit 1
    }
}

if ($NoBrowser) {
    exit 0
}

# 2. Launch Dashboard in Browser App Mode (standalone desktop window)
$browserCandidates = @(
    (Join-Path $env:ProgramFiles "BraveSoftware\Brave-Browser\Application\brave.exe"),
    (Join-Path $env:LOCALAPPDATA "BraveSoftware\Brave-Browser\Application\brave.exe"),
    (Join-Path ${env:ProgramFiles(x86)} "Microsoft\Edge\Application\msedge.exe"),
    (Join-Path $env:ProgramFiles "Microsoft\Edge\Application\msedge.exe"),
    (Join-Path $env:ProgramFiles "Google\Chrome\Application\chrome.exe"),
    (Join-Path ${env:ProgramFiles(x86)} "Google\Chrome\Application\chrome.exe")
)

$launched = $false
foreach ($candidate in $browserCandidates) {
    if ($candidate -and (Test-Path -LiteralPath $candidate)) {
        Start-Process -FilePath $candidate -ArgumentList "--app=$Url"
        $launched = $true
        break
    }
}

if (-not $launched) {
    Start-Process $Url
}
