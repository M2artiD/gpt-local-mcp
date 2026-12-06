@echo off
chcp 65001 >nul 2>&1
title Local File MCP - STOP
echo ============================================
echo   Local File MCP  -  STOP
echo   Stops this profile and its loopback HTTP process only
echo ============================================
echo.
call "%~dp0local_file_mcp\mcpctl.cmd" stop
set "RC=%ERRORLEVEL%"
echo.
if not "%RC%"=="0" (echo STOP FAILED. Exit code: %RC%) else (echo STOP OK.)
echo Press any key to close.
pause >nul
exit /b %RC%
