# backend_service.ps1 -- local legacy MCP + AgentDock lifecycle, independent of tunnel-client.
# A tunnel/control-plane reconnect must not tear down ports 18181/18765.
param(
    [ValidateSet('run','start','stop','status')]
    [string]$Action = 'status'
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$Proj = $PSScriptRoot
. (Join-Path $Proj 'mcp_service_process.ps1')
. (Join-Path $Proj 'agentdock\common.ps1')

$BackendTaskName = 'LocalFileMCP-Backend'
$BackendLog = Join-Path $Proj 'backend.log'
$McpHttpPort = 18181
$McpHttpEntry = Join-Path $Proj 'mcp_http_server.py'
$AgentDockStart = Join-Path $Proj 'agentdock\start.ps1'
$AgentDockStop = Join-Path $Proj 'agentdock\stop.ps1'

function Write-BackendLog([string]$Line) {
    if ((Test-Path $BackendLog) -and (Get-Item $BackendLog).Length -gt 2MB) {
        [IO.File]::Copy($BackendLog, "$BackendLog.1", $true)
        [IO.File]::WriteAllText($BackendLog, '')
    }
    "[{0}] {1}" -f (Get-Date -Format s), $Line | Out-File -Append -Encoding UTF8 $BackendLog
}

function Load-BackendEnvironment {
    foreach ($pair in @(@('roots.txt', 'LOCAL_MCP_ROOTS'), @('ssh-hosts.txt', 'LOCAL_MCP_SSH_HOSTS'))) {
        $path = Join-Path $Proj $pair[0]
        if (-not (Test-Path -LiteralPath $path)) { continue }
        $lines = @(Get-Content -LiteralPath $path -Encoding UTF8 |
            Where-Object { $_.Trim() -ne '' -and -not $_.Trim().StartsWith('#') })
        if ($lines.Count -eq 0) { continue }
        $sep = if ($pair[1] -eq 'LOCAL_MCP_SSH_HOSTS') { ',' } else { ';' }
        Set-Item -Path "Env:$($pair[1])" -Value (($lines | ForEach-Object { $_.Trim() }) -join $sep)
    }
    if (-not $env:LOCAL_MCP_ROOTS) {
        $env:LOCAL_MCP_ROOT = Join-Path $env:USERPROFILE 'Documents\AI-Workspace'
    }
    $env:MCP_MAX_CONCURRENT_REQUESTS = '20'
    $env:MCP_STDIO_SEND_INITIALIZED_NOTIFICATION = 'true'
    $env:LOCAL_MCP_HTTP_TOKEN = Get-AgentDockLocalToken
}

function Test-LocalMcpHttp {
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$McpHttpPort/healthz" -UseBasicParsing -TimeoutSec 2
        if ($r.StatusCode -ne 200) { return $false }
        $j = $r.Content | ConvertFrom-Json
        return ($j.status -eq 'live' -and $j.transport -eq 'streamable-http')
    } catch { return $false }
}

function Stop-LocalMcpHttp {
    $procs = @(Get-LocalMcpHttpProcess)
    if ($procs.Count -eq 0) { return }
    $procs | Stop-Process -Force -ErrorAction SilentlyContinue
    $deadline = (Get-Date).AddSeconds(8)
    while ((Get-Date) -lt $deadline -and @(Get-LocalMcpHttpProcess).Count -gt 0) {
        Start-Sleep -Milliseconds 200
    }
}


function Resolve-LocalMcpInterpreter {
    $modePath = Join-Path $Proj 'mcp-backend-runtime.txt'
    $mode = 'auto'
    if (Test-Path -LiteralPath $modePath) {
        $candidate = (Get-Content -LiteralPath $modePath -Encoding UTF8 | Select-Object -First 1).Trim().ToLowerInvariant()
        if ($candidate) { $mode = $candidate }
    }
    if ($mode -notin @('auto','v1','v2')) { throw "invalid MCP backend runtime mode: $mode" }
    $v1 = Join-Path $Proj '.venv\Scripts\pythonw.exe'
    $v2 = Join-Path $Proj 'agentdock\runtime\mcp2-venv\Scripts\pythonw.exe'
    if ($mode -eq 'v1') {
        if (-not (Test-Path -LiteralPath $v1)) { throw "missing v1 backend interpreter: $v1" }
        return $v1
    }
    if ($mode -eq 'v2') {
        if (-not (Test-Path -LiteralPath $v2)) { throw "missing v2 backend interpreter: $v2" }
        return $v2
    }
    if (Test-Path -LiteralPath $v2) { return $v2 }
    if (Test-Path -LiteralPath $v1) { return $v1 }
    throw 'no MCP backend interpreter is available'
}

