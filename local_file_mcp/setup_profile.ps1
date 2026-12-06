# @failureMode fail-closed
[CmdletBinding()]
param([string]$TunnelId = '')

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'tunnel_accounts.ps1')
$project = (Resolve-Path -LiteralPath $PSScriptRoot).Path
$example = Join-Path $project 'config\pinned-mcp-profile.example.yaml'
$reference = Join-Path $project 'config\pinned-mcp-profile.yaml'
$owner = "$AccountYaml.owner"
if (-not $TunnelId) { $TunnelId = Read-Host 'Tunnel ID' }
$TunnelId = $TunnelId.Trim()
if ($TunnelId -cnotmatch '^tunnel_[0-9a-fA-F]{16,64}$') { throw 'Invalid Tunnel ID.' }
$profile = [IO.File]::ReadAllText($example).Replace('__TUNNEL_ID__', $TunnelId)
if ((Get-AccountLine $profile).Groups['id'].Value -cne $TunnelId) { throw 'Invalid tunnel profile template.' }

Invoke-AccountLock {
    $ownsProfile = [IO.File]::Exists($owner)
    if ($ownsProfile -and [IO.File]::ReadAllText($owner) -ine $project) {
        throw 'The roaming tunnel profile belongs to another installation.'
    }
    if ([IO.File]::Exists($AccountYaml)) {
        if (-not $ownsProfile) { throw 'An existing roaming profile has no ownership marker. Use a separate Windows account for this installation.' }
        $active = Get-AccountLine ([IO.File]::ReadAllText($AccountYaml))
        if ($active.Groups['id'].Value -cne $TunnelId) { throw 'A different primary tunnel is already selected. Use the account management tools.' }
    }
    [IO.Directory]::CreateDirectory((Split-Path -Parent $AccountYaml)) | Out-Null
    if (-not $ownsProfile) { Write-AccountFile $owner $project }
    if (-not [IO.File]::Exists($reference)) { Write-AccountFile $reference $profile }
    if (-not [IO.File]::Exists($AccountYaml)) { Write-AccountFile $AccountYaml $profile }
}
Write-Host 'Local tunnel profile configured. Run .\mcpctl.cmd save-key to store your own runtime credential.'
