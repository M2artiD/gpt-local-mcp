@echo off
rem mcpctl - Local File MCP tunnel control shim
rem usage: mcpctl up ^| stop ^| status ^| watch ^| logs ^| install ^| uninstall ^| save-key ^| switch
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0..\..\tunnel_service.ps1" %*