function Start-LocalMcpHttp {
    Load-BackendEnvironment
    $existing = @(Get-LocalMcpHttpProcess)
    if ($existing.Count -gt 0 -and (Test-LocalMcpHttp)) { return }
    if ($existing.Count -gt 0) { Stop-LocalMcpHttp }

    $occupied = Get-NetTCPConnection -State Listen -LocalPort $McpHttpPort -ErrorAction SilentlyContinue
    if ($occupied) { throw "port $McpHttpPort is occupied by pid=$($occupied.OwningProcess -join ',')" }
    $pyw = Resolve-LocalMcpInterpreter
    if (-not (Test-Path -LiteralPath $McpHttpEntry)) { throw "missing backend entry: $McpHttpEntry" }

    $psi = New-Object Diagnostics.ProcessStartInfo
    $psi.FileName = $pyw
    $psi.Arguments = '"' + $McpHttpEntry + '"'
    $psi.WorkingDirectory = $Proj
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.WindowStyle = [Diagnostics.ProcessWindowStyle]::Hidden
    $psi.EnvironmentVariables['LOCAL_MCP_HTTP_PORT'] = [string]$McpHttpPort
    $psi.EnvironmentVariables['LOCAL_MCP_HTTP_TOKEN'] = Get-AgentDockLocalToken
    if ($psi.EnvironmentVariables.ContainsKey('CONTROL_PLANE_API_KEY')) {
        $psi.EnvironmentVariables.Remove('CONTROL_PLANE_API_KEY')
    }
    $proc = [Diagnostics.Process]::Start($psi)
    if (-not $proc) { throw 'failed to start local MCP HTTP backend' }

    $deadline = (Get-Date).AddSeconds(20)
    while ((Get-Date) -lt $deadline) {
        if (Test-LocalMcpHttp) {
            Write-BackendLog "legacy-mcp ready pid=$($proc.Id) port=$McpHttpPort"
            return
        }
        Start-Sleep -Milliseconds 250
    }
    throw 'legacy MCP HTTP backend did not become healthy within 20s'
}

function Test-AgentDockOuter {
    $paths = Get-AgentDockPaths
    $proc = Read-AgentDockPid $paths
    if (-not $proc) { return $false }
    return (Wait-TcpPort $paths.OuterHost $paths.OuterPort 1)
}

function Stop-AgentDockOuter {
    if (Test-Path -LiteralPath $AgentDockStop) {
        try { $null = & $AgentDockStop 2>&1 } catch { Write-BackendLog "agentdock stop warning: $($_.Exception.Message)" }
    }
}

function Start-AgentDockOuter {
    if (-not (Test-LocalMcpHttp)) { Start-LocalMcpHttp }
    if (Test-AgentDockOuter) { return }
    if (-not (Test-Path -LiteralPath $AgentDockStart)) { throw "missing AgentDock start script: $AgentDockStart" }
    $saved = [Environment]::GetEnvironmentVariable('CONTROL_PLANE_API_KEY','Process')
    Remove-Item Env:CONTROL_PLANE_API_KEY -ErrorAction SilentlyContinue
    try { $text = ((& $AgentDockStart 2>&1) -join "`n").Trim() }
    finally { if ($saved) { [Environment]::SetEnvironmentVariable('CONTROL_PLANE_API_KEY',$saved,'Process') } }
    try { $result = $text | ConvertFrom-Json } catch { throw "AgentDock start returned invalid output: $text" }
    if ($result.state -notin @('started','already_running')) { throw "AgentDock start failed: $text" }
    Write-BackendLog "agentdock $($result.state) pid=$($result.pid) port=18765"
}

