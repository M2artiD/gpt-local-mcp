# Local account selection. A single atomic profile edit selects both the tunnel
# and its DPAPI credential. Older, unmarked profiles use the original key source.
. (Join-Path $PSScriptRoot 'tunnel_peers.ps1')
$AccountDir = Join-Path $PSScriptRoot 'tunnel-accounts'
$AccountYaml = Join-Path $env:APPDATA 'tunnel-client\local-file-mcp.yaml'
$IdLine = [regex]'(?m)^(?<prefix>[ \t]+tunnel_id:[ \t]*)"(?<id>tunnel_[a-fA-F0-9]{16,64})"[ \t]*(?:#[ \t]*local-mcp-account=(?<ref>[a-f0-9]{32}))?[ \t]*(?=\r?$)'

function Invoke-AccountLock([scriptblock]$Operation) {
    $lock = [Threading.Mutex]::new($false, 'Local\LocalFileMCP-AccountSelection')
    $held = $false
    try {
        try { $held = $lock.WaitOne(15000) }
        catch [Threading.AbandonedMutexException] { $held = $true }
        if (-not $held) { throw '账号配置忙，请稍后重试。' }
        & $Operation
    } finally {
        if ($held) { $lock.ReleaseMutex() }
        $lock.Dispose()
    }
}

function Write-AccountFile([string]$Path, [string]$Text) {
    $tmp = "$Path.$([guid]::NewGuid().ToString('N')).tmp"
    try {
        [IO.File]::WriteAllText($tmp, $Text, [Text.UTF8Encoding]::new($false))
        if ([IO.File]::Exists($Path)) { [IO.File]::Replace($tmp, $Path, [NullString]::Value) }
        else { [IO.File]::Move($tmp, $Path) }
    } finally { if ([IO.File]::Exists($tmp)) { [IO.File]::Delete($tmp) } }
}

function Get-AccountLine([string]$Yaml) {
    $lines = $IdLine.Matches($Yaml)
    if ($lines.Count -ne 1) { throw 'profile 需要有且只有一行有效的 tunnel_id。' }
    return $lines[0]
}

function Get-TunnelAccount([string]$Ref) {
    if ($Ref -cnotmatch '^[0-9a-f]{32}$') { throw '账号引用无效。' }
    $record = [IO.File]::ReadAllText((Join-Path $AccountDir "credential-$Ref.json")) | ConvertFrom-Json
    if ($record.ref -cne $Ref -or !$record.name -or !$record.key -or
        $record.tunnel -notmatch '^tunnel_[0-9a-fA-F]{16,64}$') { throw '账号记录损坏。' }
    return $record
}

function Get-TunnelAccounts {
    if (Test-Path -LiteralPath $AccountDir) {
        Get-ChildItem -LiteralPath $AccountDir -Filter 'credential-*.json' -File |
            ForEach-Object {
                try { Get-TunnelAccount ($_.BaseName.Substring('credential-'.Length)) }
                catch { Write-Warning "跳过损坏的账号文件：$($_.Exception.Message)" }
            } | Sort-Object name
    }
}

function Test-TunnelAccountEnabled($Account) {
    # Records created before parallel-account support do not have this property.
    # Treat those legacy records as enabled, including under Set-StrictMode.
    $property = $Account.PSObject.Properties['parallel']
    if ($null -eq $property) { return $true }
    return ($property.Value -ne $false)
}

function New-TunnelAccount([string]$Name, [string]$Tunnel, [string]$EncryptedKey) {
    $Name = $Name.Trim()
    if (!$Name -or $Name.Length -gt 64 -or $Name -match '\p{C}') { throw '请输入 1–64 字的账号名称。' }
    if ($Tunnel -notmatch '^tunnel_[a-fA-F0-9]{16,64}$') { throw 'Tunnel ID 格式不正确。' }
    if (@(Get-TunnelAccounts | Where-Object name -eq $Name).Count) { throw '该名称已被使用。' }
    $record = [pscustomobject]@{ ref = [guid]::NewGuid().ToString('N'); name = $Name; tunnel = $Tunnel; key = $EncryptedKey }
    [IO.Directory]::CreateDirectory($AccountDir) | Out-Null
    Write-AccountFile (Join-Path $AccountDir "credential-$($record.ref).json") ($record | ConvertTo-Json)
    return $record
}

