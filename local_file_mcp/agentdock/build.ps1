# @failureMode fail-closed
[CmdletBinding()]
param([Parameter(Mandatory)][string]$Source)

$ErrorActionPreference = 'Stop'
$sourceRoot = (Resolve-Path -LiteralPath $Source).Path
$outDir = Join-Path $PSScriptRoot 'bin'
$out = Join-Path $outDir 'agentdock.exe'
New-Item -ItemType Directory -Force -Path $outDir | Out-Null
Push-Location $sourceRoot
try {
    & go build -trimpath -o $out ./cmd/agentdock
    if ($LASTEXITCODE -ne 0) { throw "go build failed with exit code $LASTEXITCODE" }
} finally { Pop-Location }
Get-Item $out | Select-Object FullName,Length,LastWriteTime | ConvertTo-Json
