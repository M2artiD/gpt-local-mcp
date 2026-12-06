# @failureMode fail-closed
[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$UpstreamUrl = '',
    [string]$AgentDockHome = '',
    [switch]$EnrollHost,
    [switch]$SkipHealthCheck
)

. (Join-Path $PSScriptRoot 'common.ps1')
$paths = Get-AgentDockPaths
$health = $null
if ($UpstreamUrl -and -not [string]::Equals($UpstreamUrl, $paths.PinnedUpstreamUrl, [StringComparison]::Ordinal)) {
    throw "UpstreamUrl is pinned to $($paths.PinnedUpstreamUrl); remote and non-loopback overrides are forbidden."
}
if ($AgentDockHome) { $paths.Home = $AgentDockHome; $paths.Registry = Join-Path $AgentDockHome 'mcp\servers.json' }
if (-not $SkipHealthCheck) { $health = Assert-UpstreamHealthy $paths }
if (-not [IO.File]::Exists($paths.PinnedHostFile) -and $EnrollHost) {
    if (-not $PSCmdlet.ShouldProcess($paths.PinnedHostFile, 'enroll this Windows host')) { return }
    Ensure-PrivateDirectory $paths.IntegrationRoot
    $hostBytes = [Text.Encoding]::UTF8.GetBytes([Net.Dns]::GetHostName())
    $file = [IO.File]::Open($paths.PinnedHostFile, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try { $file.Write($hostBytes, 0, $hostBytes.Length) } finally { $file.Dispose() }
}
$pinnedHost = Assert-AgentDockPinnedHost $paths
if (-not $PSCmdlet.ShouldProcess($paths.Registry, "write the pinned local MCP registry for '$pinnedHost'")) { return }
Ensure-PrivateDirectory $paths.Home
Ensure-PrivateDirectory $paths.Work
Ensure-PrivateDirectory $paths.Logs

if (-not $paths.Binary) {
    Write-Warning 'AgentDock binary not found. Supply bin/agentdock.exe, set AGENTDOCK_BINARY, or run build.ps1 -Source PATH.'
}

$pin = Set-AgentDockPinnedRegistry $paths
[pscustomobject]@{
    registry = $paths.Registry
    pinned_host = $pinnedHost
    pinned_server = $paths.PinnedServerName
    pin_state = if ($pin) { $pin.state } else { 'unchanged' }
    upstream = $paths.PinnedUpstreamUrl
    upstream_health = if ($health) { $health.status } else { 'skipped' }
    agentdock_binary = $paths.Binary
    outer_url = $paths.OuterUrl
} | ConvertTo-Json -Depth 5
