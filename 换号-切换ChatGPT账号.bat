@echo off
chcp 65001 >nul 2>&1
title Local File MCP - Accounts
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0local_file_mcp\tunnel_service.ps1" -Action accounts
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