function Get-ProfileAccount($Line) {
    if ($Line.Groups['ref'].Success) {
        $record = Get-TunnelAccount $Line.Groups['ref'].Value
        if ($record.tunnel -cne $Line.Groups['id'].Value) { throw '账号记录与 profile 的 Tunnel ID 不一致。' }
        return $record
    }
}

function Restart-SelectedTunnel([string]$Expected, [int]$Port) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    @(Get-LocalMcpTunnelSupervisorProcess) | Stop-Process -Force -ErrorAction Stop
    @(Get-LocalMcpTunnelProcess) | Stop-Process -Force -ErrorAction Stop
    $stopping = [datetime]::UtcNow.AddSeconds(10)
    while ((Get-ScheduledTask -TaskName $TaskName).State -eq 'Running') {
        if ([datetime]::UtcNow -ge $stopping) { throw '旧隧道任务未停止。' }
        Start-Sleep -Milliseconds 200
    }
    Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop
    $deadline = [datetime]::UtcNow.AddSeconds(90)
    do {
        Start-Sleep -Seconds 2
        if (Test-TunnelOperational -Port $Port) {
            try { $status = Invoke-RestMethod "http://127.0.0.1:$Port/api/status" -TimeoutSec 3 }
            catch { continue }
            if ($status.control_plane_tunnel_id -ceq $Expected) { return }
        }
    } while ([datetime]::UtcNow -lt $deadline)
    throw '90 秒内未确认目标隧道及 main 通道就绪。'
}

function Select-TunnelAccount([string]$Ref) {
    $account = Get-TunnelAccount $Ref
    (ConvertTo-SecureString $account.key).Dispose()
    $original = [IO.File]::ReadAllText($AccountYaml)
    $line = Get-AccountLine $original
    $oldId = $line.Groups['id'].Value
    $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($task -and $task.Actions.WorkingDirectory -ne $Proj) { throw '隧道计划任务属于另一个安装目录。' }
    $online = $task -and $task.Settings.Enabled
    if (!$online -and (@(Get-LocalMcpTunnelProcess).Count -or @(Get-LocalMcpTunnelSupervisorProcess).Count)) {
        throw '检测到手动运行的隧道，请先停止它再选择账号。'
    }
    $portMatch = [regex]::Match($original, 'listen_addr:\s*"127\.0\.0\.1:(\d+)"')
    $port = if ($portMatch.Success) { [int]$portMatch.Groups[1].Value } else { 18080 }
    $selected = $line.Groups['prefix'].Value + '"' + $account.tunnel + '" # local-mcp-account=' + $Ref
    $updated = $IdLine.Replace($original, $selected, 1)
    if ($updated -ceq $original -and !$online) { Write-Host "已选用 $($account.name)，下次启动生效。"; return }
    if (!$line.Groups['ref'].Success -and ((Test-Path -LiteralPath $KeyFile) -or $env:CONTROL_PLANE_API_KEY)) {
        # Keep the original identity selectable on the first switch.
        $legacyName = "原账号-$($oldId.Substring($oldId.Length - 8))"
        $legacyKey = Get-KeyPlain
        $known = @(Get-TunnelAccounts | Where-Object { $_.tunnel -ceq $oldId })
        $saved = $false
        foreach ($entry in $known) {
            if ((Unprotect-TunnelKey $entry.key) -ceq $legacyKey) { $saved = $true; break }
        }
        if (!$saved) {
            if (@(Get-TunnelAccounts | Where-Object name -eq $legacyName).Count) { $legacyName = '原账号-' + [guid]::NewGuid().ToString('N') }
            $secured = ConvertTo-SecureString $legacyKey -AsPlainText -Force
            try { $null = New-TunnelAccount $legacyName $oldId (ConvertFrom-SecureString $secured) }
            finally { $secured.Dispose() }
        }
    }
    # Free the target ID before promoting a parallel tunnel to primary.
    foreach ($peer in @(Get-OwnedPeerTasks)) {
        $peerRef = $peer.TaskName.Substring($PeerPrefix.Length)
        $entry = Get-TunnelAccounts | Where-Object ref -eq $peerRef
        if ($entry -and $entry.tunnel -eq $account.tunnel) { Stop-PeerTask $peer }
    }
    Write-AccountFile $AccountYaml $updated
    if (!$online) { Write-Host "已选用 $($account.name)，下次启动生效。"; return }
    try { Restart-SelectedTunnel $account.tunnel $port }
    catch {
        $reason = $_.Exception.Message
        Write-AccountFile $AccountYaml $original
        try { Restart-SelectedTunnel $oldId $port }
        catch { throw "切换失败（$reason）。已还原配置，旧连接未确认恢复：$($_.Exception.Message)" }
        throw "切换失败（$reason）。已恢复旧连接。"
    }
    Write-Host "已连接 $($account.name)，Tunnel ID 和 main 通道已核验。"
}

