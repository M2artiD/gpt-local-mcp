# @failureMode fail-closed
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$script:AgentDockPinnedServerName = 'local_file_mcp'
$script:AgentDockPinnedUpstreamUrl = 'http://127.0.0.1:18181/mcp'

function Get-AgentDockPaths {
    $root = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot 'runtime'))
    $stateHome = Join-Path $root 'home'
    $work = Join-Path $root 'work'
    $logs = Join-Path $root 'logs'
    $pidFile = Join-Path $root 'agentdock.pid.json'
    $registry = Join-Path $stateHome 'mcp\servers.json'
    $binary = if ($env:AGENTDOCK_BINARY) { $env:AGENTDOCK_BINARY } else { Join-Path $PSScriptRoot 'bin\agentdock.exe' }
    [pscustomobject]@{
        IntegrationRoot = $root
        Home = $stateHome
        Work = $work
        Logs = $logs
        PidFile = $pidFile
        Registry = $registry
        Binary = if (Test-Path -LiteralPath $binary -PathType Leaf) { (Resolve-Path -LiteralPath $binary).Path } else { $null }
        PinnedHostFile = Join-Path $root 'pinned-host.txt'
        PinnedServerName = $script:AgentDockPinnedServerName
        PinnedUpstreamUrl = $script:AgentDockPinnedUpstreamUrl
        UpstreamUrl = $script:AgentDockPinnedUpstreamUrl
        UpstreamHealth = 'http://127.0.0.1:18181/healthz'
        OuterUrl = 'http://127.0.0.1:18765/mcp'
        OuterHost = '127.0.0.1'
        OuterPort = 18765
    }
}

function Get-AgentDockLocalToken {
    $tokenFile = Join-Path $PSScriptRoot 'runtime\auth-token.dpapi'
    if (Test-Path -LiteralPath $tokenFile) {
        $cipher = ([IO.File]::ReadAllText($tokenFile)).Trim()
        if ($cipher) {
            $secure = ConvertTo-SecureString $cipher
            try {
                $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
                try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) }
                finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
            } finally { $secure.Dispose() }
        }
    }

    $bytes = New-Object byte[] 48
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    $plain = [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+','-').Replace('/','_')
    $secure = ConvertTo-SecureString $plain -AsPlainText -Force
    try {
        $cipher = ConvertFrom-SecureString $secure
    } finally { $secure.Dispose() }
    Ensure-PrivateDirectory (Split-Path -Parent $tokenFile)
    [IO.File]::WriteAllText($tokenFile, $cipher + [Environment]::NewLine)
    return $plain
}

function Assert-AgentDockPinnedHost($Paths) {
    $actual = [System.Net.Dns]::GetHostName()
    if (-not [IO.File]::Exists($Paths.PinnedHostFile)) {
        throw 'Host enrollment is required. Run agentdock/configure.ps1 -EnrollHost -SkipHealthCheck.'
    }
    $pinned = [IO.File]::ReadAllText($Paths.PinnedHostFile).Trim()
    if (-not [string]::Equals($actual, $pinned, [StringComparison]::OrdinalIgnoreCase)) {
        throw 'The enrolled host does not match this machine. Use a fresh runtime directory for a new installation.'
    }
    return $actual
}

function Get-AgentDockPinnedRegistryContent($Paths) {
    $localHostName = Assert-AgentDockPinnedHost $Paths
    if (-not [string]::Equals($Paths.UpstreamUrl, $Paths.PinnedUpstreamUrl, [StringComparison]::Ordinal)) {
        throw "AgentDock upstream is pinned to $($Paths.PinnedUpstreamUrl); refusing '$($Paths.UpstreamUrl)'."
    }
    $token = Get-AgentDockLocalToken
    if ($token.Length -lt 32) { throw 'Local MCP auth token is invalid.' }
    $registry = [ordered]@{
        version = 1
        servers = @([ordered]@{
            name = $Paths.PinnedServerName
            description = "Windows MCP on enrolled host '$localHostName'."
            transport = 'streamable_http'
            # Keep the bearer out of URLs and the registry. AgentDock resolves
            # this environment binding when it builds the upstream request.
            url = $Paths.PinnedUpstreamUrl
            header_env = [ordered]@{ 'X-Local-MCP-Token' = 'LOCAL_MCP_HTTP_TOKEN' }
            enabled = $true
            timeout_ms = 110000
        })
    }
    return (($registry | ConvertTo-Json -Depth 10) + "`n")
}

