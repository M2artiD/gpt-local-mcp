param(
    [int]$DelaySeconds = 6
)
# service_restart_helper.ps1 —— service_restart 工具的受控重启执行体
# 由 pythonw/WMI 独立启动，再经 CREATE_NO_WINDOW 启动本脚本：
#   1) 读取并清理重启请求标记 restart_request.json
#   2) 结束本服务的 tunnel-client 进程
#   3) 停止/重启计划任务 LocalFileMCP-Tunnel（最多 2 轮），并回验 readyz
# 注意：18181 legacy MCP 与 18765 AgentDock 由 LocalFileMCP-Backend 独立管理；
#       tunnel 重启绝不再触碰 backend，避免把公网瞬断放大成全栈重启。
# 全程落盘到 service_restart.log。只触碰本服务，不碰系统上其它任何进程。

$ErrorActionPreference = 'Continue'
$Proj = $PSScriptRoot
$Log = Join-Path $Proj 'service_restart.log'
$Flag = Join-Path $Proj 'restart_request.json'
$TaskName = 'LocalFileMCP-Tunnel'
. (Join-Path $PSScriptRoot 'mcp_service_process.ps1')

function Write-Log([string]$line) {
    "[{0}] {1}" -f (Get-Date -Format s), $line | Out-File -Append -Encoding UTF8 $Log
}

function Get-HealthPort {
    $y = Join-Path $env:APPDATA 'tunnel-client\local-file-mcp.yaml'
    if (Test-Path $y) {
        $m = Select-String -Path $y -Pattern 'listen_addr:\s*"127\.0\.0\.1:(\d+)"'
        if ($m) { return [int]$m.Matches[0].Groups[1].Value }
    }
    return 18080
}

function Test-TunnelHealth {
    $port = Get-HealthPort
    try {
        $r = Invoke-WebRequest -Uri ("http://127.0.0.1:{0}/readyz" -f $port) -UseBasicParsing -TimeoutSec 3
        if ($r.StatusCode -ne 200) { return $false }
        $status = Invoke-RestMethod -Uri ("http://127.0.0.1:{0}/api/status" -f $port) -TimeoutSec 3
        $main = @($status.channels | Where-Object { $_.name -eq 'main' }) | Select-Object -First 1
        return ($null -ne $main -and $main.probe_status -eq 'ok')
    } catch { return $false }
}

function Wait-TunnelOperational([int]$TimeoutSeconds) {
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $stableChecks = 0
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 3
        if (Test-TunnelHealth) { $stableChecks++ } else { $stableChecks = 0 }
        # Avoid reporting recovery during the control-plane cold-start window.
        if ($stableChecks -ge 3) { return $true }
    }
    return $false
}

Write-Log ("restart helper: start (delay={0}s pid={1})" -f $DelaySeconds, $PID)
if (Test-Path $Flag) {
    try { Write-Log ("request: " + (Get-Content $Flag -Raw -Encoding UTF8).Trim()) } catch { }
    Remove-Item $Flag -Force -ErrorAction SilentlyContinue
}

Start-Sleep -Seconds ([Math]::Max(2, $DelaySeconds))

try {
    Assert-LocalMcpProfileOwnership $Proj
    Assert-LocalMcpTaskOwnership $Proj
    # Tunnel-only restart: kill only tunnel-client. The running tunnel supervisor
    # notices the child exit and reconnects with 1/2/4/8/15/30s backoff.
    # Never stop the supervisor or backend here; doing so can orphan wrappers and
    # would turn a short control-plane outage into a full MCP outage.
    $procs = @(Get-LocalMcpTunnelProcess)
    if ($procs.Count -gt 0) {
        Write-Log ("stopping tunnel-client pid=" + (($procs | ForEach-Object { $_.Id }) -join ','))
        $procs | Stop-Process -Force -ErrorAction SilentlyContinue
    } else {
        Write-Log 'tunnel-client not running (skip stop)'
    }

    $supervisors = @(Get-LocalMcpTunnelSupervisorProcess)
    if ($supervisors.Count -eq 0) {
        Write-Log 'tunnel supervisor missing; requesting scheduled task start'
        try { Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop }
        catch { Write-Log ("Start-ScheduledTask FAILED: " + $_.Exception.Message) }
    } else {
        Write-Log ("preserving tunnel supervisor pid=" + (($supervisors | ForEach-Object { $_.Id }) -join ','))
    }

    $ok = Wait-TunnelOperational 45
    if (-not $ok -and @(Get-LocalMcpTunnelSupervisorProcess).Count -eq 0) {
        Write-Log 'first recovery window missed and supervisor absent; one fallback task start'
        try { Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop } catch { }
        $ok = Wait-TunnelOperational 45
    }
    Write-Log ("result: " + $(if ($ok) { 'OK - tunnel reconnected; backend preserved' }
                              else { 'STILL DOWN - supervisor/watchdog will keep reconnecting; backend preserved' }))
} catch {
    Write-Log ("ERROR: " + $_.Exception.Message)
}
Write-Log 'restart helper: done'
