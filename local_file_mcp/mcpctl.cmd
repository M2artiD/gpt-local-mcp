@echo off
rem mcpctl - Local File MCP control (same as the copy on PATH)
rem usage: mcpctl up ^| stop ^| status ^| watch ^| logs ^| install ^| uninstall ^| save-key ^| switch
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0tunnel_service.ps1" %*