function Get-AgentDockRegistryPinState($Paths) {
    $expected = (Get-AgentDockPinnedRegistryContent $Paths) -replace "`r`n", "`n"
    if (-not (Test-Path -LiteralPath $Paths.Registry)) { return 'missing' }
    $actual = ([System.IO.File]::ReadAllText($Paths.Registry)) -replace "`r`n", "`n"
    if ($actual.TrimEnd() -ceq $expected.TrimEnd()) { return 'ok' }
    # AgentDock may rewrite equivalent JSON with Unicode escapes (for example
    # apostrophe as \u0027). Compare parsed JSON before declaring drift.
    try {
        $expectedCanonical = (($expected | ConvertFrom-Json) | ConvertTo-Json -Depth 10 -Compress)
        $actualCanonical = (($actual | ConvertFrom-Json) | ConvertTo-Json -Depth 10 -Compress)
        if ($actualCanonical -ceq $expectedCanonical) { return 'ok' }
    } catch {
        # Malformed JSON remains drifted and is rejected by the verifier below.
    }
    return 'drifted'
}

function Set-AgentDockPinnedRegistry($Paths, [string]$BackupDirectory = '') {
    $hostName = Assert-AgentDockPinnedHost $Paths
    $expected = Get-AgentDockPinnedRegistryContent $Paths
    $before = Get-AgentDockRegistryPinState $Paths
    if ($before -eq 'ok') {
        return [pscustomobject]@{ state = 'ok'; host = $hostName; registry = $Paths.Registry; backup = $null }
    }

    $backup = $null
    if ($before -eq 'drifted' -and $BackupDirectory) {
        Ensure-PrivateDirectory $BackupDirectory
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
        $backup = Join-Path $BackupDirectory "agentdock-registry-drift-$stamp-$PID.json"
        Copy-Item -LiteralPath $Paths.Registry -Destination $backup -Force
    }

    Ensure-PrivateDirectory $Paths.Home
    New-Item -ItemType Directory -Force -Path (Split-Path $Paths.Registry) | Out-Null
    $tmp = "$($Paths.Registry).tmp-$PID"
    try {
        [System.IO.File]::WriteAllText($tmp, $expected, [System.Text.UTF8Encoding]::new($false))
        Move-Item -Force -LiteralPath $tmp -Destination $Paths.Registry
    } finally {
        Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
    }
    $state = if ($before -eq 'missing') { 'created' } else { 'restored' }
    return [pscustomobject]@{ state = $state; host = $hostName; registry = $Paths.Registry; backup = $backup }
}
function Ensure-PrivateDirectory([string]$Path) {
    New-Item -ItemType Directory -Force -Path $Path | Out-Null
    # Runtime config.Normalize installs the protected DACL on Home and Work.
}

function Assert-UpstreamHealthy($Paths) {
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Uri $Paths.UpstreamHealth -TimeoutSec 5
    } catch {
        throw "Local MCP health check failed at $($Paths.UpstreamHealth): $($_.Exception.Message)"
    }
    if ($response.StatusCode -ne 200) {
        throw "Local MCP health check returned HTTP $($response.StatusCode)"
    }
    $body = $response.Content | ConvertFrom-Json
    if ($body.transport -ne 'streamable-http') {
        throw "Local MCP health response is not streamable-http"
    }
    return $body
}

function Read-AgentDockPid($Paths) {
    if (-not (Test-Path -LiteralPath $Paths.PidFile)) { return $null }
    try {
        $record = Get-Content -Raw -LiteralPath $Paths.PidFile | ConvertFrom-Json
        $process = Get-Process -Id ([int]$record.pid) -ErrorAction SilentlyContinue
        if ($process -and $process.Path -eq $record.binary -and
            $process.StartTime.ToUniversalTime().Ticks -eq ([datetime]$record.process_started_at).ToUniversalTime().Ticks) { return $process }
    } catch {
        return $null
    }
    return $null
}

function Wait-TcpPort([string]$BindHost, [int]$Port, [int]$TimeoutSeconds = 20) {
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    do {
        $client = [System.Net.Sockets.TcpClient]::new()
        try {
            $task = $client.ConnectAsync($BindHost, $Port)
            if ($task.Wait(500) -and $client.Connected) { return $true }
        } finally {
            $client.Dispose()
        }
        Start-Sleep -Milliseconds 250
    } while ([DateTime]::UtcNow -lt $deadline)
    return $false
}

function Invoke-McpJson([string]$Url, [hashtable]$Message) {
    $json = $Message | ConvertTo-Json -Depth 20 -Compress
    $headers = @{ Accept = 'application/json, text/event-stream' }
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Method Post -Uri $Url -ContentType 'application/json' -Headers $headers -Body $json -TimeoutSec 60
    } catch {
        throw "MCP POST failed at ${Url}: $($_.Exception.Message)"
    }
    if ([string]::IsNullOrWhiteSpace($response.Content)) { return $null }
    try { return ($response.Content | ConvertFrom-Json) } catch { throw "MCP response was not JSON: $($response.Content.Substring(0, [Math]::Min(400, $response.Content.Length)))" }
}
