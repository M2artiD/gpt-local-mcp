[CmdletBinding()]
param([string]$PythonExe)

$ErrorActionPreference = 'Stop'
$ProjectDir = (Resolve-Path $PSScriptRoot).Path
$Workspace = Join-Path $env:USERPROFILE 'Documents\AI-Workspace'
New-Item -ItemType Directory -Force -Path $Workspace | Out-Null

Write-Host ''
Write-Host 'Local File MCP - Windows installer' -ForegroundColor Cyan
Write-Host "Project:   $ProjectDir"
Write-Host "Workspace: $Workspace"
Write-Host ''

$VenvDir = Join-Path $ProjectDir '.venv'
$VenvPython = Join-Path $VenvDir 'Scripts\python.exe'
if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
    $candidates = if ($PythonExe) { @($PythonExe) } else { @('py.exe', 'python.exe') }
    $created = $false
    foreach ($candidate in $candidates) {
        $interpreter = Get-Command -Name $candidate -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $interpreter) { continue }
        $options = if ($interpreter.Name -ieq 'py.exe') { @('-3') } else { @() }
        & $interpreter.Source @options -c "import sys; sys.exit(sys.version_info < (3, 10))"
        if ($LASTEXITCODE -ne 0) { continue }
        & $interpreter.Source @options -m venv $VenvDir
        if ($LASTEXITCODE -eq 0 -and (Test-Path -LiteralPath $VenvPython -PathType Leaf)) { $created = $true; break }
    }
    if (-not $created) { throw 'Could not create a Python 3.10+ virtual environment. Supply -PythonExe with the path to a working interpreter.' }
}
& $VenvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) { throw 'pip upgrade failed.' }
& $VenvPython -m pip install -r (Join-Path $ProjectDir 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed. Check your network and retry.' }

$Config = [ordered]@{
  mcpServers = [ordered]@{
    local_file_mcp = [ordered]@{
      command = $VenvPython
      args = @((Join-Path $ProjectDir 'server.py'))
      env = [ordered]@{ LOCAL_MCP_ROOT = $Workspace }
    }
  }
}
$ConfigPath = Join-Path $ProjectDir 'mcp-config-for-claude-cursor.json'
[IO.File]::WriteAllText($ConfigPath, ($Config | ConvertTo-Json -Depth 8), [Text.UTF8Encoding]::new($false))

$VsCodeConfig = [ordered]@{
  servers = [ordered]@{
    local_file_mcp = [ordered]@{
      type = 'stdio'
      command = $VenvPython
      args = @((Join-Path $ProjectDir 'server.py'))
      env = [ordered]@{ LOCAL_MCP_ROOT = $Workspace }
    }
  }
}
$VsCodePath = Join-Path $ProjectDir 'mcp-config-for-vscode.json'
[IO.File]::WriteAllText($VsCodePath, ($VsCodeConfig | ConvertTo-Json -Depth 8), [Text.UTF8Encoding]::new($false))

Write-Host ''
Write-Host 'Installation complete.' -ForegroundColor Green
Write-Host "Workspace: $Workspace"
Write-Host "Claude Desktop / Cursor config snippet: $ConfigPath"
Write-Host "VS Code config snippet: $VsCodePath"
Write-Host ''
Write-Host 'Next: follow ..\README.md to copy the matching MCP config into your AI client, then restart that client.'
Write-Host 'Security: only the workspace folder above is exposed. Do not place passwords, API keys, or sensitive documents there unless you intend the AI client to access them.'
