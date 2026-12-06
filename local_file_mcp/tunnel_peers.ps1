# Each additional account has one on-demand Task Scheduler task and one native
# client. The existing watchdog reconciles the tasks after logon and failure.
$PeerPrefix = 'LocalFileMCP-Peer-'

function Get-PeerHealthFile([string]$Ref) {
    if ($Ref -cnotmatch '^[0-9a-f]{32}$') { throw '账号引用无效。' }
    Join-Path $AccountDir "health-$Ref.url"
}

function Get-PeerState($Account) {
    $file = Get-PeerHealthFile $Account.ref
    if (![IO.File]::Exists($file)) { return '等待连接' }
    try { $url = [IO.File]::ReadAllText($file).Trim().TrimEnd('/') }
    catch { return '等待连接' }
    Get-AccountConnectionState $Account.tunnel $url
}

function Get-AccountPollSnapshot([string]$Url) {
    try {
        $metrics = (Invoke-WebRequest "$($Url.TrimEnd('/'))/metrics" -UseBasicParsing -MaximumRedirection 0 -TimeoutSec 2).Content
        $match = [regex]::Match([string]$metrics, '(?m)^commands_poll_last_successful_timestamp_seconds(?:\{[^}]*\})?\s+([0-9.eE+\-]+)\s*$')
        if (!$match.Success) { return @{ available = $false; fresh = $false; reason = 'poll_metric_missing' } }
        $stamp = [double]::Parse($match.Groups[1].Value, [Globalization.CultureInfo]::InvariantCulture)
        $age = [Math]::Max(0, [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - $stamp)
        return @{ available = $true; fresh = ($age -le 120); age_seconds = [Math]::Round($age, 1); threshold_seconds = 120 }
    } catch { return @{ available = $false; fresh = $false; reason = 'metrics_unavailable' } }
}

function Get-AccountConnectionState([string]$ExpectedId, [string]$Url) {
    try {
        if ($url -notmatch '^http://127\.0\.0\.1:[0-9]{1,5}$') { return '状态地址无效' }
        $null = Invoke-WebRequest "$url/readyz" -UseBasicParsing -MaximumRedirection 0 -TimeoutSec 2
        $st = Invoke-RestMethod "$url/api/status" -MaximumRedirection 0 -TimeoutSec 2
        if ($st.control_plane_tunnel_id -cne $ExpectedId) { return '身份不匹配' }
        $poll = Get-AccountPollSnapshot $Url
        if ($poll.available -and !$poll.fresh) { return '轮询停滞' }
        if (!$poll.available) { return '轮询未知' }
        if (@($st.channels | Where-Object { $_.name -eq 'main' -and $_.probe_status -eq 'ok' }).Count) { return '在线' }
        return '通道未就绪'
    } catch { return '未就绪' }
}

function Repair-StalePeers {
    $restarted = 0
    foreach ($row in @(Get-TunnelAccountRows | Where-Object { $_.Ref -ne 'primary' -and $_.Enabled -and $_.State -eq '轮询停滞' })) {
        $task = @(Get-OwnedPeerTasks | Where-Object TaskName -eq "$PeerPrefix$($row.Ref)") | Select-Object -First 1
        if ($task) { Stop-PeerTask $task; $restarted++ }
    }
    if ($restarted) { Sync-TunnelPeers }
    return $restarted
}

function Get-DesiredPeers($Accounts, [string]$PrimaryId) {
    $enabled = @($Accounts | Where-Object { $_ -and (Test-TunnelAccountEnabled $_) -and $_.tunnel -ne $PrimaryId })
    foreach ($group in @($enabled | Group-Object tunnel)) {
        if ($group.Count -eq 1) { $group.Group[0] }
        else { Write-Warning "多条已启用记录使用同一 Tunnel ID，请在菜单中停用重复项：$($group.Group.name -join '、')" }
    }
}

function Get-OwnedPeerTasks {
    Get-ScheduledTask -TaskName "$PeerPrefix*" -ErrorAction SilentlyContinue | Where-Object {
        $_.TaskName -cmatch "^$PeerPrefix[0-9a-f]{32}$" -and $_.TaskPath -eq '\' -and
        $_.Actions.WorkingDirectory -eq $PSScriptRoot
    }
}

function Stop-PeerClient([string]$Ref) {
    $file = Get-PeerHealthFile $Ref
    # Also reap a native client orphaned by an interrupted task shutdown.
    $arg = '(?i)(?:^|\s)--health\.url-file\s+(?:"' + [regex]::Escape($file) + '"|' + [regex]::Escape($file) + ')(?=\s|$)'
    Get-CimInstance Win32_Process -Filter "Name='tunnel-client.exe'" | Where-Object {
        $_.CommandLine -and $_.CommandLine -match $arg
    } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    if ([IO.File]::Exists($file)) { [IO.File]::Delete($file) }
}

function Stop-PeerTask($Task) {
    if ($Task.Settings.Enabled) { Disable-ScheduledTask -InputObject $Task | Out-Null }
    if ($Task.State -in 'Running','Queued') { Stop-ScheduledTask -InputObject $Task }
    Stop-PeerClient $Task.TaskName.Substring($PeerPrefix.Length)
}

function Sync-TunnelPeers([switch]$StopAll, [switch]$Uninstall) {
    $tasks = @{}
    foreach ($t in @(Get-OwnedPeerTasks)) { $tasks[$t.TaskName.Substring($PeerPrefix.Length)] = $t }
    $desired = @{}
    if (!$StopAll -and !$Uninstall -and (Test-Path -LiteralPath $AccountDir)) {
        $primary = Get-ScheduledTask -TaskName 'LocalFileMCP-Tunnel' -ErrorAction SilentlyContinue
        if ($primary -and $primary.Settings.Enabled -and $primary.Actions.WorkingDirectory -eq $PSScriptRoot) {
            $line = Get-AccountLine ([IO.File]::ReadAllText($AccountYaml))
            foreach ($record in @(Get-DesiredPeers @(Get-TunnelAccounts) $line.Groups['id'].Value)) {
                $desired[$record.ref] = $record
            }
        }
    }
    foreach ($ref in $tasks.Keys) {
        if (!$desired.ContainsKey($ref)) {
            $task = $tasks[$ref]
            if ($task.Settings.Enabled -or $task.State -eq 'Running' -or $StopAll -or $Uninstall) { Stop-PeerTask $task }
            if ($Uninstall) { Unregister-ScheduledTask -InputObject $task -Confirm:$false }
        }
    }
    foreach ($ref in $desired.Keys) {
        try {
            $task = $tasks[$ref]
            $name = "$PeerPrefix$ref"
            if (!$task) {
                $runner = Join-Path $PSScriptRoot 'mcp_silent_launch.py'
                $script = Join-Path $PSScriptRoot 'tunnel_service.ps1'
                $action = New-ScheduledTaskAction -Execute (Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe') `
                    -Argument "`"$runner`" `"$script`" -Action run-peer -AccountRef $ref" -WorkingDirectory $PSScriptRoot
                $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
                    -ExecutionTimeLimit ([timespan]::Zero) -MultipleInstances IgnoreNew
                $principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) `
                    -LogonType Interactive -RunLevel Limited
                $task = Register-ScheduledTask -TaskName $name -Action $action -Principal $principal -Settings $settings
            } elseif (!$task.Settings.Enabled) { Enable-ScheduledTask -InputObject $task | Out-Null }
            if ($task.State -notin 'Running','Queued') { Start-ScheduledTask -InputObject $task }
        } catch { Write-Warning "账号 $($desired[$ref].name) 启动失败：$($_.Exception.Message)" }
    }
}

function Start-TunnelPeer([string]$Ref) {
    $record = Get-TunnelAccount $Ref
    $primary = Get-AccountLine ([IO.File]::ReadAllText($AccountYaml))
    $allowed = @(Get-DesiredPeers @(Get-TunnelAccounts) $primary.Groups['id'].Value)
    if ($Ref -notin $allowed.ref) { return }
    $healthFile = Get-PeerHealthFile $Ref
    $exe = Find-TunnelClient
    Stop-PeerClient $Ref
    # Ambient account routing headers must not select another organization.
    foreach ($var in 'CONTROL_PLANE_ORGANIZATION_ID','CONTROL_PLANE_PROJECT_ID','CONTROL_PLANE_EXTRA_HEADERS','OPENAI_API_KEY','MCP_SERVER_URL','HEALTH_UNIX_SOCKET') {
        Remove-Item "Env:$var" -ErrorAction SilentlyContinue
    }
    # The key belongs only to this task process and its native client.
    $env:CONTROL_PLANE_API_KEY = Unprotect-TunnelKey $record.key
    if (!$env:CONTROL_PLANE_API_KEY) { throw '账号密钥为空。' }
    $previousPreference = $ErrorActionPreference
    try {
        $profile = Join-Path $PSScriptRoot 'config\pinned-mcp-profile.yaml'
        $ErrorActionPreference = 'Continue'
        & $exe run --config $profile --control-plane.tunnel-id $record.tunnel `
            --control-plane.base-url 'https://api.openai.com' --control-plane.api-key 'env:CONTROL_PLANE_API_KEY' `
            --health.listen-addr '127.0.0.1:0' --health.url-file $healthFile *> $null
        $ErrorActionPreference = $previousPreference
        if ($LASTEXITCODE -ne 0) { throw "隧道客户端退出，代码 $LASTEXITCODE。" }
    } finally {
        $ErrorActionPreference = $previousPreference
        Remove-Item Env:CONTROL_PLANE_API_KEY -ErrorAction SilentlyContinue
        if ([IO.File]::Exists($healthFile)) { [IO.File]::Delete($healthFile) }
    }
}
