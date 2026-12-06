# tunnel_service.ps1 —— Local File MCP 隧道长期化（自启 / 自愈 / 状态 / 工具指纹）
#
# 用法（在本脚本所在目录下；脚本用 $PSScriptRoot 自动定位项目，随处可跑）：
#   powershell -ExecutionPolicy Bypass -File .\tunnel_service.ps1 -Action save-key    # 保存 Runtime key（DPAPI 加密，仅本账号可解）
#   powershell -ExecutionPolicy Bypass -File .\tunnel_service.ps1 -Action install     # 注册双任务：Tunnel（登录自启长跑）+ Watch（每3分钟探活拉起）
#   powershell -ExecutionPolicy Bypass -File .\tunnel_service.ps1 -Action status      # 查看任务/守护进程健康 + 工具面指纹
#   powershell -ExecutionPolicy Bypass -File .\tunnel_service.ps1 -Action uninstall   # 注销任务（可选删 key）
#   powershell -ExecutionPolicy Bypass -File .\tunnel_service.ps1 -Action run         # 前台运行（供任务调用或手动调试）
#   powershell -ExecutionPolicy Bypass -File .\tunnel_service.ps1 -Action switch -TunnelId tunnel_xxx
#        # 换号：备份现有身份 → 用剪贴板里的新 key 覆盖 DPAPI → 改写 tunnel_id → 停旧起新
#        # 需先把新号的 Runtime API key（Tunnels Read+Use 的受限 key）复制到剪贴板
#
# key 存储：DPAPI（ConvertFrom-SecureString），文件 tunnel-key.dpapi 仅当前 Windows 账号可解密。
#           不要把它复制到别的机器或别的账号下——解不开。

param(
    [ValidateSet('up', 'stop', 'status', 'watch', 'logs', 'save-key', 'switch', 'install',
                 'uninstall', 'run', 'accounts', 'run-peer')]
    [string]$Action = 'status',
    [switch]$RemoveKey,
    [string]$AccountRef = '',
    # 换号用：-Action switch -TunnelId tunnel_xxx（key 从剪贴板取）
    [string]$TunnelId = '',
    # 非交互模式：跳过所有 Read-Host 确认（供自动化调用）
    [switch]$Yes
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'mcp_service_process.ps1')
$ProgressPreference = 'SilentlyContinue'   # 避免 Invoke-WebRequest 的进度条把状态输出搅乱
$Proj = $PSScriptRoot
if (-not $Proj) { $Proj = Split-Path -Parent $MyInvocation.MyCommand.Path }
. (Join-Path $Proj 'tunnel_accounts.ps1')
$KeyFile = Join-Path $Proj 'tunnel-key.dpapi'
$LogFile = Join-Path $Proj 'tunnel.log'
$DaemonOut = Join-Path $Proj 'tunnel-daemon.log'
$DaemonErr = Join-Path $Proj 'tunnel-daemon.err.log'
$McpHttpLog = Join-Path $Proj 'mcp-http.log'
$McpHttpRuntimeLog = Join-Path $Proj 'mcp-http-runtime.log'
$McpHttpPort = 18181
$AgentDockOuterPort = 18765
$BackendTaskName = 'LocalFileMCP-Backend'
$BackendScript = Join-Path $Proj 'backend_service.ps1'
$TaskName = 'LocalFileMCP-Tunnel'
$WatchTaskName = 'LocalFileMCP-Watch'
$WatchScript = Join-Path $Proj 'tunnel_watch.ps1'
$WatchLog = Join-Path $Proj 'tunnel_watch.log'
$Self = $MyInvocation.MyCommand.Path
if (-not $Self) { $Self = Join-Path $Proj 'tunnel_service.ps1' }

function Wait-ControlPlane {
    # 开机自启时网络/代理常常尚未就绪，先探通再启动，避免开局 1 分钟不可用。
    param([int]$TimeoutSeconds = 180, [int]$IntervalSeconds = 5)
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    $attempt = 0
    while ((Get-Date) -lt $deadline) {
        $attempt++
        $reachable = $false
        try {
            $tcp = New-Object System.Net.Sockets.TcpClient
            $async = $tcp.BeginConnect('api.openai.com', 443, $null, $null)
            if ($async.AsyncWaitHandle.WaitOne(4000, $false) -and $tcp.Connected) { $reachable = $true }
            $tcp.Close()
        } catch { $reachable = $false }
        if ($reachable) {
            "[{0}] control-plane reachable (attempt {1})" -f (Get-Date -Format s), $attempt |
                Out-File -Append -Encoding UTF8 $LogFile
            return $true
        }
        Start-Sleep -Seconds $IntervalSeconds
    }
    "[{0}] control-plane NOT reachable within {1}s; starting tunnel anyway" -f (Get-Date -Format s), $TimeoutSeconds |
        Out-File -Append -Encoding UTF8 $LogFile
    return $false
}