function Test-PrimaryPaused([string]$Tunnel) {
    $marker = Join-Path $AccountDir 'primary.paused'
    if (![IO.File]::Exists($marker)) { return $false }
    if (!$Tunnel) { $Tunnel = (Get-AccountLine ([IO.File]::ReadAllText($AccountYaml))).Groups['id'].Value }
    return ([IO.File]::ReadAllText($marker) -ceq $Tunnel)
}

function Add-ParallelAccount([string]$Name, [string]$Tunnel, [Security.SecureString]$Secret) {
    $Tunnel = $Tunnel.Trim()
    if ($Tunnel -cnotmatch '^tunnel_[a-fA-F0-9]{16,64}$') { throw '请输入完整的 Tunnel ID。' }
    $value = ([Net.NetworkCredential]::new('', $Secret)).Password.Trim()
    if ($value -cnotmatch '^sk-[a-zA-Z0-9_-]{16,}$') { throw '密钥格式不正确，请粘贴完整的 Runtime API key。' }
    $clean = ConvertTo-SecureString $value -AsPlainText -Force
    $value = $null
    try { $cipher = ConvertFrom-SecureString $clean } finally { $clean.Dispose() }
    Invoke-AccountLock {
        $primary = Get-AccountLine ([IO.File]::ReadAllText($AccountYaml))
        if ($Tunnel -eq $primary.Groups['id'].Value -or @(Get-TunnelAccounts | Where-Object tunnel -eq $Tunnel).Count) { throw '该 Tunnel ID 已配置。' }
        $null = New-TunnelAccount $Name $Tunnel $cipher
        Sync-TunnelPeers
    }
}

function Set-TunnelAccountEnabled([string]$Ref, [string]$Tunnel, [bool]$Enabled) {
    Invoke-AccountLock {
        $id = (Get-AccountLine ([IO.File]::ReadAllText($AccountYaml))).Groups['id'].Value
        if ($Ref -eq 'primary') {
            if ($id -cne $Tunnel) { throw '主隧道已更换，请刷新。' }
            $task = Get-ScheduledTask -TaskName 'LocalFileMCP-Tunnel' -ErrorAction Stop
            if ($task.Actions.WorkingDirectory -ne $PSScriptRoot) { throw '主隧道任务属于另一个安装目录。' }
            $marker = Join-Path $AccountDir 'primary.paused'
            if ($Enabled) {
                if (Test-PrimaryPaused $id) { [IO.File]::Delete($marker) }
                if ($task.Settings.Enabled -and $task.State -notin 'Running','Queued') { Start-ScheduledTask -InputObject $task }
            } else {
                [IO.Directory]::CreateDirectory($AccountDir) | Out-Null
                Write-AccountFile $marker $id
                try {
                    if ($task.State -in 'Running','Queued') { Stop-ScheduledTask -InputObject $task }
                    @(Get-LocalMcpTunnelSupervisorProcess) | Stop-Process -Force -ErrorAction SilentlyContinue
                    @(Get-LocalMcpTunnelProcess) | Stop-Process -Force -ErrorAction SilentlyContinue
                } catch { [IO.File]::Delete($marker); throw }
            }
            return
        }
        $record = Get-TunnelAccount $Ref
        if ($record.tunnel -cne $Tunnel -or $record.tunnel -eq $id) { throw '账号配置已更改，请刷新。' }
        $record | Add-Member -NotePropertyName parallel -NotePropertyValue $Enabled -Force
        Write-AccountFile (Join-Path $AccountDir "credential-$Ref.json") ($record | ConvertTo-Json)
        Sync-TunnelPeers
    }
}

