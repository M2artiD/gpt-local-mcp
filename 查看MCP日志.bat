@echo off
chcp 65001 >nul 2>&1
title Local File MCP - LOGS
echo ============================================
echo   Local File MCP  -  LOGS
echo ============================================
echo.
call "%~dp0local_file_mcp\mcpctl.cmd" logs
set "RC=%ERRORLEVEL%"
echo.
echo Press any key to close.
pause >nul
exit /b %RC%