function Rotate-Log {
    # @failureMode fail-soft: log maintenance must not stop tunnel startup.
    param([int]$MaxBytes = 5MB)
    # The independent backend keeps its HTTP logs open; only rotate tunnel-owned logs.
    foreach ($f in @($LogFile, $DaemonOut, $DaemonErr)) {
        try {
            if (-not (Test-Path -LiteralPath $f)) { continue }
            if ((Get-Item -LiteralPath $f).Length -gt $MaxBytes) {
                [System.IO.File]::Copy($f, "$f.1", $true)
                [System.IO.File]::WriteAllText($f, "")
            }
        } catch [System.IO.IOException] {
            Write-Warning "Log rotation deferred for ${f}: $($_.Exception.Message)"
        }
    }
}

function Test-LocalMcpHttp {
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$McpHttpPort/healthz" -UseBasicParsing -TimeoutSec 3
        if ($r.StatusCode -ne 200) { return $false }
        $j = $r.Content | ConvertFrom-Json
        return ($j.status -eq 'live' -and $j.transport -eq 'streamable-http')
    } catch { return $false }
}

function Test-AgentDockOuter {
    $client = [Net.Sockets.TcpClient]::new()
    try {
        $task = $client.ConnectAsync('127.0.0.1', $AgentDockOuterPort)
        return ($task.Wait(700) -and $client.Connected)
    } catch { return $false }
    finally { $client.Dispose() }
}

function Test-BackendOperational {
    return ((Test-LocalMcpHttp) -and (Test-AgentDockOuter))
}

function Test-TunnelOperational {
    param([int]$Port = 18080)
    if (-not (Test-BackendOperational)) { return $false }
    try {
        $ready = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/readyz" -UseBasicParsing -TimeoutSec 3
        if ($ready.StatusCode -ne 200) { return $false }
        $status = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/status" -TimeoutSec 3
        $main = @($status.channels | Where-Object { $_.name -eq 'main' }) | Select-Object -First 1
        return ($null -ne $main -and $main.probe_status -eq 'ok')
    } catch { return $false }
}

function Unprotect-TunnelKey([string]$Ciphertext) {
    $sec = ConvertTo-SecureString $Ciphertext
    try {
        $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
        try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
        finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
    } finally { $sec.Dispose() }
}

function Get-KeyPlain {
    if (Test-Path -LiteralPath $AccountYaml) {
        $yaml = [IO.File]::ReadAllText($AccountYaml)
        if ($yaml.Contains('# local-mcp-account=')) {
            $account = Get-ProfileAccount (Get-AccountLine $yaml)
            if (!$account) { throw '选定账号的引用无效。' }
            return Unprotect-TunnelKey $account.key
        }
    }
    if ($env:CONTROL_PLANE_API_KEY) { return $env:CONTROL_PLANE_API_KEY }
    if (Test-Path -LiteralPath $KeyFile) {
        return Unprotect-TunnelKey ([IO.File]::ReadAllText($KeyFile)).Trim()
    }
}

function Get-ToolFingerprint {
    $py = Join-Path $Proj '.venv\Scripts\python.exe'
    if (-not (Test-Path $py)) { return $null }
    $code = @'
import ast, hashlib, io, os, sys
tools = []
for p in os.environ["MCP_TOOL_PATHS"].split(os.pathsep):
    tree = ast.parse(open(p, encoding="utf-8").read())
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not any(isinstance(d, ast.Call) and getattr(getattr(d, "func", None), "attr", "") == "tool"
                   for d in node.decorator_list):
            continue
        a = node.args
        args = [x.arg for x in a.args] + [x.arg for x in a.kwonlyargs]
        tools.append(node.name + "(" + ",".join(args) + ")")
tools = sorted(set(tools))
blob = "\n".join(sorted(tools)).encode()
print(f"{len(tools)}|{hashlib.sha256(blob).hexdigest()[:16]}")
print("\n".join(sorted(tools)))
'@
    $env:MCP_TOOL_PATHS = ((Join-Path $Proj 'server_plus.py'), (Join-Path $Proj 'mcp_bg_tools_addon.py')) -join [IO.Path]::PathSeparator
    $out = $code | & $py -
    Remove-Item Env:MCP_TOOL_PATHS -ErrorAction SilentlyContinue
    return $out
}

