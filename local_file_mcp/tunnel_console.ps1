# Windows PowerShell 5.1, STA. Account operations run off the WPF dispatcher.
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationFramework
$window = [Windows.Markup.XamlReader]::Parse([IO.File]::ReadAllText((Join-Path $PSScriptRoot 'tunnel_console.xaml')))
$ui = @{}
foreach ($name in 'Home','HostLabel','Summary','Add','Accounts','Notice','LastUpdate','Refresh','Form','AccountName','TunnelId','ApiKey','FormError','Cancel','Save') {
    $ui[$name] = $window.FindName($name)
}
$ui.HostLabel.Text = "本机  /  $env:COMPUTERNAME"
$script:nextRead = [datetime]::MinValue
$script:revision = 0
$script:signature = ''
$script:readJob = $null
$script:writeJob = $null

$worker = {
    param($Root, $Operation, $Request)
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'
    . (Join-Path $Root 'mcp_service_process.ps1')
    . (Join-Path $Root 'tunnel_accounts.ps1')
    Assert-LocalMcpProfileOwnership $Root
    switch ($Operation) {
        'list' { Get-TunnelAccountRows }
        'add'  { Add-ParallelAccount $Request.Name $Request.Tunnel $Request.Secret }
        'set'  { Set-TunnelAccountEnabled $Request.Ref $Request.Tunnel $Request.Enabled }
    }
}

function Start-ConsoleJob($Operation, $Request) {
    $shell = [PowerShell]::Create()
    try {
        $null = $shell.AddScript($worker.ToString()).AddArgument($PSScriptRoot).AddArgument($Operation).AddArgument($Request)
        [pscustomobject]@{ Shell=$shell; Handle=$shell.BeginInvoke(); Operation=$Operation; Revision=$script:revision; Request=$Request }
    } catch { $shell.Dispose(); throw }
}

function Show-Notice([string]$Message) {
    $ui.Notice.Text = $Message
    $ui.Notice.Visibility = if ($Message) { 'Visible' } else { 'Collapsed' }
}

function Update-AccountCards($Rows) {
    $online = @($Rows | Where-Object State -eq '在线').Count
    $ui.Summary.Text = "$online 个在线  /  共 $($Rows.Count) 个账号"
    $ui.LastUpdate.Text = "更新于 $(Get-Date -Format 'HH:mm:ss')    ·    每 5 秒刷新"
    # Preserve keyboard focus when a poll returns an identical list.
    $signature = ConvertTo-Json -InputObject $Rows -Depth 3 -Compress
    if ($signature -ceq $script:signature) { return }
    $cards = foreach ($r in $Rows) {
        $isMain = $r.Ref -eq 'primary'
        $fg, $bg = switch ($r.State) {
            '在线'   { '#196648', '#DFF3E9' }
            '已暂停' { '#62677C', '#EBEDF3' }
            default  { '#86530B', '#FFF0D2' }
        }
        $action = if ($r.Enabled) { '暂停' } else { '恢复' }
        [pscustomobject]@{
            Ref=$r.Ref; Tunnel=$r.Tunnel; Name=$r.Name; Enabled=$r.Enabled; State=$r.State
            Caption="Tunnel  ····  $($r.Tunnel.Substring($r.Tunnel.Length-4))"
            ActionLabel=$action; ActionName="$action $($r.Name)"; StatusBg=$bg; StatusFg=$fg
            Glyph=if ($isMain) { [char]0xE770 } else { [char]0xE716 }
            IconBg=if ($isMain) { '#ECE8FE' } else { '#E4EFF9' }
            IconFg=if ($isMain) { '#5945B5' } else { '#35648B' }
        }
    }
    $ui.Accounts.ItemsSource = @($cards | Where-Object { $_ })
    $script:signature = $signature
}

function Close-AddForm {
    $ui.ApiKey.Clear()
    $ui.Form.Visibility = 'Collapsed'
    $ui.Home.IsEnabled = $true
    $null = $ui.Add.Focus()
}

function Start-Change($Operation, $Request) {
    if ($script:writeJob) { return }
    $script:revision++
    $script:writeJob = Start-ConsoleJob $Operation $Request
    $ui.Accounts.IsEnabled = $false
    $ui.Add.IsEnabled = $false
    $ui.Form.IsEnabled = $false
    Show-Notice ''
    $ui.LastUpdate.Text = '正在更新账号…'
}