function Get-TunnelAccountRows {
    param($Accounts = @(Get-TunnelAccounts))
    $id = ''
    if (Test-Path -LiteralPath $AccountYaml) {
        $body = [IO.File]::ReadAllText($AccountYaml)
        $line = Get-AccountLine $body
        $id = $line.Groups['id'].Value
        $active = $Accounts | Where-Object ref -eq $line.Groups['ref'].Value
        $name = if ($active) { $active.name } else { '主账号' }
        $listen = [regex]::Match($body, 'listen_addr:\s*"(127\.0\.0\.1:\d+)"')
        $addr = if ($listen.Success) { $listen.Groups[1].Value } else { '127.0.0.1:18080' }
        $enabled = !(Test-PrimaryPaused $id)
        $state = Get-AccountConnectionState $id "http://$addr"
        if (!$enabled -and $state -ne '在线') { $state = '已暂停' }
        [pscustomobject]@{Ref='primary'; Name=$name; Tunnel=$id; Enabled=$enabled; State=$state}
    }
    foreach ($account in $Accounts) {
        if ($account.tunnel -eq $id) { continue }
        $enabled = Test-TunnelAccountEnabled $account
        $state = if (!$enabled) { '已暂停' }
                 elseif (@($Accounts | Where-Object { $_.tunnel -eq $account.tunnel -and (Test-TunnelAccountEnabled $_) }).Count -gt 1) { 'Tunnel ID 重复' }
                 else { Get-PeerState $account }
        [pscustomobject]@{Ref=$account.ref; Name=$account.name; Tunnel=$account.tunnel; Enabled=$enabled; State=$state}
    }
}

function Show-ParallelAccounts {
    Write-Host 'ChatGPT 多账号隧道'
    $i = 0
    foreach ($row in @(Get-TunnelAccountRows)) { $i++; Write-Host "$i. $($row.Name) [$($row.State)]" }
}

function Show-TunnelAccountMenu {
    while ($true) {
        $rows = @(Get-TunnelAccountRows)
        Write-Host 'ChatGPT 多账号隧道'
        for ($i=0; $i -lt $rows.Count; $i++) { Write-Host "$($i+1). $($rows[$i].Name) [$($rows[$i].State)]" }
        $choice = (Read-Host 'A 添加并连接，R 刷新，输入编号暂停或恢复该账号，Q 退出').Trim()
        if ($choice -eq 'q' -or !$choice) { return }
        if ($choice -eq 'r') { continue }
        try {
            if ($choice -eq 'a') {
                $aliasName = Read-Host '账号名称'
                $newId = (Read-Host 'Tunnel ID').Trim()
                $secret = Read-Host 'Runtime API key（粘贴后回车，输入隐藏）' -AsSecureString
                try { Add-ParallelAccount $aliasName $newId $secret } finally { $secret.Dispose() }
            } else {
                $index = 0
                if (![int]::TryParse($choice, [ref]$index) -or $index -lt 1 -or $index -gt $rows.Count) { throw '请输入列表中的编号。' }
                $row = $rows[$index-1]
                Set-TunnelAccountEnabled $row.Ref $row.Tunnel (!$row.Enabled)
            }
        } catch { Write-Host $_.Exception.Message -ForegroundColor Red }
    }
}