function Show-Health {
    $port = 18080
    $y = Join-Path $env:APPDATA 'tunnel-client\local-file-mcp.yaml'
    if (Test-Path $y) {
        $m = Select-String -Path $y -Pattern 'listen_addr:\s*"127\.0\.0\.1:(\d+)"'
        if ($m) { $port = [int]$m.Matches[0].Groups[1].Value }
    }
    $proc = Get-LocalMcpTunnelProcess
    if ($proc) { Write-Host "守护进程: 运行中  pid=$($proc.Id -join ',')  启动=$($proc.StartTime -join ',')" }
    else { Write-Host "守护进程: 未运行" -ForegroundColor Yellow }
    $httpProc = @(Get-LocalMcpHttpProcess)
    $httpOk = Test-LocalMcpHttp
    Write-Host "  MCP HTTP: $(if ($httpOk) { 'ready' } else { 'down' }) pid=$($httpProc.Id -join ',') url=http://127.0.0.1:$McpHttpPort/mcp"
    $dockOk = Test-AgentDockOuter
    Write-Host "  AgentDock: $(if ($dockOk) { 'ready' } else { 'down' }) url=http://127.0.0.1:$AgentDockOuterPort/mcp"

    foreach ($ep in @('healthz', 'readyz')) {
        try {
            $r = Invoke-WebRequest -Uri "http://127.0.0.1:$port/$ep" -UseBasicParsing -TimeoutSec 5
            Write-Host "  /$ep -> $($r.StatusCode) $($r.Content.Trim())"
        } catch { Write-Host "  /$ep -> 无响应" -ForegroundColor Yellow }
    }
    try {
        $st = Invoke-WebRequest -Uri "http://127.0.0.1:$port/api/status" -UseBasicParsing -TimeoutSec 5
        $j = $st.Content | ConvertFrom-Json
        Write-Host "  tunnel_id = $($j.control_plane_tunnel_id)"
        foreach ($c in $j.channels) { Write-Host "  channel $($c.name): probe=$($c.probe_status)" }
        if ($j.tunnel_metadata) { Write-Host "  tunnel 名称 = $($j.tunnel_metadata.Name)" }
    } catch { Write-Host "  /api/status -> 无响应" -ForegroundColor Yellow }
}

if ($Action -in @('save-key','up','stop','run','install','uninstall','switch') -or
    ($Action -eq 'accounts' -and (Test-Path -LiteralPath $AccountYaml))) { Assert-LocalMcpProfileOwnership $Proj }
if ($Action -in @('up','stop','run','install','uninstall','switch')) {
    Assert-LocalMcpTaskOwnership $Proj
}