function Update-Console {
    if ($script:readJob -and $script:readJob.Handle.IsCompleted) {
        $job = $script:readJob
        $script:readJob = $null
        try {
            $rows = @($job.Shell.EndInvoke($job.Handle))
            if ($job.Revision -eq $script:revision -and !$script:writeJob) {
                Update-AccountCards $rows
                if ($job.Shell.Streams.Warning.Count) { Show-Notice ($job.Shell.Streams.Warning -join '  ') }
            }
        } catch {
            Show-Notice "读取状态失败：$($_.Exception.GetBaseException().Message)"
            $ui.Summary.Text = '状态读取失败'
        } finally { $job.Shell.Dispose() }
    }
    if ($script:writeJob -and $script:writeJob.Handle.IsCompleted) {
        $job = $script:writeJob
        $script:writeJob = $null
        $ui.Accounts.IsEnabled = $true
        $ui.Add.IsEnabled = $true
        $ui.Form.IsEnabled = $true
        try {
            $null = $job.Shell.EndInvoke($job.Handle)
            if ($job.Operation -eq 'add') { Close-AddForm }
            if ($job.Shell.Streams.Warning.Count) { Show-Notice ($job.Shell.Streams.Warning -join '  ') }
        } catch {
            $message = $_.Exception.GetBaseException().Message
            if ($job.Operation -eq 'add') { $ui.FormError.Text = $message } else { Show-Notice $message }
        } finally {
            if ($job.Request.Secret) { $job.Request.Secret.Dispose() }
            $job.Shell.Dispose()
            $script:nextRead = [datetime]::MinValue
        }
    }
    if (!$script:readJob -and !$script:writeJob -and [datetime]::UtcNow -ge $script:nextRead) {
        $script:readJob = Start-ConsoleJob 'list' $null
        $script:nextRead = [datetime]::UtcNow.AddSeconds(5)
    }
}

$ui.Add.Add_Click({
    $ui.AccountName.Clear()
    $ui.TunnelId.Clear()
    $ui.ApiKey.Clear()
    $ui.FormError.Text = ''
    $ui.Home.IsEnabled = $false
    $ui.Form.Visibility = 'Visible'
    $null = $ui.AccountName.Focus()
})
$ui.Cancel.Add_Click({ Close-AddForm })
$window.Add_PreviewKeyDown({ param($sender,$evt)
    if ($evt.Key -eq 'Escape' -and $ui.Form.IsVisible -and !$script:writeJob) { Close-AddForm; $evt.Handled=$true }
})
$ui.Save.Add_Click({
    $ui.FormError.Text = ''
    $name = $ui.AccountName.Text.Trim()
    if (!$name) { $ui.FormError.Text = '请输入账号名称。'; $null=$ui.AccountName.Focus(); return }
    if ($ui.TunnelId.Text.Trim() -cnotmatch '^tunnel_[a-fA-F0-9]{16,64}$') {
        $ui.FormError.Text = '请输入完整的 Tunnel ID。'; $null=$ui.TunnelId.Focus(); return
    }
    $secret = $ui.ApiKey.SecurePassword
    if (!$secret.Length) { $secret.Dispose(); $ui.FormError.Text = '请输入 Runtime API key。'; $null=$ui.ApiKey.Focus(); return }
    Start-Change 'add' @{Name=$name; Tunnel=$ui.TunnelId.Text.Trim(); Secret=$secret}
})
$ui.Accounts.AddHandler([Windows.Controls.Button]::ClickEvent, [Windows.RoutedEventHandler]{
    param($sender, $evt)
    if ($evt.OriginalSource -is [Windows.Controls.Button] -and $evt.OriginalSource.Tag -eq 'account-action') {
        $row = $evt.OriginalSource.DataContext
        Start-Change 'set' @{Ref=$row.Ref; Tunnel=$row.Tunnel; Enabled=(!$row.Enabled)}
    }
})
$ui.Refresh.Add_Click({ $script:nextRead = [datetime]::MinValue; Update-Console })
$timer = [Windows.Threading.DispatcherTimer]::new()
$timer.Interval = [timespan]::FromMilliseconds(200)
$timer.Add_Tick({ Update-Console })
$window.Add_ContentRendered({ $timer.Start(); Update-Console })
$window.Add_Closing({ param($sender,$evt)
    if ($script:writeJob) { $evt.Cancel = $true }
})
try { $null = $window.ShowDialog() }
finally {
    $timer.Stop()
    $ui.ApiKey.Clear()
    if ($script:readJob) { $script:readJob.Shell.Stop(); $script:readJob.Shell.Dispose() }
}
