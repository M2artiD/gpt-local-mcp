# Local process integration test. Scheduler calls are simulated; the workers,
# encrypted credential store, separate client processes and HTTP probes are real.
$ErrorActionPreference = 'Stop'
$src = Split-Path -Parent $PSScriptRoot
$dir = Join-Path ([IO.Path]::GetTempPath()) ('mcp-peers-' + [guid]::NewGuid().ToString('N'))
$savedAppData = $env:APPDATA
$savedStaleFixture = $env:FIXTURE_STALE_ID
$jobsByName = @{}
function Check([bool]$value, [string]$message) { if (!$value) { throw $message } }
try {
    Set-StrictMode -Version Latest
    $env:APPDATA = $dir
    $bin = [IO.Directory]::CreateDirectory((Join-Path $dir 'tools/tunnel-client')).FullName
    foreach ($name in 'tunnel_service.ps1','tunnel_accounts.ps1','tunnel_peers.ps1','mcp_service_process.ps1') {
        Copy-Item -LiteralPath (Join-Path $src $name) -Destination $dir
    }
    # Accept requests only if the CLI references the matching record's key.
    # The fixture has no outbound networking; it binds an OS-assigned loopback port.
    Add-Type -OutputAssembly (Join-Path $bin 'tunnel-client.exe') -OutputType ConsoleApplication -TypeDefinition @'
using System;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Text;
public class Fixture {
    static string Value(string[] args, string flag) {
        int i = Array.IndexOf(args, flag);
        return i < 0 ? "" : args[i + 1];
    }
    public static int Main(string[] args) {
        string id = Value(args, "--control-plane.tunnel-id");
        if (Environment.GetEnvironmentVariable("CONTROL_PLANE_API_KEY") != "sk-fixture-" + id ||
            Value(args, "--control-plane.api-key") != "env:CONTROL_PLANE_API_KEY" ||
            Value(args, "--health.listen-addr") != "127.0.0.1:0") return 3;
        var server = new TcpListener(IPAddress.Loopback, 0);
        server.Start();
        File.WriteAllText(Value(args, "--health.url-file"), "http://127.0.0.1:" + ((IPEndPoint)server.LocalEndpoint).Port);
        while (true) using (var client = server.AcceptTcpClient()) {
            var stream = client.GetStream();
            var reader = new StreamReader(stream);
            string request = reader.ReadLine();
            if (request == null) continue;
            while (!String.IsNullOrEmpty(reader.ReadLine())) {}
            long pollTimestamp = DateTimeOffset.UtcNow.ToUnixTimeSeconds();
            if (id == Environment.GetEnvironmentVariable("FIXTURE_STALE_ID")) pollTimestamp -= 600;
            string body = request.Contains("/metrics") ?
                "commands_poll_last_successful_timestamp_seconds " + pollTimestamp :
                request.Contains("/api/status") ?
                "{\"control_plane_tunnel_id\":\"" + id + "\",\"channels\":[{\"name\":\"main\",\"probe_status\":\"ok\"}]}" : "{}";
            byte[] payload = Encoding.ASCII.GetBytes("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: " + body.Length + "\r\n\r\n" + body);
            stream.Write(payload, 0, payload.Length);
        }
    }
}
'@
    function Read-Host { 'q' }
    . (Join-Path $dir 'tunnel_service.ps1') -Action accounts
    [IO.Directory]::CreateDirectory((Split-Path $AccountYaml)) | Out-Null
    $primary = 'tunnel_' + '0' * 32
    $fixturePrimaryId = $primary
    $peerConnectionState = ${function:Get-AccountConnectionState}
    function Get-AccountConnectionState([string]$ExpectedId, [string]$Url) {
        if ($ExpectedId -ceq $fixturePrimaryId) { return 'primary fixture' }
        & $peerConnectionState $ExpectedId $Url
    }
    $body = "control_plane:`n  tunnel_id: `"$primary`"`n"
    Write-AccountFile $AccountYaml $body
    function New-Fixture($Label, $Digit) {
        $id = 'tunnel_' + $Digit * 32
        $secret = ConvertTo-SecureString "sk-fixture-$id" -AsPlainText -Force
        try { New-TunnelAccount $Label $id (ConvertFrom-SecureString $secret) } finally { $secret.Dispose() }
    }
    function Get-OwnedPeerTasks { $jobsByName.Values }
    function New-ScheduledTaskAction($Execute,$Argument,$WorkingDirectory) { @{Arguments=$Argument;WorkingDirectory=$WorkingDirectory} }
    function New-ScheduledTaskSettingsSet { @{} }
    function New-ScheduledTaskPrincipal { @{} }
    function Get-ScheduledTask { @{Settings=@{Enabled=$true}; Actions=@{WorkingDirectory=$dir}} }
    function Register-ScheduledTask($TaskName,$Action,$Principal,$Settings) {
        $job = [pscustomobject]@{TaskName=$TaskName; Settings=@{Enabled=$true}; State='Ready'; Child=$null; Action=$Action}
        $jobsByName[$TaskName] = $job
        $job
    }
    function Start-ScheduledTask($InputObject) {
        $arguments = $InputObject.Action.Arguments
        Check ($arguments -match '-Action run-peer -AccountRef ([a-f0-9]{32})$') 'Wrong scheduled action'
        $ref = $Matches[1]
        $InputObject.Child = Start-Process powershell -WindowStyle Hidden -PassThru -RedirectStandardError "$dir\$ref.err" -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$dir\tunnel_service.ps1`" -Action run-peer -AccountRef $ref"
        $InputObject.State = 'Running'
    }
    function Disable-ScheduledTask($InputObject) { $InputObject.Settings.Enabled = $false }
    function Enable-ScheduledTask($InputObject) { $InputObject.Settings.Enabled = $true }
    function Stop-ScheduledTask($InputObject) {
        if ($InputObject.Child -and !$InputObject.Child.HasExited) { $InputObject.Child.Kill(); $InputObject.Child.WaitForExit(5000) | Out-Null }
        $InputObject.State = 'Ready'
    }
    function Wait-Online($Record) {
        $deadline = [datetime]::UtcNow.AddSeconds(15)
        do {
            if ((Get-PeerState $Record) -eq '在线') { return }
            Start-Sleep -Milliseconds 150
        } while ([datetime]::UtcNow -lt $deadline)
        $log = Join-Path $dir "$($Record.ref).err"
        $errorText = if (Test-Path $log) { [IO.File]::ReadAllText($log) }
        throw "Fixture $($Record.name) did not connect. $(Get-PeerState $Record) $errorText"
    }
    function Wait-Health($Record) {
        $deadline = [datetime]::UtcNow.AddSeconds(15)
        do {
            if (Test-Path (Get-PeerHealthFile $Record.ref)) { return }
            Start-Sleep -Milliseconds 150
        } while ([datetime]::UtcNow -lt $deadline)
        throw "Fixture $($Record.name) did not publish a health URL."
    }
    $a = New-Fixture AccountA '1'
    $testId = 'tunnel_' + '2' * 32
    $secret = ConvertTo-SecureString " sk-fixture-$testId " -AsPlainText -Force
    try { Add-ParallelAccount AccountB $testId $secret } finally { $secret.Dispose() }
    $b = Get-TunnelAccounts | Where-Object tunnel -eq $testId
    $null = New-Fixture Primary '0'
    Sync-TunnelPeers
    Check ($jobsByName.Count -eq 2) "Expected two scheduled tasks, got $($jobsByName.Count)"
    Wait-Online $a
    Wait-Online $b
    Check ($jobsByName.Count -eq 2) 'Primary tunnel started twice'
    $urlA = [IO.File]::ReadAllText((Get-PeerHealthFile $a.ref))
    $urlB = [IO.File]::ReadAllText((Get-PeerHealthFile $b.ref))
    Check ($urlA -ne $urlB) 'Peer health port collision'
    $pidB = $jobsByName["$PeerPrefix$($b.ref)"].Child.Id
    $jobA = $jobsByName["$PeerPrefix$($a.ref)"]
    Stop-PeerClient $a.ref
    Check ($jobA.Child.WaitForExit(5000)) 'Worker stayed running after client exit'
    $jobA.State = 'Ready'
    Sync-TunnelPeers
    Wait-Online $a
    Check ((Get-PeerState $b) -eq '在线') 'Peer failure affected sibling'
    $env:FIXTURE_STALE_ID = $a.tunnel
    Stop-PeerClient $a.ref
    Check ($jobA.Child.WaitForExit(5000)) 'Stale fixture worker stayed running'
    $jobA.State = 'Ready'
    Sync-TunnelPeers
    Wait-Health $a
    Check ((Get-PeerState $a) -eq '轮询停滞') 'Stale poll was not detected'
    $stalePid = $jobsByName["$PeerPrefix$($a.ref)"].Child.Id
    $restarted = Repair-StalePeers
    Check ($restarted -eq 1) "Expected one stale peer repair, got $restarted"
    Wait-Health $a
    Check ($jobsByName["$PeerPrefix$($a.ref)"].Child.Id -ne $stalePid) 'Stale peer worker was not restarted'
    $env:FIXTURE_STALE_ID = ''
    Stop-PeerClient $a.ref
    $jobA.State = 'Ready'
    Sync-TunnelPeers
    Wait-Online $a
    Set-TunnelAccountEnabled $a.ref $a.tunnel $false
    Check ((Get-PeerState $a) -ne '在线' -and (Get-PeerState $b) -eq '在线') 'Pause affected wrong account'
    Set-TunnelAccountEnabled $a.ref $a.tunnel $true
    Wait-Online $a
    Check ($pidB -eq $jobsByName["$PeerPrefix$($b.ref)"].Child.Id) 'Healthy sibling restarted'
    Check ([IO.File]::ReadAllText($AccountYaml) -ceq $body) 'Primary profile changed'
    Sync-TunnelPeers -StopAll
    Check ((Get-PeerState $a) -ne '在线' -and (Get-PeerState $b) -ne '在线') 'Global stop missed a peer'
    Write-Host 'PASS: simultaneous workers, separate keys and ports, primary deduplication, crash recovery, pause, resume and global stop'
} finally {
    foreach ($job in $jobsByName.Values) { Stop-PeerTask $job }
    $env:APPDATA = $savedAppData
    $env:FIXTURE_STALE_ID = $savedStaleFixture
    $target = [IO.Path]::GetFullPath($dir)
    if ((Split-Path $target) -eq [IO.Path]::GetTempPath().TrimEnd('\') -and (Split-Path $target -Leaf) -match '^mcp-peers-[a-f0-9]{32}$') {
        Remove-Item -LiteralPath $target -Recurse -Force
    }
}