switch ($Action) {

    'accounts' { Show-TunnelAccountMenu }
    'run-peer' { Start-TunnelPeer $AccountRef }

    'save-key' {
        Write-Host '保存 Runtime API key（DPAPI 加密，仅当前 Windows 账号可解）' -ForegroundColor Cyan
        $key = $null
        try { $clip = (Get-Clipboard -Raw -ErrorAction Stop) } catch { $clip = $null }
        if ($clip) { $clip = $clip.Trim() }
        if ($clip -and $clip -match '^sk-[A-Za-z0-9_\-]{16,}$') {
            Write-Host "剪贴板中检测到了符合格式的 key。" -ForegroundColor Yellow
            if ($Yes) { $key = $clip }
            else {
                $ans = (Read-Host '使用剪贴板中的这个 key？[Y/n]').Trim()
                if ($ans -eq '' -or $ans -match '^(?i)y') { $key = $clip }
            }
        }
        if (-not $key -and $Yes) {
            throw '非交互模式(-Yes)：剪贴板里没有可用 key（应以 sk- 开头）。请先复制 Runtime API key。'
        }
        $try = 0
        while (-not $key -and $try -lt 3) {
            $try++
            $sec = Read-Host "输入 Runtime API key（不回显，第 $try/3 次）" -AsSecureString
            $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
            try { $key = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr); if ($key) { $key = $key.Trim() } }
            finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr); $sec.Dispose() }
            if (-not $key) { Write-Host '为空，重试。' -ForegroundColor Yellow }
        }
        if (-not $key) { throw '未获取到 key，已中止。' }
        if ($key -notmatch '^sk-') { Write-Host '警告：不以 sk- 开头。' -ForegroundColor Yellow }
        $sec2 = ConvertTo-SecureString $key -AsPlainText -Force
        $armored = (ConvertFrom-SecureString $sec2).Trim()
        Invoke-AccountLock {
            $active = $null
            if (Test-Path -LiteralPath $AccountYaml) {
                $active = Get-ProfileAccount (Get-AccountLine ([IO.File]::ReadAllText($AccountYaml)))
            }
            if ($active) {
                $active.key = $armored
                Write-AccountFile (Join-Path $AccountDir "credential-$($active.ref).json") ($active | ConvertTo-Json)
                Write-Host "已更新账号：$($active.name)" -ForegroundColor Green
            } else {
                Write-AccountFile $KeyFile $armored
                Write-Host "已保存：$KeyFile" -ForegroundColor Green
            }
        }
    }

    'switch' {
        Write-Host '=== 切换隧道身份（换号）===' -ForegroundColor Cyan
        $newId = ''
        if ($TunnelId) { $newId = $TunnelId.Trim() }
        if (-not $newId) { throw '缺少 -TunnelId（形如 tunnel_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx）。' }
        if ($newId -notmatch '^tunnel_[0-9a-fA-F]{16,64}$') { throw "tunnel_id 格式不对：$newId" }
        $swYaml = Join-Path $env:APPDATA 'tunnel-client\local-file-mcp.yaml'
        if (-not (Test-Path $swYaml)) { throw "找不到隧道 profile：$swYaml" }

        $ck = (Get-Clipboard -Raw -ErrorAction Stop).Trim()
        if ($ck -cnotmatch '^sk-[A-Za-z0-9_\-]{16,}$') { throw '请先复制 Runtime API key。' }
        if (!$Yes -and (Read-Host '使用剪贴板中的 key 切换？[Y/n]').Trim() -notmatch '^(?:y(?:es)?)?$') { return }
        $sec = ConvertTo-SecureString $ck -AsPlainText -Force
        try {
            Invoke-AccountLock {
                $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fffffff'
                $bakDir = Join-Path $Proj "identity-backup-switch-$stamp"
                [IO.Directory]::CreateDirectory($bakDir) | Out-Null
                Copy-Item -LiteralPath $swYaml -Destination $bakDir
                if (Test-Path -LiteralPath $KeyFile) { Copy-Item -LiteralPath $KeyFile -Destination $bakDir }
                $entry = New-TunnelAccount "Tunnel-$stamp" $newId (ConvertFrom-SecureString $sec)
                Select-TunnelAccount $entry.ref
            }
        } finally { $sec.Dispose() }
    }

    'run' {
        if (Test-PrimaryPaused) { return }
        $mutex = [Threading.Mutex]::new($false, 'Local\LocalFileMCP-TunnelSupervisor')
        $ownsMutex = $false
        try { $ownsMutex = $mutex.WaitOne(0) }
        catch [Threading.AbandonedMutexException] { $ownsMutex = $true }
        if (-not $ownsMutex) {
            "[{0}] duplicate tunnel supervisor pid={1} exits; another supervisor owns mutex" -f (Get-Date -Format s), $PID |
                Out-File -Append -Encoding UTF8 $LogFile
            $mutex.Dispose()
            exit 0
        }
        Rotate-Log
        $prevInfo = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue
        "[{0}] === tunnel supervisor start (user={1}, pid={2}, prevResult={3}, prevRun={4}) ===" -f (Get-Date -Format s), $env:USERNAME, $PID, $prevInfo.LastTaskResult, $prevInfo.LastRunTime |
            Out-File -Append -Encoding UTF8 $LogFile

        try {
            $key = Get-KeyPlain
            if (-not $key) { throw '没有可用 key：请先 -Action save-key，或设置 CONTROL_PLANE_API_KEY。' }
            Set-Location $Proj
            $env:CONTROL_PLANE_API_KEY = $key
            "[{0}] tunnel credential loaded" -f (Get-Date -Format s) | Out-File -Append -Encoding UTF8 $LogFile

            if (-not (Test-Path -LiteralPath $BackendScript)) { throw "缺少 backend supervisor：$BackendScript" }
            if (-not (Test-BackendOperational)) {
                "[{0}] backend not ready; requesting independent backend task" -f (Get-Date -Format s) | Out-File -Append -Encoding UTF8 $LogFile
                $null = & $BackendScript -Action start
            }
            if (-not (Test-BackendOperational)) { throw 'backend is not operational (18181/18765)' }

            # 网络就绪预检仅影响公网 tunnel；backend 已独立运行，不随网络等待/失败而退出。
            $null = Wait-ControlPlane -TimeoutSeconds 180 -IntervalSeconds 5

            # 优先使用 tools\tunnel-client 中的程序，其次查找 PATH。
            $exe = Find-TunnelClient
            "[{0}] tunnel-client = {1}" -f (Get-Date -Format s), $exe | Out-File -Append -Encoding UTF8 $LogFile

            # Fast reconnect loop. A short control-plane disconnect must restart only the
            # tunnel transport, never AgentDock or the local MCP backend. Task Scheduler's
            # 1-minute RestartOnFailure remains only a wrapper-level fallback.
            $backoff = @(1, 2, 4, 8, 15, 30)
            $burst = 0
            while ($true) {
                $existing = @(Get-LocalMcpTunnelProcess)
                if ($existing.Count -gt 0) {
                    "[{0}] adopting existing tunnel pid={1}" -f (Get-Date -Format s), (($existing | ForEach-Object { $_.Id }) -join ',') |
                        Out-File -Append -Encoding UTF8 $LogFile
                    while (@(Get-LocalMcpTunnelProcess).Count -gt 0) { Start-Sleep -Seconds 2 }
                    "[{0}] adopted tunnel exited; reconnecting" -f (Get-Date -Format s) | Out-File -Append -Encoding UTF8 $LogFile
                }

                if (-not (Test-BackendOperational)) {
                    try { $null = & $BackendScript -Action start }
                    catch {
                        "[{0}] backend start failed before tunnel reconnect: {1}" -f (Get-Date -Format s), $_.Exception.Message |
                            Out-File -Append -Encoding UTF8 $LogFile
                        Start-Sleep -Seconds 2
                        continue
                    }
                }

                $started = Get-Date
                "[{0}] launching tunnel daemon burst={1}" -f (Get-Date -Format s), $burst | Out-File -Append -Encoding UTF8 $LogFile
                $prevEap = $ErrorActionPreference
                $ErrorActionPreference = 'Continue'
                try {
                    & $exe run --profile local-file-mcp 2>&1 |
                        ForEach-Object { "$_" | Out-File -Append -Encoding UTF8 $LogFile }
                    $code = $LASTEXITCODE
                } finally {
                    $ErrorActionPreference = $prevEap
                }
                $lifetime = ((Get-Date) - $started).TotalSeconds
                if ($lifetime -ge 60) { $burst = 0 } else { $burst = [Math]::Min($burst + 1, $backoff.Count - 1) }
                $delay = $backoff[$burst]
                "[{0}] tunnel daemon exited code={1} lifetime={2:N1}s; reconnect in {3}s; backend_preserved=true" -f (Get-Date -Format s), $code, $lifetime, $delay |
                    Out-File -Append -Encoding UTF8 $LogFile
                Start-Sleep -Seconds $delay
            }
        } catch {
            "[{0}] FATAL {1}" -f (Get-Date -Format s), $_.Exception.Message | Out-File -Append -Encoding UTF8 $LogFile
            "[{0}] stack: {1}" -f (Get-Date -Format s), $_.ScriptStackTrace | Out-File -Append -Encoding UTF8 $LogFile
            exit 1
        } finally {
            # Deliberately do NOT stop 18181/18765 here. Backend lifetime is owned by
            # LocalFileMCP-Backend and survives tunnel/control-plane failures.
            Remove-Item Env:CONTROL_PLANE_API_KEY -ErrorAction SilentlyContinue
            if ($ownsMutex) { try { $mutex.ReleaseMutex() } catch { } }
            $mutex.Dispose()
        }
    }

    'install' {
        $null = Find-TunnelClient
        if (-not (Test-Path -LiteralPath (Join-Path $Proj 'config\pinned-mcp-profile.yaml')) -or -not (Test-Path -LiteralPath $AccountYaml)) {
            throw 'Run setup_profile.ps1 before installing the tunnel.'
        }
        . (Join-Path $Proj 'agentdock\common.ps1')
        $dockPaths = Get-AgentDockPaths
        $null = Assert-AgentDockPinnedHost $dockPaths
        if (-not $dockPaths.Binary) { throw 'Supply agentdock/bin/agentdock.exe or set AGENTDOCK_BINARY before installing the tunnel.' }
        if (-not (Get-KeyPlain)) {
            throw "尚未保存 key。请先执行：  .\tunnel_service.ps1 -Action save-key"
        }
        if (-not (Test-Path -LiteralPath $BackendScript)) { throw "缺少 backend supervisor：$BackendScript" }

        $pywExe = Join-Path $Proj '.venv\Scripts\pythonw.exe'
        $launcher = Join-Path $Proj 'mcp_silent_launch.py'
        if (-not (Test-Path $pywExe)) { throw "缺少静默启动器组件：$pywExe" }
        if (-not (Test-Path $launcher)) { throw "缺少静默启动器组件：$launcher" }

        $backendAction = New-ScheduledTaskAction -Execute $pywExe `
            -Argument "`"$launcher`" `"$BackendScript`" -Action run" `
            -WorkingDirectory $Proj
        $tunnelAction = New-ScheduledTaskAction -Execute $pywExe `
            -Argument "`"$launcher`" `"$Self`" -Action run" `
            -WorkingDirectory $Proj
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
            -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
        $principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

        # Backend and tunnel are separate long-lived tasks. A tunnel failure therefore
        # cannot terminate AgentDock or the legacy MCP process tree.
        foreach ($spec in @(
            @($BackendTaskName, $backendAction, 'Local MCP backend supervisor: legacy MCP :18181 + AgentDock :18765'),
            @($TaskName, $tunnelAction, 'Local File MCP tunnel transport supervisor; backend-independent fast reconnect')
        )) {
            $name = [string]$spec[0]
            if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
                Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
                if ($name -eq $BackendTaskName) {
                    @(Get-LocalMcpBackendSupervisorProcess) | Stop-Process -Force -ErrorAction SilentlyContinue
                } elseif ($name -eq $TaskName) {
                    @(Get-LocalMcpTunnelSupervisorProcess) | Stop-Process -Force -ErrorAction SilentlyContinue
                }
                Unregister-ScheduledTask -TaskName $name -Confirm:$false
                Write-Host "已移除同名旧任务：$name"
            }
            Register-ScheduledTask -TaskName $name -Action $spec[1] `
                -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME) `
                -Settings $settings -Principal $principal -Description ([string]$spec[2]) -ErrorAction Stop | Out-Null
            Write-Host "已注册计划任务：$name" -ForegroundColor Green
        }

        # Watch is now a slow fallback, not the primary reconnect mechanism. The tunnel
        # wrapper itself reconnects in seconds; backend_service self-heals local layers.
        if (-not (Test-Path $WatchScript)) { throw "缺少看护脚本：$WatchScript" }
        $watchAction = New-ScheduledTaskAction -Execute $pywExe `
            -Argument "`"$launcher`" `"$WatchScript`"" `
            -WorkingDirectory $Proj
        $watchTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
            -RepetitionInterval (New-TimeSpan -Minutes 1) -RepetitionDuration ([TimeSpan]::MaxValue)
        $watchTrigger.Repetition.Duration = $null
        $watchSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
            -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
        if (Get-ScheduledTask -TaskName $WatchTaskName -ErrorAction SilentlyContinue) {
            Stop-ScheduledTask -TaskName $WatchTaskName -ErrorAction SilentlyContinue
            Unregister-ScheduledTask -TaskName $WatchTaskName -Confirm:$false
        }
        Register-ScheduledTask -TaskName $WatchTaskName -Action $watchAction -Trigger $watchTrigger `
            -Settings $watchSettings -Principal $principal `
            -Description 'Local File MCP fallback watchdog: verify backend/tunnel tasks once per minute' -ErrorAction Stop | Out-Null
        Write-Host "已注册计划任务：$WatchTaskName（每 1 分钟兜底探活）" -ForegroundColor Green
        Write-Host '  快恢复：tunnel wrapper 1/2/4/8/15/30s 退避，仅重连 tunnel，不动 backend'
        Write-Host '  backend：独立 task 每 2s 检查 18181/18765，局部自愈'
        Write-Host '  watchdog：每 1 分钟只负责兜底拉起缺失的 supervisor'
    }

    'uninstall' {
        foreach ($tn in @($WatchTaskName, $TaskName, $BackendTaskName)) {
            if (Get-ScheduledTask -TaskName $tn -ErrorAction SilentlyContinue) {
                Stop-ScheduledTask -TaskName $tn -ErrorAction SilentlyContinue
                Unregister-ScheduledTask -TaskName $tn -Confirm:$false
                Write-Host "已注销计划任务：$tn" -ForegroundColor Green
            } else { Write-Host "没有找到该计划任务：$tn" }
        }
        Invoke-AccountLock { Sync-TunnelPeers -Uninstall }
        @(Get-LocalMcpTunnelSupervisorProcess) | Stop-Process -Force -ErrorAction SilentlyContinue
        @(Get-LocalMcpBackendSupervisorProcess) | Stop-Process -Force -ErrorAction SilentlyContinue
        $dp = @(Get-LocalMcpTunnelProcess)
        if ($dp.Count -gt 0) { $dp | Stop-Process -Force -ErrorAction SilentlyContinue }
        if (Test-Path -LiteralPath $BackendScript) { $null = & $BackendScript -Action stop }
        if ($RemoveKey) {
            Invoke-AccountLock {
                if (Test-Path -LiteralPath $AccountYaml) {
                    $body = [IO.File]::ReadAllText($AccountYaml)
                    $line = Get-AccountLine $body
                    if ($line.Groups['ref'].Success) {
                        $ref = $line.Groups['ref'].Value
                        $plainLine = $line.Groups['prefix'].Value + '"' + $line.Groups['id'].Value + '"'
                        $legacyLine = $IdLine.Replace($body, $plainLine, 1)
                        if (Test-Path -LiteralPath $KeyFile) { Remove-Item -LiteralPath $KeyFile -Force }
                        Write-AccountFile $AccountYaml $legacyLine
                        Remove-Item -LiteralPath (Join-Path $AccountDir "credential-$ref.json") -Force
                    }
                }
                if (Test-Path -LiteralPath $KeyFile) { Remove-Item -LiteralPath $KeyFile -Force }
                Write-Host '已清除当前配置的本地密钥。其他已保存账号仍可在菜单中选择。'
            }
        }
        Write-Host '（tunnel-key.dpapi 默认保留；删除请加 -RemoveKey）'
    }

    'up' {
        Write-Host '=== Local File MCP 一键启动 + 体检 ===' -ForegroundColor Cyan
        $upPort = 18080
        $upYaml = Join-Path $env:APPDATA 'tunnel-client\local-file-mcp.yaml'
        if (Test-Path $upYaml) {
            $mm = Select-String -Path $upYaml -Pattern 'listen_addr:\s*"127\.0\.0\.1:(\d+)"'
            if ($mm) { $upPort = [int]$mm.Matches[0].Groups[1].Value }
        }

        if (-not (Get-ScheduledTask -TaskName $BackendTaskName -ErrorAction SilentlyContinue) -or
            -not (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue)) {
            Write-Host '任务未完整注册，先执行 install ...' -ForegroundColor Yellow
            & $Self -Action install | Out-Null
        }
        foreach ($tn in @($BackendTaskName, $TaskName, $WatchTaskName)) {
            $tt = Get-ScheduledTask -TaskName $tn -ErrorAction SilentlyContinue
            if ($tt -and -not $tt.Settings.Enabled) {
                Enable-ScheduledTask -TaskName $tn -ErrorAction SilentlyContinue | Out-Null
                Write-Host "  已重新启用任务: $tn"
            }
        }

        if (-not (Test-BackendOperational)) {
            Write-Host 'backend 未就绪，先独立拉起 18181/18765 ...' -ForegroundColor Yellow
            $null = & $BackendScript -Action start
        }
        Invoke-AccountLock { Sync-TunnelPeers }
        if (Test-PrimaryPaused) { Write-Host '主隧道已暂停，其他已启用账号按配置启动。'; return }
        $upAlive = Test-TunnelOperational -Port $upPort
        if (-not $upAlive) {
            Write-Host 'tunnel 未就绪，正在拉起（最多等 60s）...' -ForegroundColor Yellow
            Start-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            $stableChecks = 0
            for ($i = 0; $i -lt 30; $i++) {
                Start-Sleep -Seconds 2
                if (Test-TunnelOperational -Port $upPort) { $stableChecks++ } else { $stableChecks = 0 }
                if ($stableChecks -ge 3) { $upAlive = $true; break }
            }
        }
        Write-Host ''
        Show-Health
        Write-Host ''
        Write-Host '=== 看护 ===' -ForegroundColor Cyan
        $wi = Get-ScheduledTaskInfo -TaskName $WatchTaskName -ErrorAction SilentlyContinue
        if ($wi) { Write-Host "  $WatchTaskName 下次探活: $($wi.NextRunTime)" }
        else { Write-Host "  看护任务未注册 —— 请跑 -Action install" -ForegroundColor Yellow }
        Write-Host ''
        if ($upAlive) { Write-Host '就绪：backend 与 tunnel 已分离运行。' -ForegroundColor Green }
        else { Write-Host '仍未就绪 —— 看日志： -Action logs' -ForegroundColor Red }
    }

    'watch' {
        Write-Host '实时监控（Ctrl+C 退出）—— 每 5 秒刷新一行' -ForegroundColor Cyan
        Write-Host ''
        $wPort = 18080
        $wYaml = Join-Path $env:APPDATA 'tunnel-client\local-file-mcp.yaml'
        if (Test-Path $wYaml) {
            $mm2 = Select-String -Path $wYaml -Pattern 'listen_addr:\s*"127\.0\.0\.1:(\d+)"'
            if ($mm2) { $wPort = [int]$mm2.Matches[0].Groups[1].Value }
        }
        while ($true) {
            $wp = Get-LocalMcpTunnelProcess
            $whz = 'down'
            try { $whz = (Invoke-WebRequest "http://127.0.0.1:$wPort/healthz" -UseBasicParsing -TimeoutSec 3).Content.Trim() } catch { }
            $wi2 = Get-ScheduledTaskInfo -TaskName $WatchTaskName -ErrorAction SilentlyContinue
            $nextTick = '-'
            if ($wi2 -and $wi2.NextRunTime) { $nextTick = $wi2.NextRunTime.ToString('HH:mm:ss') }
            $lastCall = '-'
            if (Test-Path $LogFile) {
                $t = Get-Content $LogFile -Tail 400 -ErrorAction SilentlyContinue |
                     Where-Object { $_ -notmatch '^\{' -and $_ -match 'Request' } | Select-Object -Last 1
                if ($t) { $lastCall = $t.Trim().Substring(0, [Math]::Min(28, $t.Trim().Length)) }
            }
            $ok = ($whz -eq 'live')
            $line = "[{0}] {1} pid={2,-6} healthz={3,-5} 看护下次={4}  最近MCP请求={5}" -f `
                (Get-Date -Format 'HH:mm:ss'), $(if ($ok) { 'OK' } else { '!!' }), ($wp.Id -join ','), $whz, $nextTick, $lastCall
            if ($ok) { Write-Host $line -ForegroundColor Green } else { Write-Host $line -ForegroundColor Red }
            Start-Sleep -Seconds 5
        }
    }

    'logs' {
        Write-Host '=== tunnel.log（脚本事件 + 守护进程输出）tail 30 ===' -ForegroundColor Cyan
        if (Test-Path $LogFile) { Get-Content $LogFile -Tail 30 } else { Write-Host '  暂无' }
        Write-Host ''
        Write-Host '=== tunnel_watch.log（看护心跳）tail 12 ===' -ForegroundColor Cyan
        if (Test-Path $WatchLog) { Get-Content $WatchLog -Tail 12 } else { Write-Host '  暂无心跳' }
        Write-Host ''
        Write-Host '=== backend.log（独立 backend supervisor）tail 12 ===' -ForegroundColor Cyan
        $backendLog = Join-Path $Proj 'backend.log'
        if (Test-Path $backendLog) { Get-Content $backendLog -Tail 12 } else { Write-Host '  暂无' }
        Write-Host ''
        Write-Host '=== 守护进程 stderr（若曾使用文件重定向）tail 8 ===' -ForegroundColor Cyan
        if (Test-Path $DaemonErr) { Get-Content $DaemonErr -Tail 8 } else { Write-Host '  （当前模式：输出统一在 tunnel.log）' }
    }

    'stop' {
        Write-Host '=== 停止 Local File MCP ===' -ForegroundColor Cyan
        foreach ($tn in @($WatchTaskName, $TaskName, $BackendTaskName)) {
            $tt = Get-ScheduledTask -TaskName $tn -ErrorAction SilentlyContinue
            if ($tt) {
                if ($tt.Settings.Enabled) {
                    Disable-ScheduledTask -TaskName $tn -ErrorAction SilentlyContinue | Out-Null
                    Write-Host "  已禁用任务: $tn"
                }
                Stop-ScheduledTask -TaskName $tn -ErrorAction SilentlyContinue
            }
        }
        Invoke-AccountLock { Sync-TunnelPeers -StopAll }
        @(Get-LocalMcpTunnelSupervisorProcess) | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Seconds 1
        $dp = @(Get-LocalMcpTunnelProcess)
        if ($dp.Count -gt 0) {
            Write-Host "  停止 tunnel-client pid=$(($dp.Id) -join ',') ..."
            $dp | Stop-Process -Force -ErrorAction SilentlyContinue
        }
        if (Test-Path -LiteralPath $BackendScript) { $null = & $BackendScript -Action stop }
        Start-Sleep -Seconds 1
        $dpLeft = @(Get-LocalMcpTunnelProcess)
        $httpLeft = @(Get-LocalMcpHttpProcess)
        $portLeft = Get-NetTCPConnection -LocalPort 18080 -ErrorAction SilentlyContinue
        Write-Host ''
        Write-Host "  tunnel-client : $(if ($dpLeft.Count) { "仍在运行 pid=$(($dpLeft.Id) -join ',')" } else { '已停止' })" -ForegroundColor $(if ($dpLeft.Count) { 'Yellow' } else { 'Green' })
        Write-Host "  legacy MCP    : $(if ($httpLeft.Count) { "仍在运行 pid=$(($httpLeft.Id) -join ',')" } else { '已停止' })" -ForegroundColor $(if ($httpLeft.Count) { 'Yellow' } else { 'Green' })
        Write-Host "  AgentDock     : $(if (Test-AgentDockOuter) { '仍在运行' } else { '已停止' })"
        Write-Host "  端口 18080    : $(if ($portLeft) { '仍被占用' } else { '已释放' })"
        Write-Host ''
        Write-Host 'ChatGPT 侧此刻会连不上（预期）。恢复请运行： -Action up' -ForegroundColor Yellow
    }

    'status' {
        Show-ParallelAccounts
        Write-Host '=== 计划任务 ===' -ForegroundColor Cyan
        foreach ($tn in @($BackendTaskName, $TaskName, $WatchTaskName)) {
            $t = Get-ScheduledTask -TaskName $tn -ErrorAction SilentlyContinue
            if ($t) {
                $info = Get-ScheduledTaskInfo -TaskName $tn
                Write-Host "  $tn | State=$($t.State) | LastRun=$($info.LastRunTime) | LastResult=$($info.LastTaskResult) | NextRun=$($info.NextRunTime)"
            } else { Write-Host "  $tn 未注册" -ForegroundColor Yellow }
        }

        Write-Host ''
        Write-Host '=== key 存储 ===' -ForegroundColor Cyan
        $active = $null
        if (Test-Path -LiteralPath $AccountYaml) { $active = Get-ProfileAccount (Get-AccountLine ([IO.File]::ReadAllText($AccountYaml))) }
        if ($active) { Write-Host "  当前配置账号：$($active.name)（DPAPI 加密）" }
        elseif (Test-Path $KeyFile) { Write-Host "  已保存（DPAPI 加密）: $KeyFile" } else { Write-Host '  未保存' }

        Write-Host ''
        Write-Host '=== 守护进程健康 ===' -ForegroundColor Cyan
        Show-Health

        Write-Host ''
        Write-Host '=== MCP 工具面指纹（与 ChatGPT 手上快照比对用）===' -ForegroundColor Cyan
        $fp = Get-ToolFingerprint
        if ($fp) {
            Write-Host "  工具数|sha256前16位 = $($fp[0])"
            $fp[1..($fp.Count - 1)] | ForEach-Object { Write-Host "    $_" }
            Write-Host ''
            Write-Host '  如 ChatGPT 侧工具与此不符，去 Connector 设置刷新工具动作。' -ForegroundColor Yellow
        } else { Write-Host '  无法计算（缺少 venv/python）' -ForegroundColor Yellow }

        Write-Host ''
        Write-Host '=== 看护心跳（tunnel_watch.log tail）===' -ForegroundColor Cyan
        if (Test-Path $WatchLog) { Get-Content $WatchLog -Tail 5 } else { Write-Host '  暂无心跳' }

        Write-Host ''
        Write-Host '=== 近期日志（tunnel.log tail）===' -ForegroundColor Cyan
        if (Test-Path $LogFile) { Get-Content $LogFile -Tail 8 } else { Write-Host '  暂无日志' }
    }
}
