# Run in a fresh Windows PowerShell process. All identities and service
# operations below are fixtures, including the roaming profile.
$ErrorActionPreference = 'Stop'
$source = Split-Path -Parent $PSScriptRoot
$testRoot = Join-Path ([IO.Path]::GetTempPath()) ('mcp-accounts-test-' + [guid]::NewGuid().ToString('N'))
[IO.Directory]::CreateDirectory($testRoot) | Out-Null
$previousAppData = $env:APPDATA
$previousKey = $env:CONTROL_PLANE_API_KEY
function Assert-That([bool]$Ok, [string]$Message) { if (!$Ok) { throw $Message } }
try {
    $env:APPDATA = $testRoot
    $env:CONTROL_PLANE_API_KEY = $null
    foreach ($file in @('tunnel_service.ps1', 'tunnel_accounts.ps1', 'tunnel_peers.ps1', 'mcp_service_process.ps1')) {
        Copy-Item -LiteralPath (Join-Path $source $file) -Destination $testRoot
    }
    function Read-Host { 'q' }
    . (Join-Path $testRoot 'tunnel_service.ps1') -Action accounts
    $script:enabled = $false
    function Get-ScheduledTask {
        [pscustomobject]@{Settings=@{Enabled=$script:enabled};Actions=@{WorkingDirectory=$Proj};State='Ready'}
    }
    function Get-OwnedPeerTasks {}
    function Get-LocalMcpTunnelProcess {}
    function Get-LocalMcpTunnelSupervisorProcess {}
    function Stop-ScheduledTask {}
    function Start-ScheduledTask {}
    function Start-Sleep {}
    function Test-TunnelOperational { $true }
    $first = 'tunnel_' + '1' * 32
    $second = 'tunnel_' + '2' * 32
    $original = "control_plane:`r`n  tunnel_id: `"$first`"`r`nmcp:`r`n  server_urls: []`r`n"
    [IO.Directory]::CreateDirectory((Split-Path $AccountYaml)) | Out-Null
    Write-AccountFile $AccountYaml $original
    function Protect-TestValue([string]$Value) {
        $sec = ConvertTo-SecureString $Value -AsPlainText -Force
        try { ConvertFrom-SecureString $sec } finally { $sec.Dispose() }
    }
    Write-AccountFile $KeyFile (Protect-TestValue 'fixture-first')
    $b = New-TunnelAccount 'Account B' $second (Protect-TestValue 'fixture-second')
    Assert-That ((Get-KeyPlain) -ceq 'fixture-first') 'Legacy key lookup failed'
    $duplicate = $false
    try { $null = New-TunnelAccount 'Account B' $first $b.key } catch { $duplicate = $true }
    Assert-That $duplicate 'Duplicate name accepted'
    Invoke-AccountLock { Select-TunnelAccount $b.ref }
    Assert-That (@(Get-TunnelAccounts).Count -eq 2) 'Legacy identity was not imported'
    $a = Get-TunnelAccounts | Where-Object tunnel -eq $first
    $env:CONTROL_PLANE_API_KEY = 'fixture-unrelated'
    Assert-That ((Get-KeyPlain) -ceq 'fixture-second') 'Environment overrode selected account'
    Assert-That ((Get-Content -LiteralPath (Join-Path $AccountDir "credential-$($b.ref).json") -Raw) -notmatch 'fixture-second') 'Plaintext key on disk'
    $bYaml = [IO.File]::ReadAllText($AccountYaml)
    Invoke-AccountLock { Select-TunnelAccount $a.ref }
    Assert-That ((Get-KeyPlain) -ceq 'fixture-first') 'Switch back returned wrong credential'
    $aYaml = [IO.File]::ReadAllText($AccountYaml)
    $script:enabled = $true
    $script:probes = 0
    function Invoke-RestMethod {
        $script:probes++
        if ($script:probes -eq 1) { return @{control_plane_tunnel_id=$first} }
        return @{control_plane_tunnel_id=$second}
    }
    Invoke-AccountLock { Select-TunnelAccount $b.ref }
    Assert-That ($script:probes -eq 2) 'Accepted healthy channel for wrong identity'
    Assert-That ([IO.File]::ReadAllText($AccountYaml) -ceq $bYaml) 'Unexpected profile change'
    # Exercise the watchdog repair in the fixture directory without running
    # its scheduled-task, registry or process maintenance.
    $tree = [Management.Automation.Language.Parser]::ParseFile(
        (Join-Path $source 'tunnel_watch.ps1'), [ref]$null, [ref]$null)
    $pin = $tree.Find({param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Get-PinnedState'}, $true)
    $watchFixture = Join-Path $testRoot 'pin-test.ps1'
    [IO.File]::WriteAllText($watchFixture, ($pin.Extent.Text + [Environment]::NewLine + 'Get-PinnedState'), [Text.Encoding]::UTF8)
    [IO.Directory]::CreateDirectory((Join-Path $testRoot 'config')) | Out-Null
    Write-AccountFile (Join-Path $testRoot 'config\pinned-mcp-profile.yaml') ($original.Replace('server_urls: []','server_urls: [expected]'))
    $result = & $watchFixture
    Assert-That ($result -like 'restored:*' -and (Get-KeyPlain) -ceq 'fixture-second') 'Watchdog lost the selected identity'
    Assert-That ([IO.File]::ReadAllText($AccountYaml).Contains('server_urls: [expected]')) 'Watchdog did not restore MCP block'
    Write-AccountFile $AccountYaml $bYaml
    function Restart-SelectedTunnel([string]$Expected, [int]$Port) {
        if ($Expected -ceq $first) { throw 'synthetic connection failure' }
        Assert-That ($Expected -ceq $second -and (Get-KeyPlain) -ceq 'fixture-second') 'Wrong rollback target'
        $script:recovered = $true
    }
    $failed = $false
    try { Invoke-AccountLock { Select-TunnelAccount $a.ref } } catch { $failed = $true }
    Assert-That ($failed -and $script:recovered -and [IO.File]::ReadAllText($AccountYaml) -ceq $bYaml) 'Rollback failed'
    Write-AccountFile $AccountYaml ($aYaml.Replace($first, $second))
    $rejected = $false
    try { $null = Get-KeyPlain } catch { $rejected = $true }
    Assert-That $rejected 'Mismatched identity accepted'
    Write-Host 'PASS: legacy import, duplicate alias, offline selection, DPAPI, identity probe, watchdog repair, rollback, mismatched binding'
} finally {
    $env:APPDATA = $previousAppData
    $env:CONTROL_PLANE_API_KEY = $previousKey
    $tempParent = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\')
    $target = [IO.Path]::GetFullPath($testRoot)
    if ((Split-Path $target) -eq $tempParent -and (Split-Path $target -Leaf) -match '^mcp-accounts-test-[a-f0-9]{32}$') {
        Remove-Item -LiteralPath $target -Recurse -Force
    }
}
