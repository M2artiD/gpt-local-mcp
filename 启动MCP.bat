@echo off
chcp 65001 >nul 2>&1
title Local File MCP - START
echo ============================================
echo   Local File MCP  -  START
echo   Streamable HTTP 127.0.0.1:18181 + Secure Tunnel
echo ============================================
echo.
call "%~dp0local_file_mcp\mcpctl.cmd" up
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (
  echo START FAILED. Exit code: %RC%
) else (
  echo START OK. healthz/readyz and main channel were checked.
)
echo Press any key to close.
pause >nul
exit /b %RC%
