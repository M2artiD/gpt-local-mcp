# tunnel_watch.ps1 -- fast, non-destructive fallback watchdog.
# Primary recovery is local: backend_service heals 18181/18765 and tunnel_service
# reconnects tunnel-client in seconds. This task only ensures both supervisors exist.
param(
    [string]$WatchLog,
    [string]$TunnelTaskName = 'LocalFileMCP-Tunnel',
    [string]$BackendTaskName = 'LocalFileMCP-Backend',
    [int]$TimeoutSec = 3
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'mcp_service_process.ps1')
. (Join-Path $PSScriptRoot 'tunnel_accounts.ps1')
. (Join-Path $PSScriptRoot 'agentdock\common.ps1')
if (-not $WatchLog) { $WatchLog = Join-Path $PSScriptRoot 'tunnel_watch.log' }

function Write-Beat([string]$Line) {
    if ((Test-Path $WatchLog) -and (Get-Item $WatchLog).Length -gt 1MB) {
        [IO.File]::Copy($WatchLog, "$WatchLog.1", $true)
        [IO.File]::WriteAllText($WatchLog, '')
    }
    $Line | Out-File -Append -Encoding UTF8 $WatchLog
}

function Get-ListenPort {
    $y = Join-Path $env:APPDATA 'tunnel-client\local-file-mcp.yaml'
    if (Test-Path $y) {
        $m = Select-String -Path $y -Pattern 'listen_addr:\s*"127\.0\.0\.1:(\d+)"'
        if ($m) { return [int]$m.Matches[0].Groups[1].Value }
    }
    return 18080
}

function Test-Http([string]$Url) {
    try {
        $r = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSec
        return ($r.StatusCode -eq 200)
    } catch { return $false }
}

function Test-Tcp([int]$Port) {
    $c = [Net.Sockets.TcpClient]::new()
    try {
        $t = $c.ConnectAsync('127.0.0.1', $Port)
        return ($t.Wait(700) -and $c.Connected)
    } catch { return $false }
    finally { $c.Dispose() }
}

function Ensure-Task([string]$Name) {
    $task = Get-ScheduledTask -TaskName $Name -ErrorAction SilentlyContinue
    if (-not $task) { return 'missing' }
    if (-not $task.Settings.Enabled) { return 'disabled' }
    if ([string]$task.State -eq 'Running') { return 'running' }
    try {
        Start-ScheduledTask -TaskName $Name -ErrorAction Stop
        return 'start-requested'
    } catch {
        return 'start-failed:' + $_.Exception.Message
    }
}

function Get-PinnedState {
    # Compare the enrolled loopback route while preserving the selected account.
    # Golden copy: config\pinned-mcp-profile.yaml. Any drift in the mcp: block
    # (for example a switch to an ssh / remote stdio target) is snapshotted and reverted.
    $active = Join-Path $env:APPDATA 'tunnel-client\local-file-mcp.yaml'
    $golden = Join-Path $PSScriptRoot 'config\pinned-mcp-profile.yaml'
    if (-not (Test-Path -LiteralPath $golden)) { return 'golden-missing' }
    if (-not (Test-Path -LiteralPath $active)) { return 'active-missing' }
    $pattern = '(?ms)^mcp:\s*\r?\n.*?(?=^[A-Za-z_][A-Za-z0-9_-]*:|\z)'
    $a = ([regex]::Match((Get-Content -LiteralPath $active -Raw), $pattern).Value -replace "`r`n", "`n")
    $g = ([regex]::Match((Get-Content -LiteralPath $golden -Raw), $pattern).Value -replace "`r`n", "`n")
    if ($a.Trim() -eq $g.Trim() -and $a.Trim() -ne '') { return 'ok' }
    $viol = Join-Path $PSScriptRoot 'reports\pin-violations'
    if (-not (Test-Path -LiteralPath $viol)) { New-Item -ItemType Directory -Path $viol -Force | Out-Null }
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    Copy-Item -LiteralPath $active -Destination (Join-Path $viol "drifted-profile-$stamp.yaml") -Force
    $body = [IO.File]::ReadAllText($active)
    $fixedBlock = [regex]::Match([IO.File]::ReadAllText($golden), $pattern).Value
    if (!$fixedBlock) { throw 'Pinned MCP block is missing.' }
    $block = [regex]::Match($body, $pattern)
    $fixed = if ($block.Success) { $body.Remove($block.Index,$block.Length).Insert($block.Index,$fixedBlock.TrimEnd() + [Environment]::NewLine) }
             else { $body.TrimEnd() + [Environment]::NewLine + $fixedBlock }
    Write-AccountFile $active $fixed
    return "restored:$stamp"
}

