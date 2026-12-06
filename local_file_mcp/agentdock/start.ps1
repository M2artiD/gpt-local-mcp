# @failureMode fail-closed
[CmdletBinding()]
param([switch]$Reconfigure)

. (Join-Path $PSScriptRoot 'common.ps1')
$paths = Get-AgentDockPaths
$configuration = & (Join-Path $PSScriptRoot 'configure.ps1') -SkipHealthCheck | ConvertFrom-Json
$null = Assert-UpstreamHealthy $paths
$existing = Read-AgentDockPid $paths
if ($existing) {
    if (-not (Wait-TcpPort $paths.OuterHost $paths.OuterPort 2)) { throw "AgentDock PID $($existing.Id) exists but outer port is not ready" }
    [pscustomobject]@{ state = 'already_running'; pid = $existing.Id; url = $paths.OuterUrl; pinned_host = $configuration.pinned_host; pin_state = $configuration.pin_state } | ConvertTo-Json
    return
}
if (-not $paths.Binary) { throw 'AgentDock binary not found. Supply bin/agentdock.exe, set AGENTDOCK_BINARY, or run build.ps1 -Source PATH.' }
if (Wait-TcpPort $paths.OuterHost $paths.OuterPort 1) { throw 'Outer port is occupied by an untracked process; no process was stopped.' }
$stdout = Join-Path $paths.Logs 'agentdock.stdout.log'
$stderr = Join-Path $paths.Logs 'agentdock.stderr.log'
$savedEnv = @{}
$keys = @('AGENTDOCK_HOME','AGENTDOCK_DEFAULT_DIR','AGENTDOCK_HOST','AGENTDOCK_PORT','AGENTDOCK_LOG_LEVEL','AGENTDOCK_MCP_APPS_MODE','AGENTDOCK_AUTH_TOKEN','LOCAL_MCP_HTTP_TOKEN','CONTROL_PLANE_API_KEY')
foreach ($key in $keys) { $savedEnv[$key] = [Environment]::GetEnvironmentVariable($key,'Process') }
$env:AGENTDOCK_HOME = $paths.Home
$env:AGENTDOCK_DEFAULT_DIR = $paths.Work
$env:AGENTDOCK_HOST = $paths.OuterHost
$env:AGENTDOCK_PORT = [string]$paths.OuterPort
$env:AGENTDOCK_LOG_LEVEL = 'info'
$env:AGENTDOCK_MCP_APPS_MODE = 'off'
$env:LOCAL_MCP_HTTP_TOKEN = Get-AgentDockLocalToken
Remove-Item Env:CONTROL_PLANE_API_KEY -ErrorAction SilentlyContinue
try {
    $process = Start-Process -FilePath $paths.Binary -ArgumentList '--host', $paths.OuterHost, '--port', $paths.OuterPort, '--log-level', 'info' -WindowStyle Hidden -WorkingDirectory $paths.IntegrationRoot -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru
} finally {
    foreach ($key in $keys) { [Environment]::SetEnvironmentVariable($key,$savedEnv[$key],'Process') }
}
[ordered]@{ pid = $process.Id; binary = $paths.Binary; process_started_at = $process.StartTime.ToUniversalTime().ToString('o'); outer_url = $paths.OuterUrl } | ConvertTo-Json | Set-Content -LiteralPath $paths.PidFile -Encoding UTF8
if (-not (Wait-TcpPort $paths.OuterHost $paths.OuterPort 20)) {
    Stop-Process -Id $process.Id -Force -ErrorAction SilentlyContinue
    throw "AgentDock did not listen on $($paths.OuterHost):$($paths.OuterPort). See $stderr"
}
[pscustomobject]@{ state = 'started'; pid = $process.Id; url = $paths.OuterUrl; log = $stderr; pinned_host = $configuration.pinned_host; pin_state = $configuration.pin_state } | ConvertTo-Json
