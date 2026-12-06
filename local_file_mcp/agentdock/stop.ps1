# @failureMode fail-closed
[CmdletBinding()]
param()

. (Join-Path $PSScriptRoot 'common.ps1')
$paths = Get-AgentDockPaths
$process = Read-AgentDockPid $paths
if (-not $process) {
    Remove-Item -Force -LiteralPath $paths.PidFile -ErrorAction SilentlyContinue
    [pscustomobject]@{ state = 'already_stopped' } | ConvertTo-Json
    return
}
Stop-Process -Id $process.Id -ErrorAction Stop
$process.WaitForExit(10000)
if (-not $process.HasExited) { Stop-Process -Id $process.Id -Force -ErrorAction Stop }
Remove-Item -Force -LiteralPath $paths.PidFile -ErrorAction SilentlyContinue
[pscustomobject]@{ state = 'stopped'; pid = $process.Id } | ConvertTo-Json
