# inspect_tunnel.ps1
# 只读查询隧道元数据与关联信息（admin tunnels get 允许使用 Runtime key）
#
# 用法（在本包 local_file_mcp 目录下）：
#   powershell -ExecutionPolicy Bypass -File .\inspect_tunnel.ps1
#
# 只做读取，不修改任何东西。Runtime key 用完立即从环境变量清除。

param([Parameter(Mandatory)][ValidatePattern('^tunnel_[0-9a-fA-F]{16,64}$')][string]$TunnelId)

$ErrorActionPreference = 'Stop'

. (Join-Path $PSScriptRoot 'mcp_service_process.ps1')
$exe = Find-TunnelClient
Write-Host ''
Write-Host 'Tunnel inspect (read-only)' -ForegroundColor Cyan
Write-Host "TunnelId: $TunnelId"
Write-Host ''

$sec = Read-Host '输入 Runtime API key（不回显；仅本进程内存，退出即清除）' -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)

try {
    $env:CONTROL_PLANE_API_KEY = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)

    Write-Host ''
    Write-Host '=== admin tunnels get (JSON) ===' -ForegroundColor Cyan
    & $exe admin tunnels get $TunnelId --json
    Write-Host "exit=$LASTEXITCODE"

    Write-Host ''
    Write-Host '=== admin tunnels get (文本) ===' -ForegroundColor Cyan
    & $exe admin tunnels get $TunnelId
    Write-Host "exit=$LASTEXITCODE"
} finally {
    Remove-Item Env:CONTROL_PLANE_API_KEY -ErrorAction SilentlyContinue
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    $sec.Dispose()
    Write-Host ''
    Write-Host 'key 已从环境变量清除。' -ForegroundColor Green
}