function Get-AgentDockRegistryPinnedState {
    $paths = Get-AgentDockPaths
    $violations = Join-Path $PSScriptRoot 'reports\pin-violations'
    $result = Set-AgentDockPinnedRegistry $paths $violations
    if ($result.state -eq 'ok') { return 'ok' }
    $suffix = if ($result.backup) { ";backup=$($result.backup)" } else { '' }
    return "$($result.state):host=$($result.host)$suffix"
}
$ts = Get-Date -Format s
try {
    Assert-LocalMcpProfileOwnership $PSScriptRoot
    Assert-LocalMcpTaskOwnership $PSScriptRoot
    $pin = Invoke-AccountLock { Get-PinnedState }
    $peerRepair = Invoke-AccountLock { Sync-TunnelPeers; Repair-StalePeers }
    $registryPin = Get-AgentDockRegistryPinnedState
    if ($pin -like 'restored:*') {
        # The long-running supervisor (LocalFileMCP-Tunnel) re-reads the profile and
        # restarts its child within about one second, so stop only that child.
        try {
            $stale = @(Get-LocalMcpTunnelProcess)
            foreach ($p in $stale) { Stop-Process -Id $p.Id -Force -ErrorAction Stop }
            $pin = $pin + ",child-stopped:$($stale.Count)"
        } catch { $pin = $pin + ',child-stop-failed' }
    }
    $port = Get-ListenPort
    $legacyOk = Test-Http 'http://127.0.0.1:18181/healthz'
    $dockOk = Test-Tcp 18765
    $backendOk = ($legacyOk -and $dockOk)
    $backendAction = if ($backendOk) { 'none' } else { Ensure-Task $BackendTaskName }

    $tunnelProc = @(Get-LocalMcpTunnelProcess)
    $pidStr = if ($tunnelProc.Count) { ($tunnelProc.Id -join ',') } else { '-' }
    $healthOk = Test-Http "http://127.0.0.1:$port/healthz"
    $readyOk = if ($healthOk) { Test-Http "http://127.0.0.1:$port/readyz" } else { $false }

    # Do not kill or duplicate a running supervisor. If the transport child is absent,
    # the running tunnel task is normally inside its 1/2/4/8/15/30s reconnect loop.
    $tunnelAction = 'none'
    $primaryPaused = Test-PrimaryPaused
    $primaryState = if ($primaryPaused) { '已暂停' } else {
        Get-AccountConnectionState (Get-AccountLine ([IO.File]::ReadAllText($AccountYaml))).Groups['id'].Value "http://127.0.0.1:$port"
    }
    if ($primaryPaused) { $tunnelAction = 'paused' }
    elseif ($primaryState -eq '轮询停滞') {
        foreach ($p in @(Get-LocalMcpTunnelProcess)) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue }
        $tunnelAction = 'restart-stale-poll'
    }
    elseif (-not $healthOk) {
        $tunnelAction = Ensure-Task $TunnelTaskName
    }

    $state = if ($backendOk -and $healthOk -and $readyOk) { 'ok' }
             elseif ($healthOk -and -not $readyOk) { 'degraded-control-plane' }
             else { 'recovering' }
    Write-Beat "[$ts] state=$state backend=$backendOk legacy18181=$legacyOk dock18765=$dockOk backendAction=$backendAction tunnelHealth=$healthOk tunnelReady=$readyOk primaryState=$primaryState peerRepair=$peerRepair tunnelPid=$pidStr tunnelAction=$tunnelAction pin=$pin registryPin=$registryPin"

    # A degraded control plane is intentionally not treated as watchdog failure: the
    # tunnel wrapper is already reconnecting and killing it would lengthen the outage.
    if ($backendOk -and ($healthOk -or $primaryPaused)) { exit 0 }
    exit 1
} catch {
    Write-Beat "[$ts] WATCH-ERROR $($_.Exception.Message)"
    exit 1
}
