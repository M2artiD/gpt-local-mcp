# Compatibility entry point. The managed service launches both the loopback
# Streamable HTTP MCP and tunnel-client without opening persistent consoles.
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'tunnel_service.ps1') -Action up
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
