# @failureMode fail-closed
[CmdletBinding()]
param()

. (Join-Path $PSScriptRoot 'common.ps1')
$paths = Get-AgentDockPaths
$pinnedHost = Assert-AgentDockPinnedHost $paths
$registryPin = Get-AgentDockRegistryPinState $paths
if ($registryPin -ne 'ok') { throw "AgentDock registry pin is '$registryPin'; run .\configure.ps1." }
$registry = Get-Content -Raw -LiteralPath $paths.Registry | ConvertFrom-Json
$servers = @($registry.servers)
if ($servers.Count -ne 1 -or $servers[0].name -ne $paths.PinnedServerName -or
    $servers[0].transport -ne 'streamable_http' -or
    $servers[0].url -cne $paths.PinnedUpstreamUrl -or
    $servers[0].header_env.'X-Local-MCP-Token' -cne 'LOCAL_MCP_HTTP_TOKEN') {
    throw 'AgentDock registry must contain exactly one pinned local streamable-http server.'
}
if (($servers | ConvertTo-Json -Depth 10) -match '(?i)ssh\.exe|"transport"\s*:\s*"stdio"') {
    throw 'Remote AgentDock candidate detected in the pinned registry.'
}
$process = Read-AgentDockPid $paths
if (-not $process) { throw 'AgentDock is not running. Run .\start.ps1 first.' }
$health = Assert-UpstreamHealthy $paths
$init = Invoke-McpJson $paths.OuterUrl ([ordered]@{
    jsonrpc = '2.0'; id = 1; method = 'initialize'; params = [ordered]@{
        protocolVersion = '2025-06-18'; capabilities = [ordered]@{}; clientInfo = [ordered]@{ name = 'local-agentdock-verify'; version = '0.1.0' }
    }
})
$list = Invoke-McpJson $paths.OuterUrl ([ordered]@{ jsonrpc = '2.0'; id = 2; method = 'tools/list'; params = [ordered]@{} })
$search = Invoke-McpJson $paths.OuterUrl ([ordered]@{ jsonrpc = '2.0'; id = 3; method = 'tools/call'; params = [ordered]@{ name = 'mcp_tool_search'; arguments = [ordered]@{ query = 'workspace_info'; server = 'local_file_mcp'; limit = 10 } } })
$inspect = Invoke-McpJson $paths.OuterUrl ([ordered]@{ jsonrpc = '2.0'; id = 4; method = 'tools/call'; params = [ordered]@{ name = 'mcp_tool_inspect'; arguments = [ordered]@{ name = 'local_file_mcp:workspace_info' } } })
$call = Invoke-McpJson $paths.OuterUrl ([ordered]@{ jsonrpc = '2.0'; id = 5; method = 'tools/call'; params = [ordered]@{ name = 'mcp_tool_call'; arguments = [ordered]@{ name = 'local_file_mcp:workspace_info'; arguments = [ordered]@{} } } })
$unknownServerProbe = Invoke-McpJson $paths.OuterUrl ([ordered]@{ jsonrpc = '2.0'; id = 6; method = 'tools/call'; params = [ordered]@{ name = 'mcp_tool_search'; arguments = [ordered]@{ query = 'workspace_info'; server = 'unregistered_example'; limit = 1 } } })
$accountSearch = Invoke-McpJson $paths.OuterUrl ([ordered]@{ jsonrpc = '2.0'; id = 7; method = 'tools/call'; params = [ordered]@{ name = 'mcp_tool_search'; arguments = [ordered]@{ query = 'accounts_status'; server = 'local_file_mcp'; limit = 10 } } })
$accountInspect = Invoke-McpJson $paths.OuterUrl ([ordered]@{ jsonrpc = '2.0'; id = 8; method = 'tools/call'; params = [ordered]@{ name = 'mcp_tool_inspect'; arguments = [ordered]@{ name = 'local_file_mcp:accounts_status' } } })
$accountCall = Invoke-McpJson $paths.OuterUrl ([ordered]@{ jsonrpc = '2.0'; id = 9; method = 'tools/call'; params = [ordered]@{ name = 'mcp_tool_call'; arguments = [ordered]@{ name = 'local_file_mcp:accounts_status'; arguments = [ordered]@{} } } })
$unknownServerAbsent = ($unknownServerProbe.result.PSObject.Properties['isError'] -and $unknownServerProbe.result.isError -and
    $unknownServerProbe.result.structuredContent.code -eq 'MCP_SERVER_NOT_FOUND')
$toolNames = @($list.result.tools | ForEach-Object { $_.name })
$accountStatus = $accountCall.result.structuredContent.result.structuredContent
$accountRows = @($accountStatus.accounts)
$accountStatusOk = ($accountSearch.result.structuredContent.count -eq 1 -and
    $accountInspect.result.structuredContent.tool_name -eq 'accounts_status' -and
    $accountStatus.total -eq $accountRows.Count -and ($accountRows.Count -ge 1 -or ($accountStatus.PSObject.Properties['enabled'] -and $accountStatus.enabled -eq $false)))
$payload = [ordered]@{
    verified_at = [DateTime]::UtcNow.ToString('o')
    outer_url = $paths.OuterUrl
    pinned_host = $pinnedHost
    registry_pin = $registryPin
    registered_servers = @($servers.name)
    upstream_health = $health
    agentdock_pid = $process.Id
    initialize_ok = ($null -ne $init.result.protocolVersion)
    outer_tool_count = $toolNames.Count
    outer_has_dynamic_search = ($toolNames -contains 'mcp_tool_search')
    search_result = $search
    inspect_result = $inspect
    workspace_info_result = $call
    accounts_status_search_result = $accountSearch
    accounts_status_inspect_result = $accountInspect
    accounts_status_result = $accountCall
    accounts_status_account_count = $accountRows.Count
    accounts_status_ok = $accountStatusOk
    unknown_server_absent = $unknownServerAbsent
    unknown_server_probe = $unknownServerProbe
}
$reportDir = Join-Path $PSScriptRoot '..\reports\agentdock-integration'
New-Item -ItemType Directory -Force -Path $reportDir | Out-Null
$report = Join-Path $reportDir 'verify.json'
$payload | ConvertTo-Json -Depth 30 | Set-Content -LiteralPath $report -Encoding UTF8
foreach ($result in @($search,$inspect,$call,$accountSearch,$accountInspect,$accountCall)) {
    if ($result.PSObject.Properties['error'] -or
        ($result.result.PSObject.Properties['isError'] -and $result.result.isError)) { throw "Dynamic MCP operation failed; report: $report" }
}
if (-not $payload.initialize_ok -or -not $payload.outer_has_dynamic_search -or -not $payload.unknown_server_absent -or
    $search.result.structuredContent.count -ne 1 -or -not $call.result.structuredContent.result.structuredContent.runtime.instance_id -or
    -not $accountStatusOk) { throw "AgentDock outer MCP verification failed; report: $report" }
[ordered]@{ok=$true; pinned_host=$pinnedHost; registry_pin=$registryPin; registered_servers=@($servers.name); unknown_server_absent=$payload.unknown_server_absent; initialize_ok=$payload.initialize_ok; tools=$payload.outer_tool_count; accounts_status_ok=$accountStatusOk; account_count=$accountRows.Count; upstream_instance=$call.result.structuredContent.result.structuredContent.runtime.instance_id; report=$report} | ConvertTo-Json
