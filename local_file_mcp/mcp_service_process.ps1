function Find-TunnelClient {
    $local = Join-Path $PSScriptRoot 'tools\tunnel-client\tunnel-client.exe'
    if (Test-Path -LiteralPath $local -PathType Leaf) { return $local }
    $command = Get-Command -Name 'tunnel-client.exe' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($command) { return $command.Source }
    throw 'Supply the Secure MCP tunnel-client executable under tools/tunnel-client/ or add its installation directory to PATH.'
}

function Assert-LocalMcpProfileOwnership([string]$ProjectDirectory) {
    $profile = Join-Path $env:APPDATA 'tunnel-client\local-file-mcp.yaml'
    $owner = "$profile.owner"
    if (-not [IO.File]::Exists($profile) -or -not [IO.File]::Exists($owner)) {
        throw 'Run setup_profile.ps1 to initialize this installation before using the tunnel.'
    }
    if ([IO.File]::ReadAllText($owner) -ine $ProjectDirectory) { throw 'The roaming tunnel profile belongs to another installation.' }
}

function Assert-LocalMcpTaskOwnership([string]$ProjectDirectory) {
    foreach ($name in 'LocalFileMCP-Tunnel','LocalFileMCP-Backend','LocalFileMCP-Watch') {
        foreach ($task in @(Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue)) {
            $actions = @($task.Actions)
            if ($task.TaskPath -ne '\' -or $actions.Count -ne 1 -or $actions[0].WorkingDirectory -ne $ProjectDirectory) {
                throw "Scheduled task '$name' belongs to another installation."
            }
        }
    }
}

# Only this named tunnel profile. Missing command-line evidence matches nothing.
function Get-LocalMcpTunnelProcess {
    $pattern = '(?i)(?:^|\s)--profile\s+(?:"local-file-mcp"|local-file-mcp)(?=\s|$)'
    $matches = @(Get-CimInstance Win32_Process -Filter "Name='tunnel-client.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -and $_.CommandLine -match $pattern })
    foreach ($entry in $matches) {
        Get-Process -Id $entry.ProcessId -ErrorAction SilentlyContinue
    }
}

# Only the Python process whose command line names this project's dedicated
# Streamable HTTP entry point. Other Python/uvicorn processes never match.
function Get-LocalMcpHttpProcess {
    $entry = [regex]::Escape((Join-Path $PSScriptRoot 'mcp_http_server.py'))
    $listeners = @(Get-NetTCPConnection -State Listen -LocalPort 18181 -ErrorAction SilentlyContinue)
    $seen = @{}
    foreach ($listener in $listeners) {
        $pidValue = [int]$listener.OwningProcess
        while ($pidValue -gt 0 -and -not $seen.ContainsKey($pidValue)) {
            $procInfo = Get-CimInstance Win32_Process -Filter "ProcessId=$pidValue" -ErrorAction SilentlyContinue
            if (-not $procInfo -or $procInfo.Name -notmatch '^(?i:pythonw?\.exe)$' -or
                -not $procInfo.CommandLine -or $procInfo.CommandLine -notmatch $entry) { break }
            $seen[$pidValue] = $true
            Get-Process -Id $pidValue -ErrorAction SilentlyContinue
            $pidValue = [int]$procInfo.ParentProcessId
        }
    }
}

function Get-LocalMcpBackendSupervisorProcess {
    $entry = [regex]::Escape((Join-Path $PSScriptRoot 'backend_service.ps1'))
    $matches = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            $_.CommandLine -and $_.CommandLine -match $entry -and
            $_.CommandLine -match '(?i)-Action\s+run(?:\s|$)'
        })
    foreach ($entryProcess in $matches) {
        Get-Process -Id $entryProcess.ProcessId -ErrorAction SilentlyContinue
    }
}

function Get-LocalMcpTunnelSupervisorProcess {
    $entry = [regex]::Escape((Join-Path $PSScriptRoot 'tunnel_service.ps1'))
    $matches = @(Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object {
            $_.CommandLine -and $_.CommandLine -match $entry -and
            $_.CommandLine -match '(?i)-Action\s+run(?:\s|$)'
        })
    foreach ($entryProcess in $matches) {
        Get-Process -Id $entryProcess.ProcessId -ErrorAction SilentlyContinue
    }
}
