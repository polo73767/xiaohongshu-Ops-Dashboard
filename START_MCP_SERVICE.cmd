@echo off
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File ".\scripts\start_xiaohongshu_mcp.ps1" -Mode service
pause
