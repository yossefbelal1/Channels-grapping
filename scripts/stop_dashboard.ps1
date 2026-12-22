$PidFile = Join-Path $env:TEMP "leadhunter_tunnel.pid"
$LocalPort = 8000
$stopped = @()

if (Test-Path -LiteralPath $PidFile) {
    $rawPid = (Get-Content -Path $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    $parsedPid = 0
    if ([int]::TryParse($rawPid, [ref]$parsedPid) -and $parsedPid -gt 0) {
        $p = Get-Process -Id $parsedPid -ErrorAction SilentlyContinue
        if ($p -and $p.ProcessName -like "ssh*") {
            Stop-Process -Id $parsedPid -Force -ErrorAction SilentlyContinue
            $stopped += $parsedPid
        }
    }
    if ([System.IO.File]::Exists($PidFile)) {
        [System.IO.File]::Delete($PidFile)
    }
}

# Fallback: stop any ssh.exe matching the exact dashboard tunnel forwarding flag
$matching = Get-CimInstance Win32_Process -Filter "Name = 'ssh.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -like "*-L 127.0.0.1:${LocalPort}:127.0.0.1:${LocalPort}*" -or $_.CommandLine -like "*-L ${LocalPort}:127.0.0.1:${LocalPort}*" }

foreach ($proc in $matching) {
    if ($stopped -notcontains $proc.ProcessId) {
        Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
        $stopped += $proc.ProcessId
    }
}

if ($stopped.Count -gt 0) {
    Write-Output "STOPPED_TUNNEL_PIDS:$($stopped -join ',')"
} else {
    Write-Output "NO_ACTIVE_TUNNEL_FOUND"
}