function Ensure-Backend {
    if (-not (Test-LocalMcpHttp)) { Start-LocalMcpHttp }
    if (-not (Test-AgentDockOuter)) { Start-AgentDockOuter }
}

if ($Action -ne 'status') { Assert-LocalMcpTaskOwnership $Proj }

switch ($Action) {
    'run' {
        $mutex = [Threading.Mutex]::new($false, 'Local\LocalFileMCP-BackendSupervisor')
        $ownsMutex = $false
        try { $ownsMutex = $mutex.WaitOne(0) }
        catch [Threading.AbandonedMutexException] { $ownsMutex = $true }
        if (-not $ownsMutex) {
            Write-BackendLog "duplicate backend supervisor pid=$PID exits; another supervisor owns mutex"
            $mutex.Dispose()
            exit 0
        }
        Write-BackendLog "backend supervisor start pid=$PID"
        try {
            Load-BackendEnvironment
            $mcpFailures = 0
            $dockFailures = 0
            while ($true) {
                if (Test-LocalMcpHttp) {
                    $mcpFailures = 0
                } else {
                    $mcpFailures++
                    if ($mcpFailures -ge 2) {
                        Write-BackendLog 'legacy-mcp unhealthy twice; local restart only'
                        try { Start-LocalMcpHttp; $mcpFailures = 0 }
                        catch { Write-BackendLog "legacy-mcp recovery failed: $($_.Exception.Message)" }
                    }
                }

                if (Test-LocalMcpHttp) {
                    if (Test-AgentDockOuter) {
                        $dockFailures = 0
                    } else {
                        $dockFailures++
                        if ($dockFailures -ge 2) {
                            Write-BackendLog 'agentdock unhealthy twice; agentdock restart only'
                            try { Stop-AgentDockOuter; Start-AgentDockOuter; $dockFailures = 0 }
                            catch { Write-BackendLog "agentdock recovery failed: $($_.Exception.Message)" }
                        }
                    }
                }
                Start-Sleep -Seconds 2
            }
        } finally {
            if ($ownsMutex) { try { $mutex.ReleaseMutex() } catch { } }
            $mutex.Dispose()
        }
    }
    'start' {
        $task = Get-ScheduledTask -TaskName $BackendTaskName -ErrorAction SilentlyContinue
        if (-not $task) { throw "$BackendTaskName is not installed; run tunnel_service.ps1 -Action install" }
        if (-not $task.Settings.Enabled) { Enable-ScheduledTask -TaskName $BackendTaskName | Out-Null }
        if (@(Get-LocalMcpBackendSupervisorProcess).Count -eq 0) {
            Start-ScheduledTask -TaskName $BackendTaskName -ErrorAction SilentlyContinue
        }
        $deadline = (Get-Date).AddSeconds(30)
        do {
            if ((Test-LocalMcpHttp) -and (Test-AgentDockOuter)) { Write-Output 'ready'; return }
            Start-Sleep -Milliseconds 500
        } while ((Get-Date) -lt $deadline)
        throw 'backend did not become ready within 30s'
    }
    'stop' {
        $task = Get-ScheduledTask -TaskName $BackendTaskName -ErrorAction SilentlyContinue
        if ($task) { Stop-ScheduledTask -TaskName $BackendTaskName -ErrorAction SilentlyContinue }
        @(Get-LocalMcpBackendSupervisorProcess) | Stop-Process -Force -ErrorAction SilentlyContinue
        Stop-AgentDockOuter
        Stop-LocalMcpHttp
        Write-Output 'stopped'
    }
    'status' {
        $task = Get-ScheduledTask -TaskName $BackendTaskName -ErrorAction SilentlyContinue
        $paths = Get-AgentDockPaths
        $dock = Read-AgentDockPid $paths
        [pscustomobject]@{
            task = if ($task) { [string]$task.State } else { 'missing' }
            supervisor_pids = @((Get-LocalMcpBackendSupervisorProcess).Id)
            legacy_mcp = @{ healthy = (Test-LocalMcpHttp); pids = @((Get-LocalMcpHttpProcess).Id); port = 18181 }
            agentdock = @{ healthy = (Test-AgentDockOuter); pid = if ($dock) { $dock.Id } else { $null }; port = 18765 }
        } | ConvertTo-Json -Depth 6
    }
}
