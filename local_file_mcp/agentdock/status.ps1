# @failureMode fail-closed
[CmdletBinding()]
param()

. (Join-Path $PSScriptRoot 'common.ps1')
$paths = Get-AgentDockPaths
$pinnedHost = Assert-AgentDockPinnedHost $paths
$registryPin = Get-AgentDockRegistryPinState $paths
$process = Read-AgentDockPid $paths
$upstream = $null
try { $upstream = Assert-UpstreamHealthy $paths } catch { $upstream = @{ error = $_.Exception.Message } }
$port = Wait-TcpPort $paths.OuterHost $paths.OuterPort 1
[pscustomobject]@{
    pin = @{ host = $pinnedHost; registry_state = $registryPin; server = $paths.PinnedServerName; upstream = $paths.PinnedUpstreamUrl }
    process = if ($process) { @{ pid = $process.Id; name = $process.ProcessName } } else { $null }
    outer = @{ url = $paths.OuterUrl; tcp_ready = $port }
    upstream = @{ url = $paths.UpstreamUrl; health = $upstream }
    registry = $paths.Registry
} | ConvertTo-Json -Depth 10
